import asyncio
import ipaddress
import logging
import math
import re
import signal
import sys
import time
import traceback
from functools import partial
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

from tornado import autoreload
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httputil import HTTPHeaders
from tornado.ioloop import IOLoop
from tornado.log import app_log
from tornado.simple_httpclient import HTTPTimeoutError
from tornado.web import (
    Application,
    HTTPError,
    RequestHandler,
    StaticFileHandler,
    stream_request_body,
)

from .config import SatelliteConfig
from .controller import (
    BaseHandler,
    alias_handlers,
    audit_logs_handler,
    flow_handlers,
)
from .controller.exceptions import NotFoundError
from .controller.route_handlers import RouteHandler, RoutesHandler
from .controller.websocket_connection import ClientConnection
from .proxy.manager import ProxyManager
from .spec import build_openapi_spec


logger = logging.getLogger()
access_logger = logging.getLogger('tornado.access')

# Headers that describe one hop's connection, not the message itself. Tornado's
# server has already answered an Expect header.
HOP_BY_HOP_HEADERS = frozenset(
    {
        'connection',
        'expect',
        'keep-alive',
        'proxy-authenticate',
        'proxy-authorization',
        'te',
        'trailer',
        'transfer-encoding',
        'upgrade',
    }
)

# The characters Tornado refuses in a header value.
CONTROL_CHARACTERS = re.compile(r'[\x00-\x1f]')

# Limits of the reverse proxy on the public port, which holds a request and
# its response in memory. The request's own limit is a setting,
# max_request_size. These are the ones Tornado applied by default.
MAX_RESPONSE_SIZE = 100 * 1024 * 1024  # Bytes.
REQUEST_TIMEOUT = 300  # Seconds for the whole exchange with the upstream.

# The public port counts each caller's /api/* requests in windows of this
# many seconds, against the rate_limit_per_minute setting.
RATE_LIMIT_WINDOW = 60
# The callers past this many in one window share a count, so that addresses
# made up by the sender can't use up the memory.
MAX_COUNTED_CALLERS = 100_000

# A path still percent-encoded after this many decodes is refused. Each decode
# reads the whole path, so a long one could otherwise take seconds.
MAX_PATH_DECODES = 5


class _ResponseTooLarge(Exception):
    """Stops the fetch of a response larger than MAX_RESPONSE_SIZE."""


def _is_not_response_too_large(record: logging.LogRecord) -> bool:
    # Tornado's client logs an exception from a streaming callback as
    # uncaught, then again as the private exception it raises in its place.
    # Stopping a large response is expected, and the handler logs it itself.
    error = record.exc_info and record.exc_info[1]
    while error is not None:
        if isinstance(error, _ResponseTooLarge):
            return False
        error = error.__context__
    return True


app_log.addFilter(_is_not_response_too_large)


class IndexHandler(BaseHandler):
    def head(self):
        self.finish_empty_ok()


class SpecJSONHandler(BaseHandler):
    def get(self):
        self.finish(self.application.spec.to_dict())


class SpecYAMLHandler(BaseHandler):
    def get(self):
        self.set_header('Content-Type', 'text/yaml')
        self.finish(self.application.spec.to_yaml())


class NotFoundHandler(BaseHandler):
    def prepare(self) -> None:
        raise NotFoundError(f'Unknown URI: {self.request.uri}')

    def check_xsrf_cookie(self) -> None:
        # POSTs to an ErrorHandler don't actually have side effects,
        # so we don't need to check the xsrf token.  This allows POSTs
        # to the wrong url to return a 404 instead of 403.
        pass


class QuietErrorsMixin:
    """
    Tornado logs a failed request with its full URI and the error's message,
    both of which may hold sensitive values. This logs only where it failed:
    the path, the error's type and the stack, never the error's message.
    """

    def log_exception(self, typ, value, tb):
        if isinstance(value, HTTPError):
            return  # The access log records the status.
        app_log.error(
            'Uncaught exception in %s %s: %s\nTraceback (most recent call last):\n%s',
            self.request.method,
            _loggable_path(self.request.path),
            typ.__name__,
            ''.join(traceback.format_tb(tb)).rstrip(),
        )


class PublicAliasesHandler(QuietErrorsMixin, alias_handlers.AliasesHandler):
    pass


class PublicAliasHandler(QuietErrorsMixin, alias_handlers.AliasHandler):
    pass


class PublicNotFoundHandler(QuietErrorsMixin, NotFoundHandler):
    pass


class HealthHandler(RequestHandler):
    def get(self):
        self.finish()

    head = get


class _AnyMethod:
    def __contains__(self, method: str) -> bool:
        return True


@stream_request_body
class ReverseProxyHandler(QuietErrorsMixin, RequestHandler):
    """
    Passes a request to the reverse proxy and its response back as is. Both
    are held in memory, up to max_request_size and MAX_RESPONSE_SIZE, and the
    reverse proxy has REQUEST_TIMEOUT seconds to answer.
    """

    # Tornado answers 405 to a method outside SUPPORTED_METHODS, so every
    # method is proxied, whatever its name.
    SUPPORTED_METHODS = _AnyMethod()

    def initialize(
        self,
        reverse_proxy_port: int,
        http_client: AsyncHTTPClient,
        max_request_size: int,
    ):
        self._reverse_proxy_port = reverse_proxy_port
        self._http_client = http_client
        self._max_request_size = max_request_size
        self._body = bytearray()

    def prepare(self):
        # The body arrives in data_received(), which refuses one over the
        # limit with a clear answer, so the connection must not refuse it
        # first with a bare 400.
        self.request.connection.set_max_body_size(sys.maxsize)
        self._method = self.request.method
        # Parsed as Tornado parses it, which answers 400 when it can't.
        content_length = self.request.headers.get('Content-Length', '')
        try:
            declared_size = int(content_length.split(',')[0])
        except ValueError:
            declared_size = 0
        if declared_size > self._max_request_size:
            self._refuse_large_body()
            return
        # Once the body has arrived, Tornado calls the handler method named
        # after the request's method, and some names, such as FINISH or WRITE,
        # are its own methods. So every request runs proxy(), which puts the
        # method back.
        self.request.method = 'PROXY'

    def data_received(self, chunk: bytes):
        self._body += chunk
        if len(self._body) > self._max_request_size:  # A chunked body.
            self._refuse_large_body()

    async def proxy(self):
        request = self.request
        request.method = self._method
        response_body = bytearray()
        response_size = 0

        def keep_response_body(chunk: bytes):
            nonlocal response_size
            response_size += len(chunk)
            if response_size > MAX_RESPONSE_SIZE:
                # Tornado's client then closes the connection and fails the
                # fetch, instead of reading the rest of the response.
                raise _ResponseTooLarge
            response_body.extend(chunk)

        try:
            response = await self._http_client.fetch(
                HTTPRequest(
                    f'http://127.0.0.1:{self._reverse_proxy_port}{request.uri}',
                    method=request.method,
                    headers=_end_to_end_headers(request.headers),
                    body=(
                        bytes(self._body)
                        if self._body or request.method in ('PATCH', 'POST', 'PUT')
                        else None
                    ),
                    allow_nonstandard_methods=True,
                    decompress_response=False,
                    follow_redirects=False,
                    request_timeout=REQUEST_TIMEOUT,
                    streaming_callback=keep_response_body,
                ),
                raise_error=False,
            )
        except HTTPTimeoutError as exc:
            if exc.message != 'Timeout during request':
                # The request waited in the client's queue or for a connection
                # to the reverse proxy, which did not answer.
                logger.error('No answer from the reverse proxy: HTTPTimeoutError')
                self.send_error(502)
                return
            self._answer_with_error(
                504,
                f'The upstream did not answer within {REQUEST_TIMEOUT} seconds.',
            )
            return
        except Exception as exc:
            if response_size > MAX_RESPONSE_SIZE:  # Stopped by keep_response_body.
                self._answer_with_error(
                    502,
                    'The upstream\'s response is larger than '
                    f'{MAX_RESPONSE_SIZE} bytes.',
                )
                return
            # The reverse proxy did not answer.
            logger.error(f'No answer from the reverse proxy: {type(exc).__name__}')
            self.send_error(502)
            return

        self.set_status(response.code, response.reason)
        for name in ['Content-Type', 'Date', 'Server']:
            self.clear_header(name)
        for name, value in _end_to_end_headers(response.headers).get_all():
            # Tornado refuses control characters in a header value, so they
            # are passed as spaces, the same as a tab is whitespace there.
            self.add_header(name, CONTROL_CHARACTERS.sub(' ', value))
        if response_body:
            self.write(bytes(response_body))
        self.finish()

    def compute_etag(self):
        return None  # Only the upstream's own ETag is passed through.

    def _refuse_large_body(self):
        self._answer_with_error(
            413,
            f'The request body is larger than {self._max_request_size} bytes.',
        )

    def _answer_with_error(self, status: int, message: str):
        self.request.method = self._method  # For the access log.
        logger.warning(message)
        self.set_status(status)
        self.set_header('Content-Type', 'text/plain; charset=UTF-8')
        self.finish(message)


def _end_to_end_headers(headers: HTTPHeaders) -> HTTPHeaders:
    # add() keeps every value of a repeated header, such as two Cookie lines,
    # in order.
    end_to_end = HTTPHeaders()
    for name, value in headers.get_all():
        if name.lower() not in HOP_BY_HOP_HEADERS:
            end_to_end.add(name, value)
    return end_to_end


@stream_request_body
class RefusedHandler(QuietErrorsMixin, RequestHandler):
    """
    Answers with an error once the request's body has arrived, and drops the
    body. An answer that came first would close the connection while the
    client still sends, and Heroku's router would answer 503 instead (H18).
    """

    SUPPORTED_METHODS = _AnyMethod()

    def initialize(self, status: int, message: str, headers: dict = None):
        # Not self._headers, which is RequestHandler's own.
        self._refusal = (status, message, headers or {})

    def prepare(self):
        # The body is dropped as it arrives, so one of any size may finish and
        # its sender then reads this answer, not a bare 400.
        self.request.connection.set_max_body_size(sys.maxsize)
        # As in ReverseProxyHandler, every request runs one method, refuse().
        self._method = self.request.method
        self.request.method = 'REFUSE'

    def data_received(self, chunk: bytes):
        pass

    def refuse(self):
        self.request.method = self._method  # For the access log.
        status, message, headers = self._refusal
        self.set_status(status)
        for name, value in headers.items():
            self.set_header(name, value)
        self.set_header('Content-Type', 'text/plain; charset=UTF-8')
        self.finish(message)


class _RateLimiter:
    """Counts each caller's requests in fixed windows of RATE_LIMIT_WINDOW."""

    def __init__(self, limit: int):
        self._limit = limit
        self._counts = {}
        self._window_end = 0.0

    def seconds_to_wait(self, caller: str) -> int:
        """Counts the caller's request, or says how long it must wait."""
        now = time.monotonic()
        if now >= self._window_end:
            # Forgetting every caller at once keeps the memory used to the
            # callers of one window.
            self._counts.clear()
            self._window_end = now + RATE_LIMIT_WINDOW
        if caller not in self._counts and len(self._counts) >= MAX_COUNTED_CALLERS:
            caller = ''  # The callers over the maximum share one count.
        count = self._counts.get(caller, 0)
        if count >= self._limit:
            return max(1, math.ceil(self._window_end - now))
        self._counts[caller] = count + 1
        return 0


def _has_unsafe_path(path: str) -> bool:
    """
    Whether a server behind could read a . or .. segment in the path, or the
    path is still encoded after MAX_PATH_DECODES.
    """
    # Decoded again and again, since a server behind may decode a path more
    # than once. Some servers also read a backslash as a slash, and drop what
    # follows a semicolon in a segment.
    for _ in range(MAX_PATH_DECODES + 1):
        segments = re.split(r'[/\\]', path)
        if any(segment.split(';')[0] in ('.', '..') for segment in segments):
            return True
        decoded = unquote(path)
        if decoded == path:
            return False
        path = decoded
    return True


def _caller(request) -> str:
    """
    The address that sent the request.

    Behind a proxy such as Heroku's router, the socket's peer is the proxy, so
    the caller is the address the proxy adds at the end of X-Forwarded-For,
    after any the caller sent itself, on one line or several.
    """
    forwarded = ','.join(request.headers.get_list('X-Forwarded-For'))
    for address in [forwarded.split(',')[-1].strip(), request.remote_ip]:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue  # No header, or not an address: use the connection's.
        # An IPv4 address written as IPv6, such as ::ffff:203.0.113.1.
        ip = getattr(ip, 'ipv4_mapped', None) or ip
        if ip.version == 6:
            # One IPv6 client usually holds a whole /64.
            return str(ipaddress.ip_network(f'{ip}/64', strict=False))
        return str(ip)
    return request.remote_ip


class PublicApplication(Application):
    """
    Serves on one port what a client of Satellite needs: the alias API, behind
    HTTP Basic auth, and the reverse proxy. Every other path is not found.

    It expects to sit behind a proxy that ends TLS and sets X-Forwarded-Proto
    and X-Forwarded-For, such as Heroku's router. It refuses a request that
    came in over plain http, a path with a . or .. segment or encoded too many
    times, and /api/* requests from a caller over rate_limit_per_minute.
    """

    def __init__(self, config: SatelliteConfig):
        self._rate_limiter = _RateLimiter(config.rate_limit_per_minute)
        credentials = {'credentials': (config.api_username, config.api_password)}
        reverse_proxy = {
            'max_request_size': config.max_request_size,
            'reverse_proxy_port': config.reverse_proxy_port,
            # Tornado's shared client runs only 10 requests at once and fails
            # the rest after 20 seconds in its queue. The handler keeps a
            # response only up to its own limit, and the client must not
            # close the connection first, as if the reverse proxy had failed.
            'http_client': AsyncHTTPClient(
                force_instance=True,
                max_clients=1000,
                max_body_size=sys.maxsize,
            ),
        }
        super().__init__(
            handlers=[
                (r'/aliases', PublicAliasesHandler, credentials),
                (r'/aliases/(?P<public_alias>.+)', PublicAliasHandler, credentials),
                (r'/api/.*', ReverseProxyHandler, reverse_proxy),
                (r'/healthz', HealthHandler),
            ],
            default_handler_class=PublicNotFoundHandler,
            log_function=_log_public_request,
        )

    def find_handler(self, request, **kwargs):
        refusal = self._refusal(request)
        if refusal:
            return self.get_handler_delegate(request, RefusedHandler, refusal)
        return super().find_handler(request, **kwargs)

    def _refusal(self, request) -> Optional[dict]:
        # Without a proxy in front there is no X-Forwarded-Proto, as when
        # Satellite runs on one's own machine. A redirect would have the
        # client send its request, and any value in it, a second time.
        # With several proxies there can be a value for each, and one http
        # among them means the values crossed that part in plain text.
        protocols = ','.join(request.headers.get_list('X-Forwarded-Proto'))
        if 'X-Forwarded-Proto' in request.headers and any(
            protocol.strip().lower() != 'https' for protocol in protocols.split(',')
        ):
            return {'status': 403, 'message': 'Use https.'}
        # The client that forwards a request drops a tab, a line break and
        # anything after a #, which can make a dot segment of what was not
        # one, so the path is also checked as it will be forwarded.
        try:
            forwarded_path = urlsplit(f'http://satellite{request.uri}').path
        except ValueError:  # Such as "GET [".
            return {'status': 400, 'message': 'Not a valid path.'}
        if _has_unsafe_path(request.path) or _has_unsafe_path(forwarded_path):
            return {
                'status': 400,
                'message': 'A path with a . or .. segment, or encoded too many times.',
            }
        if request.path.startswith('/api/'):
            seconds = self._rate_limiter.seconds_to_wait(_caller(request))
            if seconds:
                return {
                    'status': 429,
                    'message': f'Too many requests. Try again in {seconds} seconds.',
                    'headers': {'Retry-After': str(seconds)},
                }
        return None


def _log_public_request(handler: RequestHandler):
    status = handler.get_status()
    if status < 400:
        log_method = access_logger.info
    elif status < 500:
        log_method = access_logger.warning
    else:
        log_method = access_logger.error
    request = handler.request
    log_method(
        '%d %s %s %.2fms',
        status,
        request.method,
        _loggable_path(request.path),
        1000.0 * request.request_time(),
    )


def _loggable_path(path: str) -> str:
    # Unlike Tornado's own log, leaves out the query string, which may hold
    # sensitive values, and the alias in /aliases/<alias>.
    return '/aliases/<alias>' if path.startswith('/aliases/') else path


class WebApplication(Application):
    def __init__(self, config: SatelliteConfig = None):
        self.config = config or SatelliteConfig()

        api_handlers = [
            (r'/aliases', alias_handlers.AliasesHandler),
            (r'/aliases/(?P<public_alias>.+)', alias_handlers.AliasHandler),
            (r'/flows', flow_handlers.Flows),
            (r'/flows/(?P<flow_id>[^/]+)', flow_handlers.FlowHandler),
            (r'/flows/(?P<flow_id>[^/]+)/duplicate', flow_handlers.DuplicateFlow),
            (r'/flows/(?P<flow_id>[^/]+)/replay', flow_handlers.ReplayFlow),
            (r'/logs/(?P<flow_id>[^/]+)', audit_logs_handler.AuditLogsHandler),
            (r'/route', RoutesHandler),
            (r'/route/(?P<route_id>[^/]+)', RouteHandler),
        ]

        self.spec = build_openapi_spec(api_handlers)

        super().__init__(
            handlers=[
                *api_handlers,
                (r'/', IndexHandler),
                (r'/flows.json', flow_handlers.Flows),
                (r'/spec.json', SpecJSONHandler),
                (r'/spec.yaml', SpecYAMLHandler),
                (r'/updates', ClientConnection),
                (
                    r'/apidocs/?(.*)',
                    StaticFileHandler,
                    {
                        'default_filename': 'index.html',
                        'path': Path(__file__).parent / 'static' / 'swagger',
                    },
                ),
            ],
            debug=self.config.debug,
            default_handler_class=NotFoundHandler,
        )

        self._should_exit = False

        self.proxy_manager = ProxyManager(
            forward_proxy_port=self.config.forward_proxy_port,
            reverse_proxy_port=self.config.reverse_proxy_port,
            event_handler=partial(
                self._proxy_event_handler,
                loop=asyncio.get_event_loop(),
            ),
            public=self.config.public,
            upstream_url=self.config.upstream_url,
        )

    def _proxy_event_handler(self, event, loop):
        asyncio.run_coroutine_threadsafe(
            ClientConnection.process_proxy_event(event),
            loop,
        )

    def start(self):
        loop = asyncio.get_event_loop()
        for sig in [signal.SIGINT, signal.SIGTERM]:
            loop.add_signal_handler(sig, self.stop)

        if self.settings.get('autoreload'):
            autoreload.add_reload_hook(self.proxy_manager.stop)

        self.proxy_manager.start()

        if self.config.public:
            self.listen(self.config.web_server_port, address='127.0.0.1')
            PublicApplication(self.config).listen(
                self.config.public_port,
                max_body_size=self.config.max_request_size,
            )
            logger.info(f'Public server listening at {self.config.public_port} port.')
        else:
            self.listen(self.config.web_server_port)
        logger.info(f'Web server listening at {self.config.web_server_port} port.')
        IOLoop.current().start()

    def stop(self):
        if self._should_exit:
            return
        self._should_exit = True
        self.proxy_manager.stop()
        IOLoop.current().stop()

import asyncio
import logging
import re
import signal
import sys
import traceback
from functools import partial
from pathlib import Path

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
# its response in memory. They are the ones Tornado applied by default.
MAX_BODY_SIZE = 100 * 1024 * 1024  # Bytes, for a request and for a response.
REQUEST_TIMEOUT = 300  # Seconds for the whole exchange with the upstream.


class _ResponseTooLarge(Exception):
    """Stops the fetch of a response larger than MAX_BODY_SIZE."""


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
    are held in memory, up to MAX_BODY_SIZE each, and the reverse proxy has
    REQUEST_TIMEOUT seconds to answer.
    """

    # Tornado answers 405 to a method outside SUPPORTED_METHODS, so every
    # method is proxied, whatever its name.
    SUPPORTED_METHODS = _AnyMethod()

    def initialize(self, reverse_proxy_port: int, http_client: AsyncHTTPClient):
        self._reverse_proxy_port = reverse_proxy_port
        self._http_client = http_client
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
        if declared_size > MAX_BODY_SIZE:
            self._refuse_large_body()
            return
        # Once the body has arrived, Tornado calls the handler method named
        # after the request's method, and some names, such as FINISH or WRITE,
        # are its own methods. So every request runs proxy(), which puts the
        # method back.
        self.request.method = 'PROXY'

    def data_received(self, chunk: bytes):
        self._body += chunk
        if len(self._body) > MAX_BODY_SIZE:  # A chunked body.
            self._refuse_large_body()

    async def proxy(self):
        request = self.request
        request.method = self._method
        response_body = bytearray()
        response_size = 0

        def keep_response_body(chunk: bytes):
            nonlocal response_size
            response_size += len(chunk)
            if response_size > MAX_BODY_SIZE:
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
            if response_size > MAX_BODY_SIZE:  # Stopped by keep_response_body.
                self._answer_with_error(
                    502,
                    f'The upstream\'s response is larger than {MAX_BODY_SIZE} bytes.',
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
            f'The request body is larger than {MAX_BODY_SIZE} bytes.',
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


class PublicApplication(Application):
    """
    Serves on one port what a client of Satellite needs: the alias API, behind
    HTTP Basic auth, and the reverse proxy. Every other path is not found.
    """

    def __init__(self, config: SatelliteConfig):
        credentials = {'credentials': (config.api_username, config.api_password)}
        reverse_proxy = {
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
            PublicApplication(self.config).listen(self.config.public_port)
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

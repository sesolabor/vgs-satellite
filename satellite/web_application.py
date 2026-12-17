import asyncio
import logging
import signal
from functools import partial
from pathlib import Path

from tornado import autoreload
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httputil import HTTPHeaders
from tornado.ioloop import IOLoop
from tornado.web import Application, RequestHandler, StaticFileHandler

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

# Headers that describe one hop's connection, not the message itself.
HOP_BY_HOP_HEADERS = frozenset(
    {
        'connection',
        'keep-alive',
        'proxy-authenticate',
        'proxy-authorization',
        'te',
        'trailer',
        'transfer-encoding',
        'upgrade',
    }
)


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


class HealthHandler(RequestHandler):
    def get(self):
        self.finish()


class ReverseProxyHandler(RequestHandler):
    """Passes a request to the reverse proxy and its response back as is."""

    def initialize(self, reverse_proxy_port: int):
        self._reverse_proxy_port = reverse_proxy_port

    async def _proxy(self):
        request = self.request
        headers = HTTPHeaders()
        for name, value in request.headers.get_all():
            if name.lower() not in HOP_BY_HOP_HEADERS:
                headers.add(name, value)

        response = await AsyncHTTPClient().fetch(
            HTTPRequest(
                f'http://127.0.0.1:{self._reverse_proxy_port}{request.uri}',
                method=request.method,
                headers=headers,
                body=(
                    request.body
                    if request.body or request.method in ('PATCH', 'POST', 'PUT')
                    else None
                ),
                allow_nonstandard_methods=True,
                decompress_response=False,
                follow_redirects=False,
                request_timeout=300,
            ),
            raise_error=False,
        )
        if response.code == 599:  # The reverse proxy did not answer.
            self.send_error(502)
            return

        self.set_status(response.code, response.reason)
        for name in ['Content-Type', 'Date', 'Server']:
            self.clear_header(name)
        for name, value in response.headers.get_all():
            if name.lower() not in HOP_BY_HOP_HEADERS:
                self.add_header(name, value)
        if response.body:
            self.write(response.body)
        self.finish()

    delete = get = head = options = patch = post = put = _proxy


class PublicApplication(Application):
    """
    Serves on one port what a client of Satellite needs: the alias API, behind
    HTTP Basic auth, and the reverse proxy. Every other path is not found.
    """

    def __init__(self, config: SatelliteConfig):
        credentials = {'credentials': (config.api_username, config.api_password)}
        super().__init__(
            handlers=[
                (r'/aliases', alias_handlers.AliasesHandler, credentials),
                (
                    r'/aliases/(?P<public_alias>.+)',
                    alias_handlers.AliasHandler,
                    credentials,
                ),
                (
                    r'/api/.*',
                    ReverseProxyHandler,
                    {'reverse_proxy_port': config.reverse_proxy_port},
                ),
                (r'/healthz', HealthHandler),
            ],
            default_handler_class=NotFoundHandler,
            log_function=_log_public_request,
        )


def _log_public_request(handler: RequestHandler):
    # Unlike Tornado's own log, leaves out the query string, which may hold
    # sensitive values.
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
        request.path,
        1000.0 * request.request_time(),
    )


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

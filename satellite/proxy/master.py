import json
import logging
from types import MappingProxyType
from typing import Optional

from blinker import signal
from mitmproxy.addons import default_addons
from mitmproxy.addons.view import View
from mitmproxy.flow import Error
from mitmproxy.http import HTTPFlow, HTTPResponse, make_error_response
from mitmproxy.log import LogEntry
from mitmproxy.master import Master as Master
from mitmproxy.options import Options
from mitmproxy.proxy.config import ProxyConfig

from . import ProxyMode
from .server import ProxyServer
from .. import db
from ..routes import manager as route_manager
from ..vault.vault_handler import VaultFlows


logger = logging.getLogger()

# In the form of the API's errors.
NO_INBOUND_ROUTES_RESPONSE = json.dumps(
    {
        'error': {
            'reason': 'No inbound routes',
            'message': (
                'No inbound routes are configured, so the request is refused '
                'instead of being passed to the upstream unredacted.'
            ),
        }
    }
).encode()


class ProxyEventsAddon:
    PROXY_LOG_LEVELS = MappingProxyType(
        {
            'error': logging.ERROR,
            'info': logging.INFO,
            'warning': logging.WARNING,
        }
    )

    def __init__(self, refuse_without_inbound_routes: bool = False):
        self._refuse_without_inbound_routes = refuse_without_inbound_routes
        self._warned_no_inbound_routes = False

    def running(self):
        signal('sat_proxy_started').send(self)

    def request(self, flow: HTTPFlow):
        # Remove "vgs-client" header, that is sent by VGS-Collect.
        # This copies logic from proxy
        flow.request.headers.pop('vgs-client', None)
        if flow.request.host == 'dummy-upstream':
            flow.error = Error('No upstream is configured.')
            flow.response = make_error_response(
                400,
                'No upstream is configured.',
            )
        elif self._refuse_without_inbound_routes and not _has_inbound_routes():
            # With no inbound route nothing would be redacted, so the request
            # must not reach the upstream. Checked for every request, since a
            # client may keep its connection open while the routes change.
            if not self._warned_no_inbound_routes:
                self._warned_no_inbound_routes = True
                logger.warning(
                    'Refusing reverse proxy requests: no inbound routes are '
                    'configured.'
                )
            flow.error = Error('No inbound routes are configured.')
            flow.response = HTTPResponse.make(
                503,
                NO_INBOUND_ROUTES_RESPONSE,
                {'Content-Type': 'application/json'},
            )

    def log(self, entry: LogEntry):
        level = self.PROXY_LOG_LEVELS.get(entry.level)
        if level is not None:
            logger.log(level, entry.msg)


def _has_inbound_routes() -> bool:
    try:
        return bool(route_manager.get_all_by_type(is_outbound=False))
    finally:
        db.end_transaction()


class ProxyMaster(Master):
    def __init__(
        self,
        mode: ProxyMode,
        port: int,
        public: bool = False,
        upstream_url: Optional[str] = None,
    ):
        # Without an upstream URL, a request with no inbound route goes to
        # dummy-upstream, which refuses it.
        refuse_without_inbound_routes = mode == ProxyMode.REVERSE and bool(upstream_url)
        mode = (
            f'{mode.value}:https://dummy-upstream'
            if mode == ProxyMode.REVERSE
            else mode.value
        )
        # In public mode only the public port is reachable from outside.
        listen_host = '127.0.0.1' if public else ''
        opts = Options(mode=mode, listen_host=listen_host, listen_port=port)
        super().__init__(opts)

        # The view keeps every flow, with its bodies, for the /flows page. In
        # public mode it is not added, so flows are dropped once they finish.
        self.view = View()
        self.addons.add(
            *default_addons(),
            VaultFlows(public=public),
            *([] if public else [self.view]),
            ProxyEventsAddon(refuse_without_inbound_routes),
        )

        self.server = ProxyServer(ProxyConfig(opts), upstream_url)

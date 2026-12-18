import logging
from copy import copy
from typing import Optional

from mitmproxy.proxy.config import ProxyConfig
from mitmproxy.proxy.server import (
    ConnectionHandler,
    ProxyServer as BaseProxyServer,
)

from .. import db
from ..ctx import get_proxy_context
from ..proxy import ProxyMode
from ..routes import manager as route_manager


logger = logging.getLogger()


class ProxyServer(BaseProxyServer):
    def __init__(self, config: ProxyConfig, upstream_url: Optional[str] = None):
        super().__init__(config)
        self._upstream_url = upstream_url

    def handle_client_connection(self, conn, client_address):
        config = self.config

        if get_proxy_context().mode == ProxyMode.REVERSE:
            upstream = self._get_upstream()
            if upstream:
                options = copy(self.config.options)
                options.mode = f'reverse:{upstream}'
                config = ProxyConfig(options)

        handler = ConnectionHandler(
            conn,
            client_address,
            config,
            self.channel,
        )
        handler.handle()

    def _get_upstream(self):
        if self._upstream_url:
            return self._upstream_url
        # Runs in the client connection's thread, which does nothing else with
        # the DB.
        try:
            routes = route_manager.get_all_by_type(is_outbound=False)
            return routes and routes[0].destination_override_endpoint
        finally:
            db.end_transaction()

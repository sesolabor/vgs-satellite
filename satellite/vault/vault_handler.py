import json
import logging
import traceback
from typing import Union

from mitmproxy.connections import ServerConnection
from mitmproxy.http import HTTPFlow, HTTPRequest, HTTPResponse

from satellite import audit_logs, ctx, db
from satellite.aliases import RedactFailed, RevealFailed
from satellite.operations.pipeline import build_pipeline
from satellite.routes import Operation, Phase
from satellite.routes.matcher import match_route
from satellite.transformers import PayloadParseError
from satellite.transformers.manager import transform

logger = logging.getLogger()

# Marks a flow that Satellite answered itself instead of forwarding.
_REFUSED = 'satellite_refused'


class VaultFlows:
    def __init__(self, public: bool = False):
        self._public = public

    def serverconnect(self, conn: ServerConnection):
        conn.rfile.start_log()
        conn.wfile.start_log()

    def request(self, flow: HTTPFlow):
        # A replayed flow keeps its metadata from the last run.
        flow.metadata.pop(_REFUSED, None)
        try:
            audit_logs.emit(
                audit_logs.records.VaultRequestAuditLogRecord(
                    flow_id=flow.id,
                    proxy_mode=ctx.get_proxy_context().mode,
                    method=flow.request.method,
                    uri=flow.request.url,
                )
            )
            flow.request_raw = flow.request.copy()
            self._process(flow, Phase.REQUEST)

        except (Exception, RedactFailed, RevealFailed) as exc:
            # Forwarding the request would pass on the values it was meant to
            # tokenize. A response set here makes mitmproxy skip the upstream.
            # Set it before logging, in case logging fails too.
            flow.response = _error_response(
                flow, 'Satellite could not tokenize this request'
            )
            flow.response_raw = flow.response.copy()
            flow.metadata[_REFUSED] = True
            _log_failure(flow, Phase.REQUEST, exc)

        finally:
            db.end_transaction()

    def response(self, flow: HTTPFlow):
        if flow.metadata.get(_REFUSED):
            return  # Nothing came from the upstream.

        try:
            proxy_context = ctx.get_proxy_context()

            for sock, label in [
                (flow.server_conn.wfile, audit_logs.records.TrafficLabel.TO_SERVER),
                (flow.server_conn.rfile, audit_logs.records.TrafficLabel.FROM_SERVER),
            ]:
                if sock and sock.is_logging():
                    # TODO: (SAT-98) trigger TO_SERVER-event at the right time.
                    audit_logs.emit(
                        audit_logs.records.VaultTrafficLogRecord(
                            flow_id=flow.id,
                            proxy_mode=proxy_context.mode,
                            bytes=len(sock.get_log()),
                            label=label,
                        )
                    )
                    sock.stop_log()

            audit_logs.emit(
                audit_logs.records.UpstreamResponseLogRecord(
                    flow_id=flow.id,
                    proxy_mode=proxy_context.mode,
                    upstream=flow.request.host,
                    status_code=flow.response.status_code,
                )
            )

            flow.response_raw = flow.response.copy()
            self._process(flow, Phase.RESPONSE)

        except (Exception, RedactFailed, RevealFailed) as exc:
            # The body may be half processed, so none of it goes back.
            flow.response = _error_response(
                flow, 'Satellite could not reveal this response'
            )
            _log_failure(flow, Phase.RESPONSE, exc)

        finally:
            db.end_transaction()

    def _process(self, flow: HTTPFlow, phase: Phase):
        route, filters = match_route(
            proxy_mode=ctx.get_proxy_context().mode,
            phase=phase,
            flow=flow,
        )
        if not route:
            return

        # In public mode anyone can call the reverse proxy, and an upstream's
        # error may echo the request, so reveals would hand out values.
        skip_reveals = (
            self._public
            and phase == Phase.RESPONSE
            and flow.response.status_code >= 400
        )

        match_details = {'filters': [], 'route_id': route.id}
        matched_filters = match_details['filters']
        for fltr in filters:
            if skip_reveals and fltr.operation == Operation.ENRICH:
                continue
            if fltr.has_operations:
                pipeline = build_pipeline(fltr)
                pipeline.evaluate(flow, phase)
                operation_applied = True
            else:
                try:
                    operation_applied = transform(flow, phase, fltr)
                except PayloadParseError as exc:
                    if phase == Phase.REQUEST:
                        raise  # It may still hold a value to tokenize.
                    # This filter revealed nothing, so its body can go back
                    # as the upstream sent it.
                    logger.warning(
                        'Filter %s of route %s could not parse the response of'
                        ' flow %s and left it unchanged: %s',
                        fltr.id,
                        route.id,
                        flow.id,
                        type(exc.__cause__ or exc).__name__,
                    )
                    operation_applied = False
            matched_filters.append(
                {
                    'id': fltr.id,
                    'operation_applied': operation_applied,
                }
            )

        phase_obj = getattr(flow, phase.value.lower())
        phase_obj.match_details = match_details

        _keep_one_body_length(phase_obj)


def _keep_one_body_length(message: Union[HTTPRequest, HTTPResponse]):
    """
    Leaves a message that came in chunks with one header that says where its
    body ends. It can have two: mitmproxy adds a Content-Length when a body is
    changed, and accepts a message whose sender set both. Clients refuse such
    a message, or trust the wrong header and read the rest of the body as the
    next message.
    """
    headers = message.headers
    codings = headers.get('Transfer-Encoding', '').strip().lower()
    # The same test as mitmproxy's, which then sends the body in chunks.
    if 'Content-Length' not in headers or 'chunked' not in codings:
        return

    if codings == 'chunked':
        del headers['Transfer-Encoding']
        # The sender's own Content-Length may not match the body.
        headers['Content-Length'] = str(len(message.raw_content))
    else:
        # Only this header tells the receiver about the other codings, such as
        # gzip, which mitmproxy does not decode.
        del headers['Content-Length']


def _error_response(flow: HTTPFlow, message: str) -> HTTPResponse:
    # mitmproxy sends a response's body whatever the method, and a client
    # that sent HEAD would read one as the start of the next response.
    if flow.request.method == 'HEAD':
        body = b''
    else:
        body = json.dumps({'errors': [{'message': message}]})
    return HTTPResponse.make(502, body, {'Content-Type': 'application/json'})


def _log_failure(flow: HTTPFlow, phase: Phase, exc: BaseException):
    # An error's message may quote the values being processed, so log only
    # the type and stack of the error and of each error it was raised from.
    errors = []
    error = traceback.TracebackException.from_exception(exc)
    while error:
        stack = ''.join(error.stack.format()).rstrip()
        errors.append(
            f'{error.exc_type.__name__}\n'
            f'Traceback (most recent call last):\n{stack}'
        )
        error = error.__cause__ or (
            None if error.__suppress_context__ else error.__context__
        )
    logger.error(
        'Satellite could not process the %s of flow %s: %s',
        phase.value.lower(),
        flow.id,
        '\nRaised while handling: '.join(errors),
    )

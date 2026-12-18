from abc import ABCMeta, abstractproperty
from enum import Enum, unique
from typing import Type

from mitmproxy.http import HTTPFlow
from mitmproxy.net.http.headers import Headers
from pylarky.eval.http_evaluator import HttpEvaluator
from pylarky.model.http_message import HttpMessage

from .utils import measure_execution_time
from .. import audit_logs
from ..audit_logs.records import OperationLogRecord
from ..ctx import get_proxy_context
from ..routes import Phase


def evaluate(code: str, message: HttpMessage) -> HttpMessage:
    evaluator = HttpEvaluator(code)
    return evaluator.evaluate(message)


@unique
class OperationStatus(Enum):
    OK = 'OK'
    ERROR = 'ERROR'


# Filled in by OperationMeta
_supported_operations = {}


class OperationMeta(ABCMeta):
    def __new__(mcls, name, bases, namespace, **kwargs):
        cls = super().__new__(mcls, name, bases, namespace, **kwargs)

        if name != 'Operation':
            if cls.operation_name is None:
                raise TypeError(f'Expected operation_name defined for {name}')
            _supported_operations[cls.operation_name] = cls

        return cls


class Operation(metaclass=OperationMeta):
    operation_name: str = None

    def __init__(self, route_id: str, filter_id: str):
        self._route_id = route_id
        self._filter_id = filter_id

    @abstractproperty
    def code(self):
        """Return operation code."""

    def evaluate(self, flow: HTTPFlow, phase: Phase):
        flow_phase_obj = getattr(flow, phase.value.lower())
        input_message = HttpMessage(
            url=flow.request.url,
            headers=dict(
                [(name, value) for name, value in flow_phase_obj.headers.items()]
            ),
            data=flow_phase_obj.content.decode(),
        )

        failure = None
        output_message = None

        with measure_execution_time() as exc_time_ctx:
            try:
                output_message = evaluate(self.code, input_message)
            except Exception as exc:
                failure = exc

        audit_logs.emit(
            OperationLogRecord(
                flow_id=flow.id,
                proxy_mode=get_proxy_context().mode,
                route_id=self._route_id,
                filter_id=self._filter_id,
                phase=phase,
                operation_name=self.operation_name,
                execution_time_ms=exc_time_ctx.elapsed_ms,
                execution_time_ns=exc_time_ctx.elapsed_ns,
                status=(
                    OperationStatus.OK if failure is None else OperationStatus.ERROR
                ),
                error_message=None if failure is None else str(failure),
            )
        )

        if failure is not None:
            # The caller refuses the flow rather than forward a body the
            # operation never processed, and logs the error without its
            # message, which may quote the body's values.
            raise failure

        if output_message:
            if input_message.headers != output_message.headers:
                # The script sees a repeated header, such as two Cookie lines,
                # as one comma-joined value, so a header it left alone keeps
                # its own lines.
                fields = []
                for name, value in output_message.headers.items():
                    if input_message.headers.get(name) == value:
                        values = flow_phase_obj.headers.get_all(name)
                    else:
                        values = [value]
                    fields.extend(
                        (name.encode('UTF-8'), value.encode('UTF-8'))
                        for value in values
                    )
                flow_phase_obj.headers = Headers(fields)
            if input_message.data != output_message.data:
                flow_phase_obj.text = output_message.data


class CustomScriptOperation(Operation):
    operation_name = 'github.com/verygoodsecurity/common/compute/LarkyHttp'

    def __init__(self, route_id: str, filter_id: str, script: str):
        super().__init__(route_id=route_id, filter_id=filter_id)
        self._code = script

    @property
    def code(self):
        return self._code


class UnknownOperation(Exception):
    def __init__(self, operation_name: str):
        super().__init__(f'Unknown operation name: {operation_name}')


def get_operation_class(operation_name: str) -> Type[Operation]:
    cls = _supported_operations.get(operation_name)
    if not cls:
        raise UnknownOperation(operation_name)
    return cls


def get_supported_operations():
    return list(_supported_operations)

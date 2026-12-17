import json
from typing import Callable

from jsonpath_ng import parse

from . import Transformer


class JsonTransformer(Transformer):
    def transform(self, payload: str, operation: Callable) -> str:
        payload_json = json.loads(payload)
        for expression in self.config.array:
            updated_paths = set()
            for match in parse(expression).find(payload_json):
                path = str(match.full_path)
                if path not in updated_paths:
                    updated_paths.add(path)
                    match.full_path.update(payload_json, operation(match.value))
        return json.dumps(payload_json)

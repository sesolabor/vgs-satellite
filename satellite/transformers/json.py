import json
from typing import Callable

from jsonpath_ng import parse

from . import PayloadParseError, Transformer


class JsonTransformer(Transformer):
    def transform(self, payload: str, operation: Callable) -> str:
        try:
            payload_json = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise PayloadParseError('Invalid JSON payload.') from exc
        for expression in self.config.array:
            # A union whose sides overlap matches one location twice; transform
            # it once. Compare paths by structure: their text is ambiguous for
            # keys that contain dots, and they are not hashable.
            updated_paths = []
            for match in parse(expression).find(payload_json):
                if match.value is None:
                    continue  # A null holds nothing to redact or reveal.
                path = match.full_path
                if not any(path == done for done in updated_paths):
                    updated_paths.append(path)
                    path.update(payload_json, operation(match.value))
        return json.dumps(payload_json)

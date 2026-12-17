import json
import uuid

import pytest

from satellite.transformers import TransformerConfig
from satellite.transformers.json import JsonTransformer


def run(payload: dict, expressions: list):
    calls = []

    def operation(value):
        calls.append(value)
        return f'tok_{value}'

    result = JsonTransformer(TransformerConfig(expressions)).transform(
        payload=json.dumps(payload),
        operation=operation,
    )
    return json.loads(result), calls


@pytest.mark.parametrize('field', ['revealTokens', 'redact_tokens'])
def test_json_array_transforms_each_value(field):
    payload = {field: ['a', 'b', 'c'], 'other': 'x'}

    result, calls = run(payload, [f'$.{field}[*]'])

    assert result == {field: ['tok_a', 'tok_b', 'tok_c'], 'other': 'x'}
    assert calls == ['a', 'b', 'c']


def test_json_list_of_objects():
    payload = {
        'workers': [
            {'name': 'Ann', 'ssn': '111'},
            {'name': 'Bob', 'ssn': '222'},
        ],
    }

    result, calls = run(payload, ['$.workers[*].ssn'])

    assert result == {
        'workers': [
            {'name': 'Ann', 'ssn': 'tok_111'},
            {'name': 'Bob', 'ssn': 'tok_222'},
        ],
    }
    assert calls == ['111', '222']


def test_json_single_value():
    result, calls = run({'ssn': '111', 'name': 'Ann'}, ['$.ssn'])

    assert result == {'ssn': 'tok_111', 'name': 'Ann'}
    assert calls == ['111']


def test_json_no_match():
    payload = {'name': 'Ann', 'tokens': ['a']}

    result, calls = run(payload, ['$.ssn', '$.missing[*]'])

    assert result == payload
    assert calls == []


def test_json_two_expressions():
    payload = {'ssn': '111', 'cards': ['4111', '4222'], 'name': 'Ann'}

    result, calls = run(payload, ['$.ssn', '$.cards[*]'])

    assert result == {
        'ssn': 'tok_111',
        'cards': ['tok_4111', 'tok_4222'],
        'name': 'Ann',
    }
    assert calls == ['111', '4111', '4222']


def test_json_overlapping_union_transforms_each_value_once():
    result, calls = run({'a': ['p', 'q']}, ['($.a[*]) | ($.a[0])'])

    assert result == {'a': ['tok_p', 'tok_q']}
    assert calls == ['p', 'q']


def test_json_dotted_keys_are_distinct_locations():
    payload = {'x.y': {'ssn': '111'}, 'x': {'y': {'ssn': '222'}}}

    result, calls = run(payload, ['$..ssn'])

    assert result == {
        'x.y': {'ssn': 'tok_111'},
        'x': {'y': {'ssn': 'tok_222'}},
    }
    assert calls == ['111', '222']


def test_json_redact_then_reveal_array():
    vault = {}

    def redact(value):
        token = f'tok_{uuid.uuid4().hex}'
        vault[token] = value
        return token

    payload = json.dumps({'tokens': ['first', 'second', 'third']})
    transformer = JsonTransformer(TransformerConfig(['$.tokens[*]']))

    redacted = transformer.transform(payload, redact)
    tokens = json.loads(redacted)['tokens']
    revealed = transformer.transform(redacted, vault.__getitem__)

    assert len(set(tokens)) == 3
    assert json.loads(revealed) == {'tokens': ['first', 'second', 'third']}

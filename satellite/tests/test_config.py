import dataclasses
import traceback
from pathlib import Path
from types import MappingProxyType

import pytest
from ruamel.yaml import YAML

from satellite.config import InvalidConfigError, configure


DEFAULT_CONFIG_VALUES = MappingProxyType(
    {
        'api_password': None,
        'api_username': None,
        'db_path': str(Path.home() / '.vgs-satellite' / 'db.sqlite'),
        'db_url': None,
        'debug': False,
        'forward_proxy_port': 9099,
        'log_path': None,
        'public_port': None,
        'reverse_proxy_port': 9098,
        'routes_path': None,
        'silent': False,
        'upstream_url': None,
        'volatile_aliases_ttl': 3600,
        'web_server_port': 8089,
    }
)


def _write_config(config_path: Path, raw_data: str = None, **kwargs):
    with open(config_path, 'w') as stream:
        if raw_data:
            stream.write(raw_data)
        else:
            YAML().dump(kwargs, stream)


def test_defaults(monkeypatch, tmp_path):
    monkeypatch.setattr(
        'satellite.config.DEFAULT_CONFIG_PATH',
        tmp_path / 'config.yml',
    )
    config = configure()
    assert dataclasses.asdict(config) == DEFAULT_CONFIG_VALUES


def test_from_default_config_file(monkeypatch, tmp_path):
    config_path = tmp_path / 'config.yml'
    _write_config(config_path, web_server_port=1)
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', config_path)
    config = configure()
    assert dataclasses.asdict(config) == {
        **DEFAULT_CONFIG_VALUES,
        'web_server_port': 1,
    }


def test_from_custom_config_file(monkeypatch, tmp_path):
    default_config_path = tmp_path / 'config.yml'
    _write_config(default_config_path, web_server_port=1)
    monkeypatch.setattr(
        'satellite.config.DEFAULT_CONFIG_PATH',
        default_config_path,
    )

    custom_config_path = tmp_path / 'custom-config.yml'
    _write_config(custom_config_path, web_server_port=2)

    config = configure(config_path=custom_config_path)
    assert dataclasses.asdict(config) == {
        **DEFAULT_CONFIG_VALUES,
        'web_server_port': 2,
    }


def test_invalid_config_syntax(monkeypatch, tmp_path):
    config_path = tmp_path / 'config.yml'
    _write_config(config_path, raw_data='{invalid')
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', config_path)
    with pytest.raises(InvalidConfigError):
        configure()


def test_invalid_config_data(monkeypatch, tmp_path):
    config_path = tmp_path / 'config.yml'
    _write_config(config_path, web_server_port='invalid')
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', config_path)
    with pytest.raises(InvalidConfigError):
        configure()


def test_invalid_config_args(monkeypatch, tmp_path):
    config_path = tmp_path / 'config.yml'
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', config_path)
    with pytest.raises(InvalidConfigError):
        configure(web_server_port='invalid')


@pytest.mark.parametrize(
    'credentials',
    [
        {'api_password': 'password'},
        {'api_username': 'user'},
        {'api_username': '', 'api_password': 'password'},
        {'api_username': 'user', 'api_password': ''},
    ],
)
def test_public_port_requires_credentials(monkeypatch, tmp_path, credentials):
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', tmp_path / 'c.yml')
    with pytest.raises(InvalidConfigError):
        configure(public_port=8080, **credentials)

    config = configure(public_port=8080, api_username='user', api_password='pass')
    assert config.public


@pytest.mark.parametrize(
    'url',
    ['https://app.example.com/base', 'ftp://app.example.com', ' https://a.com'],
)
def test_invalid_upstream_url(monkeypatch, tmp_path, url):
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', tmp_path / 'c.yml')
    with pytest.raises(InvalidConfigError):
        configure(upstream_url=url)

    config = configure(upstream_url='https://app.example.com')
    assert config.upstream_url == 'https://app.example.com'


@pytest.mark.parametrize(
    'credentials',
    [
        {'api_password': 'password'},
        {'api_username': 'user'},
        {'api_username': 'user', 'api_password': 'password'},
    ],
)
def test_credentials_require_the_public_port(monkeypatch, tmp_path, credentials):
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', tmp_path / 'c.yml')
    # Without the public port the API would not check them.
    with pytest.raises(InvalidConfigError) as exc_info:
        configure(**credentials)
    assert 'SATELLITE_PUBLIC_PORT' in str(exc_info.value)


def test_invalid_upstream_url_is_not_quoted(monkeypatch, tmp_path):
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', tmp_path / 'c.yml')
    with pytest.raises(InvalidConfigError) as exc_info:
        configure(upstream_url='https://user:Xy9Q@app.example.com/base')
    # As a startup error would print it, with any exception it was raised from.
    error = ''.join(traceback.format_exception(exc_info.type, exc_info.value, None))
    assert 'Invalid upstream URL' in error
    assert 'Xy9Q' not in error


def test_invalid_config_syntax_does_not_quote_values(monkeypatch, tmp_path):
    config_path = tmp_path / 'config.yml'
    _write_config(config_path, raw_data='web_server_port: 1\napi_password: *Xy9Q\n')
    monkeypatch.setattr('satellite.config.DEFAULT_CONFIG_PATH', config_path)
    with pytest.raises(InvalidConfigError) as exc_info:
        configure()
    assert 'Xy9Q' not in str(exc_info.value)
    assert 'line 2' in str(exc_info.value)

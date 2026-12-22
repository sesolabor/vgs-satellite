import dataclasses
import os
from pathlib import Path
from typing import Optional

import marshmallow_dataclass
from mitmproxy.net import server_spec
from ruamel.yaml import YAML
from ruamel.yaml.error import MarkedYAMLError


SATELLITE_DIR = Path(
    os.getenv(
        'SATELLITE_DIR',
        Path.home() / '.vgs-satellite',
    )
)
DEFAULT_CONFIG_PATH = SATELLITE_DIR / 'config.yml'
DEFAULT_DB_PATH = SATELLITE_DIR / 'db.sqlite'
# configure() reads these from the environment itself: Click 7 does not say
# whether an option's value came from the command line or the environment.
DB_ENV_VARS = {'db_path': 'SATELLITE_DB_PATH', 'db_url': 'SATELLITE_DB_URL'}


@dataclasses.dataclass(frozen=True)
class SatelliteConfig:
    api_password: Optional[str] = dataclasses.field(default=None, repr=False)
    api_username: Optional[str] = None
    db_path: str = str(DEFAULT_DB_PATH)
    db_url: Optional[str] = None
    debug: bool = False
    forward_proxy_port: int = 9099
    log_path: Optional[str] = None
    # The largest request body the public port accepts, in bytes.
    max_request_size: int = 20 * 1024 * 1024
    public_port: Optional[int] = None
    # How many /api/* requests one caller may send the public port in a minute.
    rate_limit_per_minute: int = 6000
    reverse_proxy_port: int = 9098
    routes_path: Optional[str] = None
    silent: bool = False
    upstream_url: Optional[str] = None
    volatile_aliases_ttl: int = 3600
    web_server_port: int = 8089

    @property
    def public(self) -> bool:
        return self.public_port is not None


SatelliteConfigSchema = marshmallow_dataclass.class_schema(SatelliteConfig)


class InvalidConfigError(Exception):
    pass


def init_satellite_dir():
    SATELLITE_DIR.mkdir(exist_ok=True)


def configure(config_path: str = None, **kwargs):
    """Build the config from kwargs (the command line), then the config file.

    The DB settings are also read from the environment here, so they follow
    one rule wherever Satellite starts: see _get_db_params().
    """
    params_from_file = _get_params_from_config_file(config_path)
    params = {**params_from_file, **kwargs}
    for name in DB_ENV_VARS:
        params.pop(name, None)
    params.update(_get_db_params(kwargs, params_from_file))
    config = _load(params)
    for name in ['max_request_size', 'rate_limit_per_minute']:
        if getattr(config, name) < 1:
            raise InvalidConfigError(f'{name} must be at least 1.')
    if config.public and not (config.api_username and config.api_password):
        raise InvalidConfigError(
            'An API username and password (SATELLITE_API_USERNAME and '
            'SATELLITE_API_PASSWORD) are required when the public port is set.'
        )
    if (config.api_username or config.api_password) and not config.public:
        # The API checks them only in public mode, so without the public port
        # it would answer anyone.
        raise InvalidConfigError(
            'An API username or password (SATELLITE_API_USERNAME or '
            'SATELLITE_API_PASSWORD) is set, but the API checks them only when '
            'the public port (SATELLITE_PUBLIC_PORT) is set. Set the public '
            'port, or remove the username and password.'
        )
    if config.upstream_url:
        try:
            server_spec.parse(config.upstream_url)
        except ValueError:
            # The parser's message quotes the URL, which may hold a password.
            raise InvalidConfigError(
                'Invalid upstream URL. It takes a scheme, host and port, '
                'without a path, such as https://app.example.com:443.'
            ) from None

    global __config
    __config = config
    return __config


def get_config() -> SatelliteConfig:
    return __config


def read_db_config() -> SatelliteConfig:
    """
    Reads only the DB settings, for the migrations, so that settings they
    don't use, such as the API credentials, can't stop them. The DB settings
    follow configure()'s rule: see _get_db_params(). The other settings keep
    their defaults.
    """
    return _load(_get_db_params({}, _get_params_from_config_file()))


def _load(params: dict) -> SatelliteConfig:
    schema = SatelliteConfigSchema(unknown='EXCLUDE')
    errors = schema.validate(params)
    if errors:
        raise InvalidConfigError(errors)
    config = SatelliteConfig(**schema.dump(params))
    if not config.db_url and Path(config.db_path).is_dir():
        raise InvalidConfigError(f'The DB path {config.db_path} is a directory.')
    return config


def _get_db_params(command_line: dict, config_file: dict) -> dict:
    """Take db_path or db_url from the highest-priority source that sets one.

    The command line beats the environment, which beats the config file, as
    for every other setting. Otherwise a db_url in the config file would
    override an explicit db_path, because a db_url is used instead of a
    db_path.
    """
    environment = {
        name: os.environ.get(env_var) for name, env_var in DB_ENV_VARS.items()
    }
    for source, params in [
        ('command line', command_line),
        ('environment', environment),
        ('config file', config_file),
    ]:
        found = {name: params[name] for name in DB_ENV_VARS if params.get(name)}
        if len(found) > 1:
            # Never print the values: the DB URL holds a password.
            raise InvalidConfigError(
                f'Both db_path and db_url are set in the {source}. '
                'Set only one of them.'
            )
        if found:
            return found
    return {}


def _get_params_from_config_file(config_path: str = None) -> dict:
    for path in filter(None, [config_path, DEFAULT_CONFIG_PATH]):
        path = Path(path).expanduser().resolve()
        if path.exists():
            try:
                with open(path) as stream:
                    config = YAML().load(stream) or {}
                if not isinstance(config, dict):
                    raise TypeError(
                        f'Expecting mapping, but got {type(config).__name__}.'
                    )
            except MarkedYAMLError as exc:
                # The parser's message can quote a value, such as a password.
                mark = exc.problem_mark or exc.context_mark
                where = mark and f' at line {mark.line + 1}, column {mark.column + 1}'
                raise InvalidConfigError(f'Invalid YAML{where or ""}.') from exc
            except Exception as exc:
                raise InvalidConfigError(str(exc)) from exc

            return config

    return {}


__config: SatelliteConfig = None

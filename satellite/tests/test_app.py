from unittest.mock import Mock

import app
import pytest
from click.testing import CliRunner

from satellite import config as satellite_config


DB_URL = 'postgresql://user:Pa55w0rd@db.example.com/satellite'


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Runs the command line up to the point it connects to the DB."""
    monkeypatch.setattr(satellite_config, 'DEFAULT_CONFIG_PATH', tmp_path / 'c.yml')
    monkeypatch.setattr(
        satellite_config, '__config', getattr(satellite_config, '__config')
    )
    for name in ['set_start_method', 'init_satellite_dir', 'satellite_logging']:
        monkeypatch.setattr(app, name, Mock())
    monkeypatch.setattr(app, 'AliasStore', Mock())
    monkeypatch.setattr(app, 'WebApplication', Mock())
    monkeypatch.setattr(app.db, 'configure', Mock())
    monkeypatch.setattr(app.db, 'init', Mock())

    def run(args, env):
        return CliRunner().invoke(app.main, args, env=env)

    return run


def test_db_path_option_beats_db_url_env_var(start, tmp_path):
    db_path = str(tmp_path / 'db.sqlite')

    result = start(['--db-path', db_path], {'SATELLITE_DB_URL': DB_URL})

    assert result.exit_code == 0, result.output
    app.db.configure.assert_called_once_with(db_path, None)


def test_db_path_env_var_that_is_a_directory(start, tmp_path):
    result = start([], {'SATELLITE_DB_PATH': str(tmp_path)})

    assert result.exit_code == 1
    assert 'is a directory' in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    app.db.configure.assert_not_called()


def test_limits_from_the_environment(start):
    result = start(
        [],
        {'SATELLITE_MAX_REQUEST_SIZE': '10', 'SATELLITE_RATE_LIMIT_PER_MINUTE': '1'},
    )

    assert result.exit_code == 0, result.output
    config = app.WebApplication.call_args[0][0]
    assert (config.max_request_size, config.rate_limit_per_minute) == (10, 1)

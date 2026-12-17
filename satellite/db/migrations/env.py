import os
from logging.config import fileConfig

from alembic import context

from satellite import db
from satellite.config import configure as sat_configure
from satellite.db.models import Base


alembic_cfg = context.config

engine = db.get_engine()
if engine is None:
    # Like the app, take the DB from the environment over the config file,
    # and the settings the config checks together with the API credentials.
    sat_config = sat_configure(
        **{
            name: os.environ[env_var]
            for name, env_var in [
                ('db_path', 'SATELLITE_DB_PATH'),
                ('db_url', 'SATELLITE_DB_URL'),
                ('public_port', 'SATELLITE_PUBLIC_PORT'),
                ('api_username', 'SATELLITE_API_USERNAME'),
                ('api_password', 'SATELLITE_API_PASSWORD'),
            ]
            if os.environ.get(env_var)
        }
    )
    db.configure(sat_config.db_path, sat_config.db_url)
    fileConfig(alembic_cfg.config_file_name)

alembic_cfg.attributes['engine'] = db.get_engine()

target_metadata = Base.metadata


def run_migrations_online():
    with alembic_cfg.attributes['engine'].connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )

        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()

import sys
import os
from dotenv import load_dotenv

# Cargar variables de entorno desde .env
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env'))

# Load environment variables
load_dotenv()

# Añadir ambas rutas posibles para cubrir tanto desarrollo local como Docker
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../backend')))
sys.path.append('/backend')  # Ruta absoluta en Docker

from logging.config import fileConfig

import re

from sqlalchemy import engine_from_config
from sqlalchemy import pool
from sqlalchemy import text as sa_text

from alembic import context

# stdout is for alembic: with --sql it is the script.
print("Importing Base from database", file=sys.stderr)

# Importar después de ajustar el path
try:
    from db.database import Base
    # CRITICAL: Import models to register them with Base.metadata
    # models/__init__.py imports all model classes
    import models
    # a2a-sdk tables (a2a_tasks/a2a_task_events/a2a_task_versions) are NOT in Mattin's
    # Base.metadata -- they are created only by the a2a001 migration, hard-coded to mirror
    # services.a2a_server.sdk_models.get_sdk_metadata() exactly (AD-2). include_name() below
    # must ignore them, or autogenerate would propose dropping them.
    # Imported from table_names (not sdk_models) deliberately: table_names has no a2a-sdk
    # import, so a broken/missing a2a-sdk install can never block an unrelated migration
    # run just because env.py needed these three strings.
    from services.a2a_server.table_names import TASKS_TABLE, EVENTS_TABLE, VERSIONS_TABLE
    print(f"Base and models imported. Tables registered: {len(Base.metadata.tables)}", file=sys.stderr)
except ImportError as e:
    print(f"Error al importar: {e}", file=sys.stderr)
    import traceback
    traceback.print_exc()
    sys.exit(1)

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Asegurarse de que la ubicación de scripts sea correcta
script_location = os.path.dirname(os.path.dirname(__file__))
if os.path.exists('/alembic'):
    # Estamos en el contenedor Docker
    script_location = '/alembic'
config.set_main_option('script_location', script_location)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
fileConfig(config.config_file_name)

# Sobreescribir la URL de SQLAlchemy con variables de entorno
database_url = f"postgresql://{os.getenv('DATABASE_USER')}:{os.getenv('DATABASE_PASSWORD')}@{os.getenv('DATABASE_HOST')}:{os.getenv('DATABASE_PORT')}/{os.getenv('DATABASE_NAME')}"
config.set_main_option('sqlalchemy.url', database_url)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = Base.metadata

def include_name(name, type_, parent_names):
    """Filter which tables to include in migrations"""
    # Add the tables you want to ignore here
    ignored_tables = [
        'langchain_pg_collection',
        'langchain_pg_embedding',
        'checkpoints',
        'checkpoint_blobs',
        'checkpoint_writes',
        'checkpoint_migrations',
        # a2a-sdk tables: created only by the a2a001 migration, never part of
        # Mattin's Base.metadata (AD-2). `a2a_context_link` IS Mattin metadata
        # and must NOT be added here.
        TASKS_TABLE,
        EVENTS_TABLE,
        VERSIONS_TABLE,
    ]
    if type_ == "index" and name is not None and (
        name.startswith("ix_a2a_tasks") or name.startswith("idx_a2a_tasks") or name.startswith("ix_a2a_task_events")
    ):
        return False
    return name not in ignored_tables

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline():
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_name=include_name
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        # Fail fast instead of queueing behind live reads/writes: a DDL statement
        # (ALTER TABLE, ALTER TYPE, etc.) that cannot acquire its lock within this
        # window raises immediately rather than blocking the connection -- and, by
        # extension, every other query waiting behind it -- indefinitely.
        # ALEMBIC_LOCK_TIMEOUT overrides the default for a one-off slow migration.
        lock_timeout = os.getenv('ALEMBIC_LOCK_TIMEOUT', '5s')
        if not re.fullmatch(r'[0-9]+(ms|s|min|h|d)?', lock_timeout):
            raise ValueError(
                f"ALEMBIC_LOCK_TIMEOUT={lock_timeout!r} is not a valid Postgres interval "
                "(e.g. '5s', '500ms', '2min')"
            )
        # SET SESSION (not just SET, which is transaction-scoped by default under
        # psycopg2's non-autocommit connections) so the timeout survives whatever
        # transaction boundaries the migrations below open/close (e.g.
        # `op.get_context().autocommit_block()` for `ALTER TYPE ... ADD VALUE`).
        # The explicit commit() closes out this statement's own implicit
        # transaction so Alembic's `context.begin_transaction()` right below starts
        # from a clean slate -- leaving the connection mid-transaction here breaks
        # migrations that rely on `autocommit_block()`.
        connection.execute(sa_text(f"SET SESSION lock_timeout = '{lock_timeout}'"))
        connection.commit()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_name=include_name
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

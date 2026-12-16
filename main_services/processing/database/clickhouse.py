"""ClickHouse client helpers and migrations for processing storage.

Storage is split across ``1 + N`` databases:

* ``Hoover4_Processing`` (:data:`GLOBAL_DB`) holds everything that is not scoped to a
  single collection: users, groups, collections, the dataset registry, sessions,
  server settings and the search cache. Migrations live in ``db_global_migrations/``.
* ``Hoover4_Collection_<collectionname>`` holds one collection's ingested data: blobs,
  VFS, parsed content, plans, errors, term dictionaries. Migrations live in
  ``db_collection_migrations/`` and are applied to *every* collection database.

Pick the client by what you are reading, never by convenience:
:func:`get_global_client` for global tables, :func:`get_collection_client` when the
collection is known, :func:`get_client_for_dataset` when only a ``collection_dataset``
is in hand.

Clients are pooled per ``(thread, database)`` for the process lifetime.
Every insert uses async mode and waits for storage before it returns.
"""

import logging
import pathlib
import re
import threading
from contextlib import contextmanager

import clickhouse_connect
from clickhouse_connect.driver.httputil import get_pool_manager

from database import storage_identity

log = logging.getLogger(__name__)

CLICKHOUSE_HOST = 'clickhouse'
# The database names and the user come from database/storage_identity.py. Without its
# variables they are Hoover4_Processing, Hoover4_Collection_<name> and hoover4.
CLICKHOUSE_USER = storage_identity.setting('clickhouse_user')
CLICKHOUSE_PASS = storage_identity.setting('clickhouse_password')

GLOBAL_DB = storage_identity.global_database()
COLLECTION_DB_PREFIX = storage_identity.collection_database_prefix()

_MIGRATIONS_ROOT = pathlib.Path(__file__).parent.resolve()
GLOBAL_MIGRATIONS_PATH = str(_MIGRATIONS_ROOT / 'db_global_migrations')
COLLECTION_MIGRATIONS_PATH = str(_MIGRATIONS_ROOT / 'db_collection_migrations')

CLIENT_SETTINGS = {
    'async_insert': 1,
    'wait_for_async_insert': 1,
    # A FINAL read of vfs_files that filters `hash` uses the bloom filter index of that column.
    # Without the exact mode, the index can skip the newer row of a path whose hash changed,
    # and FINAL then returns the older row.
    'use_skip_indexes_if_final_exact_mode': 1,
}

_INSERT_WAIT = {'async_insert': 1, 'wait_for_async_insert': 1}

#: The most file hashes in one bound array parameter. The client sends each parameter as one
#: URL field, and the server refuses a field longer than `http_max_field_value_size` (128 KiB).
#: About 1,900 hashes of 64 characters exceed it.
HASHES_PER_PARAMETER = 500
#: The most bytes of the strings in one bound array parameter, half the server limit.
PARAMETER_BYTES = 64 * 1024


def in_slices(values, size: int = HASHES_PER_PARAMETER, max_bytes: int = PARAMETER_BYTES):
    """The consecutive slices of the strings `values`, each with at most `size` items and `max_bytes`."""
    current, used = [], 0
    for value in values:
        # The quotes and the separator of each item add 4 bytes.
        length = len(value.encode()) + 4
        if current and (len(current) >= size or used + length > max_bytes):
            yield current
            current, used = [], 0
        current.append(value)
        used += length
    if current:
        yield current

# Common and tika workers run 8 concurrent activities; nested resolve_collection
# holds a second client on the same thread. urllib3's default maxsize is 8 and
# discards the extra TCP connections under that load.
HTTP_POOL_MAXSIZE = 32
HTTP_POOL_NUM_POOLS = 8

_http_pool = None
_http_pool_lock = threading.Lock()
_tls = threading.local()


def _shared_pool_manager():
    """One urllib3 pool for the process, sized above the activity-slot count."""
    global _http_pool
    if _http_pool is not None:
        return _http_pool
    with _http_pool_lock:
        if _http_pool is None:
            _http_pool = get_pool_manager(
                maxsize=HTTP_POOL_MAXSIZE,
                num_pools=HTTP_POOL_NUM_POOLS,
            )
        return _http_pool


class _ThreadClients:
    def __init__(self):
        self.by_db: dict[str, object] = {}
        self.refs: dict[str, int] = {}


def _thread_clients() -> _ThreadClients:
    state = getattr(_tls, 'state', None)
    if state is None:
        state = _ThreadClients()
        _tls.state = state
    return state


def reset_client_pool_for_tests() -> None:
    """Drop this thread's pooled clients so a test can re-record ``get_client``."""
    _tls.state = _ThreadClients()


def insert_durable(client, table, data, **kwargs):
    """Insert rows and wait for storage."""
    settings = dict(kwargs.pop('settings', None) or {})
    settings.update(_INSERT_WAIT)
    return client.insert(table, data, settings=settings, **kwargs)


def insert_arrow_durable(client, table, arrow_table, **kwargs):
    """Insert Arrow rows and wait for storage."""
    settings = dict(kwargs.pop('settings', None) or {})
    settings.update(_INSERT_WAIT)
    return client.insert_arrow(table, arrow_table, settings=settings, **kwargs)

def insert_parser_arrow(client, table, arrow_table, **kwargs):
    """Collect parser rows within a stage activity, or write them waited."""
    from tasks.P3_parse_files.insert_batch import current_batch

    batch = current_batch()
    if batch is None:
        return insert_arrow_durable(client, table, arrow_table, **kwargs)
    return batch.add(client, table, arrow_table, kwargs)


# Mirrors website/backend/src/api/admin/collections.rs::collectionname_valid.
# Duplicated deliberately: the two runtimes must independently refuse a bad name.
MAX_COLLECTIONNAME_LENGTH = 48
# No '-': every Manticore identifier (<name>_<n>_pages|_meta|_vectors) is interpolated
# UNQUOTED into SQL in both runtimes, and a dashed table name does not parse.
_COLLECTIONNAME_RE = re.compile(r'^[a-z0-9_]+$')
_SHARD_SUFFIX_RE = re.compile(r'_[0-9]+$')
RESERVED_COLLECTIONNAME_SUFFIXES = ('_pages', '_meta', '_vectors')
RESERVED_COLLECTIONNAMES = ('processing',)

# collection_dataset -> collectionname. A dataset belongs to exactly one collection and
# never moves, so this is cached forever.
_COLLECTION_OF_DATASET: dict[str, str] = {}


class UnknownDatasetError(KeyError):
    """Raised when a ``collection_dataset`` has no row in the dataset registry."""


def validate_collectionname(collectionname: str) -> str:
    """Return ``collectionname`` unchanged, or raise ``ValueError``.

    This is the last line of defence against SQL injection through a database name:
    ClickHouse cannot bind a database name as a parameter, so the name is always
    string-interpolated and must be validated before it reaches any statement.
    """
    if not isinstance(collectionname, str):
        raise ValueError(f'collectionname must be a string, got {type(collectionname).__name__}')
    if not collectionname:
        raise ValueError('collectionname must not be empty')
    if len(collectionname) > MAX_COLLECTIONNAME_LENGTH:
        raise ValueError(
            f'collectionname must be at most {MAX_COLLECTIONNAME_LENGTH} characters, '
            f'got {len(collectionname)}'
        )
    if not _COLLECTIONNAME_RE.match(collectionname):
        raise ValueError(
            f'collectionname {collectionname!r} is not a valid slug: only [a-z0-9_] allowed'
        )
    if _SHARD_SUFFIX_RE.search(collectionname):
        raise ValueError(
            f'collectionname {collectionname!r} must not end in _<digits>: '
            'that would collide with a Manticore shard name'
        )
    for suffix in RESERVED_COLLECTIONNAME_SUFFIXES:
        if collectionname.endswith(suffix):
            raise ValueError(
                f'collectionname {collectionname!r} must not end in {suffix!r}: '
                'reserved Manticore table suffix'
            )
    if collectionname in RESERVED_COLLECTIONNAMES:
        raise ValueError(f'collectionname {collectionname!r} is reserved')
    return collectionname


def collection_db_name(collectionname: str) -> str:
    """``Hoover4_Collection_<collectionname>``, after validating the name."""
    return COLLECTION_DB_PREFIX + validate_collectionname(collectionname)


def _client(database: str):
    return clickhouse_connect.get_client(
        host=CLICKHOUSE_HOST,
        username=CLICKHOUSE_USER,
        password=CLICKHOUSE_PASS,
        database=database,
        settings=dict(CLIENT_SETTINGS),
        pool_mgr=_shared_pool_manager(),
    )


@contextmanager
def _client_ctx(database: str):
    """One client per ``(thread, database)``, kept for the process lifetime.

    Nested ``with`` blocks on the same thread and database share that client and
    must not close it when the inner block exits: ``resolve_collection`` opens
    the global client while a caller may already hold a collection client
    (different database, two pooled entries) and some call sites nest the same
    database.
    """
    state = _thread_clients()
    client = state.by_db.get(database)
    if client is None:
        client = _client(database)
        state.by_db[database] = client
        state.refs[database] = 0
    state.refs[database] = state.refs.get(database, 0) + 1
    try:
        yield client
    finally:
        state.refs[database] -= 1


@contextmanager
def get_dedicated_collection_client(collectionname: str):
    """A client of this collection's own, outside the per-thread pool.

    For the one shape the pool cannot serve: writing while a STREAM from the same
    thread is still open. `query_arrow_stream` holds its HTTP session until the loop
    ends, and the pooled client is shared by `(thread, database)`, so an insert issued
    from inside that loop reuses the streaming session and ClickHouse answers
    `SESSION_IS_LOCKED`. It only shows up once a result is large enough to arrive in
    more than one batch, which is why it can hide until the biggest dataset.

    Closed on exit, unlike the pooled clients, because nothing else can be holding it.
    """
    client = _client(collection_db_name(collectionname))
    try:
        yield client
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 -- a failed close must not mask the body
            pass


@contextmanager
def get_global_client():
    """Client bound to :data:`GLOBAL_DB`."""
    with _client_ctx(GLOBAL_DB) as client:
        yield client


@contextmanager
def get_collection_client(collectionname: str):
    """Client bound to this collection's database."""
    with _client_ctx(collection_db_name(collectionname)) as client:
        yield client


@contextmanager
def get_client_for_dataset(collection_dataset: str):
    """Client bound to the database of the collection owning ``collection_dataset``."""
    with get_collection_client(resolve_collection(collection_dataset)) as client:
        yield client


def resolve_collection(collection_dataset: str) -> str:
    """Return the collectionname owning ``collection_dataset``.

    Cached forever in-process: a dataset's collection is fixed at creation (D1).
    Never falls back to the global database - routing collection data into
    ``Hoover4_Processing`` is the worst possible failure mode here, so an unknown
    dataset raises instead.
    """
    cached = _COLLECTION_OF_DATASET.get(collection_dataset)
    if cached is not None:
        return cached

    with get_global_client() as client:
        rows = client.query(
            'SELECT collectionname FROM dataset FINAL '
            'WHERE collection_dataset = {cd:String} AND is_deleted = 0 LIMIT 1',
            parameters={'cd': collection_dataset},
        ).result_rows

    if not rows or not rows[0][0]:
        raise UnknownDatasetError(
            f'dataset {collection_dataset!r} has no collection in '
            f'{GLOBAL_DB}.dataset - cannot pick a collection database'
        )

    collectionname = rows[0][0]
    _COLLECTION_OF_DATASET[collection_dataset] = collectionname
    return collectionname


def list_collections() -> list[str]:
    """Non-deleted collectionnames, sorted."""
    with get_global_client() as client:
        rows = client.query(
            'SELECT collectionname FROM collections FINAL '
            'WHERE is_deleted = 0 ORDER BY collectionname'
        ).result_rows
    return [r[0] for r in rows]


def get_server_setting(key: str) -> str | None:
    """The current value of a ``server_settings`` key, or ``None`` when never written.

    ``server_settings`` is a ReplacingMergeTree versioned by ``updated_at``, so the
    current value is the argMax. Readers of the embeddings probe
    (``embeddings_serving_model`` / ``embeddings_serving_dim``) go through here, the
    probed value is the truth about what the GPU tier serves, and the ini is only the
    request.
    """
    with get_global_client() as client:
        rows = client.query(
            'SELECT argMax(value, updated_at) FROM server_settings WHERE key = {k:String}',
            parameters={'k': key},
        ).result_rows
    value = rows[0][0] if rows else None
    return value or None


def _cluster():
    from clickhouse_migrations.clickhouse_cluster import ClickhouseCluster

    return ClickhouseCluster(CLICKHOUSE_HOST, CLICKHOUSE_USER, CLICKHOUSE_PASS,
                             settings=dict(CLIENT_SETTINGS))


def migrate_collection(collectionname: str) -> str:
    """Create this collection's database if needed and apply the collection migrations.

    Idempotent, and the hook used whenever a collection is created.
    Returns the database name.
    """
    db_name = collection_db_name(collectionname)
    _cluster().migrate(
        db_name,
        COLLECTION_MIGRATIONS_PATH,
        cluster_name=None,
        create_db_if_no_exists=True,
        multi_statement=True,
    )
    return db_name


def drop_collection_db(collectionname: str) -> str:
    """``DROP DATABASE IF EXISTS`` for this collection. Destructive and irreversible."""
    db_name = collection_db_name(collectionname)
    with get_global_client() as client:
        client.command(f'DROP DATABASE IF EXISTS `{db_name}`')
    _COLLECTION_OF_DATASET.clear()
    log.warning('Dropped collection database %s', db_name)
    return db_name


def clickhouse_migrate():
    """Migrate the global database, then every non-deleted collection's database.

    Safe to run repeatedly and on a fresh install with zero collections.
    """
    _cluster().migrate(
        GLOBAL_DB,
        GLOBAL_MIGRATIONS_PATH,
        cluster_name=None,
        create_db_if_no_exists=True,
        multi_statement=True,
    )
    log.info('Migrated global database %s', GLOBAL_DB)

    collections = list_collections()
    for collectionname in collections:
        db_name = migrate_collection(collectionname)
        log.info('Migrated collection database %s', db_name)

    log.info('Migrated global + %d collection databases', len(collections))


if __name__ == "__main__":
    clickhouse_migrate()

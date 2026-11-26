"""Integration tests: the AI flag of the groups after the global migrations.

`00058_group_ai_content.sql` gives the flag to `user` and `admin`, and
`00059_admin_group_ai_off.sql` takes it from `admin` once. Each test migrates its own
temporary global database.
"""

import shutil
import uuid
from pathlib import Path

import pytest

from database import clickhouse

pytestmark = pytest.mark.integration

AI_OFF = "00059"


@pytest.fixture
def global_db(tmp_path):
    name = "groups_ai_a" + uuid.uuid4().hex[:12]
    cluster = clickhouse._cluster()

    def migrate(folder=clickhouse.GLOBAL_MIGRATIONS_PATH):
        cluster.migrate(clickhouse.collection_db_name(name), str(folder),
                        cluster_name=None, create_db_if_no_exists=True, multi_statement=True)

    def migrate_before_ai_off():
        folder = tmp_path / "before"
        folder.mkdir()
        for path in sorted(Path(clickhouse.GLOBAL_MIGRATIONS_PATH).glob("*.sql")):
            if path.name >= AI_OFF:
                break
            shutil.copy(path, folder / path.name)
        migrate(folder)

    admin = clickhouse._client("default")
    admin.command(f"CREATE DATABASE {clickhouse.collection_db_name(name)}")
    try:
        with clickhouse.get_collection_client(name) as client:
            yield client, migrate, migrate_before_ai_off
    finally:
        admin.command(f"DROP DATABASE IF EXISTS {clickhouse.collection_db_name(name)}")
        admin.close()


def flags(client) -> dict:
    rows = client.query("SELECT groupname, ai_enabled FROM user_groups FINAL WHERE is_deleted = 0 "
                        "AND groupname IN ('user', 'admin')").result_rows
    return dict(rows)


def admin_rows(client) -> list:
    return client.query("SELECT updated_at, ai_enabled FROM user_groups WHERE groupname = 'admin' "
                        "ORDER BY updated_at").result_rows


def test_a_new_installation_gives_the_flag_to_user_only(global_db):
    client, migrate, _ = global_db
    migrate()
    assert flags(client) == {"user": 1, "admin": 0}


def test_an_admin_flag_ahead_of_the_clock_goes_off_with_a_larger_version(global_db):
    client, migrate, migrate_before_ai_off = global_db
    migrate_before_ai_off()
    client.command("INSERT INTO user_groups (groupname, fullname, created_at, updated_at, is_deleted, ai_enabled) "
                   "VALUES ('admin', 'Administrators', now(), now() + 3600, 0, 1)")
    stored = admin_rows(client)[-1][0]
    migrate()
    newest, flag = admin_rows(client)[-1]
    assert flag == 0 and newest > stored
    assert flags(client) == {"user": 1, "admin": 0}


def test_an_admin_flag_that_is_off_writes_no_row(global_db):
    client, migrate, migrate_before_ai_off = global_db
    migrate_before_ai_off()
    client.command("INSERT INTO user_groups (groupname, fullname, created_at, updated_at, is_deleted, ai_enabled) "
                   "VALUES ('admin', 'admin', now(), now() + 3600, 0, 0)")
    before = len(admin_rows(client))
    migrate()
    assert len(admin_rows(client)) == before
    assert flags(client)["admin"] == 0


def test_an_enabled_flag_stays_on_after_a_second_migration_run(global_db):
    client, migrate, _ = global_db
    migrate()
    client.command("INSERT INTO user_groups (groupname, fullname, created_at, updated_at, is_deleted, ai_enabled) "
                   "SELECT groupname, fullname, created_at, updated_at + 1, 0, 1 FROM user_groups FINAL "
                   "WHERE groupname = 'admin'")
    migrate()
    assert flags(client)["admin"] == 1

"""The object check of searchable PDF part objects, with a fake client and a fake store."""

from types import SimpleNamespace

import pytest

from tasks.P_admin.updates import object_check


class Client:
    """The rows that the check reads and the rows that it writes."""

    def __init__(self, keys, checks=()):
        self.keys, self.checks, self.marks = list(keys), list(checks), []

    def query(self, sql, parameters=None):
        p = parameters or {}
        if "FROM ocr_object_checks" in sql:
            if not self.checks:
                return SimpleNamespace(result_rows=[((0, "", 0), 0)])
            newest = max(self.checks, key=lambda row: row[-1])
            return SimpleNamespace(result_rows=[((newest[1], newest[3], newest[6]), len(self.checks))])
        if "SELECT DISTINCT blob_key" in sql:
            return SimpleNamespace(result_rows=[(key,) for key in sorted(self.keys) if key > p["after"]][:int(
                sql.rsplit("LIMIT", 1)[1])])
        if "blob_key IN" in sql:
            return SimpleNamespace(result_rows=[("h", "original", "tesseract", "rus", 1, 1, key, 10, 5)
                                                for key in p["keys"]])
        raise AssertionError(sql)

    def insert(self, table, rows, column_names=None, settings=None):
        assert settings == {"async_insert": 1, "wait_for_async_insert": 1}
        (self.checks if table == "ocr_object_checks" else self.marks).extend(rows)


class Store:
    def __init__(self, absent=(), outage=False):
        self.absent, self.outage, self.heads = set(absent), outage, []

    def stat_object(self, bucket, key):
        self.heads.append(key)
        if self.outage:
            raise ConnectionError("store unavailable")
        if key in self.absent:
            raise type("S3Error", (Exception,), {"code": "NoSuchKey"})()
        return SimpleNamespace(size=10)


def test_a_missing_object_is_marked_and_the_cursor_moves():
    client = Client(["a", "b", "c"])
    result = object_check.check_dataset(client, Store(absent={"b"}), "bucket", "c_ds", limit=2)
    assert result["checked"] == 2 and result["missing"] == 1 and not result["complete"]
    assert [row[7] for row in client.marks] == ["b"] and client.marks[0][10:12] == ["object_missing", "open"]
    assert client.checks[-1][:7] == ["c_ds", 1, "a", "b", 2, 1, 0]
    second = object_check.check_dataset(client, Store(), "bucket", "c_ds", limit=2)
    # The rest of the keys ends the cycle. The next check starts again from the first key.
    assert second["checked"] == 1 and second["complete"]
    assert object_check.cursor(client, "c_ds") == (2, "")


def test_a_store_outage_keeps_the_cursor_and_writes_no_mark():
    client = Client(["a", "b", "c"])
    object_check.check_dataset(client, Store(), "bucket", "c_ds", limit=2)
    before = list(client.checks)
    with pytest.raises(ConnectionError):
        object_check.check_dataset(client, Store(outage=True), "bucket", "c_ds", limit=2)
    assert client.checks == before and client.marks == []
    assert object_check.cursor(client, "c_ds") == (1, "b")
    resumed = object_check.check_dataset(client, Store(absent={"c"}), "bucket", "c_ds", limit=2)
    assert resumed["checked"] == 1 and [row[7] for row in client.marks] == ["c"]

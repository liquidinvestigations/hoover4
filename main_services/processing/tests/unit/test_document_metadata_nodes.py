"""The container read of `document_metadata`: only container nodes, the same closure.

Pure, no stack. `document_metadata` reads the container nodes above the chunk's documents,
one read for each container level (`read_container_parents`). It keeps the map only inside
the activity. These tests pin the filter, the equality with the closure of every node, and
a container with several parents.
"""

import tasks.P6_index_data.activities as p6
from tasks.P6_index_data.vfs_nodes import (
    KIND_CONTAINER,
    KIND_DIR,
    KIND_FILE,
    KIND_TO_INT,
    ancestor_node_keys,
    container_parents_from_nodes,
    kind_from_wire,
)


def test_the_container_read_keeps_only_container_nodes():
    normalised = " ".join(p6.CONTAINER_NODES_SQL.split())
    assert normalised.count("kind = 'container'") == 2, normalised
    assert normalised.count("file_hash IN {hashes:Array(String)}") == 2, normalised


def _row(container_hash, path, kind, file_hash=""):
    return {"container_hash": container_hash, "path": path, "kind": kind, "file_hash": file_hash}


def test_the_filtered_rows_give_the_same_closure():
    # One archive on disk, one archive inside it, and the same archive twice in two
    # folders, with the dir and file rows around them. `kind` arrives as a name or as an
    # ordinal, so the fixture holds both forms.
    rows = [
        _row("", "/", KIND_DIR),
        _row("", "/mail", KIND_DIR),
        _row("", "/mail/a.txt", KIND_FILE, "h_text"),
        _row("", "/mail/outer.zip", KIND_CONTAINER, "h_outer"),
        _row("", "/copy/outer.zip", KIND_TO_INT[KIND_CONTAINER], "h_outer"),
        _row("h_outer", "/", KIND_DIR),
        _row("h_outer", "/inner", KIND_TO_INT[KIND_DIR]),
        _row("h_outer", "/inner/inner.tar", KIND_CONTAINER, "h_inner"),
        _row("h_inner", "/doc.pdf", KIND_TO_INT[KIND_FILE], "h_doc"),
    ]
    filtered = [row for row in rows if kind_from_wire(row["kind"]) == KIND_CONTAINER]

    assert len(filtered) == 3
    closure = container_parents_from_nodes(rows)
    assert container_parents_from_nodes(filtered) == closure
    assert closure == {
        "h_outer": [("", "/mail/outer.zip"), ("", "/copy/outer.zip")],
        "h_inner": [("h_outer", "/inner/inner.tar")],
    }


class _Nodes:
    """A client that answers `CONTAINER_NODES_SQL` from a list of node rows."""

    def __init__(self, rows):
        self.rows = rows
        self.reads = []

    def query_arrow(self, sql, parameters):
        assert sql == p6.CONTAINER_NODES_SQL
        self.reads.append(list(parameters["hashes"]))
        wanted = set(parameters["hashes"])
        rows = [row for row in self.rows
                if kind_from_wire(row["kind"]) == KIND_CONTAINER and row["file_hash"] in wanted]
        return type("Table", (), {"to_pylist": lambda self: rows})()


def test_a_container_with_several_parents_reaches_every_path():
    # `h_inner` sits on disk and inside `h_outer`, and `h_outer` sits in two folders. A
    # document inside `h_inner` is reachable through all three folders. `h_self` holds itself.
    rows = [
        _row("", "/mail/outer.zip", KIND_CONTAINER, "h_outer"),
        _row("", "/copy/outer.zip", KIND_TO_INT[KIND_CONTAINER], "h_outer"),
        _row("h_outer", "/inner/inner.tar", KIND_CONTAINER, "h_inner"),
        _row("", "/loose/inner.tar", KIND_CONTAINER, "h_inner"),
        _row("", "/self.eml", KIND_CONTAINER, "h_self"),
        _row("h_self", "/self.eml", KIND_CONTAINER, "h_self"),
        _row("", "/unrelated.zip", KIND_CONTAINER, "h_other"),
        _row("", "/mail/a.txt", KIND_FILE, "h_text"),
    ]
    client = _Nodes(rows)
    parents = p6.read_container_parents(client, "cd", ["h_inner", "", "h_self"])

    assert client.reads == [["h_inner", "h_self"], ["h_outer"]]
    assert parents == {
        "h_inner": [("h_outer", "/inner/inner.tar"), ("", "/loose/inner.tar")],
        "h_outer": [("", "/mail/outer.zip"), ("", "/copy/outer.zip")],
        "h_self": [("", "/self.eml"), ("h_self", "/self.eml")],
    }
    every = container_parents_from_nodes(rows)
    documents = [("h_inner", "/doc.pdf"), ("h_self", "/part.txt")]
    assert ancestor_node_keys("cd", documents, parents) == ancestor_node_keys("cd", documents, every)
    keys, _truncated = ancestor_node_keys("cd", [documents[0]], parents)
    assert {"cd\x1f\x1f/mail", "cd\x1f\x1f/copy", "cd\x1f\x1f/loose"} <= keys

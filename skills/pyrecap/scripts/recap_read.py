"""Open a RECAP database for reading and walk its namespaces.

Import this from your own scripts (put this directory on ``sys.path``)::

    from recap_read import open_readonly, walk_namespaces

    with open_readonly("experiment.db") as client:
        for path, scoped in walk_namespaces(client):
            ...
"""

import os
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from recap import Field, RecapClient

API_KEY_VARIABLE = "RECAP_API_KEY"


def is_url(source):
    return str(source).startswith(("http://", "https://"))


def _snapshot(path, snapshot):
    """Copy a SQLite database without writing anything beside the original."""
    with path.open("rb") as file:
        header = file.read(20)
    if len(header) == 20 and 2 in header[18:20]:
        # Write-ahead-log mode: even a read-only connection would create -shm
        # and -wal files next to the database, so copy the files instead. The
        # log goes first: if it is merged into the database between the two
        # copies, replaying the older log over the newer database is harmless.
        log = Path(f"{path}-wal")
        if log.exists():
            shutil.copy2(log, f"{snapshot}-wal")
        shutil.copy2(path, snapshot)
        return
    read_only_uri = f"{path.resolve().as_uri()}?mode=ro"
    with (
        closing(sqlite3.connect(read_only_uri, uri=True)) as original,
        closing(sqlite3.connect(snapshot)) as copy,
    ):
        original.backup(copy)


@contextmanager
def open_readonly(source):
    """Yield a client for a SQLite path or a server URL.

    ``RecapClient.from_sqlite`` migrates the file it opens and creates one that
    is missing, so a SQLite database is snapshotted into a scratch directory and
    the snapshot is opened instead. The original is only ever read. A server is
    opened directly with the key in ``RECAP_API_KEY``; nothing stops writes
    there, so call query methods only.
    """
    if is_url(source):
        key = os.environ.get(API_KEY_VARIABLE)
        if not key:
            raise RuntimeError(f"Set {API_KEY_VARIABLE} to read from {source}")
        with RecapClient.from_url(str(source), api_key=key) as client:
            yield client
        return

    path = Path(source)
    if not path.is_file():
        raise FileNotFoundError(f"No RECAP database file at {path}")
    with tempfile.TemporaryDirectory(prefix="recap-read-") as scratch:
        snapshot = Path(scratch) / path.name
        _snapshot(path, snapshot)
        with RecapClient.from_sqlite(snapshot) as client:
            yield client


def walk_namespaces(client):
    """Yield ``(path, scoped client)`` for the client's namespace and all below it.

    A query sees one namespace and the resources of its ancestors, never its
    descendants, so covering a database means querying every namespace.
    """
    yield client.namespace_path, client
    for name in sorted(client.list_namespaces()):
        yield from walk_namespaces(client.namespace(name))


def own(scoped):
    """Predicate keeping only records stored in this exact namespace.

    Resource and template queries also return what ancestors hold; add
    ``.where(own(scoped))`` when totalling across namespaces to avoid counting
    those records once per descendant.
    """
    return Field("namespace_id") == scoped.namespace_context.id


def including_drafts(query):
    """Run a query and also return archived and unfinished (``MUTABLE``) records.

    The query DSL has no public switch for drafts, so this goes through the
    query's own backend. Use it only to report that unfinished work exists.
    """
    spec = query._spec.model_copy(
        update={"include_archived": True, "include_mutable": True}
    )
    return query._backend.query(query.model, spec, namespace_path=query._context.path)

"""Optional, synchronous libSQL transport for the Padel Escape Store."""
import sqlite3
from urllib.parse import urlsplit


class Row:
    def __init__(self, columns, values):
        self._columns = columns
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._columns.index(key)
            except ValueError:
                raise IndexError("No such column") from None
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return list(self._columns)


class Cursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self._columns = tuple(col[0] for col in cursor.description or ())
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid

    def _row(self, value):
        return Row(self._columns, value) if value is not None else None

    def fetchone(self):
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row


class Connection:
    def __init__(self, connection):
        self.raw = connection

    def execute(self, sql, binds=()):
        return Cursor(self.raw.execute(sql, binds))

    def executemany(self, sql, binds):
        return Cursor(self.raw.executemany(sql, list(binds)))

    def executescript(self, script):
        # Preserve the surrounding transaction; DB-API executescript may commit it.
        # The bundled schema scripts are fixed, trusted strings.
        pending = ""
        for line in script.splitlines(keepends=True):
            pending += line
            if sqlite3.complete_statement(pending):
                stmt, pending = pending.strip(), ""
                # Server controls its own journaling, and changing it in a transaction
                # is neither needed nor supported.
                if stmt.rstrip(";").strip().upper() != "PRAGMA JOURNAL_MODE=WAL":
                    self.execute(stmt)
        if pending.strip():
            self.execute(pending)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


def _safe_url(url):
    parts = urlsplit(url)
    if (parts.scheme not in ("libsql", "https") or not parts.hostname
            or not parts.hostname.endswith(".turso.io") or parts.path not in ("", "/")
            or parts.port not in (None, 443) or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("Expected a Turso database URL")
    return url


def connect(url, token):
    import libsql
    try:
        return Connection(libsql.connect(_safe_url(url), auth_token=token, timeout=12,
                                         isolation_level=None))
    except Exception:
        # DB driver errors can include connection details; don't print them here.
        raise RuntimeError("Turso connection could not be initialized") from None

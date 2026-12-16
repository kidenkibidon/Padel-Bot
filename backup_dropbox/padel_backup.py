"""Read-only Turso snapshot to encrypted, app-folder-scoped Dropbox storage."""
import argparse
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from itertools import islice
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet

MAX_PAGES = 16384  # 64 MiB before compression; never grows without bounds
SCHEMA = ("users", "events", "entries", "settings", "player_ratings", "rating_history")


def ident(s):
    return '"' + s.replace('"', '""') + '"'


def snapshot(src):
    """One read transaction; create and verify a standalone SQLite file in RAM."""
    with closing(sqlite3.connect(":memory:")) as dest:
        dest.execute("PRAGMA page_size=4096")
        dest.execute(f"PRAGMA max_page_count={MAX_PAGES}")
        dest.execute("PRAGMA foreign_keys=OFF")
        src.execute("BEGIN")
        try:
            schema = src.execute(
                "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL "
                "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY rowid"
            ).fetchall()
            tables = {name for typ, name, sql in schema if typ == "table"}
            if not set(SCHEMA).issubset(tables):
                raise ValueError("Missing expected application tables")
            for typ, name, sql in schema:
                if typ != "table":
                    continue
                if not sql.upper().startswith("CREATE TABLE "):
                    raise ValueError("Unsupported table")
                dest.execute(sql)
                columns = [r[1] for r in src.execute(f"PRAGMA table_xinfo({ident(name)})").fetchall()
                           if r[6] == 0]
                if not columns:
                    raise ValueError("No writable columns")
                fields = ",".join(map(ident, columns))
                cursor = src.execute(f"SELECT {fields} FROM {ident(name)}")
                q = f"INSERT INTO {ident(name)}({fields}) VALUES ({','.join('?' for c in columns)})"
                rows = iter(cursor.fetchone, None)
                while batch := list(islice(rows, 256)):
                    dest.executemany(q, batch)
            if src.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
                dest.execute("DELETE FROM sqlite_sequence")
                dest.executemany("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)",
                                 src.execute("SELECT name,seq FROM sqlite_sequence").fetchall())
            for typ, name, sql in schema:
                if typ in ("index", "view", "trigger"):
                    dest.execute(sql)
                elif typ != "table":
                    raise ValueError("Unsupported schema object")
            for field in ("user_version", "application_id"):
                n = int(src.execute("PRAGMA " + field).fetchone()[0])
                dest.execute(f"PRAGMA {field}={n}")
        finally:
            src.execute("ROLLBACK")
        dest.commit()
        if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Snapshot integrity check failed")
        return dest.serialize()


def encrypt_bytes(raw, key):
    codec = Fernet(key)
    content = gzip.compress(raw, mtime=0)
    sealed = codec.encrypt(content)
    if codec.decrypt(sealed) != content:
        raise ValueError("Encryption check failed")
    return sealed


def dropbox_hash(content):
    inner = hashlib.sha256()
    step = 4 * 1024 * 1024
    for i in range(0, len(content), step):
        inner.update(hashlib.sha256(content[i:i+step]).digest())
    return inner.hexdigest()


def post_json(url, body, headers=None):
    try:
        with urlopen(Request(url,data=body,headers=headers or {},method="POST"),timeout=90) as r:
            return json.load(r)
    except HTTPError as exc:
        raise RuntimeError(f"Dropbox HTTP {exc.code}") from None


def send(content, client_id, refresh_token, now=None):
    token = post_json(
        "https://api.dropboxapi.com/oauth2/token",
        urlencode({"grant_type":"refresh_token","client_id":client_id,
                   "refresh_token":refresh_token}).encode(),
        {"Content-Type":"application/x-www-form-urlencoded"}
    )["access_token"]
    epoch = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H%M%S%fZ")
    path = f"/padel-escape-{epoch}.sqlite.gz.fernet"
    meta = post_json("https://content.dropboxapi.com/2/files/upload",content,{
        "Authorization":f"Bearer {token}", "Content-Type":"application/octet-stream",
        "Dropbox-API-Arg":json.dumps({"path":path,"mode":"add","autorename":False,"mute":True})
    })
    if meta.get("content_hash") != dropbox_hash(content) or meta.get("size") != len(content):
        raise ValueError("Dropbox did not confirm the bytes")
    return path


def remote_snapshot(url, token):
    import libsql
    p = urlsplit(url)
    if (p.scheme not in ("libsql","https") or not re.fullmatch(r"[A-Za-z0-9-]+\.aws-[a-z0-9-]+\.turso\.io", p.hostname or "")
            or p.path not in ("","/") or p.port not in (None,443)
            or p.username or p.password or p.query or p.fragment):
        raise ValueError("Unexpected Turso URL")
    with closing(libsql.connect(url, auth_token=token, timeout=15, isolation_level=None)) as db:
        return snapshot(db)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--restore",nargs=2,metavar=("ENCRYPTED_FILE","NEW_SQLITE_FILE"))
    args=p.parse_args()
    try:
        env=os.environ
        if args.restore:
            src, dst = args.restore
            with open(src,"rb") as fh:
                raw=gzip.decompress(Fernet(env["PADEL_BACKUP_KEY"]).decrypt(fh.read()))
            with closing(sqlite3.connect(":memory:")) as local:
                local.deserialize(raw)
                if local.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Restore integrity check failed")
            fd=os.open(dst,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,"wb") as fh:
                fh.write(raw)
            print("Verified SQLite copy restored to a new local file.")
        else:
            key=env["PADEL_BACKUP_KEY"]
            Fernet(key)
            client=env["DROPBOX_APP_KEY"]
            refresh=env["DROPBOX_REFRESH_TOKEN"]
            raw=remote_snapshot(env["TURSO_DATABASE_URL"],env["TURSO_BACKUP_READ_TOKEN"])
            print("Verified encrypted Dropbox backup:",send(encrypt_bytes(raw,key),client,refresh))
    except Exception as e:
        msg = str(e) if type(e) is RuntimeError and re.fullmatch(r"Dropbox HTTP \d+",str(e)) else type(e).__name__
        sys.exit("Backup or local restore failed: " + msg)


if __name__ == "__main__":
    main()

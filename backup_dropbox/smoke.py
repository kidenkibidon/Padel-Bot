import gzip, sqlite3, tempfile, os
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken
from core import Store
from database_remote import Connection
from padel_backup import snapshot, encrypt_bytes, send, dropbox_hash
from unittest.mock import patch

with tempfile.TemporaryDirectory() as td:
    path=Path(td)/'db.sqlite3'
    if url := os.environ.get('LOCAL_LIBSQL_URL'):
        import libsql
        conn=lambda:libsql.connect(url,isolation_level=None)
        Store(path,remote_connection=lambda:Connection(conn()))
        remote=conn()
    else:
        Store(path)
        remote=sqlite3.connect(path,isolation_level=None)
    remote.execute("insert into settings(key,value) values ('backup_integration','data preserved')")
    raw=snapshot(remote)
    key=Fernet.generate_key()
    blob=encrypt_bytes(raw,key)
    new=sqlite3.connect(":memory:")
    new.deserialize(gzip.decompress(Fernet(key).decrypt(blob)))
    assert new.execute("select value from settings where key='backup_integration'").fetchone()==('data preserved',)
    assert remote.execute('select count(1) from sqlite_schema').fetchone()==new.execute('select count(1) from sqlite_schema').fetchone()
    try: Fernet(Fernet.generate_key()).decrypt(blob)
    except InvalidToken: pass
    else: raise AssertionError('wrong key accepted')
    with patch("padel_backup.post_json", side_effect=[{"access_token":"test"}, {"content_hash":dropbox_hash(blob),"size":len(blob)}]) as post:
        assert send(blob,"app","test_refresh").endswith(".sqlite.gz.fernet")
        assert b'data preserved' not in post.call_args_list[1].args[1]
print("Snapshot and encrypted restore passed; Dropbox hash confirmation tested with a mock.")

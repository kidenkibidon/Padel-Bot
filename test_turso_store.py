import os
import tempfile
import unittest
from pathlib import Path

from core import Store
from database_remote import Connection, _safe_url


class TursoStoreTests(unittest.TestCase):
    def test_expected_turso_host_only(self):
        self.assertEqual(_safe_url("libsql://test.turso.io"), "libsql://test.turso.io")
        for invalid in ("https://localhost", "libsql://test.turso.io@external.test",
                        "https://test.turso.io?token=invalid", "http://test.turso.io"):
            with self.assertRaises(ValueError):
                _safe_url(invalid)

    def test_reopen_preserves_bind_reservation_and_rating(self):
        try:
            import libsql
        except ImportError:
            self.skipTest("optional libSQL driver not installed")
        now = 1800000000.0
        with tempfile.TemporaryDirectory() as directory:
            url = os.getenv("LIBSQL_TEST_URL") or str(Path(directory) / "test.sqlite3")
            # This optional environment setting is for an empty local sqld fixture only.
            if os.getenv("LIBSQL_TEST_URL"):
                from urllib.parse import urlsplit
                if urlsplit(url).hostname != "127.0.0.1":
                    self.fail("Integration tests must never run against production")
            factory = lambda: Connection(libsql.connect(url, timeout=12, isolation_level=None))
            store = Store(None, lambda: now, remote_connection=factory)
            store.setting("group_id", -81234)
            for uid in range(1, 5):
                store.touch_user({"id":uid,"first_name":f"Fixture {uid}"}, True)
                store.register(uid, "", "C")
            event = store.save_event(1, dict(court="Fixture", format="Mexicano",
                                     start=now+3600, close_at=now+1500, duration=90, capacity=4,
                                     location="",price=0,currency="AED",included="",levels=["C"]))
            store.publish(1,event)
            self.assertEqual(store.join(event,1,"go"),"confirmed")
            with store.db() as db:
                db.execute("INSERT INTO player_ratings (user_id,rating,rated_events,wins) VALUES(1,3.432,4,1)")
            fresh = Store(None, lambda: now, remote_connection=factory)
            self.assertEqual(fresh.get_setting("group_id"), -81234)
            self.assertEqual(len(fresh.entries(event)), 1)
            self.assertEqual(fresh.rating_profile(1)["rating"], 3.432)
            self.assertEqual(fresh.admin_player_roster()[0]["rank"], 1)
            with self.assertRaisesRegex(RuntimeError,"rollback"):
                with fresh.db() as db:
                    db.execute("UPDATE player_ratings SET rating=1.0")
                    raise RuntimeError("rollback")
            self.assertEqual(fresh.rating_profile(1)["rating"], 3.432)

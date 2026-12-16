import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core import Store

DUBAI = ZoneInfo("Asia/Dubai")


def local(day, hour, minute=0):
    return datetime(2027, 1, day, hour, minute, tzinfo=DUBAI).timestamp()


class QuietRemindersTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.now = local(14, 14)
        self.s = Store(Path(scratch.name) / "quiet.sqlite3", lambda: self.now)
        self.eid = self.s.save_event(1, dict(court="Test court", format="Mexicano", price=0,
                                           capacity=4, duration=90, start=local(16, 10, 45),
                                           close_at=local(16, 10), included="", levels=[]))
        self.s.publish(1, self.eid)
        self.s.touch_user(dict(id=2, first_name="Test member"), True)
        self.s.register(2, "", "C")
        self.s.join(self.eid, 2, "go")

    def reminders(self):
        with self.s.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM outbox WHERE kind='reminder' AND state='pending' ORDER BY due")]

    def test_evening_and_morning_are_shifted_in_dubai_and_survive_repeat_tick(self):
        self.s.tick()
        self.s.tick()
        notices = self.reminders()
        self.assertEqual([n["due"] for n in notices],
                         [local(15, 10, 45), local(15, 22), local(16, 9), local(16, 9, 45)])
        self.assertIn("16.01 10:45", notices[2]["text"])
        self.now = local(15, 22, 30)
        self.assertFalse(self.s.notification_valid(notices[1]))

    def test_collision_at_nine_is_one_notice(self):
        data = self.s.event(self.eid)
        self.s.save_event(1, dict(data, start=local(16, 10), close_at=local(16, 9, 59)), self.eid)
        self.s.tick()
        self.assertEqual([r["due"] for r in self.reminders()].count(local(16, 9)), 1)

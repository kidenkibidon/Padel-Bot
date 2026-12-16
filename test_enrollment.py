import sqlite3
import unittest

from core import RuleError, Store


class SharedMemory(sqlite3.Connection):
    def close(self):
        pass


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.now = 1800000000
        self.c = sqlite3.connect(":memory:", factory=SharedMemory, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.s = Store(":memory:", lambda: self.now, remote_connection=lambda: self.c)
        for uid in range(1, 8):
            self.s.touch_user({"id": uid, "first_name": "Fixture"+str(uid)}, True)
            self.s.register(uid, "", "C")

    def tearDown(self):
        sqlite3.Connection.close(self.c)

    def event(self, *, price=10000, policy=None, start=21600):
        fields = dict(court="Test", format="Mexicano", start=self.now+start, duration=90,
                      capacity=4, price=price, currency="AED", levels=["C"],
                      payment_url="https://example.com/pay" if price else "")
        if policy is not None:
            fields["payment_policy"]=policy
        eid=self.s.save_event(99,fields)
        self.s.publish(99,eid)
        return eid

    def test_strict_expiry_claim_audit_and_manual_approval(self):
        eid=self.event()
        self.assertEqual(self.s.join(eid,1,"go"),"pending_payment")
        self.assertEqual(self.s.join(eid,2,"go"),"pending_payment")
        self.assertEqual(self.s.payment_hold(eid,1)["due"],self.now+1800)
        self.s.claim_payment(eid,2)
        self.now+=1801
        self.s.tick()
        self.assertEqual(self.s.entry(eid,1)["status"],"declined")
        self.assertEqual(self.s.entry(eid,2)["status"],"pending_payment")
        with self.assertRaises(RuleError): self.s.join(eid,2,"no")
        self.s.paid(99,eid,2,True)
        self.assertEqual(self.s.entry(eid,2)["status"],"confirmed")
        self.assertEqual(self.s.entry(eid,2)["paid_amount"],10000)
        self.s.paid(99,eid,2,True)
        notice, = [n for n in self.s.due_notifications() if n["kind"] == "payment_confirmed"]
        self.assertEqual(notice["user_id"], 2)
        self.assertTrue(self.s.notification_valid(notice))
        self.s.join(eid,2,"no")
        self.assertFalse(self.s.notification_valid(notice))

    def test_not_strict_free_or_pay_later(self):
        self.assertEqual(self.s.join(self.event(price=0),1,"go"),"confirmed")
        self.assertEqual(self.s.join(self.event(policy="later"),1,"go"),"confirmed")

    def test_fifo_protected_until_delivery_and_fifteen_minutes(self):
        eid=self.event(price=0)
        for uid in range(1,5): self.assertEqual(self.s.join(eid,uid,"go"),"confirmed")
        self.assertEqual(self.s.join(eid,5,"go"),"ready")
        self.assertEqual(self.s.join(eid,6,"go"),"ready")
        self.s.join(eid,1,"no")
        self.assertEqual(self.s.join(eid,7,"go"),"ready")
        notice=self.s.vacancy_tasks()[0]
        self.assertEqual(notice["user_id"],5)
        self.now+=30
        self.s.vacancy_result(notice,message_id=200)
        self.assertEqual(self.c.execute("SELECT due FROM vacancy_reservations").fetchone()[0],self.now+900)
        self.assertEqual(self.s.join(eid,6,"go"),"ready")
        self.assertEqual(self.s.join(eid,5,"go"),"confirmed")

    def test_failed_dm_passes_fifo_and_does_not_free_second_late(self):
        eid=self.event(price=0)
        for uid in range(1,5): self.s.join(eid,uid,"go")
        self.s.join(eid,5,"go")
        self.s.join(eid,6,"go")
        self.s.join(eid,1,"no")
        first=self.s.vacancy_tasks()[0]
        self.s.vacancy_result(first,error="fixture cannot DM",permanent=True)
        second=self.s.vacancy_tasks()[0]
        self.assertEqual(second["user_id"],6)
        self.s.vacancy_result(second,message_id=777)
        self.now+=901
        self.assertEqual(self.s.join(eid,7,"go"),"confirmed")

    def test_two_vacancies_protect_two_fifo_recipients(self):
        eid=self.event(price=0)
        for uid in range(1,5): self.s.join(eid,uid,"go")
        self.s.join(eid,5,"go")
        self.s.join(eid,6,"go")
        self.s.join(eid,1,"no")
        self.s.join(eid,2,"no")
        self.assertEqual([n["user_id"] for n in self.s.vacancy_tasks()],[5,6])
        self.assertEqual(self.s.join(eid,7,"go"),"ready")
        self.assertEqual(self.s.join(eid,6,"go"),"confirmed")
        self.assertEqual(self.s.join(eid,5,"go"),"confirmed")

    def test_late_open_race(self):
        eid=self.event(price=0,start=3600)
        for uid in range(1,5): self.s.join(eid,uid,"go")
        self.s.join(eid,5,"go")
        self.s.join(eid,1,"no")
        self.assertFalse(self.c.execute("SELECT 1 FROM vacancy_reservations").fetchone())
        self.assertEqual(self.s.join(eid,7,"go"),"confirmed")


if __name__ == "__main__":
    unittest.main()

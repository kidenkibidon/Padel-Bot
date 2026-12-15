"""Private Telegram update-path integration tests for round entry."""
import unittest

import test_bot


class LiveRoundAdminTests(unittest.TestCase):
    def setUp(self):
        self.fx = test_bot.DomainTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.fx.fill()
        self.store, self.eid = self.fx.s, self.fx.eid

    def click(self, label):
        self.fx.repeat_click(self.fx.repeat_buttons()[label])

    def test_guest_picker_and_score_are_private_reviewed_and_reusable(self):
        self.fx.repeat_click(f"lr_hub:{self.eid}", uid=1)
        self.fx.repeat_click(f"lr_hub:{self.eid}", private=False)
        self.assertIsNone(self.store.session(999))
        self.fx.repeat_click(f"ae:{self.eid}")
        self.click("Раунды и счёт")
        self.click("Следующий раунд")
        self.click("Добавить корт")
        self.fx.repeat_click(next(cb for cb in self.fx.repeat_buttons().values() if cb.endswith(":pick:p:1")))
        self.click("ИГРОК · добавить гостя")
        self.fx.repeat_text("Анна | 3,50")
        self.click("Анна (гость)")
        self.fx.repeat_click(next(cb for cb in self.fx.repeat_buttons().values() if cb.endswith(":pick:p:2")))
        self.fx.repeat_click(next(cb for cb in self.fx.repeat_buttons().values() if cb.endswith(":pick:p:3")))
        self.fx.repeat_text("14:-10")
        self.assertEqual(self.store.session(999)["mode"], "score")
        self.fx.repeat_text("14:10")
        self.click("Проверить раунд")
        self.assertEqual(self.store.live_rounds(self.eid)["rounds"], [])
        self.click("Сохранить и дальше")
        self.assertEqual(self.store.session(999)["round_no"], 2)
        self.click("Добавить корт")
        self.assertIn("Анна (гость)", self.fx.repeat_buttons())
        self.assertEqual(len(self.store.live_rounds(self.eid)["guests"]), 1)
        calls = [(method, req) for method,req in self.fx.api.calls if method in ("sendMessage","editMessageText")]
        self.assertTrue(all(req["chat_id"] != -123 for method,req in calls))

    def test_paste_preview_finalize_after_five_and_edit_without_double_credit(self):
        self.fx.repeat_click(f"lr_hub:{self.eid}")
        for num in range(1,6):
            self.click("Следующий раунд")
            self.click("Вставить раунд")
            self.assertNotIn("p:1", self.fx.api.calls[-1][1]["text"])
            self.fx.repeat_text("1 2 3 4 14 10")
            self.assertEqual(len(self.store.live_rounds(self.eid)["rounds"]), num-1)
            self.click("Подтвердить раунд")
            self.assertEqual("Проверить и завершить" in self.fx.repeat_buttons(), num >=5)
        self.assertEqual(self.store.rating_profile(1)["rated_events"],0)
        self.click("Проверить и завершить")
        self.assertIn("игр: 5", self.fx.api.calls[-1][1]["text"])
        final = self.fx.repeat_buttons()["Подтвердить итоги"]
        self.fx.repeat_click(final)
        self.fx.repeat_click(final)
        self.assertEqual(self.store.rating_profile(1)["rated_events"],1)
        self.click("Раунд 1")
        self.click("Корт 1: счёт")
        self.fx.repeat_text("8:16")
        self.click("Проверить раунд")
        self.click("Подтвердить раунд")
        self.click("Проверить и пересчитать")
        self.click("Подтвердить итоги")
        self.assertEqual(self.store.rating_profile(1)["rated_events"],1)
        self.assertEqual(self.store.live_rounds(self.eid)["rounds"][0]["matches"][0]["score_a"],8)

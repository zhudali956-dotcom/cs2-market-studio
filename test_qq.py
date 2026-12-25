import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import qq_bot as bot
import sqlite3
import monitor
from test_monitor import NAME, T, sample


class QQTest(unittest.TestCase):
    def trial(self, first=70, second=84, count=90, skew=0):
        from qq_preview import trial
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        monitor.init(db, {NAME: ["枪械", "死神"]})
        monitor.ingest(db, sample(T, price=first), T)
        monitor.ingest(db, sample(T+3600, price=second, count=count, skew=skew), T+3600)
        return trial(db)

    def test_overlap_is_shown_once(self):
        result = self.trial()
        self.assertEqual(result["counts"], [1, 1, 0])
        self.assertEqual(result["message"].count("死神"), 1)
        self.assertIn("优先复核", result["message"])
        self.assertIn("大户库存未接入", result["message"])
        self.assertEqual(len(result["details"]), 1)

    def test_early_move_independent_of_async_spread(self):
        result = self.trial(second=72.1, count=95, skew=900)
        self.assertEqual(result["counts"], [0, 1, 0])
        self.assertIn("走强", result["message"])
        self.assertNotIn("优先复核", result["message"])

    def test_small_change_low_price_and_missing_stock_are_quiet(self):
        for kwargs in [dict(second=71), dict(first=.1, second=.2),
                       dict(second=73, count=None), dict(second=73, count=96)]:
            self.assertEqual(self.trial(**kwargs)["details"], [])

    def test_falling_price_is_risk_not_a_buy_signal(self):
        result = self.trial(second=66.5, count=105)
        self.assertEqual(result["counts"], [0, 0, 1])
        self.assertIn("下跌", result["message"])
        self.assertEqual(self.trial(second=66.5, count=100)["details"], [])

    def test_preview_distinguishes_delayed_quotes_and_retains_moves(self):
        from qq_preview import preview
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        monitor.init(db, {NAME: ["枪械", "死神"]})
        monitor.ingest(db, sample(T), T)
        monitor.ingest(db, sample(T+3600, price=84, count=85, skew=900), T+3600)
        message = preview(db)
        self.assertIn("错时观察 1", message)
        self.assertIn("新增待复核 0", message)
        self.assertIn("死神", message)
        self.assertIn("在售 -15", message)
        self.assertNotIn("已复核", message)
        monitor.ingest(db, sample(T+7200, price=84), T+7200)
        self.assertIn("新增待复核 0", preview(db))
        self.assertIn("恢复同步 1", preview(db))
        self.assertNotIn("待复核 · 死神", preview(db))
        monitor.ingest(db, sample(T+10800, price=84), T+10800)
        self.assertIn("新增待复核 0", preview(db))
        self.assertIn("恢复同步 0", preview(db))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.event = {"op": 0, "t": "C2C_MESSAGE_CREATE",
                      "d": {"content": "绑定 12345678", "author": {"user_openid": "owner"}}}
        (self.root / "pair").write_text("12345678")
    
    def test_no_group_wrong_code_or_late_rebind(self):
        owner = self.root / "owner"
        bot.bind(dict(self.event, t="GROUP_AT_MESSAGE_CREATE"), self.root)
        self.assertFalse(owner.exists())
        bot.bind(dict(self.event, d=dict(self.event["d"], content="绑定 12345679")), self.root)
        self.assertFalse(owner.exists())
        bot.bind(self.event, self.root)
        self.assertEqual(owner.read_text(), "owner")
        self.assertFalse((self.root / "pair").exists())
        self.event["d"]["author"]["user_openid"] = "stranger"
        bot.bind(self.event, self.root)
        self.assertEqual(owner.read_text(), "owner")

    @patch("qq_bot.api")
    def test_disabled_and_unbound_never_send(self, api):
        bot.send("token", "预览", self.root)
        (self.root / "broadcast.enabled").touch()
        bot.send("token", "预览", self.root)
        api.assert_not_called()

    @patch("qq_bot.api", return_value={"id":"receipt"})
    def test_bound_private_endpoint_only(self, api):
        bot.bind(self.event, self.root)
        (self.root / "broadcast.enabled").touch()
        self.assertTrue(bot.send("fake", "样例", self.root))
        api.assert_called_once_with("/v2/users/owner/messages", "fake", {"msg_type":0, "content":"样例"})

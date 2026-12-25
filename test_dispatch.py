import unittest
import tempfile
import sqlite3
from pathlib import Path
from unittest.mock import patch
from test_monitor import T, NAME, sample
import monitor
import qq_dispatch as dispatch


class DispatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conf = Path(tmp.name)
        (self.conf / "owner").write_text("recipient")
        (self.conf / "broadcast.enabled").touch()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        monitor.init(self.db, {NAME:["枪械","死神"]})
        monitor.ingest(self.db, sample(T), T)

    def test_quiet_no_new_signal_or_old_batch(self):
        self.assertIsNone(dispatch.hourly(self.db,T))
        monitor.ingest(self.db, sample(T+3600, price=84, count=75), T+3600)
        self.assertIsNone(dispatch.hourly(self.db,T+7200))
        text=dispatch.hourly(self.db,T+3610)
        self.assertIn("优先复核",text)
        self.assertEqual(text.count("死神"),1)
        self.assertNotIn("试播",text)

    @patch("qq_bot.access",return_value={"access_token":"fake"})
    @patch("qq_bot.api",return_value={"id":"ok"})
    def test_once_only(self,api,access):
        self.assertTrue(dispatch.deliver(self.conf,"hour-1","消息"))
        self.assertFalse(dispatch.deliver(self.conf,"hour-1","消息"))
        self.assertEqual(api.call_count,1)
        self.assertEqual(api.call_args.args[0],"/v2/users/recipient/messages")

    def test_disabled_or_empty(self):
        with patch("qq_bot.api") as api:
            self.assertFalse(dispatch.deliver(self.conf,"hour",None))
            (self.conf / "broadcast.enabled").unlink()
            self.assertFalse(dispatch.deliver(self.conf,"hour","测试"))
            api.assert_not_called()

    def test_prior_receipts_do_not_block_valid_alerts_or_summary(self):
        folder=self.conf/"receipts"
        folder.mkdir()
        (folder/"instant-1").write_text("accepted")
        msg="【UU 升价异动】次轮已确认 仅观察挂牌变化 https://www.youpin898.com/market/goods-list?templateId=1414"
        with patch.object(Path,"iterdir",side_effect=AssertionError("不扫描历史回执限制总量")), patch("qq_bot.access",return_value={"access_token":"x"}), patch("qq_bot.send",return_value=True) as send:
            self.assertFalse(dispatch.deliver(self.conf,"uu-3","测试"))
            self.assertFalse(dispatch.deliver(self.conf,"instant-3","测试"))
            self.assertTrue(dispatch.deliver(self.conf,"uu-4",msg))
            self.assertFalse(dispatch.deliver(self.conf,"uu-4",msg))
            self.assertTrue(dispatch.deliver(self.conf,"summary-123","测试"))
            self.assertEqual(send.call_count,2)

    def test_unknown_response_not_retried(self):
        with patch("qq_bot.access",return_value={"access_token":"fake"}), patch("qq_bot.send",side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                dispatch.deliver(self.conf,"summary","123")
            self.assertFalse(dispatch.deliver(self.conf,"summary","123"))

    def test_incomplete_window_never_sends_early(self):
        self.assertIsNone(dispatch.final_text(None,T,T+86399))

    def test_direct_requires_previous_and_current_sync_and_deduplicates(self):
        from trial24 import trial as t
        t.init(self.db)
        def tick(slot,price,skew=0):
            sec=T+slot*60
            t.log(self.db,slot,"cf","1414",sec,80,"ok",{"rows":[["i","name",10,.34,sec]]*5})
            t.log(self.db,slot,"uu","1414",sec+skew,120,"ok",
                  {"offers":[["id",price,.34,sec]],"stock":30,"orders":[],"complete":False})
        tick(0,70)
        tick(3,77,45)
        tick(6,77)
        self.assertFalse(dispatch.direct(self.db,7,T,T+600))
        tick(9,70)
        tick(12,77)
        tick(15,70)
        tick(18,77)
        signals=dispatch.direct(self.db,7,T,T+1200)
        self.assertEqual(len(signals),1)
        self.assertIn("红线",signals[0])
        self.assertFalse(dispatch.direct(self.db,7,T+1100,T+1200))

    def test_summary_includes_missing_observations(self):
        from trial24 import trial as t
        t.init(self.db)
        with patch("trial24.run.switch_slot",return_value=None):
            self.assertIn("0/1440",dispatch.final_text(self.db,T,T+86400))
        with patch("trial24.run.switch_slot",return_value=63):
            summary=dispatch.final_text(self.db,T,T+86400)
            self.assertIn("0/2817",summary)
            self.assertIn("1500 次配对",summary)

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import major_alerts as ma
import multi_market as mm
import whale_radar as wr


class MajorAlertsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = ma.connect(self.root)
        self.addCleanup(self.db.close)

    def _seed_tradeup(self, now: int):
        payload = {
            "at": now - 20,
            "furnaces": [
                {
                    "id": "good_132",
                    "group_cn": "解体厂收藏品",
                    "blind_count": 0,
                    "roi_pct": 132.4,
                    "ev_profit": 45000,
                    "total_cost": 140000,
                    "ev_cents": 185000,
                    "win_prob": 0.65,
                    "platforms": ["BUFF", "CSFloat"],
                    "outcomes": [{"cn": "双持贝瑞塔 | 决斗家 (略磨)", "net_cents": 230000}],
                },
                # 含盲扫假单必须被拦截
                {
                    "id": "blind_fake",
                    "group_cn": "盲扫假单",
                    "blind_count": 2,
                    "roi_pct": 190.0,
                    "ev_profit": 90000,
                    "total_cost": 100000,
                },
                # ROI 不足 125% 不触发
                {
                    "id": "low_roi",
                    "group_cn": "普通正EV",
                    "blind_count": 0,
                    "roi_pct": 118.0,
                    "ev_profit": 15000,
                    "total_cost": 90000,
                },
            ],
        }
        (self.root / "tradeup_live.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")

    def _seed_whales(self, now: int):
        wdb = wr.connect(self.root)
        try:
            with wdb:
                # 达标低位连吸 >=3 天
                wdb.execute("""
                    INSERT INTO radar_items(
                        name, cn, cat, holder_count, total_qty, total_value,
                        buyers_24h, net_qty_24h, buyers_7d, net_qty_7d, sellers_7d, net_val_7d,
                        curr_price, price_chg_7d, uu_stock, stage, radar_score, updated_at, tradable_qty,
                        buy_14d, sell_14d, buy_days, sell_days, buy_avg_price
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    "Desert Eagle | Kumicho Dragon (Factory New)", "沙漠之鹰 | 大佬龙 (崭新出厂)", "手枪",
                    8, 60, 3_000_000, 1, 5, 3, 25, 0, 1_250_000,
                    50600, 0.04, 200, "低位连吸", 220.0, now, 50,
                    41, 4, 7, 2, 50400,
                ))
                # 倒手占比过高（buy 20 / sell 18）不应触发低位连吸推送
                wdb.execute("""
                    INSERT INTO radar_items(
                        name, cn, cat, holder_count, total_qty, total_value,
                        buyers_24h, net_qty_24h, buyers_7d, net_qty_7d, sellers_7d, net_val_7d,
                        curr_price, price_chg_7d, uu_stock, stage, radar_score, updated_at, tradable_qty,
                        buy_14d, sell_14d, buy_days, sell_days, buy_avg_price
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    "AK-47 | Churn (Factory New)", "AK-47 | 倒手测试 (崭新出厂)", "步枪/狙击",
                    6, 50, 2_000_000, 0, 0, 2, 2, 2, 100_000,
                    40000, 0.05, 100, "低位连吸", 120.0, now, 40,
                    20, 18, 4, 4, 39500,
                ))
                # 百万巨鲸 24h 单品清仓砸盘（¥21,000）
                wdb.execute("""
                    INSERT INTO whale_t_signals VALUES(
                        'dump_exit:76561198000000001:M4A4 | The Coalition (Minimal Wear)',
                        'dump_exit', '巨鲸砸盘清仓', '76561198000000001', '大商A', 150000000, 1, '', 'unproven',
                        'M4A4 | The Coalition (Minimal Wear)', 'M4A4 | 合纵 (略磨)',
                        15, 0, 0, 2100000, 0, 140000, 0.35, -30, '14日出货15件·已清仓', ?, 200.0, ?
                    )
                """, (now - 300, now - 200))
        finally:
            wdb.close()

    def _seed_multi(self, now: int):
        mdb = sqlite3.connect(self.root / mm.DB_NAME)
        mm.init_db(mdb)
        try:
            with mdb:
                # 1) 安全 CSFloat -> UU 12% 套利（应触发）
                mdb.execute("""
                    INSERT INTO arbitrage(
                        id, name, cn, template, buy_source, sell_source, buy_cents, buy_native,
                        sell_ask, sell_bid, sell_vol, gross_cents, gross_pct, deposit_cents, sell_fee_cents,
                        net_ask_cents, net_ask_pct, net_bid_cents, net_bid_pct,
                        skew_sec, strict30, buy_ts, sell_ts, buy_url, sell_url, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    "csfloat:uu:SafeAK", "AK-47 | Safe (Field-Tested)", "AK-47 | 安全测试 (久经沙场)", "1001",
                    "csfloat", "uu", 20000, 2900, 23000, 22600, 200, 3000, 0.15, 202, 230,
                    2568, 0.1284, 2168, 0.1084, 18, 1, now - 20, now - 15,
                    "https://csfloat.com/search?market_hash_name=Safe", "https://youpin898.com", now,
                ))
                # 2) 未开户 LisSkins 18%（不应推送）
                mdb.execute("""
                    INSERT INTO arbitrage(
                        id, name, cn, template, buy_source, sell_source, buy_cents, buy_native,
                        sell_ask, sell_bid, sell_vol, gross_cents, gross_pct, deposit_cents, sell_fee_cents,
                        net_ask_cents, net_ask_pct, net_bid_cents, net_bid_pct,
                        skew_sec, strict30, buy_ts, sell_ts, buy_url, sell_url, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    "lisskins:uu:Unbuyable", "AK-47 | Lis (Field-Tested)", "AK-47 | 未开户 (久经沙场)", "1002",
                    "lisskins", "uu", 20000, 2900, 24000, None, 200, 4000, 0.20, 202, 240,
                    3558, 0.1779, None, None, 15, 1, now - 20, now - 15,
                    "https://lis-skins.com", "https://youpin898.com", now,
                ))
                # 3) 高危暴拉砸盘品（应被 T+7 风控拦截不推）
                mdb.execute("""
                    INSERT INTO arbitrage(
                        id, name, cn, template, buy_source, sell_source, buy_cents, buy_native,
                        sell_ask, sell_bid, sell_vol, gross_cents, gross_pct, deposit_cents, sell_fee_cents,
                        net_ask_cents, net_ask_pct, net_bid_cents, net_bid_pct,
                        skew_sec, strict30, buy_ts, sell_ts, buy_url, sell_url, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    "csfloat:uu:Coalition", "M4A4 | The Coalition (Minimal Wear)", "M4A4 | 合纵 (略磨)", "1003",
                    "csfloat", "uu", 350000, 50000, 410000, None, 30, 60000, 0.1714, 3542, 4100,
                    52358, 0.1495, None, None, 12, 1, now - 20, now - 15,
                    "https://csfloat.com", "https://youpin898.com", now,
                ))
        finally:
            mdb.close()
        # 在 行情.sqlite 写一条 +35% 暴涨让 Coalition 触发高危风控
        hdb = sqlite3.connect(self.root / "行情.sqlite")
        try:
            hdb.executescript("""
                CREATE TABLE batches(batch INTEGER PRIMARY KEY, collected INTEGER, rate REAL);
                CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE quotes(batch INTEGER, item INTEGER, uu REAL);
            """)
            hdb.execute("INSERT INTO batches VALUES(1, ?, 7.0), (2, ?, 7.0)", (now - 7 * 86400, now - 60))
            hdb.execute("INSERT INTO items VALUES(1, 'M4A4 | The Coalition (Minimal Wear)')")
            hdb.execute("INSERT INTO quotes VALUES(1, 1, 3000.0), (2, 1, 4100.0)")
            hdb.commit()
        finally:
            hdb.close()

    def test_signals_baseline_cooldown_and_risk_filtering(self):
        now = 1_798_200_000
        self._seed_tradeup(now)
        self._seed_whales(now)
        self._seed_multi(now)

        sigs = ma.collect_all_signals(self.root, now)
        keys = {s["sig_key"] for s in sigs}
        self.assertIn("tradeup:good_132", keys)
        self.assertNotIn("tradeup:blind_fake", keys)
        self.assertNotIn("tradeup:low_roi", keys)
        self.assertIn("whale_accum:Desert Eagle | Kumicho Dragon (Factory New)", keys)
        self.assertNotIn("whale_accum:AK-47 | Churn (Factory New)", keys)
        self.assertIn("mega_dump:76561198000000001:M4A4 | The Coalition (Minimal Wear)", keys)
        self.assertIn("safe_arb:AK-47 | Safe (Field-Tested)", keys)
        self.assertNotIn("safe_arb:AK-47 | Lis (Field-Tested)", keys)
        # Coalition 近 7 日暴涨 +36.7% 且有大商实锤出货，必须被安全套利风控拦截
        self.assertNotIn("safe_arb:M4A4 | The Coalition (Minimal Wear)", keys)

        # 首启应仅发 1 条切换确认、不轰炸存量
        sent = []
        r0 = ma.run_once(self.root, self.db, now, deliver_fn=lambda k, m: sent.append((k, m)) or True)
        self.assertEqual(r0["mode"], "baseline")
        self.assertEqual(r0["baselined"], 4)
        self.assertEqual(len(sent), 1)
        self.assertIn("已静音日常刷屏", sent[0][1])

        # 冷却期内重复跑应 0 推送
        r1 = ma.run_once(self.root, self.db, now + 600, deliver_fn=lambda k, m: sent.append((k, m)) or True)
        self.assertEqual(r1["sent"], 0)
        self.assertEqual(len(sent), 1)

        # 当炼金 ROI 跃升 >= +8%（132.4% -> 145.0%）应立即补发
        p = self.root / "tradeup_live.json"
        j = json.loads(p.read_text(encoding="utf8"))
        j["at"] = now + 700
        j["furnaces"][0]["roi_pct"] = 145.0
        p.write_text(json.dumps(j, ensure_ascii=False), encoding="utf8")
        with patch.object(ma, "MIN_GAP_SEC", 0):
            r2 = ma.run_once(self.root, self.db, now + 720, deliver_fn=lambda k, m: sent.append((k, m)) or True)
        self.assertEqual(r2["sent"], 1)
        self.assertIn("实单炼金 145.0%", sent[-1][1])

    def test_legacy_qq_paused_blocks_routine_but_allows_major(self):
        import qq_dispatch
        with tempfile.TemporaryDirectory() as td:
            conf = Path(td)
            (conf / "broadcast.enabled").write_text("", encoding="utf8")
            (conf / "owner").write_text("user_openid_123", encoding="utf8")
            (conf / "legacy-qq.paused").write_text("major-only", encoding="utf8")
            uu_msg = "【UU 升价异动】\n次轮已确认\n仅观察挂牌变化\nhttps://www.youpin898.com/market/goods-list?templateId=1"
            with patch("qq_bot.access", return_value={"access_token": "tok"}), patch("qq_bot.send", return_value=True) as mock_send:
                self.assertFalse(qq_dispatch.deliver(conf, "uu-123", uu_msg))
                self.assertFalse(qq_dispatch.deliver(conf, "instant-123", "【CSFloat→UU 价差】"))
                mock_send.assert_not_called()
                self.assertTrue(qq_dispatch.deliver(conf, "major-abc", "【重大信号 · 实单炼金】"))
                mock_send.assert_called_once()

    def test_stealth_major_signal_filters_strictly(self):
        fake_snap = {
            "at": 1798200000,
            "items": [
                {
                    "name": "Tec-9 | Snake-9 (Factory New)",
                    "cn": "Tec-9 | 蛇-9 (崭新出厂)",
                    "cat": "枪械",
                    "grade": "S",
                    "pattern": "阶梯潜伏",
                    "track": "blind",
                    "score": 76.5,
                    "drain_pct": 0.44,
                    "single_drop_share": 0.30,
                    "price_chg": 0.01,
                    "bid_ratio": 0.93,
                    "swept_cents": 1_350_000,
                    "base_stock": 530,
                    "curr_stock": 296,
                    "curr_uu_cents": 5500,
                    "down_steps": 6,
                    "total_steps": 8,
                    "cf_stock_chg": -0.14,
                    "uu_url": "https://www.youpin898.com/market/goods-list?listType=10&templateId=1&gameId=730",
                },
                {
                    "name": "M4A4 | Delist (Factory New)",
                    "cn": "单跳撤单",
                    "cat": "枪械",
                    "grade": "S",
                    "pattern": "阶梯潜伏",
                    "track": "blind",
                    "score": 78.0,
                    "drain_pct": 0.50,
                    "single_drop_share": 0.72,  # 单跳太高应拦截
                    "price_chg": 0.0,
                    "bid_ratio": 0.94,
                    "swept_cents": 2_000_000,
                },
            ],
        }
        with patch("stealth_radar.scan_stealth", return_value=fake_snap):
            sigs = ma.scan_stealth_signals(self.root, 1798200000)
        self.assertEqual([s["sig_key"] for s in sigs], ["stealth_accum:Tec-9 | Snake-9 (Factory New)"])
        self.assertIn("全市场潜伏缩量 (无名小号盲区)", sigs[0]["message"])


if __name__ == "__main__":
    unittest.main()

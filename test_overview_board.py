import tempfile
import unittest
from pathlib import Path

import overview_board as ob
import whale_radar as wr


class OverviewBoardTest(unittest.TestCase):
    def test_aggregates_aum_syndicates_deltas_and_top_opps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = 1798200000
            wdb = wr.connect(root)
            try:
                with wdb:
                    wdb.execute(
                        "INSERT INTO whales(id,label,tier,total_items,total_value,last_ok,pan_tags) VALUES(?,?,?,?,?,?,?)",
                        ("76561198000000001", "大商甲", "S", 120, 120_000_000, now - 600, "千战"),
                    )
                    wdb.execute(
                        "INSERT INTO whales(id,label,tier,total_items,total_value,last_ok,pan_tags) VALUES(?,?,?,?,?,?,?)",
                        ("76561198000000002", "大商乙", "A", 80, 80_000_000, now - 7200, "河南会员"),
                    )
                    wdb.execute(
                        "INSERT INTO whale_events(steam_id,at,name,cn,cat,delta,est_value) VALUES(?,?,?,?,?,?,?)",
                        ("76561198000000001", now - 1200, "AK-47 | Redline (FT)", "AK-47 | 红线", "步枪/狙击", 10, 500_000),
                    )
                    wdb.execute(
                        "INSERT INTO whale_events(steam_id,at,name,cn,cat,delta,est_value) VALUES(?,?,?,?,?,?,?)",
                        ("76561198000000002", now - 1800, "AWP | Asiimov (FT)", "AWP | 二西莫夫", "步枪/狙击", -4, 300_000),
                    )
                    wdb.execute(
                        "INSERT INTO candidates(id,label,source,first_seen,state) VALUES(?,?,?,?,?)",
                        ("76561198000000099", "盲区号", "domestic_graph", now - 900, "new"),
                    )
            finally:
                wdb.close()

            snap = ob.snapshot(
                root,
                now,
                multi={
                    "arbTotal": 500,
                    "strict30Count": 12,
                    "askPassCount": 40,
                    "perf": {"updates_per_min": 3200, "match_us": 450, "total_quotes": 90000},
                    "sources": [{"status": "ok"}, {"status": "ok"}],
                    "arbitrage": [
                        {"id": "a1", "name": "AK", "cn": "AK | 测试", "buy_source": "csfloat", "sell_source": "uu", "net_ask_pct": 0.11, "net_ask_cents": 2500, "skew_sec": 12, "strict30": 1, "dumpRisk": None},
                        {"id": "a2", "name": "Risk", "cn": "高危品", "buy_source": "csfloat", "sell_source": "uu", "net_ask_pct": 0.25, "net_ask_cents": 8000, "skew_sec": 12, "strict30": 1, "dumpRisk": {"level": "high"}},
                    ],
                    "anomalies": [{"id": "an1", "name": "M4", "cn": "M4 | 异动", "source": "csfloat", "pct": -0.15, "curr_cents": 12000, "detected_at": now - 300}],
                },
                whales={
                    "radar": [{"name": "USP", "cn": "USP | 守护者", "follow_grade": "S", "win_prob": 82, "buy_14d": 15, "sell_14d": 1, "buy_days": 3, "pan_buyers_tags": "千战×1", "curr_price": 4700}],
                },
                stealth={
                    "summary": {"totalScanned": 16875, "batches": 72, "blindSpotCount": 42, "resonanceCount": 13, "sCount": 2},
                    "items": [{"name": "Tec9", "cn": "Tec-9 | 蛇-9", "grade": "S", "score": 78, "track": "blind", "track_label": "无名小号盲区", "drain_pct": 0.44, "price_chg": 0.0, "swept_cents": 1300000}],
                },
                tradeup_live={
                    "summary": {"ev110Count": 120, "ev100Count": 200, "bestRoi": 184.0},
                    "furnaces": [{"id": "f1", "title": "解体厂混炉", "blind_count": 0, "roi_pct": 165.0, "ev_profit": 42000, "total_cost": 90000, "win_prob": 0.72, "platforms": ["BUFF"]}],
                },
            )

            self.assertEqual(snap["aum"]["totalValueCents"], 200_000_000)
            self.assertEqual(snap["aum"]["ge5wWhales"], 2)
            self.assertEqual(snap["aum"]["flow24h"]["netCents"], 200_000)
            self.assertEqual(len(snap["aum"]["syndicates"]), 2)
            self.assertEqual(snap["aum"]["syndicates"][0]["name"], "千战")
            self.assertEqual(snap["workDelta"]["whalesSynced1h"], 1)
            self.assertEqual(snap["workDelta"]["whalesSynced24h"], 2)
            self.assertEqual(snap["workDelta"]["candsNew1h"], 1)
            # 高危套利必须被排除出直通车
            self.assertEqual([x["id"] for x in snap["topOpps"]["arb"]], ["a1"])
            self.assertEqual(len(snap["topOpps"]["follow"]), 1)
            self.assertEqual(len(snap["topOpps"]["stealth"]), 1)
            self.assertEqual(len(snap["topOpps"]["tradeup"]), 1)
            self.assertGreaterEqual(len(snap["ticker"]), 4)
            self.assertGreaterEqual(len(snap["liveFeed"]), 3)


if __name__ == "__main__":
    unittest.main()

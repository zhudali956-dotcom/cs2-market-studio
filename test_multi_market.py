import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import monitor
import multi_market as mm
import uu_market
from trial24 import trial


class MultiMarketTest(unittest.TestCase):
    def test_fees_and_net_conservative(self):
        # 买价 100 元（10000 分），卖价 120 元（12000 分）
        # UU: 0% 出售 + 1% 提现 = 120 分；充值 506/50000 => 102 分；净余 = 2000 - 102 - 120 = 1778
        net_uu, dep_uu, sfee_uu = mm.calc_net(10000, 12000, "marketcsgo", "uu")
        self.assertEqual(dep_uu, 102)
        self.assertEqual(sfee_uu, 120)
        self.assertEqual(net_uu, 1778)

        # BUFF: 2.5% 出售 = 300 分，余 11700 分再 1% 提现 = 117 分，总卖方费 417 分
        net_buff, _, sfee_buff = mm.calc_net(10000, 12000, "waxpeer", "buff")
        self.assertEqual(sfee_buff, 417)
        self.assertEqual(net_buff, 12000 - 10000 - 102 - 417)

        # C5: 2% 出售 = 240 分，余 11760 分再 1% 提现 = 118 分，总卖方费 358 分
        net_c5, _, sfee_c5 = mm.calc_net(10000, 12000, "skinport", "c5")
        self.assertEqual(sfee_c5, 358)
        self.assertEqual(net_c5, 12000 - 10000 - 102 - 358)

    def test_parse_buff_orders_filters_conditional_bids(self):
        sell = {
            "code": "OK",
            "data": {
                "total_count": 88,
                "items": [{"price": "162.5"}, {"price": "161.8"}],
            },
        }
        buy = {
            "code": "OK",
            "data": {
                "items": [
                    # 高价但限磨损，必须被剔除
                    {"price": "330", "num": 2, "real_num": 0, "specific": [{"type": "paintwear", "values": ["0.15", "0.16"]}]},
                    # 通用求购 158 元，剩 3 件
                    {"price": "158.0", "num": 5, "real_num": 2, "specific": []},
                    # 通用求购 155 元，剩 4 件（在 95% 区间内）
                    {"price": "155.0", "num": 4, "real_num": 0, "specific": []},
                    # 已满额，不计入
                    {"price": "160.0", "num": 1, "real_num": 1, "specific": []},
                ]
            },
        }
        res = mm.parse_buff_orders(sell, buy, 2000)
        self.assertEqual(res["ask_fen"], 16180)
        self.assertEqual(res["bid_fen"], 15800)
        self.assertEqual(res["bid_qty"], 7)
        self.assertEqual(res["top_cond_bid"], 33000)
        self.assertEqual(res["volume"], 88)

    def test_strict30_arbitrage_and_local_ro_sync(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            name = "AK-47 | Redline (Field-Tested)"
            catalog = {name: ["枪械", "AK-47 | 红线 (久经沙场)"]}
            (root / "品种.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

            # 创建只读基础库 行情.sqlite / 悠悠列表.sqlite / live.sqlite
            main = sqlite3.connect(root / "行情.sqlite")
            monitor.init(main, catalog)
            with main:
                main.execute("INSERT INTO batches VALUES(1, 5000, 1, 7.0)")
                main.execute("INSERT INTO quotes(batch,item,template,stock,cf_count,cf,uu,cf_time,uu_time) VALUES(1,1,1414,200,50,20,160,4980,4980)")
            main.close()

            uu = sqlite3.connect(root / "悠悠列表.sqlite")
            uu_market.init(uu)
            with uu:
                uu.execute("INSERT INTO items VALUES(1, 1414, ?)", (name,))
                # 另一条模板号不一致的同品名应被忽略
                uu.execute("INSERT INTO items VALUES(2, 9999, ?)", (name,))
                uu.execute("INSERT INTO rounds VALUES(1, 5000, 5010, '完成', 0)")
                uu.execute("INSERT INTO quotes VALUES(1, 1, 5010, 16500, 150, '步枪', 1, 5000)")
                uu.execute("INSERT INTO quotes VALUES(2, 1, 5012, 99999, 150, '步枪', 1, 5000)")
            uu.close()

            live = sqlite3.connect(root / "live.sqlite")
            trial.init(live)
            trial.log(live, 1, "focus", "1414", 5005, 100, "ok", {"rows": [["98765", name, 20.0, 0.25, 5000]]})
            live.close()

            db = sqlite3.connect(root / mm.DB_NAME)
            try:
                mm.init_db(db)
                cat_set = mm.load_catalog(root, db)
                self.assertEqual(mm.sync_local_uu(db, root, cat_set, 5020), 1)
                self.assertEqual(mm.sync_local_csfloat(db, root, cat_set, 7.0, 5020), 1)

                # 校验模板号不匹配的 99999 没有混入
                uu_q = db.execute("SELECT ask_cents, direct FROM quotes WHERE name=? AND source='uu'", (name,)).fetchone()
                self.assertEqual(uu_q["ask_cents"], 16500)
                self.assertEqual(uu_q["direct"], 1)

                # 尝试用更旧的 OpenSkin 快照写入，不得覆盖直采价
                mm.upsert_quotes(db, [(name, "uu", "CNY", 15000, 15000, None, None, 100, 4900, 5020, 0, "", None)])
                uu_q2 = db.execute("SELECT ask_cents, direct FROM quotes WHERE name=? AND source='uu'", (name,)).fetchone()
                self.assertEqual(uu_q2["ask_cents"], 16500)
                self.assertEqual(uu_q2["direct"], 1)

                # 再写入一个更便宜的 Market.CSGO 直采价（$19.00 => 13300 分，时差 5 秒）
                mm.upsert_quotes(db, [(name, "marketcsgo", "USD", 13300, 1900, None, None, 25, 5015, 5020, 1, "https://market.csgo.com", None)])
                # 写入一个 BUFF 直采价（170 元，求购 164 元，时差 8 秒）
                mm.upsert_quotes(db, [(name, "buff", "CNY", 17000, 17000, 16400, 16400, 80, 5018, 5020, 1, "https://buff.163.com/goods/33960", None)])

                n = mm.compute_arbitrage(db, 5025)
                self.assertGreaterEqual(n, 3)
                rows = db.execute("SELECT buy_source, sell_source, strict30, skew_sec, net_ask_cents, net_bid_cents FROM arbitrage ORDER BY net_ask_pct DESC").fetchall()
                # 确认 Market.CSGO -> UU 和 Market.CSGO -> BUFF 都是 strict30=1
                by_pair = {(r["buy_source"], r["sell_source"]): r for r in rows}
                self.assertEqual(by_pair[("marketcsgo", "uu")]["strict30"], 1)
                self.assertEqual(by_pair[("marketcsgo", "uu")]["skew_sec"], 5)
                self.assertEqual(by_pair[("marketcsgo", "buff")]["strict30"], 1)
                self.assertGreater(by_pair[("marketcsgo", "buff")]["net_bid_cents"], 2000)
            finally:
                db.close()

    def test_anomaly_detection(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        mm.init_db(db)
        name = "AWP | Asiimov (Field-Tested)"
        db.execute("INSERT INTO item_meta VALUES(?,?,?,?,NULL,NULL)", (name, "AWP | 二西莫夫 (久经沙场)", "枪械", "100"))
        mm.record_history_and_anomalies(db, [(name, "waxpeer", "USD", 70000, 10000, None, None, 20, 1000, 1000, 1, "", None)], 1000)
        # 5 分钟后海外价格骤降 6%
        mm.record_history_and_anomalies(db, [(name, "waxpeer", "USD", 65800, 9400, None, None, 22, 1300, 1300, 1, "", None)], 1300)
        anoms = db.execute("SELECT * FROM anomalies").fetchall()
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["source"], "waxpeer")
        self.assertLess(anoms[0]["pct"], -0.05)

    def test_c5_outlier_filtered_against_fresh_uu_buff(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        mm.init_db(db)
        name = "Sticker | woxic (Gold) | Copenhagen 2024"
        db.execute("INSERT INTO item_meta VALUES(?,?,?,?,NULL,NULL)", (name, "印花 | woxic (金色)", "印花", "100"))
        mm.upsert_quotes(db, [
            (name, "csfloat", "USD", 3546, 529, None, None, 10, 5000, 5000, 1, "", None),
            (name, "uu", "CNY", 2000, 2000, None, None, 40, 5000, 5000, 1, "", None),
            # 离群过时 C5 价 66.09 元（远高于 UU 的 20 元），必须被过滤
            (name, "c5", "USD", 6609, 986, None, None, None, 4000, 5000, 0, "", None),
        ])
        self.assertEqual(mm.compute_arbitrage(db, 5010), 0)

    def test_market_book_incremental_matching_speed_and_accuracy(self):
        book = mm.MarketBook()
        # 构造 1,000 款内存底簿
        for i in range(1000):
            nm = f"AK-47 | Skin {i} (Field-Tested)"
            book.meta[nm] = dict(cn=f"测试步枪 {i}", category="枪械", template=str(1000 + i), buff_id=str(5000 + i))
        init_rows = []
        for i in range(1000):
            nm = f"AK-47 | Skin {i} (Field-Tested)"
            init_rows.append((nm, "marketcsgo", "USD", 10000, 1400, None, None, 20, 5000, 5000, 1, "", None))
            init_rows.append((nm, "uu", "CNY", 10200, 10200, None, None, 100, 5000, 5000, 1, "", None))
        book.ingest_rows(init_rows, 5005)
        # 单品突发降价 -> 增量撮合必须瞬间完成并产出 strict30=1 套利
        target = "AK-47 | Skin 42 (Field-Tested)"
        acc, changed = book.ingest_rows([(target, "lisskins", "USD", 8500, 1190, None, None, 30, 5004, 5005, 1, "", None)], 5005)
        self.assertEqual(acc, 1)
        self.assertEqual(changed, 1)
        self.assertLess(book.last_match_us, 10000)  # < 10ms（实测通常 < 100us）
        top, total = book.top_arbitrage()
        self.assertGreaterEqual(total, 1)
        self.assertEqual(top[0][1], target)
        self.assertEqual(top[0][29], 1)  # strict30=1


if __name__ == "__main__":
    unittest.main()

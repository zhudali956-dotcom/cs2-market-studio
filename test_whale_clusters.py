import unittest

import whale_clusters as wc


class WhaleClustersTest(unittest.TestCase):
    def test_jaccard_clusters_shared_holdings(self):
        whales = {
            "s1": {"id": "s1", "label": "大商A", "tier": "S", "total_value": 50_000_000, "total_items": 100},
            "s2": {"id": "s2", "label": "大商B", "tier": "A", "total_value": 40_000_000, "total_items": 80},
            "s3": {"id": "s3", "label": "路人C", "tier": "B", "total_value": 10_000_000, "total_items": 20},
        }
        holders = {
            "s1": [
                {"name": "ItemA", "cn": "饰品A", "cat": "步枪", "qty": 20, "tradable_qty": 20, "value_cents": 20_000_000},
                {"name": "ItemB", "cn": "饰品B", "cat": "手枪", "qty": 15, "tradable_qty": 15, "value_cents": 15_000_000},
            ],
            "s2": [
                {"name": "ItemA", "cn": "饰品A", "cat": "步枪", "qty": 12, "tradable_qty": 12, "value_cents": 12_000_000},
                {"name": "ItemB", "cn": "饰品B", "cat": "手枪", "qty": 10, "tradable_qty": 10, "value_cents": 10_000_000},
            ],
            "s3": [
                {"name": "ItemZ", "cn": "无关品Z", "cat": "其他", "qty": 10, "tradable_qty": 10, "value_cents": 5_000_000},
            ],
        }
        clusters = wc.compute_clusters(whales, holders, {"ItemA": 0.05, "ItemB": 0.08}, now=10000)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["member_count"], 2)
        self.assertEqual({m["id"] for m in clusters[0]["members"]}, {"s1", "s2"})


if __name__ == "__main__":
    unittest.main()

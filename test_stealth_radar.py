import unittest

import stealth_radar as sr


class StealthRadarTest(unittest.TestCase):
    def test_compute_stealth_signal_detects_stock_drain(self):
        ser = [
            (1000 + i * 3600, 100.0 + i * 0.4, 200 - i * 12, 95.0, 40 - i)
            for i in range(8)
        ]
        sig = sr.compute_stealth_signal("AK-47 | Sample (Field-Tested)", "AK示例", "枪械", 123, ser)
        self.assertIsNotNone(sig)
        self.assertGreater(sig["drain_pct"], 0.35)
        self.assertIn(sig["grade"], ("S", "A"))
        self.assertEqual(sig["track"], "blind")

    def test_whale_dump_caps_grade_to_d(self):
        ser = [(1000 + i * 3600, 100.0, 200 - i * 10, 95.0, 30) for i in range(6)]
        sig = sr.compute_stealth_signal(
            "AK-47 | Sample (Field-Tested)", "AK示例", "枪械", 123, ser,
            whale_info={"holder_count": 5, "buy_14d": 1, "sell_14d": 20},
        )
        self.assertIsNotNone(sig)
        self.assertEqual(sig["grade"], "D")
        self.assertEqual(sig["track"], "whale_dump")


if __name__ == "__main__":
    unittest.main()

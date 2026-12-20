import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import github_runner as runner


class RunnerSafetyTests(unittest.TestCase):
    def test_exponential_429_backoff_scales_and_caps(self):
        b1 = runner.compute_rate_limit_wait(300, 1)
        b2 = runner.compute_rate_limit_wait(300, 2)
        b3 = runner.compute_rate_limit_wait(300, 3)
        b5 = runner.compute_rate_limit_wait(300, 5)
        self.assertTrue(315 <= b1 <= 345)
        self.assertTrue(615 <= b2 <= 645)
        self.assertTrue(1215 <= b3 <= 1245)
        self.assertTrue(1215 <= b5 <= 1245)  # capped at 4x

    def test_window_check_handles_off_and_24h(self):
        self.assertFalse(runner.is_within_window("off"))
        self.assertTrue(runner.is_within_window("0-24"))

    def test_jitter_stays_within_bounds(self):
        for _ in range(20):
            val = runner.compute_jitter_wait(300)
            self.assertTrue(280 <= val <= 310)


if __name__ == "__main__":
    unittest.main()

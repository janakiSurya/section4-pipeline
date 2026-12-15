from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import unittest
from tempfile import TemporaryDirectory

from rollout.controller import evaluate, timestamp

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.manifest = json.loads((EXAMPLES / "submission-manifest.json").read_text())
        self.sample, self.bad, self.worse = json.loads((EXAMPLES / "observations.json").read_text())

    def check(self, sample=None, **changes):
        data = (sample or self.sample) | changes
        return evaluate(self.db, self.manifest, data, timestamp(data["observed_at"]))

    def test_demo(self):
        self.assertEqual(self.check()["target_percent"], 20)
        self.assertEqual(self.check(self.bad)["action"], "watch")
        self.assertEqual(self.check(self.bad)["action"], "ignore")
        self.assertEqual(self.check(self.worse)["action"], "halt")
        self.assertEqual(self.check(self.worse)["action"], "review")

    def test_thresholds(self):
        self.assertEqual(self.check(sessions=1000, crash_free_sessions=99.8,
                                    crash_free_users=99.5)["action"], "promote")

    def test_minimum_sessions(self):
        self.assertEqual(self.check(sessions=999)["action"], "hold")

    def test_minimum_time(self):
        self.assertEqual(self.check(self.bad, sessions=3000, crash_free_sessions=100)["action"], "hold")

    def test_stages(self):
        self.assertEqual(self.check(percent=20, sessions=2000)["target_percent"], 50)
        self.assertEqual(self.check(percent=50, sessions=5000,
                                    stage_started_at="2026-01-02T00:01:00Z",
                                    observed_at="2026-01-03T00:01:00Z")["target_percent"], 100)

    def test_symbols(self):
        self.assertEqual(self.check(symbols_verified=False)["action"], "hold")

    def test_warning(self):
        self.assertEqual(self.check(anr=0.20)["action"], "hold")

    def test_anr(self):
        self.assertEqual(self.check(anr=0.47)["health"], "unhealthy")

    def test_unknown(self):
        self.assertEqual(self.check(crash_free_users=None)["action"], "hold")

    def test_stale(self):
        now = timestamp(self.sample["observed_at"]) + timedelta(hours=1)
        self.assertEqual(evaluate(self.db, self.manifest, self.sample, now)["action"], "hold")

    def test_critical(self):
        self.assertTrue(self.check(critical=True, sessions=0)["create_hotfix"])

    def test_full_release(self):
        self.assertEqual(self.check(percent=100, critical=True)["action"], "incident")

    def test_ios(self):
        self.assertEqual(self.check(platform="ios", hang_regression=20)["action"], "monitor")

    def test_ios_missing(self):
        self.assertEqual(self.check(platform="ios")["action"], "pause")
        self.assertEqual(self.check(platform="ios", hang_regression=0,
                                    observed_at="2026-01-02T00:15:00Z")["action"], "review")

    def test_ios_hangs(self):
        self.assertEqual(self.check(platform="ios", hang_regression=51)["action"], "watch")
        self.assertEqual(self.check(platform="ios", hang_regression=51,
                                    observed_at="2026-01-02T00:15:00Z")["action"], "pause")

    def test_internal(self):
        self.manifest["android"]["track"] = "internal"
        self.assertEqual(self.check()["action"], "skip")

    def test_pending(self):
        self.assertEqual(self.check(platform="ios", active_update=False)["action"], "skip")

    def test_identity(self):
        with self.assertRaises(ValueError):
            self.check(build_number=43)

    def test_restart(self):
        with TemporaryDirectory() as folder:
            for data, expected in [(self.bad, "watch"), (self.worse, "halt")]:
                db = sqlite3.connect(Path(folder) / "state.sqlite")
                try:
                    decision = evaluate(db, self.manifest, data, timestamp(data["observed_at"]))
                    self.assertEqual(decision["action"], expected)
                finally:
                    db.close()

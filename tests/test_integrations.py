from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, Mock
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rollout.approval import sign, consume
from rollout.controller import timestamp
from rollout.services import disable, API
from rollout.stores import State, store_state
from rollout.worker import tick, setup, deliver
from rollout.telemetry import firebase, table

ROOT = Path(__file__).resolve().parents[1]
ENV = {
    "JIRA_BASE_URL": "https://example.atlassian.net",
    "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/example",
}


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.track = {
            "track": "production",
            "releases": [
                {
                    "versionCodes": ["42"],
                    "status": "inProgress",
                    "userFraction": 0.05,
                    "name": "keep",
                }
            ],
        }
        self.phase = "ACTIVE"
        self.day = 2
        self.metrics = dict(
            sessions=1200, crash_free_sessions=99.9, crash_free_users=99.9, unmatched=0
        )
        self.fail = ""
        self.existing = []
        self.rate = "0.001"
        self.apple_build = "42"

    def request(self, method, url, body=None, **options):
        self.calls.append((method, url, deepcopy(body), options))
        if self.fail and url.endswith(self.fail):
            raise RuntimeError("injected error")
        if url.endswith("/edits"):
            return {"id": "edit"}
        if url.endswith("/production"):
            if method == "PUT":
                self.draft = body
            return deepcopy(self.track)
        if url.endswith(":commit"):
            self.track = self.draft
            return {}
        if method == "DELETE":
            return {}
        if url.endswith("/apps"):
            return {
                "data": [{"id": "a", "attributes": {"bundleId": "org.example.demo"}}]
            }
        if url.endswith("/appStoreVersions"):
            return {
                "data": [
                    {
                        "id": "v",
                        "attributes": {
                            "versionString": "1.2.0",
                            "appVersionState": "READY_FOR_DISTRIBUTION",
                            "platform": "IOS",
                        },
                    }
                ]
            }
        if url.endswith("/build"):
            return {"data": {"attributes": {"version": self.apple_build}}}
        if url.endswith("/appStoreVersionPhasedRelease"):
            return {
                "data": {
                    "id": "phase",
                    "attributes": {
                        "phasedReleaseState": self.phase,
                        "currentDayNumber": self.day,
                    },
                }
            }
        if method == "PATCH" and url.endswith("/appStoreVersionPhasedReleases/phase"):
            self.phase = body["data"]["attributes"]["phasedReleaseState"]
            return {}
        if url.endswith("/queries"):
            return {
                "jobComplete": True,
                "rows": [{"f": [{"v": json.dumps(self.metrics)}]}],
            }
        if url.endswith(":query"):
            return {
                "rows": [
                    {
                        "dimensions": [
                            {"dimension": "versionCode", "int64Value": "42"}
                        ],
                        "metrics": [
                            {"metric": "anrRate", "decimalValue": {"value": self.rate}}
                        ],
                    }
                ]
            }
        if url.endswith("remoteConfig"):
            return {
                "_etag": "version",
                "parameters": {
                    "sale": {
                        "valueType": "BOOLEAN",
                        "conditionalValues": {"VIP": {"value": "true"}},
                    },
                    "other": {},
                },
            }
        if url.endswith("/search/jql"):
            return {"issues": self.existing}
        if url.endswith("/issue"):
            return {"key": "DEMO-1"}
        if options.get("provider") == "slack":
            return {}
        raise AssertionError((method, url))


@patch.dict("os.environ", ENV)
class Integrations(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        setup(self.db)
        self.addCleanup(self.db.close)
        self.api = FakeAPI()
        self.now = timestamp("2026-02-04T12:15:00Z")
        self.api.metrics["observed_at"] = self.now.isoformat()
        self.m = json.loads((ROOT / "examples/submission-manifest.json").read_text())
        self.m["git"] = {"commit_sha": "abc"}
        self.m["android"]["mapping_txt_sha256"] = "a" * 64
        self.m["ios"]["dsyms_sha256"] = "a" * 64
        self.cfg = dict(
            project="demo",
            location="US",
            sessions_table="demo.sessions.app",
            crashes_table="demo.crash.app",
            max_bytes=12345,
            app_id="demo",
            update=True,
            package_name="org.example.demo",
            bundle_id="org.example.demo",
            anr_unit="fraction",
            live_since="2026-02-01T00:00:00Z",
            stable_hang_rate=10,
            jira_project="DEMO",
            allowed_flags=["sale"],
        )
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def check(
        self, p="android", critical=False, approval=None, verified=True, healthy=True
    ):
        sig = self.folder / "signal"
        rec = self.folder / "receipt"
        signal = dict(
            app_id="demo",
            platform=p,
            build_number=42,
            critical=critical,
            export_healthy=healthy,
            hang_rate=11,
            observed_at=self.now.isoformat(),
        )
        sig.write_text(json.dumps(signal))
        rec.write_text(
            json.dumps(
                dict(
                    uploaded=verified,
                    app_id="demo",
                    version=self.m["version"],
                    identifier="org.example.demo",
                    sha256="a" * 64,
                    commit_sha="abc",
                    platform=p,
                )
            )
        )
        return tick(
            self.db, self.api, self.cfg, self.m, p, self.now, sig, rec, approval
        )

    def advance(self, minutes=15):
        self.now += timedelta(minutes=minutes)
        self.api.metrics["observed_at"] = self.now.isoformat()

    def test_stage_to_promotion(self):
        self.assertEqual(self.check()["action"], "hold")
        self.advance(1440)
        self.assertEqual(self.check()["execution"], "accepted")
        self.assertEqual(self.api.track["releases"][0]["userFraction"], 0.2)
        self.assertEqual(self.api.track["releases"][0]["name"], "keep")
        self.advance()
        self.assertEqual(self.check()["action"], "hold")

    def test_missing_receipt(self):
        self.check()
        self.advance(1440)
        self.assertEqual(self.check(verified=False)["action"], "hold")

    def test_critical_halt_and_delivery(self):
        self.assertEqual(self.check(critical=True)["action"], "halt")
        self.assertEqual(self.api.track["releases"][0]["status"], "halted")
        self.api.fail = "/issue"
        deliver(self.db, self.api, self.cfg)
        self.api.fail = ""
        deliver(self.db, self.api, self.cfg)
        deliver(self.db, self.api, self.cfg)
        self.assertEqual(
            self.db.execute("SELECT ticket,alert,jira FROM reports").fetchone(),
            ("DEMO-1", 0, 0),
        )
        self.assertEqual(sum("hooks.slack" in c[1] for c in self.api.calls), 1)

    def test_retry_halt(self):
        self.api.fail = ":commit"
        with self.assertRaises(RuntimeError):
            self.check(critical=True)
        self.api.fail = ""
        self.advance()
        self.assertEqual(self.check()["execution"], "accepted")
        self.assertEqual(self.check()["action"], "review")

    def test_failed_promotion_is_rechecked(self):
        self.check()
        self.advance(1440)
        self.api.fail = ":commit"
        with self.assertRaises(RuntimeError):
            self.check()
        self.api.fail = ""
        self.advance()
        self.assertEqual(self.check(critical=True)["action"], "halt")

    def test_duplicate_jira(self):
        self.api.existing = [{"key": "DEMO-2"}]
        self.check(critical=True)
        deliver(self.db, self.api, self.cfg)
        self.assertFalse(any(url.endswith("/issue") for _, url, *_ in self.api.calls))

    def test_anr(self):
        self.check()
        self.advance(180)
        self.api.rate = "0.005"
        self.assertEqual(self.check()["action"], "watch")
        self.advance()
        self.assertEqual(self.check()["action"], "halt")

    def test_ios_pause_resume(self):
        self.assertEqual(self.check("ios", healthy=False)["action"], "pause")
        self.assertEqual(self.api.phase, "PAUSED")
        self.assertEqual(self.check("ios")["action"], "review")
        self.advance()
        with self.assertRaises(ValueError):
            self.check("ios", approval="approved", verified=False)
        self.assertEqual(self.check("ios", approval="approved")["action"], "resume")
        self.assertEqual(self.api.phase, "ACTIVE")

    def test_ios_progression(self):
        self.assertEqual(self.check("ios")["action"], "monitor")
        self.api.day = 3
        self.advance()
        self.assertEqual(self.check("ios")["action"], "monitor")

    def test_ios_stale(self):
        self.api.metrics["observed_at"] = "2026-02-01T01:00:00Z"
        self.assertEqual(self.check("ios")["action"], "pause")

    def test_ios_wrong_build(self):
        self.api.apple_build = "41"
        with self.assertRaises(ValueError):
            self.check("ios")

    def test_queries(self):
        self.check("ios")
        query = next(c[2] for c in self.api.calls if c[1].endswith("/queries"))
        self.assertEqual(query["maximumBytesBilled"], "12345")
        self.assertEqual(query["queryParameters"][0]["parameterValue"]["value"], "42")
        with self.assertRaises(ValueError):
            table("broken` WHERE 1=1")

    def test_unmatched(self):
        self.api.metrics["unmatched"] = 1
        with self.assertRaises(ValueError):
            firebase(self.api, self.cfg, 42, self.now, self.now)

    def test_wrong_app(self):
        self.cfg["app_id"] = "other"
        with self.assertRaises(ValueError):
            self.check()
        self.assertFalse(self.api.calls)

    def test_play_race(self):
        with self.assertRaises(ValueError):
            store_state(self.api, self.m, "android", (State(20), "promote", 50))
        self.assertEqual(self.api.calls[-1][0], "DELETE")
        self.assertFalse(any(c[0] == "PUT" for c in self.api.calls))

    def test_play_complete(self):
        self.api.track["releases"][0]["userFraction"] = 0.5
        store_state(self.api, self.m, "android", (State(50), "promote", 100))
        self.assertNotIn("userFraction", self.api.track["releases"][0])
        self.assertEqual(store_state(self.api, self.m, "android"), State(100))

    def test_flag(self):
        with self.assertRaises(ValueError):
            disable(self.api, self.cfg, "other")
        disable(self.api, self.cfg, "sale")
        _, _, body, opts = self.api.calls[-1]
        self.assertEqual(opts["headers"]["If-Match"], "version")
        self.assertIn("other", body["parameters"])
        self.assertEqual(
            body["parameters"]["sale"],
            {"defaultValue": {"value": "false"}, "valueType": "BOOLEAN"},
        )

    def test_approval(self):
        key = Ed25519PrivateKey.generate()
        args = ("demo", "ios", 42, "resume", None)
        token = sign(key, *args, "review-1")
        with self.assertRaises(ValueError):
            consume(self.db, key.public_key(), token, "demo", "ios", 43, "resume", None)
        self.assertEqual(consume(self.db, key.public_key(), token, *args), "review-1")
        with self.assertRaises(sqlite3.IntegrityError):
            consume(self.db, key.public_key(), token, *args)

    @patch("requests.request")
    def test_http_failure(self, request):
        request.return_value = Mock(status_code=302)
        with self.assertRaises(RuntimeError):
            API().request(
                "POST", "https://hooks.slack.com/services/example", provider="slack"
            )
        self.assertFalse(request.call_args.kwargs["allow_redirects"])

    def test_early_crashes_without_vitals(self):
        self.check()
        self.advance()
        self.api.metrics["crash_free_sessions"] = 98
        self.assertEqual(self.check()["action"], "watch")
        self.advance()
        self.assertEqual(self.check()["action"], "halt")

    def test_reporting_outage_blocks_promotion(self):
        self.check()
        self.advance(1440)
        self.api.fail = ":query"
        self.assertEqual(self.check()["action"], "hold")

    def test_critical_supersedes_missing_data(self):
        self.check(healthy=False)
        self.assertEqual(self.check(critical=True)["action"], "halt")

    def test_ios_full_release_window(self):
        self.api.phase = "COMPLETE"
        self.assertFalse(self.check("ios")["minimum_window_complete"])
        self.advance(48 * 60)
        self.assertTrue(self.check("ios")["minimum_window_complete"])

    def test_android_resume(self):
        self.check(critical=True)
        self.advance(180)
        self.assertEqual(self.check(approval="approved")["action"], "resume")
        self.assertEqual(store_state(self.api, self.m, "android"), State(5))


class WorkerCLI(unittest.TestCase):
    def test_opt_in(self):
        from rollout.worker import main

        with (
            patch("sys.argv", ["worker", "once", "android", "--dir", "/missing"]),
            patch("sys.stderr"),
        ):
            with self.assertRaises(SystemExit) as err:
                main()
            self.assertEqual(err.exception.code, 2)

    def test_scheduler(self):
        from rollout.worker import main

        with tempfile.TemporaryDirectory() as d:
            for name in ("app-release.yaml", "submission-manifest.json"):
                (Path(d) / name).write_bytes((ROOT / "examples" / name).read_bytes())
            with (
                patch(
                    "sys.argv", ["worker", "watch", "android", "--dir", d, "--apply"]
                ),
                patch("rollout.worker.tick", return_value={"action": "hold"}) as check,
                patch("rollout.worker.time.monotonic", side_effect=[0, 4]),
                patch(
                    "rollout.worker.time.sleep", side_effect=KeyboardInterrupt
                ) as sleep,
            ):
                with self.assertRaises(KeyboardInterrupt):
                    main()
                sleep.assert_called_once_with(896)
                check.assert_called_once()

    def test_scorecard(self):
        from rollout.worker import main

        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(Path(d) / "android.sqlite")
            setup(db)
            db.execute(
                "INSERT INTO reports(body,ticket,alert,jira) VALUES(?,?,?,?)",
                ('{"action":"halt"}', "DEMO-123", 0, 0),
            )
            db.commit()
            db.close()
            with (
                patch("sys.argv", ["worker", "scorecard", "android", "--dir", d]),
                patch("builtins.print") as output,
            ):
                main()
                self.assertEqual(
                    json.loads(output.call_args.args[0])["ticket"], "DEMO-123"
                )

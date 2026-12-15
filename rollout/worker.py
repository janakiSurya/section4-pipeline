"""One process per app/platform. Durable decisions and retryable delivery."""

import argparse
from contextlib import closing
from datetime import datetime, timezone, timedelta
import fcntl
import json
from pathlib import Path
import sqlite3
import time

import yaml

from .approval import consume
from .controller import evaluate, health, DEFAULTS, timestamp
from .services import API, disable, slack, ticket
from .stores import State, store_state
from .symbols import matches
from .telemetry import collect


def read(path):
    return json.loads(Path(path).read_text())


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS stages (id TEXT PRIMARY KEY, percent INTEGER, started TEXT);
        CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, release TEXT, body TEXT,
          pending INTEGER, alert INTEGER, jira INTEGER, ticket TEXT);
    """)


def deliver(db, api, cfg):
    rows = db.execute(
        "SELECT id,release,body,alert,jira FROM reports WHERE alert OR jira"
    ).fetchall()
    for event, key, body, alert, jira in rows:
        report = json.loads(body)
        message = (
            f"{report['app_id']} {report['platform']} v{report['version']['name']} "
            f"build {report['version']['build_number']} at {report['percent']}% "
            f"{report['action']} ({report['reason']}) "
            f"store={report['execution']} metrics={json.dumps(report['metrics'])}"
        )
        if alert:
            try:
                slack(api, message)
                with db:
                    db.execute("UPDATE reports SET alert=0 WHERE id=?", (event,))
            except Exception as err:
                print("Slack delivery deferred", type(err).__name__, flush=True)
        if jira:
            try:
                issue = ticket(api, cfg, key + report["observed_at"], message)
                with db:
                    db.execute(
                        "UPDATE reports SET jira=0,ticket=? WHERE id=?", (issue, event)
                    )
            except Exception as err:
                print("Jira delivery deferred", type(err).__name__, flush=True)


def execute(db, api, m, p, event, report, state, now):
    action = report["action"]
    expected = State(report["percent"], action == "resume")
    target = report.get("target_percent")
    if (
        state == State(target)
        or (action in ("pause", "halt") and state.paused)
        or (action == "resume" and state == State(expected.percent))
    ):
        outcome = "reconciled"
    elif action == "promote" and (
        state != expected or now - report_time(report) > timedelta(minutes=30)
    ):
        outcome = "cancelled"
    else:
        if action in ("halt", "pause") and state.percent < 100:
            expected = state
        if state != expected or state.percent == 100:
            outcome = "manual review"
        else:
            store_state(api, m, p, (expected, action, target))
            outcome = "accepted"
    report["execution"] = outcome
    with db:
        db.execute(
            "UPDATE reports SET pending=0,body=?,alert=1 WHERE id=?",
            (json.dumps(report), event),
        )
        if action == "resume" and outcome in ("accepted", "reconciled"):
            key = json.dumps((m["app_id"], p, m["version"]["build_number"]))
            db.execute("DELETE FROM checks WHERE release=?", (key,))
    return report


def report_time(report):
    return timestamp(report["observed_at"])


def tick(db, api, cfg, m, p, now, signal_path, receipt_path, approval=None):
    store = m[p]
    build = m["version"]["build_number"]
    android = p == "android"
    name = "package_name" if android else "bundle_id"
    if (
        cfg["app_id"] != m["app_id"]
        or cfg[name] != store[name]
        or cfg["update"] is not True
        or m["schema_version"] != 1
        or type(build) is not int
        or build <= 0
        or store["version_code" if android else "build_number"] != build
        or store["track"] != ("production" if android else "appstore")
        or (not android and store["phased_release"] is not True)
    ):
        raise ValueError("not an eligible production update")
    key = json.dumps((m["app_id"], p, build))
    state = store_state(api, m, p)
    pending = db.execute(
        "SELECT id,body FROM reports WHERE release=? AND pending", (key,)
    ).fetchone()
    if pending:
        event, body = pending
        prior = json.loads(body)
        needs_recheck = (prior["action"] == "resume" and state.paused) or (
            prior["action"] == "promote" and state == State(prior["percent"])
        )
        if not needs_recheck:
            return execute(db, api, m, p, event, prior, state, now)
        # A failed promotion must pass a fresh evaluation, never retry blindly.
        prior["execution"] = "cancelled"
        with db:
            db.execute(
                "UPDATE reports SET pending=0,body=? WHERE id=?",
                (json.dumps(prior), event),
            )
    if state.paused and not approval:
        return {"action": "review", "reason": "paused in store"}
    if approval and not state.paused:
        raise ValueError("cannot resume active release")
    row = db.execute("SELECT percent,started FROM stages WHERE id=?", (key,)).fetchone()
    if not row or row[0] != state.percent:
        start = now
        with db:
            db.execute(
                "INSERT OR REPLACE INTO stages VALUES (?,?,?)",
                (key, state.percent, start.isoformat()),
            )
    else:
        start = timestamp(row[1])
    # Apple controls stage changes. Use release-wide signals, without beta data.
    query_start = start if android else timestamp(cfg["live_since"])
    try:
        verified = matches(read(receipt_path), m, p)
    except (KeyError, TypeError, ValueError, OSError):
        verified = False
    try:
        metrics = collect(api, cfg, m, p, query_start, now, read(signal_path))
        when = timestamp(metrics["observed_at"])
        if not query_start <= when <= now or now - when > timedelta(minutes=30):
            raise ValueError("stale metrics")
    except Exception as err:
        print("Telemetry unavailable", type(err).__name__, flush=True)
        metrics = {"observed_at": now.isoformat()}
    sample = dict(
        metrics,
        app_id=m["app_id"],
        platform=p,
        build_number=build,
        active_update=True,
        percent=state.percent,
        stage_started_at=start.isoformat() if android else query_start.isoformat(),
        symbols_verified=verified,
    )
    if (
        not verified
        and not android
        and health(sample, p, DEFAULTS | cfg.get("thresholds", {})) == "healthy"
    ):
        sample.pop("crash_free_sessions", None)
    with db:
        db.execute("BEGIN IMMEDIATE")
        report = evaluate(db, m, sample, now, cfg.get("thresholds"), transaction=True)
        if state.percent == 100 and "minimum_window_complete" in report:
            report["minimum_window_complete"] = now - start >= timedelta(hours=48)
        if approval:
            if (
                not verified
                or health(sample, p, DEFAULTS | cfg.get("thresholds", {})) != "healthy"
            ):
                raise ValueError("resume requires healthy telemetry and symbols")
            report.update(action="resume", reason="approved", approval=approval)
        if report["action"] == "review" and state.percent < 100:
            report["action"] = "halt" if android else "pause"
        change = report["action"] in ("promote", "halt", "pause", "resume")
        report.update(
            metrics=metrics,
            symbols_verified=verified,
            dry_run=False,
            execution="pending" if change else "none",
        )
        event = db.execute(
            "INSERT INTO reports(release,body,pending,alert,jira) VALUES(?,?,?,?,?)",
            (
                key,
                json.dumps(report),
                change,
                report.get("notify", False),
                report.get("create_hotfix", False),
            ),
        ).lastrowid
    if change:
        return execute(db, api, m, p, event, report, state, now)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", choices=["once", "watch", "resume", "disable", "scorecard"]
    )
    parser.add_argument("platform", choices=["android", "ios"])
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--flag")
    parser.add_argument("--approval")
    args = parser.parse_args()
    folder = args.dir.resolve()
    p = args.platform
    if args.command != "scorecard" and not args.apply:
        parser.error("live operations require --apply")
    if args.command in ("resume", "disable") and not args.approval:
        parser.error("supply a protected approval reference")
    if args.command == "disable" and not args.flag:
        parser.error("supply --flag")
    path = folder / (p + ".sqlite")
    if args.command == "scorecard":
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for body, issue, alert, jira in db.execute(
                "SELECT body,ticket,alert,jira FROM reports ORDER BY id"
            ):
                print(
                    json.dumps(
                        dict(
                            json.loads(body),
                            ticket=issue,
                            slack_pending=bool(alert),
                            jira_pending=bool(jira),
                        )
                    )
                )
        return
    with (
        (folder / (p + ".lock")).open("a") as lock,
        closing(sqlite3.connect(path)) as db,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        setup(db)
        api = API()
        config = yaml.safe_load((folder / "app-release.yaml").read_text())
        cfg = dict(config["rollout"][p], app_id=config["app_id"], **config[p])
        approval = None
        manifest_path = folder / "submission-manifest.json"
        if args.command in ("disable", "resume"):
            manifest = read(manifest_path)
            if manifest["app_id"] != cfg["app_id"]:
                raise ValueError("wrong app")
            approval = consume(
                db,
                (folder / "approver.pub").read_bytes(),
                Path(args.approval).read_text().strip(),
                cfg["app_id"],
                p,
                manifest["version"]["build_number"],
                args.command,
                args.flag,
            )
        if args.command == "disable":
            disable(api, cfg, args.flag)
            print("Disabled", args.flag, "approval", approval)
            return
        while True:
            start = time.monotonic()
            try:
                report = tick(
                    db,
                    api,
                    cfg,
                    manifest if approval else read(manifest_path),
                    p,
                    datetime.now(timezone.utc),
                    folder / (p + "-signal.json"),
                    folder / (p + "-receipt.json"),
                    approval,
                )
                print(json.dumps(report), flush=True)
            except Exception as err:
                print("Check failed", type(err).__name__, flush=True)
                if args.command != "watch":
                    raise SystemExit(1) from None
            finally:
                deliver(db, api, cfg)
            if args.command != "watch":
                break
            fcntl.flock(lock, fcntl.LOCK_UN)
            time.sleep(max(0, 900 - (time.monotonic() - start)))
            fcntl.flock(lock, fcntl.LOCK_EX)


if __name__ == "__main__":
    main()

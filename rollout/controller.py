"""Offline release decisions. Only the caller can execute a recommendation."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from math import isfinite
import json

# Current percentage: minimum hours, minimum stage sessions, next percentage
STAGES = {5: (24, 1000, 20), 20: (12, 2000, 50), 50: (24, 5000, 100)}
DEFAULTS = {
    "sessions": (99.8, 99.5),
    "users": (99.5, 99.0),
    "anr": (0.20, 0.47),
    "hang_regression": (20, 50),
}


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return result.astimezone(timezone.utc)


def number(value, low=0, high=100):
    return type(value) in (float, int) and isfinite(value) and low <= value <= high


def health(data, platform, limits):
    if data.get("critical") is True:
        return "critical"
    if (
        data.get("critical") is not False
        or type(data.get("sessions")) is not int
        or data["sessions"] < 1
    ):
        return "unknown"
    sessions = data.get("crash_free_sessions")
    users = data.get("crash_free_users")
    android = platform == "android"
    rate = data.get("anr" if android else "hang_regression")
    if not number(sessions) or not number(users):
        return "unknown"
    sg, sb = limits["sessions"]
    ug, ub = limits["users"]
    rg, rb = limits["anr" if android else "hang_regression"]
    if sessions < sb or users < ub:
        return "unhealthy"
    if not (number(rate) if android else number(rate, -100, float("inf"))):
        return "unknown"
    if rate >= rb if android else rate > rb:
        return "unhealthy"
    if sessions >= sg and users >= ug and (rate < rg if android else rate <= rg):
        return "healthy"
    return "warning"


def evaluate(db, manifest, sample, now, overrides=None, *, transaction=False):
    platform = sample["platform"]
    if platform not in ("android", "ios") or manifest["schema_version"] != 1:
        raise ValueError("unsupported platform or schema")
    store = manifest[platform]
    android = platform == "android"
    build = manifest["version"]["build_number"]
    identity = (manifest["app_id"], platform, build)
    if (
        identity != (sample["app_id"], platform, sample["build_number"])
        or type(build) is not int
        or build <= 0
        or store["version_code" if android else "build_number"] != build
        or not manifest["app_id"]
    ):
        raise ValueError("release identity mismatch")
    limits = DEFAULTS | (overrides or {})
    if limits.keys() != DEFAULTS.keys():
        raise ValueError("unknown threshold")
    for name, (good, bad) in limits.items():
        if not (
            number(good)
            and number(bad)
            and (good > bad if name in ("sessions", "users") else good < bad)
        ):
            raise ValueError("invalid thresholds")
    percent = sample["percent"]
    if type(percent) is not int or percent not in (
        (5, 20, 50, 100) if android else (1, 2, 5, 10, 20, 50, 100)
    ):
        raise ValueError("invalid rollout percentage")
    observed = timestamp(sample["observed_at"])
    start = timestamp(sample["stage_started_at"])
    report = dict(
        schema_version=1,
        app_id=identity[0],
        platform=platform,
        version=manifest["version"],
        percent=percent,
        observed_at=observed.isoformat(),
        dry_run=True,
    )

    def result(action, reason, **fields):
        return dict(report, action=action, reason=reason, **fields)

    if (
        store["track"] != ("production" if android else "appstore")
        or sample.get("active_update") is not True
        or (not android and store.get("phased_release") is not True)
    ):
        return result("skip", "requires a confirmed active production update")
    hold = "hold" if android or percent == 100 else "pause"
    if not start <= observed <= now or now - observed > timedelta(minutes=30):
        return result(hold, "invalid or stale telemetry")
    key = json.dumps(identity)
    with nullcontext() if transaction else db:
        if not transaction:
            db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS checks (
            release TEXT PRIMARY KEY, observed TEXT, started TEXT,
            percent INTEGER, strikes INTEGER, stopped INTEGER)""")
        previous = db.execute(
            "SELECT observed, started, percent, strikes, stopped "
            "FROM checks WHERE release=?",
            (key,),
        ).fetchone()
        strikes = 0
        if previous:
            last, since, stage, strikes, stopped = previous
            if stopped:
                return result("review", "pause or incident requires team approval")
            if observed <= timestamp(last) and sample.get("critical") is not True:
                return result("ignore", "duplicate or older observation")
            if (
                percent < stage
                or (percent == stage and start != timestamp(since))
                or (android and percent > stage and start < timestamp(last))
            ):
                return result(hold, "inconsistent stage history")
            if stage != percent or observed - timestamp(last) > timedelta(minutes=30):
                strikes = 0
        status = health(sample, platform, limits)
        strikes = strikes + 1 if status == "unhealthy" else 0
        stopped = status == "critical" or strikes >= 2
        db.execute(
            "INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?,?)",
            (
                key,
                observed.isoformat(),
                start.isoformat(),
                percent,
                strikes,
                stopped or (hold == "pause" and status in ("unknown", "warning")),
            ),
        )
        report.update(health=status, consecutive_unhealthy=strikes)
        if stopped:
            action = "halt" if android else "pause"
            return result(
                "incident" if percent == 100 else action,
                status,
                create_hotfix=True,
                notify=True,
            )
        if status != "healthy":
            return result(hold if status != "unhealthy" else "watch", status)
        hours = (observed - start).total_seconds() / 3600
        if percent == 100:
            return result(
                "monitor", "post-release", minimum_window_complete=hours >= 48
            )
        if not android:
            return result("monitor", "Apple manages progression")
        minimum, sessions, target = STAGES[percent]
        if hours < minimum or sample["sessions"] < sessions:
            return result("hold", "stage minimums not reached")
        if sample.get("symbols_verified") is not True:
            return result("hold", "symbol verification missing")
        return result("promote", "healthy and eligible", target_percent=target)

"""Stage-scoped Firebase sessions, Crashlytics and platform stability signals."""

from datetime import timedelta
import json
import re

from .controller import timestamp, number
from .services import identifier


def table(name):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+\.[\w]+\.[\w]+", name):
        raise ValueError("expected fully qualified BigQuery table")
    return "`" + name + "`"


def firebase(api, cfg, build, start, end):
    sql = f"""
    WITH sessions AS (
      SELECT DISTINCT session_id, instance_id, event_timestamp
      FROM {table(cfg["sessions_table"])}
      WHERE application.build_version=@build AND event_type='SESSION_START'
        AND event_timestamp BETWEEN @start AND @end
    ), fatal AS (
      SELECT DISTINCT firebase_session_id AS session_id
      FROM {table(cfg["crashes_table"])}
      WHERE application.build_version=@build AND error_type='FATAL'
        AND event_timestamp BETWEEN @start AND @end
    )
    SELECT TO_JSON_STRING(STRUCT(
      COUNT(DISTINCT s.session_id) AS sessions,
      100*(1-SAFE_DIVIDE(COUNT(DISTINCT f.session_id), COUNT(DISTINCT s.session_id))) AS crash_free_sessions,
      100*(1-SAFE_DIVIDE(COUNT(DISTINCT IF(f.session_id IS NULL,NULL,s.instance_id)),
                         COUNT(DISTINCT s.instance_id))) AS crash_free_users,
      MAX(s.event_timestamp) AS observed_at,
      COUNTIF(s.session_id IS NULL OR s.instance_id IS NULL) AS unmatched
    )) FROM sessions s FULL JOIN fatal f ON s.session_id=f.session_id
    """
    params = [
        dict(name=k, parameterType={"type": t}, parameterValue={"value": v})
        for k, t, v in [
            ("build", "STRING", str(build)),
            ("start", "TIMESTAMP", start.isoformat()),
            ("end", "TIMESTAMP", end.isoformat()),
        ]
    ]
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{identifier(cfg['project'])}/queries"
    data = api.request(
        "POST",
        url,
        dict(
            query=sql,
            useLegacySql=False,
            parameterMode="NAMED",
            queryParameters=params,
            location=cfg["location"],
            maximumBytesBilled=str(cfg["max_bytes"]),
            timeoutMs=25000,
        ),
    )
    if data.get("jobComplete") is not True or data.get("errors"):
        raise ValueError("incomplete query")
    metrics = json.loads(data["rows"][0]["f"][0]["v"])
    if metrics.pop("unmatched") or not metrics["sessions"]:
        raise ValueError("incomplete crash coverage")
    return metrics


def vitals(api, package, build, start, now, scale):
    # Only use the last complete UTC hour, fully inside this rollout stage.
    end = now.replace(minute=0, second=0, microsecond=0)
    begin = end - timedelta(hours=1)
    if begin < start or scale not in ("fraction", "percent"):
        raise ValueError("missing complete hour or unit")

    def dt(t):
        return dict(
            year=t.year, month=t.month, day=t.day, hours=t.hour, timeZone={"id": "UTC"}
        )

    url = f"https://playdeveloperreporting.googleapis.com/v1beta1/apps/{identifier(package)}/anrRateMetricSet:query"
    data = api.request(
        "POST",
        url,
        dict(
            timelineSpec=dict(
                aggregationPeriod="HOURLY", startTime=dt(begin), endTime=dt(end)
            ),
            dimensions=["versionCode"],
            filter=f"versionCode = {build}",
            metrics=["anrRate"],
        ),
    )
    (row,) = data["rows"]
    (dim,) = row["dimensions"]
    (metric,) = row["metrics"]
    if (
        data.get("nextPageToken")
        or dim["dimension"] != "versionCode"
        or int(dim["int64Value"]) != build
        or metric["metric"] != "anrRate"
    ):
        raise ValueError("wrong Play sample")
    raw = metric["decimalValue"]
    return float(raw["value"] if isinstance(raw, dict) else raw) * (
        100 if scale == "fraction" else 1
    )


def collect(api, cfg, manifest, platform, start, now, signal):
    build = manifest["version"]["build_number"]
    if (
        signal["app_id"] != manifest["app_id"]
        or signal["platform"] != platform
        or signal["build_number"] != build
        or type(signal["critical"]) is not bool
    ):
        raise ValueError("wrong health signal")
    end = timestamp(signal["observed_at"])
    if end > now or now - end > timedelta(minutes=30):
        raise ValueError("stale health signal")
    if signal["critical"]:
        return dict(
            critical=True,
            observed_at=max(start, end).isoformat(),
            confirmed_at=end.isoformat(),
        )
    if start > end or signal["export_healthy"] is not True:
        raise ValueError("export unavailable")
    metrics = firebase(api, cfg, build, start, end)
    metrics["critical"] = False
    if platform == "android":
        try:
            metrics["anr"] = vitals(
                api,
                manifest["android"]["package_name"],
                build,
                start,
                end,
                cfg["anr_unit"],
            )
        except Exception as err:
            # A reporting outage cannot invalidate verified crash counts.
            metrics["vitals_error"] = type(err).__name__
    else:
        rate, base = signal.get("hang_rate"), cfg.get("stable_hang_rate")
        if (
            not number(rate, 0, float("inf"))
            or not number(base, 0, float("inf"))
            or base == 0
        ):
            return metrics
        metrics["hang_regression"] = 100 * (rate - base) / base
    return metrics

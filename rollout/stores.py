from contextlib import contextmanager
from dataclasses import dataclass

from .services import identifier


@dataclass(frozen=True)
class State:
    percent: int
    paused: bool = False


@contextmanager
def play(api, store, build, change=None):
    """Keep the read and any mutation in one Play edit. Discard read-only edits."""
    package = identifier(store["package_name"])
    base = f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{package}/edits"
    edit = base + "/" + identifier(api.request("POST", base, {})["id"])
    committed = False
    try:
        url = edit + "/tracks/production"
        track = api.request("GET", url)
        releases = track["releases"]
        candidates = [r for r in releases if str(build) in r.get("versionCodes", [])]
        if (
            len(candidates) != 1
            or candidates[0]["versionCodes"] != [str(build)]
            or any(int(v) > build for r in releases for v in r.get("versionCodes", []))
        ):
            raise ValueError("missing, ambiguous or superseded Play release")
        r = candidates[0]
        if r["status"] == "completed":
            state = State(100)
        elif r["status"] in ("halted", "inProgress") and r.get("userFraction") in (
            0.05,
            0.2,
            0.5,
        ):
            state = State(round(r["userFraction"] * 100), r["status"] == "halted")
        else:
            raise ValueError("unsupported Play release")
        yield state
        if change:
            expected, action, target = change
            if state != expected or state.percent == 100:
                raise ValueError("Play release changed")
            if (
                action == "promote"
                and not state.paused
                and target == {5: 20, 20: 50, 50: 100}[state.percent]
            ):
                if target == 100:
                    r.pop("userFraction")
                    r["status"] = "completed"
                else:
                    r["userFraction"] = target / 100
            elif action == "halt" and not state.paused:
                r["status"] = "halted"
            elif action == "resume" and state.paused:
                r["status"] = "inProgress"
            else:
                raise ValueError("invalid Play transition")
            api.request("PUT", url, track)
            api.request("POST", edit + ":commit")
            committed = True
    finally:
        if not committed:
            api.request("DELETE", edit)


def apple(api, store, version, change=None):
    base = "https://api.appstoreconnect.apple.com/v1/"

    def get(path, **params):
        return api.request("GET", base + path, params=params, provider="apple")["data"]

    def one(items):
        if len(items) != 1:
            raise ValueError("ambiguous or missing Apple resource")
        return items[0]

    # Resolve actual IDs instead of accepting composite placeholders from submission.
    app = one(get("apps", **{"filter[bundleId]": store["bundle_id"]}))
    if app["attributes"]["bundleId"] != store["bundle_id"]:
        raise ValueError("wrong bundle")
    item = one(
        get(
            "apps/" + app["id"] + "/appStoreVersions",
            **{"filter[platform]": "IOS", "filter[versionString]": version["name"]},
        )
    )
    attrs = item["attributes"]
    if (
        attrs["versionString"] != version["name"]
        or attrs["platform"] != "IOS"
        or attrs.get("appVersionState", attrs.get("appStoreState"))
        not in ("READY_FOR_DISTRIBUTION", "READY_FOR_SALE")
    ):
        raise ValueError("version is not live")
    path = "appStoreVersions/" + item["id"] + "/"
    if get(path + "build")["attributes"]["version"] != str(version["build_number"]):
        raise ValueError("wrong Apple build")
    phase = get(path + "appStoreVersionPhasedRelease")
    a = phase["attributes"]
    status = a["phasedReleaseState"]
    if status == "COMPLETE":
        state = State(100)
    elif status in ("ACTIVE", "PAUSED"):
        state = State(
            {1: 1, 2: 2, 3: 5, 4: 10, 5: 20, 6: 50, 7: 100}[a["currentDayNumber"]],
            status == "PAUSED",
        )
    else:
        raise ValueError("inactive phased release")
    if change:
        expected, action, _ = change
        if (
            state != expected
            or state.percent == 100
            or action != ("resume" if state.paused else "pause")
        ):
            raise ValueError("Apple release changed")
        resource = "appStoreVersionPhasedReleases"
        api.request(
            "PATCH",
            base + resource + "/" + phase["id"],
            {
                "data": {
                    "type": resource,
                    "id": phase["id"],
                    "attributes": {
                        "phasedReleaseState": "ACTIVE" if state.paused else "PAUSED"
                    },
                }
            },
            provider="apple",
        )
    return state


def store_state(api, manifest, platform, change=None):
    store = manifest[platform]
    version = manifest["version"]
    if platform == "android":
        with play(api, store, version["build_number"], change) as state:
            return state
    return apple(api, store, version, change)

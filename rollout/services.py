"""Network boundary. Never log request bodies, credentials or webhook URLs."""

import hashlib
import os
import re
import time
from functools import cached_property

import google.auth
from google.auth.transport.requests import Request
import jwt
import requests


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", value) or value in (".", ".."):
        raise ValueError("invalid resource ID")
    return value


class API:
    @cached_property
    def google(self):
        return google.auth.default(
            scopes=[
                "https://www.googleapis.com/auth/" + scope
                for scope in (
                    "androidpublisher",
                    "playdeveloperreporting",
                    "bigquery",
                    "firebase.remoteconfig",
                )
            ]
        )[0]

    def request(
        self, method, url, body=None, *, provider="google", headers=None, params=None
    ):
        headers = dict(headers or {})
        auth = None
        if provider == "google":
            if not url.startswith("https://") or not url.split("/")[2].endswith(
                ".googleapis.com"
            ):
                raise ValueError("invalid Google endpoint")
            self.google.before_request(Request(), method, url, headers)
        elif provider == "apple":
            now = int(time.time())
            token = jwt.encode(
                dict(
                    iss=os.environ["ASC_ISSUER_ID"],
                    iat=now,
                    exp=now + 600,
                    aud="appstoreconnect-v1",
                ),
                os.environ["ASC_PRIVATE_KEY"],
                algorithm="ES256",
                headers={"kid": os.environ["ASC_KEY_ID"]},
            )
            headers["Authorization"] = "Bearer " + token
        elif provider == "jira":
            auth = (os.environ["JIRA_EMAIL"], os.environ["JIRA_TOKEN"])
        response = requests.request(
            method,
            url,
            json=body,
            headers=headers,
            params=params,
            auth=auth,
            timeout=(5, 40),
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"{provider} HTTP {response.status_code}")
        if provider == "slack":
            if response.text.strip() != "ok":
                raise RuntimeError("Slack did not acknowledge")
            return {}
        data = response.json() if response.content else {}
        if "ETag" in response.headers and url.endswith("/remoteConfig"):
            data["_etag"] = response.headers["ETag"]
        return data


def disable(api, cfg, flag):
    if flag not in cfg.get("allowed_flags", []):
        raise ValueError("flag not approved for this app")
    url = f"https://firebaseremoteconfig.googleapis.com/v1/projects/{identifier(cfg['project'])}/remoteConfig"
    template = api.request("GET", url, headers={"Accept-Encoding": "gzip"})
    tag = template.pop("_etag")
    if not tag or tag == "*":
        raise ValueError("missing template version")
    param = template["parameters"][flag]
    if param.get("valueType") != "BOOLEAN":
        raise ValueError("expected a boolean feature")
    param["defaultValue"] = {"value": "false"}
    param.pop("conditionalValues", None)
    template.pop("version", None)
    api.request("PUT", url, template, headers={"If-Match": tag})


def slack(api, message):
    url = os.environ["SLACK_WEBHOOK_URL"]
    if not url.startswith("https://hooks.slack.com/services/"):
        raise ValueError("invalid Slack webhook")
    api.request("POST", url, {"text": message, "mrkdwn": False}, provider="slack")


def ticket(api, cfg, incident, message):
    base = os.environ["JIRA_BASE_URL"].rstrip("/")
    if not re.fullmatch(r"https://[\w-]+\.atlassian\.net", base):
        raise ValueError("invalid Jira Cloud site")
    url = base + "/rest/api/3/"
    label = "rollout-" + hashlib.sha256(incident.encode()).hexdigest()[:24]
    project = identifier(cfg["jira_project"])
    matches = api.request(
        "POST",
        url + "search/jql",
        {
            "jql": f'project = "{project}" AND labels = "{label}"',
            "maxResults": 1,
            "fields": ["key"],
        },
        provider="jira",
    )["issues"]
    if matches:
        return matches[0]["key"]
    fields = dict(
        project={"key": project},
        issuetype={"name": cfg.get("jira_type", "Bug")},
        labels=[label],
        summary=("Hotfix: " + message)[:250],
    )
    return api.request("POST", url + "issue", {"fields": fields}, provider="jira")[
        "key"
    ]

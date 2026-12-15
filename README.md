# Section 4 · Mobile rollout controller

[![Section 4 tests](https://github.com/janakiSurya/section4-pipeline/actions/workflows/section4-tests.yml/badge.svg)](https://github.com/janakiSurya/section4-pipeline/actions/workflows/section4-tests.yml)

Evaluate Android and iOS release health, advance eligible Google Play updates, pause unhealthy releases and record the outcome. This repository includes a standalone simulator and an opt-in worker with real service clients. Only the simulator and mocked integrations have been tested. No app credentials are included.

## Try it offline

Use Python 3.11 or later. Replay needs only the standard library.

```sh
python3 -m rollout examples/submission-manifest.json examples/observations.json --replay
```

The sample is eligible for promotion from 5% to 20%. Two subsequent unhealthy checks produce `watch` and then `halt`. Replay never contacts a service.

## Run the tests

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
docker build -t rollout-demo .
docker run --rm --network none rollout-demo
```

## Integrate with an app

| Step | Component |
| --- | --- |
| Before production | [GitHub composite action](action.yml) checks release identity, verifies mapping or dSYMs and invokes the app's upload tooling. |
| After approval and submission | [Worker](rollout/worker.py) checks the store and collects Firebase, Play Vitals and app-provided health signals every 15 minutes. |
| Incident response | SQLite retains decisions, pending store actions, Slack notifications and Jira ticket references. A signed approval is required for a resume or feature disable. |
| Release review | Export the scorecard as JSON Lines for CI and hotfix triage. |

Read the [setup guide](docs/section4-setup-guide.md) before enabling network operations. The worker requires trusted manifests, real app instrumentation, persistent storage and operator-managed credentials. The default Docker command runs the offline example.

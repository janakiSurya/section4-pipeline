# Section 4 setup and integration

Run the commands in the [README](../README.md) from the repository root. Each invocation processes a batch in order and exits.

## Inputs

1. Supply a [submission manifest](../examples/submission-manifest.json) with schema version 1, app ID, version and the relevant platform object. The controller compares the build number with Android version code or iOS build number. It checks the production track and requires phased release on iOS.
2. Supply an array of [observations](../examples/observations.json). Each observation identifies one app, platform and build. Use timezone-aware ISO timestamps. The current stage and its start time come from the observation because the submission manifest describes an earlier point in time.
3. Use `--replay` only for historical simulations. Otherwise observations older than 30 minutes or in the future produce a hold or pause recommendation. The intended sampling interval is 15 minutes.
4. Use `--state state.sqlite` to remember observations across runs. Without this flag each invocation starts fresh. Use separate files for separate simulations. A recorded stop requires review and this demo has no approval or resume operation.

The future store adapter must verify that the build is live and is an update before setting `active_update`. A pending review alone is insufficient. The demo trusts `symbols_verified` as an input for Android promotions. A separate pre-production check must verify release checksums, matching build identifiers and successful symbol uploads for both platforms before store submission.

## Decision rules

Use percentages on a 0–100 scale, including Android ANR rate. iOS hang regression is the percentage change from a stable baseline. Supply stage-specific session counts and explicit boolean critical status. Missing metrics prevent promotion. A confirmed critical regression triggers an incident immediately on a fresh, active observation.

| Android stage | Minimum hours | Minimum sessions | Next stage |
| --- | ---: | ---: | ---: |
| 5% | 24 | 1,000 | 20% |
| 20% | 12 | 2,000 | 50% |
| 50% | 24 | 5,000 | 100% |

Apple controls the iOS percentages. Missing or borderline health recommends pausing iOS and holding Android. Two successive unhealthy observations in one stage recommend stopping. A gap over 30 minutes resets the count. At 100% the controller reports incidents and tracks a 48-hour monitoring window. It cannot roll back installed updates.

For per-app overrides pass `--thresholds path/to/limits.json`. Each pair gives the healthy boundary followed by the unhealthy boundary. Example defaults follow.

```json
{"sessions":[99.8,99.5],"users":[99.5,99],"anr":[0.2,0.47],"hang_regression":[20,50]}
```

Here sessions and users mean crash-free percentages. Values below the second boundary are unhealthy. ANR must stay below the first boundary and becomes unhealthy at the second. Hang regression is healthy through the first boundary and unhealthy above the second.

## Outputs and next integration steps

Each JSON line includes release identity, observation time, current percentage, action and reason. Promotion includes a target. Incident flags describe proposed side effects only. A recommendation does not prove the store changed. Before connecting live services, reconcile each decision with the actual store state, require approval for resumes, deduplicate incident delivery and verify telemetry freshness and coverage for each build. Keep credentials and real manifests outside the public repository.

# Section 4 setup and integration

Run the commands in the [README](../README.md) from the repository root. Each replay invocation processes a batch in order and exits.

## Offline replay inputs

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

## Before production

Install Crashlytics, Firebase Sessions and Remote Config in each app. Confirm that consent and collection settings match the deployment. Default risky features to off in the app, activate fetched values and implement a safe fallback when offline. A kill switch cannot undo an installed binary.

Call the composite action in a trusted app release job **after signing and before production promotion**. Pin the reviewed action commit. The caller must check out the exact release commit and supply the original build workspace, trusted build and release manifests and the archived decoder from its private vault. Use Python-compatible runners with Gradle and the Crashlytics plugin on Android or Xcode and Firebase tools on macOS.

```yaml
- uses: janakiSurya/section4-pipeline@REVIEWED_COMMIT_SHA
  with:
    platform: android
    project: android
    asset: vault/demo-mapping.txt
    build: vault/build-manifest.json
    release: vault/release-manifest.json
    receipt: android-receipt.json
```

Android assumes the standard app module and release variant. Keep the original mapping, mapping ID and plugin intermediates. Confirm the upload task ran with mapping upload enabled. For iOS use platform ios, a zipped dSYM asset, an ios-receipt.json output, and add the tool and plist inputs pointing to upload-symbols and GoogleService-Info.plist. The action verifies the bundle ID and compares the full UUID set using dwarfdump.

Require the job to succeed in the production workflow. Never use continue-on-error. Transfer the resulting receipt privately with the matching submission manifest to the worker. A successful tool exit is upload evidence only. Force a controlled crash in a beta build on each platform and verify readable method names and file locations in Crashlytics before approving production. Do not run privileged app builds on public pull requests.

## Configure a worker

Use a separate persistent directory per app. Keep all real files outside this public checkout. Protect this directory, configuration, approval public key and receipt transfer as deployment infrastructure. The worker trusts them. Start with [app-release.yaml](../examples/app-release.yaml) and merge the rollout block into the app's existing settings. Each enabled platform needs the following.

- A production submission-manifest.json with app ID, version, build, git.commit_sha, store identifiers, tracks and mapping_txt_sha256 or dsyms_sha256. Match the corresponding android-receipt.json or ios-receipt.json to this build.
- Set update to true only for an approved update. Never use this worker for first releases. Check Play access and coordinate exclusive edit ownership with the submission job. Reading Play state opens and discards an edit, which can interfere with another edit under the same identity.
- Enable [Crashlytics and Firebase Sessions streaming export](https://firebase.google.com/docs/crashlytics/bigquery-export). Supply per-app, per-platform, production-only tables or deduplicated views in the same location using the [Firebase schema](https://firebase.google.com/docs/crashlytics/bigquery-dataset-schema). Ensure coverage across the entire stage, including streaming and historical rows. Use complete session collection. The query joins fatal events by session ID and counts distinct installations as users. Missing joins block advancement. Set a per-query byte cap and verify costs on real data.
- Publish a fresh [Android signal](../examples/android-signal.json) or [iOS signal](../examples/ios-signal.json) every 15 minutes via atomic file replacement. The trusted monitoring system must confirm export health independently of crash count and explicitly identify confirmed critical regressions. Do not refresh a timestamp on stale data. Missing signals prevent advancement and can pause iOS.
- For Android compare the raw [Vitals ANR response](https://developers.google.com/play/developer/reporting/reference/rest/v1beta1/vitals.anrrate/query) against Play Console. Set anr_unit to fraction for 0.0047 or percent for 0.47 representing 0.47%. Until configured, promotion is blocked. Only the last complete UTC hour fully within the observed stage is used. Reporting lag can hold promotion. Stage timing starts when the worker first observes the stage.
- For iOS supply the confirmed production live_since in UTC and stable_hang_rate from a comparable stable cohort. Supply hang_rate from the app's Apple performance monitoring feed, in matching units such as seconds per foreground hour. [MetricKit and Organizer](https://developer.apple.com/documentation/xcode/analyzing-responsiveness-issues-in-your-shipping-app) require app-specific collection. Missing or delayed measurements must not be represented as zero. The worker evaluates iOS across the live release and follows Apple's phases.

## Credentials and operation

Install requirements.txt in a dedicated environment. Use Google Application Default Credentials for the intended Firebase project, BigQuery jobs and reads, Play Developer Reporting and Play release edits. Use a dedicated service identity and restrict it to the relevant apps. For Apple team API keys supply ASC_ISSUER_ID, ASC_KEY_ID and ASC_PRIVATE_KEY with actual PEM newlines. Use secret injection for SLACK_WEBHOOK_URL, JIRA_BASE_URL (HTTPS Jira Cloud site), JIRA_EMAIL and JIRA_TOKEN. Set jira_project and optionally jira_type. The Jira client needs search and create access.

The commands below can change real stores and send notifications. Run against an isolated test app first. Keep one worker per platform. Mount the same protected state directory across restarts, writable by UID 10001 for Docker. Pass credentials through deployment secrets. Restart the worker after configuration changes.

```sh
python -m rollout.worker once android --dir /srv/demo --apply
python -m rollout.worker watch android --dir /srv/demo --apply
python -m rollout.worker scorecard android --dir /srv/demo > scorecard.jsonl
```

For the container, pass rollout.worker watch android --dir /state --apply after the image name with the state volume mounted at /state. Substitute ios for Apple. The worker logs failures and retries at the next interval. Monitor the service logs independently, particularly for store authentication errors. If state cannot be verified the worker cannot stop a store. Use the store console during outages.

The SQLite scorecard includes observations, decisions, execution status and notification backlog. Accepted means the write returned successfully. Confirm the actual state on the following check. Pending halts are reconciled against the store. A failed promotion requires a new check. Jira retries look up a deterministic label. Slack delivery is at least once and an ambiguous network failure may duplicate a message. At 100% the worker continues monitoring and raises incidents without requesting a rollback.

## Human approval and feature controls

Generate an Ed25519 key pair in the approver's protected environment. Store only the public PEM as approver.pub in the worker directory. Keep the signing key off the worker. A teammate must review the build, current metrics and operation before issuing a token from the exact submission manifest. Run the signing command in the approver's environment and transfer the token privately.

```sh
python -m rollout.approval /secure/approver.pem submission-manifest.json ios resume REVIEW-123 > resume.jwt
python -m rollout.worker resume ios --dir /srv/demo --approval resume.jwt --apply
python -m rollout.approval /secure/approver.pem submission-manifest.json android disable REVIEW-124 --flag demo_checkout > disable.jwt
python -m rollout.worker disable android --dir /srv/demo --flag demo_checkout --approval disable.jwt --apply
```

Tokens expire after 15 minutes and are consumed once per worker database, including failed attempts. Resume requires healthy telemetry and matching symbol evidence. Disable updates an allowlisted top-level boolean through [Remote Config](https://firebase.google.com/docs/remote-config/automate-rc) with an exact ETag. It removes conditional overrides for that flag and sets its default to false **across the Firebase project**. Use isolated projects or dedicated keys. Review conflicts manually. Re-enabling features is a separate human decision.

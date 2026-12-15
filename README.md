# Section 4 · Mobile rollout controller

Simulate Android staged rollouts and iOS phased releases from a submission manifest and a sequence of health observations. The controller prints one JSON decision per check. It runs offline and never changes a store, sends a notification or opens a ticket.

## Run the demo

Use Python 3.11 or newer. No packages or credentials are required.

```sh
python3 -m rollout examples/submission-manifest.json examples/observations.json --replay
python3 -m unittest discover -s tests -v
```

The sample starts at 5% with 1,100 sessions. The first decision recommends 20%. The next observation simulates that change and shows a drop in crash-free sessions. The controller recommends watching the first failure and halting after the second.

To run the same demo inside Docker, use the following commands.

```sh
docker build -t rollout-demo .
docker run --rm --network none rollout-demo
```

See the [setup and integration guide](docs/section4-setup-guide.md) for input units, persistence and decision rules.

## Scope

This initial implementation covers policy evaluation and local replay. The inputs are synthetic. Live telemetry collection, symbol uploads, store controls, scheduling, approval handling, feature flags, alerts and ticket creation remain integration work.

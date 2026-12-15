import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .controller import evaluate, timestamp

parser = argparse.ArgumentParser(
    description="Simulate a rollout from JSON observations"
)
parser.add_argument("manifest", type=Path)
parser.add_argument("samples", type=Path, help="JSON array in observation order")
parser.add_argument("--state", default=":memory:", help="SQLite path for repeated runs")
parser.add_argument(
    "--replay", action="store_true", help="use historical observation times"
)
parser.add_argument(
    "--thresholds", type=Path, help="JSON threshold overrides for this app"
)
args = parser.parse_args()
try:
    manifest = json.loads(args.manifest.read_text())
    samples = json.loads(args.samples.read_text())
    limits = json.loads(args.thresholds.read_text()) if args.thresholds else {}
    with closing(sqlite3.connect(args.state)) as db:
        for sample in samples:
            now = (
                timestamp(sample["observed_at"])
                if args.replay
                else datetime.now(timezone.utc)
            )
            print(
                json.dumps(evaluate(db, manifest, sample, now, limits), allow_nan=False)
            )
except (
    KeyError,
    TypeError,
    ValueError,
    OSError,
    sqlite3.Error,
    OverflowError,
) as error:
    parser.error(str(error))

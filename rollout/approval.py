"""Short-lived, single-use approvals signed outside the worker."""

import argparse
import json
from pathlib import Path
import time
import uuid

import jwt


def sign(private, app, platform, build, action, flag, reference):
    now = int(time.time())
    return jwt.encode(
        dict(
            app=app,
            platform=platform,
            build=build,
            action=action,
            flag=flag,
            reference=reference,
            iat=now,
            exp=now + 900,
            jti=str(uuid.uuid4()),
        ),
        private,
        algorithm="EdDSA",
    )


def consume(db, public, token, app, platform, build, action, flag):
    claims = jwt.decode(
        token, public, algorithms=["EdDSA"], options={"require": ["iat", "exp", "jti"]}
    )
    if (
        claims["exp"] - claims["iat"] > 900
        or not claims["reference"]
        or (app, platform, build, action, flag)
        != tuple(claims[k] for k in ("app", "platform", "build", "action", "flag"))
    ):
        raise ValueError("approval does not match request")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO approvals VALUES (?)", (claims["jti"],))
    return claims["reference"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("key", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("platform", choices=["android", "ios"])
    parser.add_argument("action", choices=["resume", "disable"])
    parser.add_argument("reference")
    parser.add_argument("--flag")
    args = parser.parse_args()
    m = json.loads(args.manifest.read_text())
    print(
        sign(
            args.key.read_bytes(),
            m["app_id"],
            args.platform,
            m["version"]["build_number"],
            args.action,
            args.flag,
            args.reference,
        )
    )

"""Make a throwaway app with a fake Gradle task to exercise the composite action."""

from hashlib import sha256
import json
from pathlib import Path
import sys

base = Path(sys.argv[1])
mapping = base / "app/build/outputs/mapping/release/mapping.txt"
mapping.parent.mkdir(parents=True)
mapping.write_text("Example -> a:")
task = base / "gradlew"
task.write_text('#!/bin/sh\ntest "$1" = ":app:uploadCrashlyticsMappingFileRelease"\n')
task.chmod(0o700)
manifest = dict(
    schema_version=1,
    app_id="demo",
    git={"commit_sha": "example"},
    version={"name": "1.2.0", "build_number": 42},
    android={"package_name": "org.example.demo"},
)
(base / "build.json").write_text(json.dumps(manifest))
manifest["android"].update(
    signing_verified=True,
    mapping_txt=dict(
        filename="mapping.txt", sha256=sha256(mapping.read_bytes()).hexdigest()
    ),
)
(base / "release.json").write_text(json.dumps(manifest))

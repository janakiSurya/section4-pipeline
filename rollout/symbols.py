"""Run in the trusted app build workspace, before production submission."""

import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import uuid
import zipfile


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify(build, release, platform, asset):
    android = platform == "android"
    key = "package_name" if android else "bundle_id"
    meta = release[platform]
    decoder = meta["mapping_txt" if android else "dsyms"]
    if (
        build["schema_version"] != 1
        or release["schema_version"] != 1
        or build["app_id"] != release["app_id"]
        or build["version"] != release["version"]
        or build["git"]["commit_sha"] != release["git"]["commit_sha"]
        or build[platform][key] != meta[key]
        or meta["signing_verified"] is not True
        or asset.name != decoder["filename"]
        or not asset.stat().st_size
        or digest(asset) != decoder["sha256"]
    ):
        raise ValueError("decoder or build identity mismatch")
    return dict(
        app_id=release["app_id"],
        platform=platform,
        version=release["version"],
        commit_sha=release["git"]["commit_sha"],
        identifier=meta[key],
        sha256=decoder["sha256"],
    )


def upload(build, release, platform, asset, project, tool=None, plist=None):
    receipt = verify(build, release, platform, asset)
    if platform == "android":
        mapping = project / "app/build/outputs/mapping/release/mapping.txt"
        if digest(mapping) != receipt["sha256"]:
            raise ValueError("Gradle workspace has a different mapping")
        subprocess.run(
            [
                "./gradlew",
                ":app:uploadCrashlyticsMappingFileRelease",
                "-x",
                ":app:minifyReleaseWithR8",
            ],
            cwd=project,
            check=True,
        )
        if digest(mapping) != receipt["sha256"]:
            raise ValueError("mapping changed during upload")
    else:
        with plist.open("rb") as file:
            if plistlib.load(file)["BUNDLE_ID"] != receipt["identifier"]:
                raise ValueError("wrong Firebase app")
        expected = {uuid.UUID(x) for x in release["ios"]["dsym_uuids"]}
        if not expected:
            raise ValueError("missing dSYM UUIDs")
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(asset) as archive:
            found = set()
            for entry in archive.infolist():
                if (
                    ".dSYM/Contents/Resources/DWARF/" not in entry.filename
                    or entry.is_dir()
                ):
                    continue
                with tempfile.NamedTemporaryFile(dir=tmp) as binary:
                    binary.write(archive.read(entry))
                    binary.flush()
                    out = subprocess.check_output(
                        ["xcrun", "dwarfdump", "--uuid", binary.name], text=True
                    )
                    ids = re.findall(r"UUID: ([\da-fA-F-]{36})", out)
                    if not ids:
                        raise ValueError("unreadable dSYM")
                    found.update(map(uuid.UUID, ids))
            if found != expected:
                raise ValueError("wrong dSYM UUIDs")
        subprocess.run(
            [
                str(tool.resolve()),
                "-gsp",
                str(plist.resolve()),
                "-p",
                "ios",
                str(asset.resolve()),
            ],
            check=True,
        )
    return receipt | {"uploaded": True}


def matches(receipt, manifest, platform):
    store = manifest[platform]
    return (
        receipt.get("uploaded") is True
        and receipt["app_id"] == manifest["app_id"]
        and receipt["platform"] == platform
        and receipt["version"] == manifest["version"]
        and receipt["commit_sha"] == manifest["git"]["commit_sha"]
        and receipt["identifier"]
        == store["package_name" if platform == "android" else "bundle_id"]
        and receipt["sha256"]
        == store["mapping_txt_sha256" if platform == "android" else "dsyms_sha256"]
        and bool(re.fullmatch("[a-f0-9]{64}", receipt["sha256"]))
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=["android", "ios"])
    for key in ("build", "release", "asset", "project", "receipt"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--tool", type=Path)
    parser.add_argument("--plist", type=Path)
    args = parser.parse_args()
    if args.receipt.exists():
        parser.error("use a new receipt path")
    result = upload(
        json.loads(args.build.read_text()),
        json.loads(args.release.read_text()),
        args.platform,
        args.asset,
        args.project,
        args.tool,
        args.plist,
    )
    with args.receipt.open("x") as file:
        json.dump(result, file)

# SPDX-License-Identifier: Apache-2.0
"""Publish one batch of verified assets without replacing a tag or file."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote

from .releases import Asset, ReleaseAssets, api, read_asset


def nightly_assets(releases: ReleaseAssets, names: list[str]) -> dict[str, Asset]:
    requested = set(names)
    if not names or len(requested) != len(names):
        raise ValueError("Expected a nonempty list of unique Nightly filenames")
    for name in names:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]*(?<!\.)", name):
            raise ValueError(f"Invalid Nightly filename: {name}")

    nightly = api(f"{releases.repo}/releases/tags/latest")
    if nightly["draft"] or nightly["tag_name"] != "latest":
        raise ValueError("Expected a published Nightly release")
    selected: dict[str, Asset] = {}
    for entry in releases.asset_entries(nightly["id"]):
        name = entry["name"]
        if name not in requested:
            continue
        asset = read_asset(entry)
        if asset is None or name in selected:
            raise ValueError(f"Ambiguous or unverifiable Nightly asset: {name}")
        selected[name] = asset
    if missing := requested - selected.keys():
        raise ValueError(f"Missing Nightly assets: {', '.join(sorted(missing))}")
    return {name: selected[name] for name in names}


def publish(
    version: str, revision: str, notes: str, names: list[str], verify_asset: str = ""
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version) or ".." in version:
        raise ValueError("Invalid upstream version")
    if not re.fullmatch(r"[1-9][0-9]*", revision):
        raise ValueError("Expected a positive build revision")
    tag = f"v{version}-{revision}"
    notes = notes.replace("\r\n", "\n").strip()
    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ["GITHUB_SHA"]
    releases = ReleaseAssets(repo)
    files = nightly_assets(releases, names)
    release = releases.release_by_tag(tag)
    ref = api(f"{releases.repo}/git/ref/tags/{quote(tag, safe='')}", missing_is_ok=True)
    draft = release is None or release["draft"]
    target = sha if release is None or draft else release["target_commitish"]
    if ref is None and not draft:
        raise ValueError(f"Published tag {tag} is missing")
    if ref and (ref["object"]["type"] != "commit" or ref["object"]["sha"] != target):
        raise ValueError(f"Unexpected commit for {tag}")

    expected_notes = notes
    if draft:
        # Only resume a draft for the complete original batch, in any order.
        digests = {name: asset["digest"] for name, asset in files.items()}
        plan = json.dumps(digests, sort_keys=True).encode()
        expected_notes = (
            f"{notes}\n\n<!-- aosstudio:{sha256(plan).hexdigest()} -->".strip()
        )

    def check_release(entry: dict[str, Any]) -> None:
        if (
            entry["prerelease"]
            or entry["draft"] != draft
            or entry["tag_name"] != tag
            or entry["target_commitish"] != target
            or (entry["body"] or "").replace("\r\n", "\n").strip() != expected_notes
        ):
            raise ValueError(f"Unexpected release or source notes for {tag}")

    entries = []
    if release is not None:
        check_release(release)
        entries = releases.asset_entries(release["id"])
    missing = files.copy()
    for entry in entries:
        name = entry["name"]
        if not draft and name not in files:
            continue
        asset = read_asset(entry)
        if (
            name not in missing
            or not asset
            or asset["digest"] != files[name]["digest"]
            or asset["size"] != files[name]["size"]
        ):
            raise ValueError(
                f"Conflicting or unverifiable asset {name} on {tag}. Use a new build revision."
            )
        del missing[name]

    # Use the selected asset IDs even if Nightly changes during this run.
    with TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as directory:
        if verify_asset and missing:
            # Check the entire batch before creating a draft tied to its digests.
            verifier = Path(verify_asset).resolve(strict=True)
            env = os.environ.copy()
            env.pop("GH_TOKEN", None)
            env.pop("GITHUB_TOKEN", None)
            for name, source in missing.items():
                path = Path(directory) / name
                releases.download(source, path)
                subprocess.run([verifier, path], check=True, env=env)
        if release is None:
            release = releases.create_draft(tag, sha, expected_notes)
            check_release(release)
        release_id = release["id"]
        for name, source in missing.items():
            path = Path(directory) / name
            if not verify_asset:
                releases.download(source, path)
            releases.upload(release_id, name, path, digest=source["digest"])
            path.unlink()
    if draft:
        published = api(
            f"{releases.repo}/releases/{release_id}",
            "--method",
            "PATCH",
            "-f",
            f"body={notes}",
            "-F",
            "draft=false",
            "-f",
            "make_latest=false",
        )
        if published["draft"] or published["tag_name"] != tag:
            raise RuntimeError(f"Could not publish {tag}")
    print(f"{tag}: uploaded {len(missing)}, unchanged {len(files) - len(missing)}")


if __name__ == "__main__":
    publish(
        os.environ["VERSION"],
        os.environ["BUILD_REVISION"],
        os.environ["NOTES"],
        os.environ["ASSETS"].splitlines(),
        os.environ.get("VERIFY_ASSET", ""),
    )

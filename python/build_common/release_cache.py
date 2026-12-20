# SPDX-License-Identifier: Apache-2.0
"""Store and restore verified stage assets in a branch's draft Release."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfileobj
import subprocess
import tempfile
from typing import BinaryIO, TypedDict
from urllib.parse import quote

from .releases import Asset as Asset, ReleaseAssets, api, read_asset


ASSET_BYTES = 1024**3
COPY_BYTES = 1024**2


class Receipt(TypedDict):
    id: int
    digest: str
    parts: list[Asset]


def write_part(source: BinaryIO, path: Path, size: int) -> str:
    digest = sha256()
    with path.open("wb") as part:
        while size:
            block = source.read(min(size, COPY_BYTES))
            if not block:
                raise ValueError("Cache archive was truncated while splitting")
            part.write(block)
            digest.update(block)
            size -= len(block)
    return "sha256:" + digest.hexdigest()


def branch_stem(branch: str, prefix: str = "") -> str:
    slug = re.sub(r"[^a-z0-9-]", "-", branch.lower())
    return (f"{prefix}-{slug}" if prefix else slug)[:40]


class ReleaseCache(ReleaseAssets):
    def __init__(
        self, repo: str, branch: str, *, project: str, stem: str | None = None
    ) -> None:
        super().__init__(repo)
        subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"], check=True)
        self.branch = branch
        if stem is None:
            stem = branch_stem(branch)
        if not re.fullmatch(r"[a-z0-9-]{1,40}", stem):
            raise ValueError(f"Invalid branch cache stem: {stem}")
        ref_digest = sha256(f"refs/heads/{branch}".encode()).hexdigest()[:24]
        self.tag = f"ci-cache-{stem}-{ref_digest}"
        self.marker = f"{project} CI cache for refs/heads/{branch}"

    def branch_exists(self) -> bool:
        ref = quote(f"heads/{self.branch}", safe="/")
        result = api(f"{self.repo}/git/ref/{ref}", missing_is_ok=True)
        return result is not None and result["ref"] == f"refs/heads/{self.branch}"

    def find(self) -> int | None:
        release = self.release_by_tag(self.tag)
        if release is None:
            return None
        if not release["draft"] or release["body"] != self.marker:
            raise ValueError(f"Unexpected release for {self.tag}")
        return int(release["id"])

    def ensure(self) -> int:
        if not self.branch_exists():
            raise ValueError(f"Branch {self.branch} no longer exists")
        release_id = self.find()
        if release_id is not None:
            return release_id
        result = self.create_draft(self.tag, self.branch, self.marker)
        return int(result["id"])

    def cleanup(self) -> None:
        if self.branch_exists():
            return
        release_id = self.find()
        if release_id is not None and not self.branch_exists():
            api(
                f"{self.repo}/releases/{release_id}",
                "--method",
                "DELETE",
                missing_is_ok=True,
            )

    def assets(self, release_id: int) -> dict[str, Asset]:
        return {
            asset["name"]: asset
            for entry in self.asset_entries(release_id)
            if (asset := read_asset(entry)) is not None
        }

    def lookup(
        self,
        release_id: int | None,
        name: str,
        assets: dict[str, Asset] | None = None,
        *,
        fallback: dict[str, Asset] | None = None,
    ) -> Receipt | None:
        """Read a branch asset first, then a caller-approved snapshot of another draft.

        The caller decides which assets are compatible and can omit fallback for a
        stage that needs to build. Each multipart index is resolved within its own
        draft. Writes still use the caller's release ID and branch checks.
        """
        if assets is None:
            assets = self.assets(release_id) if release_id is not None else {}
        for draft in (assets, fallback):
            if draft is None:
                continue
            if asset := draft.get(name):
                return Receipt(id=asset["id"], digest=asset["digest"], parts=[asset])
            if index := draft.get(f"{name}.json"):
                with tempfile.TemporaryDirectory() as temporary:
                    manifest = Path(temporary) / "manifest.json"
                    self.download(index, manifest)
                    parts: list[Asset] = json.loads(
                        manifest.read_text(encoding="utf-8")
                    )
                if parts and all(draft.get(part["name"]) == part for part in parts):
                    return Receipt(id=index["id"], digest=index["digest"], parts=parts)
        return None

    def store(self, release_id: int, name: str, path: Path) -> Receipt:
        if not self.branch_exists():
            raise ValueError(f"Branch {self.branch} no longer exists")
        # A newly created draft may not yet appear in the release listing.
        release = api(f"{self.repo}/releases/{release_id}", missing_is_ok=True)
        if release is None or not (
            release["draft"]
            and release["tag_name"] == self.tag
            and release["body"] == self.marker
        ):
            raise ValueError(f"Expected draft {self.tag} at release {release_id}")
        entries = self.asset_entries(release_id)
        assets = {
            asset["name"]: asset
            for entry in entries
            if (asset := read_asset(entry)) is not None
        }
        if existing := self.lookup(release_id, name, assets=assets):
            return existing
        # An interrupted upload can leave a starter asset or an index whose
        # parts were deleted. Clear the exact unfinished entry before retrying.
        for entry in entries:
            if entry["name"] in {name, f"{name}.json"}:
                api(
                    f"{self.repo}/releases/assets/{entry['id']}",
                    "--method",
                    "DELETE",
                    missing_is_ok=True,
                )
        run = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        label = f"{os.environ['GITHUB_SHA']} {run}"
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"Empty cache archive: {path}")
        if size <= ASSET_BYTES:
            asset = self.upload(release_id, name, path, label=label)
            return Receipt(id=asset["id"], digest=asset["digest"], parts=[asset])

        by_name = {entry["name"]: entry for entry in entries}
        with (
            tempfile.TemporaryDirectory(dir=path.parent) as temporary,
            path.open("rb") as source,
        ):
            scratch = Path(temporary)
            parts: list[Asset] = []
            part = scratch / "part"
            remaining = size
            while remaining:
                length = min(remaining, ASSET_BYTES)
                digest = write_part(source, part, length)
                part_name = (
                    f"{name}.part-{len(parts):05d}.{digest.removeprefix('sha256:')}"
                )
                if cached := assets.get(part_name):
                    if cached["size"] != length or cached["digest"] != digest:
                        raise ValueError(f"Unexpected cache part at {part_name}")
                else:
                    if unfinished := by_name.get(part_name):
                        api(
                            f"{self.repo}/releases/assets/{unfinished['id']}",
                            "--method",
                            "DELETE",
                            missing_is_ok=True,
                        )
                    cached = self.upload(
                        release_id, part_name, part, label=label, digest=digest
                    )
                parts.append(cached)
                remaining -= length
            if source.read(1):
                raise ValueError("Cache archive grew while splitting")
            part.unlink()
            manifest = scratch / "manifest.json"
            # Publish the existing ordered index format only after every part is verified.
            manifest.write_text(json.dumps(parts), encoding="utf-8")
            asset = self.upload(release_id, f"{name}.json", manifest, label=label)
        return Receipt(id=asset["id"], digest=asset["digest"], parts=parts)

    def fetch(self, receipt: Receipt, destination: Path) -> None:
        if len(receipt["parts"]) == 1:
            self.download(receipt["parts"][0], destination)
            return
        with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
            scratch = Path(temporary)
            part_file = scratch / "part"
            staged = scratch / "archive"
            with staged.open("wb") as archive:
                for part in receipt["parts"]:
                    self.download(part, part_file)
                    with part_file.open("rb") as stream:
                        copyfileobj(stream, archive, length=COPY_BYTES)
                    part_file.unlink()
            staged.replace(destination)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Remove the draft Release for a deleted build branch."
    )
    parser.add_argument("--branch", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--stem-prefix", default="")
    args = parser.parse_args()
    cache = ReleaseCache(
        os.environ["GITHUB_REPOSITORY"],
        args.branch,
        project=args.project,
        stem=branch_stem(args.branch, args.stem_prefix),
    )
    cache.cleanup()


if __name__ == "__main__":
    main()

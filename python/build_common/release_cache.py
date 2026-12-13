# SPDX-License-Identifier: Apache-2.0
"""Store and restore verified stage assets in a branch's draft Release."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfileobj
import subprocess
import sys
import tempfile
from time import sleep
from typing import Any, BinaryIO, TypedDict
from urllib.parse import quote, urlencode


ASSET_BYTES = 1024**3
COPY_BYTES = 1024**2


class Asset(TypedDict):
    id: int
    name: str
    size: int
    digest: str


class Receipt(TypedDict):
    id: int
    digest: str
    parts: list[Asset]


def api(endpoint: str, *options: str, missing_is_ok: bool = False) -> Any:
    result = subprocess.run(
        ["gh", "api", *options, endpoint], capture_output=True, text=True
    )
    if result.returncode:
        if missing_is_ok and result.stderr.rstrip().endswith("(HTTP 404)"):
            return None
        raise RuntimeError(result.stderr.rstrip())
    return json.loads(result.stdout) if result.stdout else None


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + file_digest(stream, "sha256").hexdigest()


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


def read_asset(entry: dict[str, Any]) -> Asset | None:
    digest = entry.get("digest")
    if (
        entry["state"] != "uploaded"
        or not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
        or entry["size"] <= 0
    ):
        return None
    return Asset(id=entry["id"], name=entry["name"], size=entry["size"], digest=digest)


def branch_stem(branch: str, prefix: str = "") -> str:
    slug = re.sub(r"[^a-z0-9-]", "-", branch.lower())
    return (f"{prefix}-{slug}" if prefix else slug)[:40]


class ReleaseCache:
    def __init__(
        self, repo: str, branch: str, *, project: str, stem: str | None = None
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Expected owner/repository")
        subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"], check=True)
        self.repo = f"repos/{repo}"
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
        pages = api(f"{self.repo}/releases?per_page=100", "--paginate", "--slurp")
        matching = [
            release
            for page in pages
            for release in page
            if release["tag_name"] == self.tag
        ]
        if not matching:
            return None
        if len(matching) != 1 or not (
            matching[0]["draft"] and matching[0]["body"] == self.marker
        ):
            raise ValueError(f"Unexpected release for {self.tag}")
        return int(matching[0]["id"])

    def ensure(self) -> int:
        if not self.branch_exists():
            raise ValueError(f"Branch {self.branch} no longer exists")
        release_id = self.find()
        if release_id is not None:
            return release_id
        result = api(
            f"{self.repo}/releases",
            "--method",
            "POST",
            "-f",
            f"tag_name={self.tag}",
            "-f",
            f"name={self.tag}",
            "-f",
            f"target_commitish={self.branch}",
            "-f",
            f"body={self.marker}",
            "-F",
            "draft=true",
        )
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

    def asset_entries(self, release_id: int) -> list[dict[str, Any]]:
        pages = api(
            f"{self.repo}/releases/{release_id}/assets?per_page=100",
            "--paginate",
            "--slurp",
        )
        return [entry for page in pages for entry in page]

    def assets(self, release_id: int) -> dict[str, Asset]:
        return {
            asset["name"]: asset
            for entry in self.asset_entries(release_id)
            if (asset := read_asset(entry)) is not None
        }

    def download(self, asset: Asset, destination: Path) -> None:
        with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
            staged = Path(temporary) / destination.name
            command = [
                "gh",
                "api",
                "-H",
                "Accept: application/octet-stream",
                f"{self.repo}/releases/assets/{asset['id']}",
            ]
            for attempt in range(3):
                with staged.open("wb") as stream:
                    result = subprocess.run(command, stdout=stream, check=False)
                if result.returncode == 0:
                    break
                if attempt < 2:
                    print(
                        f"Download failed for {asset['name']}, retrying ({attempt + 2}/3)",
                        file=sys.stderr,
                        flush=True,
                    )
                    sleep(2 ** (attempt + 1))
            result.check_returncode()
            if (
                staged.stat().st_size != asset["size"]
                or checksum(staged) != asset["digest"]
            ):
                raise ValueError(f"Digest mismatch for {asset['name']}")
            staged.replace(destination)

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

    def upload(
        self, release_id: int, name: str, path: Path, *, digest: str | None = None
    ) -> Asset:
        # GitHub's uploads host accepts the file stream and returns the stored digest.
        url = f"https://uploads.github.com/{self.repo}/releases/{release_id}/assets?"
        headers = f"Authorization: Bearer {os.environ['GH_TOKEN']}\nContent-Type: application/octet-stream\n"
        run = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        label = f"{os.environ['GITHUB_SHA']} {run}"
        result = subprocess.run(
            [
                "curl",
                "--disable",
                "--fail-with-body",
                "--silent",
                "--show-error",
                "--proto",
                "=https",
                "--header",
                "@-",
                "--data-binary",
                f"@{path}",
                url + urlencode({"name": name, "label": label}),
            ],
            input=headers,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            details = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(f"Could not upload {name}: {details}")
        entry = read_asset(json.loads(result.stdout))
        if (
            entry is None
            or entry["name"] != name
            or entry["size"] != path.stat().st_size
            or entry["digest"] != (digest if digest is not None else checksum(path))
        ):
            raise ValueError(f"Upload could not be verified for {name}")
        return entry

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
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"Empty cache archive: {path}")
        if size <= ASSET_BYTES:
            asset = self.upload(release_id, name, path)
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
                    cached = self.upload(release_id, part_name, part, digest=digest)
                parts.append(cached)
                remaining -= length
            if source.read(1):
                raise ValueError("Cache archive grew while splitting")
            part.unlink()
            manifest = scratch / "manifest.json"
            # Publish the existing ordered index format only after every part is verified.
            manifest.write_text(json.dumps(parts), encoding="utf-8")
            asset = self.upload(release_id, f"{name}.json", manifest)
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

# SPDX-License-Identifier: Apache-2.0
"""GitHub Release operations shared by draft caches and versioned releases."""

from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import sleep
from typing import Any, TypedDict
from urllib.parse import urlencode


class Asset(TypedDict):
    id: int
    name: str
    size: int
    digest: str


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


class ReleaseAssets:
    def __init__(self, repo: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Expected owner/repository")
        self.repo = f"repos/{repo}"

    def release_by_tag(self, tag: str) -> dict[str, Any] | None:
        pages = api(f"{self.repo}/releases?per_page=100", "--paginate", "--slurp")
        matching: list[dict[str, Any]] = [
            release for page in pages for release in page if release["tag_name"] == tag
        ]
        if len(matching) > 1:
            raise ValueError(f"Ambiguous release for {tag}")
        return matching[0] if matching else None

    def create_draft(self, tag: str, target: str, body: str) -> dict[str, Any]:
        result: dict[str, Any] = api(
            f"{self.repo}/releases",
            "--method",
            "POST",
            "-f",
            f"tag_name={tag}",
            "-f",
            f"name={tag}",
            "-f",
            f"target_commitish={target}",
            "-f",
            f"body={body}",
            "-F",
            "draft=true",
        )
        return result

    def asset_entries(self, release_id: int) -> list[dict[str, Any]]:
        pages = api(
            f"{self.repo}/releases/{release_id}/assets?per_page=100",
            "--paginate",
            "--slurp",
        )
        return [entry for page in pages for entry in page]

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

    def upload(
        self,
        release_id: int,
        name: str,
        path: Path,
        *,
        label: str | None = None,
        digest: str | None = None,
    ) -> Asset:
        # GitHub's uploads host accepts the file stream and returns the stored digest.
        url = f"https://uploads.github.com/{self.repo}/releases/{release_id}/assets?"
        params = {"name": name}
        if label is not None:
            params["label"] = label
        headers = f"Authorization: Bearer {os.environ['GH_TOKEN']}\nContent-Type: application/octet-stream\n"
        result = subprocess.run(
            [
                "curl",
                "--disable",
                "--globoff",
                "--fail-with-body",
                "--silent",
                "--show-error",
                "--proto",
                "=https",
                "--header",
                "@-",
                "--request",
                "POST",
                "--upload-file",
                str(path),
                url + urlencode(params),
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

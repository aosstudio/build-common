# SPDX-License-Identifier: Apache-2.0
"""Download build inputs and verify them before installing them in the cache."""

from collections.abc import Callable
from hashlib import file_digest
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def fetch_verified(
    target: Path,
    url: str,
    expected: str,
    *,
    checksum: Callable[[Path], str] = sha256_file,
    transform: Callable[[bytes], bytes] | None = None,
) -> None:
    if target.is_file() and checksum(target) == expected:
        return
    if not url.startswith("https://"):
        raise ValueError(f"Expected an HTTPS URL: {url}")

    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".download-", dir=target.parent) as scratch:
        temporary = Path(scratch) / target.name
        subprocess.run(
            [
                "curl",
                "--disable",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--retry",
                "3",
                "--output",
                temporary,
                url,
            ],
            check=True,
        )
        if transform is not None:
            temporary.write_bytes(transform(temporary.read_bytes()))
        if checksum(temporary) != expected:
            raise ValueError(f"SHA-256 mismatch for {url}")
        temporary.replace(target)

# SPDX-License-Identifier: Apache-2.0
"""Download build inputs and verify them before installing them in the cache."""

from collections.abc import Callable
from hashlib import file_digest, sha256
import logging
from os import environ
from pathlib import Path
from shutil import which
import subprocess
from tarfile import TarError
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from build_common.registry_cache import RegistryCache


LOGGER = logging.getLogger(__name__)


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _bypass_registry(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".")
    # Gradle distribution URLs can redirect to GitHub Release assets.
    return (
        not host
        or host == "ghcr.io"
        or f".{host}".endswith((".github.com", ".githubusercontent.com"))
        or (
            host in {"downloads.gradle.org", "services.gradle.org"}
            and parsed.path.startswith("/distributions/")
        )
    )


class _DownloadCache:
    def __init__(
        self, repository: str, url: str, expected: str, *, custom_checksum: bool
    ) -> None:
        self.package = f"ghcr.io/{repository.lower()}-downloads"
        self.source_url = f"https://github.com/{repository}"
        if custom_checksum:
            key = sha256(f"{url}\0{expected}".encode()).hexdigest()
            self.reference = f"{self.package}:v1-verified-{key}"
        else:
            self.reference = f"{self.package}:v1-sha256-{expected}"
        config = environ.get("BUILD_COMMON_DOWNLOAD_REGISTRY_CONFIG")
        self.registry = RegistryCache(["--registry-config", config] if config else [])

    def restore(
        self,
        directory: Path,
        target: Path,
        expected: str,
        checksum: Callable[[Path], str],
    ) -> bool:
        try:
            digest = self.registry.resolve(self.reference)
            if digest is None:
                return False
            self.registry.pull(f"{self.package}@{digest}", directory)
            payload = directory / "payload"
            if payload.is_symlink() or not payload.is_file():
                raise ValueError("Missing regular payload file")
            payload.replace(target)
            if checksum(target) != expected:
                raise ValueError("SHA-256 mismatch")
        except (
            OSError,
            RuntimeError,
            ValueError,
            EOFError,
            TarError,
            subprocess.CalledProcessError,
        ) as error:
            LOGGER.warning("Could not restore %s: %s", self.reference, error)
            return False
        return True

    def publish(self, directory: Path, file: Path) -> None:
        try:
            directory.mkdir()
            (directory / "payload").hardlink_to(file)
            self.registry.publish_missing(
                self.reference,
                directory,
                ["payload:application/octet-stream"],
                artifact_type="application/vnd.aosstudio.verified-download.v1",
                source_url=self.source_url,
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            subprocess.CalledProcessError,
        ) as error:
            LOGGER.warning("Could not cache %s: %s", self.reference, error)


def fetch_verified(
    target: Path,
    url: str,
    expected: str,
    *,
    checksum: Callable[[Path], str] = sha256_file,
    transform: Callable[[bytes], bytes] | None = None,
    before_download: Callable[[], None] | None = None,
) -> None:
    """Fetch a locked file, using the repository's OCI cache when available.

    ``before_download`` runs immediately before starting the upstream download.
    Callers can use it to rate-limit origin requests. Cache hits return before
    the callback runs.
    """
    if target.is_file() and checksum(target) == expected:
        return
    if not url.startswith("https://"):
        raise ValueError(f"Expected an HTTPS URL: {url}")
    parsed_url = urlsplit(url)
    logged_url = parsed_url._replace(
        netloc=parsed_url.netloc.rsplit("@", 1)[-1], query="", fragment=""
    ).geturl()

    repository = environ.get("GITHUB_REPOSITORY")
    cache = (
        _DownloadCache(
            repository, url, expected, custom_checksum=checksum is not sha256_file
        )
        if repository and not _bypass_registry(url) and which("oras") is not None
        else None
    )

    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".download-", dir=target.parent) as scratch:
        work = Path(scratch)
        download = work / "download"
        download.mkdir()
        temporary = download / target.name
        if cache is not None:
            if cache.restore(work / "restore", temporary, expected, checksum):
                temporary.replace(target)
                print(
                    f"Restored {target} from ORAS cache {cache.reference} for {logged_url}",
                    flush=True,
                )
                return
            temporary.unlink(missing_ok=True)

        write_out = ["--write-out", "%{url_effective}"] if cache is not None else []
        if before_download is not None:
            before_download()
        result = subprocess.run(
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
                *write_out,
                url,
            ],
            check=True,
            stdout=subprocess.PIPE if cache is not None else None,
            text=True,
        )
        if transform is not None:
            temporary.write_bytes(transform(temporary.read_bytes()))
        if checksum(temporary) != expected:
            raise ValueError(f"SHA-256 mismatch for {url}")
        cache_key = ""
        if cache is not None and not _bypass_registry(result.stdout):
            cache.publish(work / "publish", temporary)
            cache_key = f" (cache key {cache.reference})"
        temporary.replace(target)
        print(f"Downloaded {target} from {logged_url}{cache_key}", flush=True)

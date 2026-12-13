# SPDX-License-Identifier: Apache-2.0
"""Export a locked Git commit using a cache of its verified source objects."""

from argparse import ArgumentParser
from collections.abc import Sequence
from hashlib import sha256
import json
import logging
from os import environ
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import sleep
from urllib.parse import urlsplit

from build_common.fetch import _bypass_registry
from build_common.registry_cache import RegistryCache


LOGGER = logging.getLogger(__name__)
PACK = re.compile(r"pack-([a-f0-9]{40})[.]pack")


def _git(
    repo: Path,
    *args: str | Path,
    data: bytes | None = None,
    capture: bool = False,
) -> bytes:
    return subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            *args,
        ],
        input=data,
        stdout=subprocess.PIPE if capture else None,
        check=True,
    ).stdout


def _fetch(repo: Path, *args: str, data: bytes | None = None) -> None:
    for attempt in range(3):
        try:
            _git(
                repo,
                "-c",
                "fetch.unpackLimit=1",
                "-c",
                "fetch.negotiationAlgorithm=noop",
                "fetch",
                "--no-auto-maintenance",
                "--no-recurse-submodules",
                "--no-tags",
                *args,
                data=data,
            )
            return
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            LOGGER.warning("Git source transfer failed, retrying (%s/3)", attempt + 2)
            sleep(2 ** (attempt + 1))


def _missing_blobs(repo: Path, paths: Sequence[str]) -> list[bytes]:
    entries = [
        entry
        for selection in (paths, (":(glob)**/.gitattributes",))
        for entry in _git(
            repo,
            "ls-files",
            "--format=%(objectmode) %(objectname)",
            "--",
            *selection,
            capture=True,
        ).splitlines()
    ]
    blobs = sorted(
        {entry.split()[1] for entry in entries if not entry.startswith(b"160000 ")}
    )
    objects = _git(
        repo,
        "cat-file",
        "--batch-check=%(objectname) %(objecttype)",
        data=b"\n".join(blobs + [b""]),
        capture=True,
    )
    return [
        entry.split()[0]
        for entry in objects.splitlines()
        if entry.endswith(b" missing")
    ]


def _export(
    repo: Path,
    revision: str,
    paths: Sequence[str],
    destination: Path,
    *,
    fetch_blobs: bool,
) -> None:
    epoch = (
        _git(repo, "show", "-s", "--format=%ct", revision, capture=True)
        .strip()
        .decode()
    )
    destination.mkdir()
    if not paths:
        with subprocess.Popen(
            ["git", "-C", repo, "archive", revision],
            stdout=subprocess.PIPE,
        ) as archive:
            assert archive.stdout is not None
            with archive.stdout:
                subprocess.run(
                    ["tar", "-xf", "-", "-C", destination],
                    stdin=archive.stdout,
                    check=True,
                )
            if archive.wait():
                raise subprocess.CalledProcessError(archive.returncode, archive.args)
        return

    _git(repo, "read-tree", "--reset", revision)
    missing = _missing_blobs(repo, paths)
    if missing and not fetch_blobs:
        raise ValueError(f"Missing {len(missing)} locked Git blobs in {repo}")
    for first in range(0, len(missing), 512):
        wants = b"\n".join(missing[first : first + 512]) + b"\n"
        _fetch(
            repo,
            "--no-write-fetch-head",
            "--filter=blob:none",
            "--stdin",
            "origin",
            data=wants,
        )
    entries = _git(repo, "ls-files", "-z", "--", *paths, capture=True)
    _git(
        repo,
        "checkout-index",
        "-z",
        "--stdin",
        f"--prefix={destination}/",
        data=entries,
    )
    subprocess.run(
        [
            "find",
            destination,
            "-depth",
            "-exec",
            "touch",
            "-h",
            "-d",
            f"@{epoch}",
            "--",
            "{}",
            "+",
        ],
        check=True,
    )


def _restore_packs(
    cache: RegistryCache,
    reference: str,
    directory: Path,
    repo: Path,
) -> bool:
    digest = cache.resolve(reference)
    if digest is None:
        return False
    cache.pull(f"{reference.split(':', 1)[0]}@{digest}", directory)
    packs = sorted(directory.iterdir())
    if not packs:
        raise ValueError("Git source cache contains no packs")
    for pack in packs:
        name = PACK.fullmatch(pack.name)
        if name is None or pack.is_symlink() or not pack.is_file():
            raise ValueError(f"Unexpected Git source cache entry: {pack.name}")
        # Rebuild the index so object IDs come from the pack bytes.
        actual = _git(repo, "index-pack", pack, capture=True).strip().decode()
        if actual != name[1]:
            raise ValueError(f"Git pack digest mismatch: {pack.name}")
    for pack in packs:
        for path in (pack, pack.with_suffix(".idx")):
            path.replace(repo / ".git/objects/pack" / path.name)
    return True


def _export_online(
    url: str,
    revision: str,
    paths: Sequence[str],
    work: Path,
    destination: Path,
) -> None:
    repo = work / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    repository = environ.get("GITHUB_REPOSITORY", "")
    use_cache = (
        environ.get("GITHUB_ACTIONS") == "true"
        and repository
        and not _bypass_registry(url)
        and shutil.which("oras")
    )
    cache = None
    reference = ""
    if use_cache:
        config = environ.get("BUILD_COMMON_DOWNLOAD_REGISTRY_CONFIG")
        cache = RegistryCache(["--registry-config", config] if config else [])
        key = sha256(json.dumps([url, revision, list(paths)]).encode()).hexdigest()
        reference = f"ghcr.io/{repository.lower()}-downloads:v1-git-{key}"
        try:
            if _restore_packs(cache, reference, work / "restore", repo):
                (repo / ".git/shallow").write_text(f"{revision}\n", encoding="ascii")
                _export(repo, revision, paths, destination, fetch_blobs=False)
                return
        except (
            OSError,
            ValueError,
            RuntimeError,
            subprocess.CalledProcessError,
        ) as error:
            LOGGER.warning("Could not restore %s: %s", reference, error)
            shutil.rmtree(repo)
            shutil.rmtree(work / "restore", ignore_errors=True)
            shutil.rmtree(destination, ignore_errors=True)
            (work / "index").unlink(missing_ok=True)
            repo.mkdir()
            _git(repo, "init", "--quiet")

    print(f"Fetch {url} at {revision}", flush=True)
    _git(repo, "remote", "add", "origin", url)
    filters = ("--filter=blob:none",) if paths else ()
    _fetch(repo, "--depth=1", *filters, "origin", revision)
    actual = (
        _git(repo, "rev-parse", "FETCH_HEAD^{commit}", capture=True).strip().decode()
    )
    if actual != revision:
        raise ValueError(f"Expected Git commit {revision}, got {actual}")
    _export(repo, revision, paths, destination, fetch_blobs=True)
    if cache is not None:
        directory = repo / ".git/objects/pack"
        layers = [
            f"{pack.name}:application/x-git-packed-objects"
            for pack in sorted(directory.glob("*.pack"))
        ]
        if layers:
            try:
                cache.publish_missing(
                    reference,
                    directory,
                    layers,
                    artifact_type="application/vnd.aosstudio.git-source.v1",
                    source_url=url,
                )
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.CalledProcessError,
            ) as error:
                LOGGER.warning("Could not cache %s: %s", reference, error)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, help="Export from an existing repository offline"
    )
    parser.add_argument("url")
    parser.add_argument("revision")
    parser.add_argument("destination", type=Path)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.query
        or url.fragment
    ):
        parser.error("source must be a public HTTPS Git URL")
    if not re.fullmatch(r"[a-f0-9]{40}", args.revision):
        parser.error("revision must be a full Git commit SHA")
    destination: Path = args.destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    environ.update(
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
    )
    with TemporaryDirectory(prefix=".git-source-", dir=destination.parent) as temporary:
        work = Path(temporary)
        environ["GIT_INDEX_FILE"] = str(work / "index")
        source = work / "source"
        if args.reference:
            _export(
                args.reference.resolve(strict=True),
                args.revision,
                args.paths,
                source,
                fetch_blobs=False,
            )
        else:
            _export_online(args.url, args.revision, args.paths, work, source)
        if destination.exists():
            subprocess.run(
                ["cp", "-aT", "--reflink=auto", "--", source, destination], check=True
            )
        else:
            source.rename(destination)


if __name__ == "__main__":
    main()

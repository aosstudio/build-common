# SPDX-License-Identifier: Apache-2.0
"""Bundle relocatable host libraries for the Linux toolchain archives."""

import argparse
from collections import deque
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .elf import LOADERS, check_elf, elf_files, imports, system_libraries

TABLES = Path(__file__).resolve().parents[2] / "linux-runtime"


def _download(target: Path, url: str) -> None:
    """Cache distribution files by package filename, outside the verified OCI cache."""
    if target.is_file() and target.stat().st_size:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        download = Path(tmp) / target.name
        subprocess.run(
            [
                "curl",
                "--disable",
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--retry",
                "3",
                "-o",
                download,
                url,
            ],
            check=True,
        )
        download.replace(target)


def runtime_inputs(component: str, host: str, stage: Path, notices: Path) -> Path:
    """Collect the distribution packages and notices used by one component."""
    cache = Path("out/inputs/linux-runtime")
    packages = []
    for line in (TABLES / f"{host}.tsv").read_text().splitlines():
        remote, name, components = line.split("\t")
        if component in components.split(","):
            packages.append((remote, name))
    if not packages:
        raise ValueError(f"No Linux runtime for {component} {host}")
    musl = host.endswith("-musl")
    base = (
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/"
        if musl
        else "https://deb.debian.org/debian/"
    )
    names = {name for _, name in packages}
    downloads = [
        (cache / host / Path(remote).name, base + remote) for remote, _ in packages
    ]
    sources: dict[str, tuple[Path, list[str]]] = {}
    if musl:
        for line in (TABLES / "musl-notices.tsv").read_text().splitlines():
            project, archive, members = line.split("\t")
            if project in names:
                sources[project] = (cache / archive, members.split())
                downloads.append(
                    (
                        cache / archive,
                        "https://distfiles.alpinelinux.org/distfiles/v3.24/" + archive,
                    )
                )
        if names != set(sources):
            raise ValueError(f"Missing notices for {sorted(names - set(sources))}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = [pool.submit(_download, *args) for args in downloads]
        for task in pending:
            task.result()
    notices.mkdir(parents=True)
    for remote, _ in packages:
        package = cache / host / Path(remote).name
        if musl:
            subprocess.run(
                [
                    "tar",
                    "--warning=no-unknown-keyword",
                    "-xzf",
                    package,
                    "-C",
                    stage,
                    "usr/lib/",
                ],
                check=True,
            )
        else:
            subprocess.run(["dpkg-deb", "-x", package, stage], check=True)
    (notices / "packages.tsv").write_text(
        "".join("\t".join(row) + "\n" for row in packages)
    )
    (notices / "README.txt").write_text(
        "Runtime libraries from "
        + base
        + " (packages.tsv lists package paths and notice owners).\n"
        "AOSStudio adjusted the ELF library search paths for relocation.\n"
    )
    if musl:
        for project, (tarball, files) in sources.items():
            dest = notices / project
            dest.mkdir()
            subprocess.run(
                [
                    "tar",
                    "-xf",
                    tarball,
                    "-C",
                    dest,
                    "--strip-components=1",
                    *files,
                ],
                check=True,
            )
            if project == "libdrm":
                # Upstream supplies the license in the source header.
                source = dest / "xf86drm.c"
                text = source.read_text()
                (dest / "LICENSE").write_text(
                    text[: text.index("*/", text.index("Copyright")) + 2] + "\n"
                )
                source.unlink()
        return stage / "usr/lib"
    for name in sorted(names):
        doc = stage / "usr/share/doc" / name / "copyright"
        shutil.copyfile(doc, notices / (name + ".txt"))
    shutil.copytree("/usr/share/common-licenses", notices / "common-licenses")
    return stage / "usr/lib" / host


def bundle(
    root: Path,
    host: str,
    files: Iterable[Path],
    source: Path,
    private: Path,
    search_dirs: list[Path],
    extra: Iterable[str] = (),
) -> None:
    """Resolve direct imports separately for each object, including copied libraries."""
    queue = deque(files)
    system = system_libraries(host)
    private.mkdir(parents=True)

    def copy_library(name: str) -> None:
        target = private / name
        if target.exists():
            return
        path = source / name
        if name.startswith("libpulsecommon-"):
            path = source / "pulseaudio" / name
        shutil.copyfile(path, target)
        queue.append(target)

    for name in extra:
        copy_library(name)
    while queue:
        binary = queue.popleft()
        dynamic = subprocess.check_output(
            ["readelf", "-dW", binary], env=os.environ | {"LC_ALL": "C"}, text=True
        )
        needed, old = imports(dynamic)
        paths = []
        for entry in old:
            if entry == "$ORIGIN" or entry.startswith("$ORIGIN/"):
                directory = Path(entry.replace("$ORIGIN", str(binary.parent))).resolve()
                if directory.is_relative_to(root):
                    paths.append(directory)
        for name in needed:
            if name in system:
                continue
            if not name or "/" in name:
                raise ValueError(f"Invalid import in {binary}: {name}")
            for directory in (*paths, binary.parent, *search_dirs, private):
                if (directory / name).is_file():
                    break
            else:
                copy_library(name)
                directory = private
            if directory not in paths:
                paths.append(directory)
        search = []
        for path in paths:
            rel = os.path.relpath(path, binary.parent)
            search.append("$ORIGIN" if rel == "." else "$ORIGIN/" + rel)
        if search != old:
            subprocess.run(
                ["patchelf", "--set-rpath", ":".join(search), binary], check=True
            )


def install(
    component: str,
    root: Path,
    host: str,
    files: Iterable[Path],
    extra: Iterable[str] = (),
) -> None:
    lib = root / "lib"
    notices = (
        root
        / (
            "share/licenses"
            if component in {"clang-tools", "lldb"}
            else "legal"
            if component == "jdk"
            else "license"
        )
        / "linux-runtime"
    )
    with TemporaryDirectory(dir=root.parent, prefix="runtime.") as tmp:
        source = runtime_inputs(component, host, Path(tmp), notices)
        java = root / "jbr/lib" if component == "studio" else lib
        bundle(
            root,
            host,
            files,
            source,
            lib / "runtime",
            [lib, java, java / "server"],
            extra,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "verify"])
    parser.add_argument("component", choices=["clang-tools", "lldb", "jdk"])
    parser.add_argument("host", choices=LOADERS)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    files = elf_files(root)
    if args.action == "install":
        install(args.component, root, args.host, files)
    else:
        check_elf(root, args.host, files)

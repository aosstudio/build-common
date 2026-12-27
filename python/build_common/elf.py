# SPDX-License-Identifier: Apache-2.0
"""Check Linux host ELF dependencies without relying on a developer's system libraries."""

import argparse
from collections import deque
from collections.abc import Iterable, Iterator
import os
from pathlib import Path
import re
import subprocess

from .native import LOADERS as LOADERS, foreign_targets, ndk_stub_path

HOST_SYSTEMD = {"libsystemd.so.0", "libudev.so.1"}


def system_libraries(host: str) -> set[str]:
    if host.endswith("-musl"):
        return {f"libc.musl-{host.split('-')[0]}.so.1"}
    return {
        Path(LOADERS[host]).name,
        *HOST_SYSTEMD,
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "libresolv.so.2",
        "libutil.so.1",
    }


def elf_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as stream:
                magic = stream.read(4)
                if magic == b"\x7fELF":
                    yield path
                else:
                    try:
                        targets = foreign_targets(stream, magic)
                    except ValueError as error:
                        raise ValueError(f"{path}: {error}") from error
                    if targets:
                        raise ValueError(
                            f"Unexpected {sorted(targets)} in Linux package: {path}"
                        )


def imports(dynamic: str) -> tuple[list[str], list[str]]:
    needed = re.findall(r"\(NEEDED\).*?\[(.*?)\]", dynamic)
    paths = re.search(r"\(RUNPATH\).*?\[(.*?)\]", dynamic) or re.search(
        r"\(RPATH\).*?\[(.*?)\]", dynamic
    )
    return needed, paths[1].split(":") if paths else []


def _check_versions(binary: Path, host: str, elf: str) -> None:
    # Only imported versions constrain the host, not versions the library defines.
    if host.endswith("-musl") and "Shared library: [libc.so.6]" in elf:
        raise ValueError(f"glibc dependency libc.so.6 in the musl package: {binary}")
    provider = ""
    for line in elf.partition("Version needs section")[2].splitlines():
        if dependency := re.search(r"\bFile: (\S+)\s+Cnt:", line):
            provider = dependency[1]
        version = re.search(r"\bName: (GLIBC_\S+)", line)
        if not version:
            continue
        if host.endswith("-musl"):
            # Alpine's AArch64 libgcc versions its unwind symbols this way.
            if host == "aarch64-linux-musl" and (provider, version[1]) == (
                "libgcc_s.so.1",
                "GLIBC_2.0",
            ):
                continue
            raise ValueError(f"{binary} requires {version[1]} from {provider} on musl")
        if match := re.match(r"GLIBC_(\d+)\.(\d+)", version[1]):
            if (int(match[1]), int(match[2])) > (2, 38):
                raise ValueError(f"{binary} requires {version[1]}, above glibc 2.38")


def _dependencies(
    root: Path, binary: Path, elf: str, system: set[str]
) -> Iterator[Path]:
    needed, paths = imports(elf)
    directories = []
    for entry in paths:
        if entry != "$ORIGIN" and not entry.startswith("$ORIGIN/"):
            raise ValueError(f"Non-relative search path in {binary}: {entry}")
        directory = Path(entry.replace("$ORIGIN", str(binary.parent))).resolve()
        if not directory.is_relative_to(root):
            raise ValueError(f"Search path escapes the package in {binary}: {entry}")
        directories.append(directory)
    for name in needed:
        if name in system:
            continue
        if "/" in name:
            raise ValueError(f"Non-portable dependency in {binary}: {name}")
        for directory in directories:
            library = directory / name
            if library.is_file():
                if not library.resolve().is_relative_to(root):
                    raise ValueError(f"{binary} loads {name} from outside the package")
                yield library
                break
        else:
            raise ValueError(f"{binary} cannot load {name} from the package")


def _android_target(relative: Path, elf: str) -> bool:
    if re.search(r"^\s*Android\s+0x[0-9a-fA-F]+\s+NT_VERSION\b", elf, re.M):
        return True
    if not ndk_stub_path(relative):
        return False
    if relative.suffix == ".o":
        return bool(re.search(r"Type:\s+REL\b", elf))
    return (
        relative.suffix == ".so"
        and bool(re.search(r"Type:\s+DYN\b", elf))
        and "Requesting program interpreter:" not in elf
        and "(NEEDED)" not in elf
    )


def _check_host(binary: Path, host: str, elf: str) -> None:
    machine = (
        "AArch64" if host.startswith("aarch64-") else "Advanced Micro Devices X86-64"
    )
    if not re.search(
        r"Machine:\s+" + re.escape(machine) + r"\s*$", elf, re.M
    ) or not re.search(r"Class:\s+ELF64\b", elf):
        raise ValueError(f"Unexpected host architecture for {binary} (expected {host})")
    _check_versions(binary, host, elf)
    soname = re.search(r"\(SONAME\).*?\[(.*?)\]", elf)
    if host.endswith("-gnu") and (
        binary.name in HOST_SYSTEMD or (soname and soname[1] in HOST_SYSTEMD)
    ):
        raise ValueError(f"Host systemd library bundled in package: {binary}")
    if "Requesting program interpreter:" in elf and (
        f"[Requesting program interpreter: {LOADERS[host]}]" not in elf
    ):
        raise ValueError(f"Unexpected ELF interpreter for {binary} (expected {host})")


def check_elf(root: Path, host: str, files: Iterable[Path]) -> None:
    """Audit the entire package. Explicit inputs must always be host files."""
    root = root.resolve()
    loader = LOADERS[host]
    system = system_libraries(host)
    required_files = {path.resolve(strict=True) for path in files}
    if not required_files:
        raise ValueError(f"No host ELF files in {root}")
    pending = deque(sorted(required_files))
    pending.extend(path for path in elf_files(root) if path not in required_files)
    programs = []
    errors: dict[Path, str] = {}
    dependencies: dict[Path, list[Path]] = {}
    while pending:
        binary = pending.popleft().resolve(strict=True)
        if binary in dependencies or binary in errors:
            continue
        if not binary.is_relative_to(root):
            raise ValueError(f"ELF file outside {root}: {binary}")
        elf = subprocess.check_output(
            ["readelf", "-hldVnW", binary], text=True, env=os.environ | {"LC_ALL": "C"}
        )
        if _android_target(binary.relative_to(root), elf):
            if binary in required_files:
                errors[binary] = f"Android binary used as a host file: {binary}"
            continue
        try:
            _check_host(binary, host, elf)
            dependencies[binary] = list(_dependencies(root, binary, elf, system))
        except ValueError as error:
            errors[binary] = str(error)
            continue
        for library in dependencies[binary]:
            target = library.resolve()
            if target not in required_files:
                required_files.add(target)
                pending.append(target)
        if "Requesting program interpreter:" in elf:
            programs.append(binary)
    if errors:
        raise ValueError("\n".join(errors.values()))

    for binary in programs:
        # The host's libsystemd and libudev may load additional system libraries.
        # Enforce private resolution for every import made by the package itself.
        required: set[Path] = set()
        pending.extend(dependencies[binary])
        while pending:
            library = pending.popleft()
            if library not in required:
                required.add(library)
                pending.extend(dependencies[library.resolve()])
        private = {library.name for library in required}
        listing = subprocess.check_output([loader, "--list", binary], text=True)
        for name, location in re.findall(r"(\S+) => (.+?) \(0x", listing):
            if name in private and not Path(location).resolve().is_relative_to(root):
                raise ValueError(f"{binary} uses system {name} at {location}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=LOADERS)
    parser.add_argument("root", type=Path)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    check_elf(args.root, args.host, args.files)

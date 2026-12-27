# SPDX-License-Identifier: Apache-2.0
"""Inspect loose host binaries by content, including tools without file extensions."""

import argparse
from collections.abc import Iterable
from pathlib import Path
import re
import struct
from typing import BinaryIO

LOADERS = {
    "x86_64-linux-gnu": "/lib64/ld-linux-x86-64.so.2",
    "x86_64-linux-musl": "/lib/ld-musl-x86_64.so.1",
    "aarch64-linux-gnu": "/lib/ld-linux-aarch64.so.1",
    "aarch64-linux-musl": "/lib/ld-musl-aarch64.so.1",
}

HOSTS = (*LOADERS, "aarch64-macos", "x86_64-macos", "aarch64-windows", "x86_64-windows")
MACH = {0x1000007: "x86_64", 0x100000C: "aarch64"}
PE = {0x8664: "x86_64", 0xAA64: "aarch64"}


def _read(stream: BinaryIO, offset: int, size: int) -> bytes:
    if offset < 0 or offset > 2**63 - 1 or size > 1024 * 1024:
        raise ValueError("Invalid header offset or size")
    stream.seek(offset)
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Truncated binary")
    return data


def _macho(stream: BinaryIO, offset: int) -> str:
    magic, cpu = struct.unpack("<II", _read(stream, offset, 8))
    if magic != 0xFEEDFACF or cpu not in MACH:
        raise ValueError("Unsupported Mach-O architecture")
    return MACH[cpu]


def _slices(stream: BinaryIO, magic: bytes) -> set[str]:
    wide = magic[3] == 0xBF
    count = int.from_bytes(_read(stream, 4, 4), "big")
    # Java class files have the same CAFEBABE magic followed by minor/major.
    if not wide and count >= 45:
        return set()
    if not 1 <= count <= 32:
        raise ValueError("Invalid Mach-O slice count")
    result = set()
    for index in range(count):
        entry = 8 + index * (32 if wide else 20)
        cpu = int.from_bytes(_read(stream, entry, 4), "big")
        offset = int.from_bytes(_read(stream, entry + 8, 8 if wide else 4), "big")
        arch = _macho(stream, offset)
        if arch != MACH.get(cpu) or arch in result:
            raise ValueError("Inconsistent Mach-O slice table")
        result.add(arch)
    return result


def ndk_stub_path(path: Path) -> bool:
    """Only Android API sysroots contain unmarked crt objects and linker stubs."""
    return bool(
        re.search(
            r"(?:^|/)sysroot/usr/lib/[^/]+-linux-android(?:eabi)?/[0-9]+/[^/]+$",
            path.as_posix(),
        )
    )


def _elf(stream: BinaryIO, host: str, required: bool) -> set[str]:
    # Only Linux verification invokes readelf. Walk the little-endian program
    # headers here so Windows and macOS can recognize Android device payloads.
    header = _read(stream, 0, 52)
    wide = header[4] == 2
    if header[4] not in (1, 2) or header[5] != 1:
        raise ValueError("Unsupported ELF encoding")
    machine = int.from_bytes(header[18:20], "little")
    arch = {62: "x86_64", 183: "aarch64"}.get(machine)
    start = int.from_bytes(header[32:40] if wide else header[28:32], "little")
    stride, count = struct.unpack("<HH", _read(stream, 54 if wide else 42, 4))
    path = Path(stream.name)
    stub = ndk_stub_path(path)
    etype = int.from_bytes(header[16:18], "little")
    interp = b""
    needed = False
    for i in range(count):
        ph = _read(stream, start + i * stride, 56 if wide else 32)
        kind = int.from_bytes(ph[:4], "little")
        offset = int.from_bytes(ph[8:16] if wide else ph[4:8], "little")
        size = int.from_bytes(ph[32:40] if wide else ph[16:20], "little")
        if stub and kind == 2:  # PT_DYNAMIC
            entry = struct.Struct("<QQ" if wide else "<II")
            if size % entry.size:
                raise ValueError("Invalid ELF dynamic table")
            for tag, _ in entry.iter_unpack(_read(stream, offset, size)):
                if tag == 0:
                    break
                if tag == 1:  # DT_NEEDED
                    needed = True
                    break
        if kind == 3:  # PT_INTERP
            interp = _read(stream, offset, min(size, 512)).rstrip(b"\0")
        if kind == 4:  # PT_NOTE
            end = offset + size
            while offset + 12 <= end:
                namesz, descsz, note = struct.unpack("<III", _read(stream, offset, 12))
                if (
                    namesz == 8
                    and note == 1
                    and descsz >= 4
                    and offset + 20 + descsz <= end
                    and _read(stream, offset + 12, 8) == b"Android\0"
                ):
                    if required:
                        raise ValueError("Android device binary at a host path")
                    return set()
                offset += 12 + ((namesz + 3) & ~3) + ((descsz + 3) & ~3)
    if stub and (
        (path.suffix == ".o" and etype == 1)
        or (path.suffix == ".so" and etype == 3 and not interp and not needed)
    ):
        if required:
            raise ValueError("Android sysroot input at a host path")
        return set()
    if host not in LOADERS or not wide or not arch:
        raise ValueError(f"Unexpected ELF (machine {machine})")
    if interp and interp != LOADERS[host].encode():
        raise ValueError(f"Unexpected ELF interpreter {interp!r}")
    return {arch + "-linux"}


def _targets(stream: BinaryIO, host: str, required: bool) -> set[str]:
    magic = stream.read(4)
    if magic == b"\x7fELF":
        return _elf(stream, host, required)
    return foreign_targets(stream, magic)


def foreign_targets(stream: BinaryIO, magic: bytes) -> set[str]:
    """Identify PE and Mach-O images in any package, including Linux trees."""
    if magic[:2] == b"MZ":
        offset = int.from_bytes(_read(stream, 60, 4), "little")
        signature, cpu = struct.unpack("<4sH", _read(stream, offset, 6))
        if signature != b"PE\0\0" or cpu not in PE:
            raise ValueError(f"Invalid or unsupported PE (machine 0x{cpu:x})")
        return {PE[cpu] + "-windows"}
    if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        # CPack embeds this PowerPC/i386 launcher in generated packages.
        # It is a template for the target, never a program for the host.
        if (
            Path(stream.name).match("Modules/Internal/CPack/CPack.OSXScriptLauncher.in")
            and _read(stream, 4, 8) == struct.pack(">II", 2, 18)
            and _read(stream, 28, 4) == struct.pack(">I", 7)
        ):
            return set()
        return {arch + "-macos" for arch in _slices(stream, magic)}
    if magic in (
        b"\xcf\xfa\xed\xfe",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
    ):
        return {_macho(stream, 0) + "-macos"}
    return set()


def check_native(root: Path, host: str, files: Iterable[Path] = ()) -> None:
    """Check the format and architecture of package files without running them."""
    if host not in HOSTS:
        raise ValueError(f"Unknown host: {host}")
    root = root.resolve(strict=True)
    expected = host.rsplit("-", 1)[0] if host in LOADERS else host
    required = {p.resolve() for p in files}
    errors = []
    found = False
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        mandatory = path in required
        required.discard(path)
        try:
            with path.open("rb") as stream:
                targets = _targets(stream, host, mandatory)
            if not targets and not mandatory:
                continue
            if expected not in targets:
                raise ValueError(
                    "Found " + (", ".join(sorted(targets)) or "no native binary")
                )
            found = True
        except ValueError as error:
            errors.append(f"{path}: {error} (expected {host})")
    if required:
        errors.append(f"Missing or external host files: {sorted(required)}")
    if errors:
        raise ValueError("\n".join(errors))
    if not found:
        raise ValueError(f"No native host binaries in {root}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=HOSTS)
    parser.add_argument("root", type=Path)
    parser.add_argument("files", type=Path, nargs="*")
    args = parser.parse_args()
    try:
        check_native(args.root, args.host, args.files)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")

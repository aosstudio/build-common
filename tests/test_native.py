# SPDX-License-Identifier: Apache-2.0
"""Regression coverage for tools carried over from a shared IDE image."""

from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory
import unittest

from build_common.native import check_native


def pe(machine: int) -> bytes:
    return b"MZ".ljust(60, b"\0") + pack("<I4sH", 64, b"PE\0\0", machine)


def macho(cpu: int) -> bytes:
    return pack("<IIIIIIII", 0xFEEDFACF, cpu, 0, 2, 0, 0, 0, 0)


class NativeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.resources = self.root / "plugins/android/resources"
        self.resources.mkdir(parents=True)
        self.launcher = self.root / "launcher"

    def test_shared_linux_tools_are_not_windows_or_macos_binaries(self) -> None:
        elf = pack(
            "<16sHHIQQQIHHHHHH",
            b"\x7fELF\2\1\1",
            2,
            62,
            1,
            0,
            64,
            0,
            0,
            64,
            56,
            0,
            0,
            0,
            0,
        )
        for tool in ("traceconv", "trace_processor_daemon"):
            (self.resources / tool).write_bytes(elf)
        for host, launcher in (
            ("x86_64-windows", pe(0x8664)),
            ("aarch64-macos", macho(0x100000C)),
        ):
            with self.subTest(host=host):
                self.launcher.write_bytes(launcher)
                with self.assertRaises(ValueError) as failure:
                    check_native(self.root, host, [self.launcher])
                for tool in ("traceconv", "trace_processor_daemon"):
                    self.assertIn(tool, str(failure.exception))

    def test_arm_windows_requires_native_executables(self) -> None:
        self.launcher.write_bytes(pe(0xAA64))
        helper = self.resources / "traceconv.exe"
        helper.write_bytes(pe(0x8664))
        with self.assertRaisesRegex(ValueError, "traceconv.exe"):
            check_native(self.root, "aarch64-windows")
        helper.write_bytes(pe(0xAA64))
        check_native(self.root, "aarch64-windows", [helper])
        helper.write_text("missing binary")
        with self.assertRaisesRegex(ValueError, "traceconv.exe"):
            check_native(self.root, "aarch64-windows", [helper])

    def test_universal_binary_requires_real_matching_slices(self) -> None:
        (self.root / "Main.class").write_bytes(pack(">IHH", 0xCAFEBABE, 0, 65))
        intel, arm = 0x1000007, 0x100000C
        header = (
            pack(">II", 0xCAFEBABE, 2)
            + pack(">5I", intel, 0, 48, 32, 0)
            + pack(">5I", arm, 0, 80, 32, 0)
        )
        self.launcher.write_bytes(header + macho(intel) + macho(arm))
        for arch in ("x86_64", "aarch64"):
            check_native(self.root, arch + "-macos")
        self.launcher.write_bytes(header + macho(intel) + macho(intel))
        with self.assertRaisesRegex(ValueError, "launcher"):
            check_native(self.root, "aarch64-macos")

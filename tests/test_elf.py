# SPDX-License-Identifier: Apache-2.0
"""Check real loader behavior after relocating a tool with a private dependency chain."""

import os
from pathlib import Path
import platform
import shutil
from struct import pack
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_common.elf import check_elf
from build_common.linux_runtime import bundle


@unittest.skipUnless(platform.system() == "Linux", "requires a Linux host compiler")
class ElfTest(unittest.TestCase):
    def setUp(self) -> None:
        work = Path(self.enterContext(TemporaryDirectory()))
        arch = platform.machine()
        self.root = work / "relocated SDK"
        lib = work / "lib"
        lib.mkdir()

        def compile_c(output: str, source: str, *flags: str) -> None:
            subprocess.run(
                ["cc", "-x", "c", "-", "-o", output, "-L.", *flags],
                cwd=lib,
                input=source,
                text=True,
                check=True,
            )

        compile_c("libleaf.so", "int leaf(void) { return 0; }", "-shared", "-fPIC")
        compile_c(
            "libmiddle.so",
            "int leaf(void); int middle(void) { return leaf(); }",
            "-shared",
            "-fPIC",
            "-lleaf",
            "-Wl,--enable-new-dtags,-rpath,$ORIGIN",
        )
        compile_c(
            "tool",
            "int middle(void); int main(void) { return middle(); }",
            "-lmiddle",
            "-Wl,--enable-new-dtags,-rpath,$ORIGIN",
            "-Wl,-rpath-link,.",
        )
        lib.rename(self.root)
        self.tool = self.root / "tool"
        headers = subprocess.check_output(["readelf", "-lW", self.tool], text=True)
        libc = "musl" if "ld-musl-" in headers else "gnu"
        self.host = f"{arch}-linux-{libc}"

    def test_unlisted_plugin_tools_must_match_the_host(self) -> None:
        plugins = self.root / "plugins" / "tools"
        plugins.mkdir(parents=True)
        foreign = bytearray(self.tool.read_bytes())
        # Change ELF e_machine to the other supported architecture.
        foreign[18:20] = (183 if platform.machine() == "x86_64" else 62).to_bytes(
            2, "little"
        )
        (plugins / "converter").write_bytes(foreign)
        subprocess.run(
            [
                "cc",
                "-x",
                "c",
                "-",
                "-Wl,--dynamic-linker=/wrong/ld.so",
                "-o",
                plugins / "daemon",
            ],
            input=b"int main(void) { return 0; }",
            check=True,
        )
        with self.assertRaises(ValueError) as result:
            check_elf(self.root, self.host, [self.tool])
        self.assertIn("converter", str(result.exception))
        self.assertIn("daemon", str(result.exception))

    def test_android_payload_cannot_replace_a_host_dependency(self) -> None:
        note = self.root.parent / "android.note"
        note.write_bytes(pack("<III8sI", 8, 4, 1, b"Android", 28))
        device = self.root / "device.so"
        subprocess.run(
            [
                "objcopy",
                "--add-section",
                f".note.android.ident={note}",
                self.root / "libleaf.so",
                device,
            ],
            check=True,
        )
        # The device may share the host CPU. Its ABI is still Android.
        check_elf(self.root, self.host, [self.tool])
        device.replace(self.root / "libleaf.so")
        with self.assertRaisesRegex(ValueError, "libleaf"):
            check_elf(self.root, self.host, [self.tool])

    @unittest.skipUnless(shutil.which("patchelf"), "requires patchelf")
    def test_relocated_tool_loads_both_levels_of_private_libraries(self) -> None:
        source = self.root.parent / "inputs"
        source.mkdir()
        for library in self.root.glob("*.so"):
            library.rename(source / library.name)
        bundle(self.root, self.host, [self.tool], source, self.root / "lib", [])
        moved = self.root.rename(self.root.parent / "new location")
        shutil.rmtree(source)
        check_elf(moved, self.host, [moved / "tool"])
        subprocess.run([moved / "tool"], check=True)

    def test_indirect_dependency_must_stay_inside_package(self) -> None:
        check_elf(self.root, self.host, [self.tool])
        leaf = self.root / "libleaf.so"
        outside = leaf.rename(self.root.parent / leaf.name)
        leaf.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "libleaf"):
            check_elf(self.root, self.host, [self.tool])

    def test_rejects_renamed_systemd_libraries(self) -> None:
        if not self.host.endswith("-gnu"):
            self.skipTest("systemd is a glibc host dependency")
        library = self.root / "renamed.so"
        for name in ("libsystemd.so.0", "libudev.so.1"):
            with self.subTest(name=name):
                subprocess.run(
                    [
                        "cc",
                        "-x",
                        "c",
                        "-",
                        "-shared",
                        f"-Wl,-soname,{name}",
                        "-o",
                        library,
                    ],
                    input=b"int sample(void) { return 0; }",
                    check=True,
                )
                with self.assertRaisesRegex(ValueError, "systemd"):
                    check_elf(self.root, self.host, [library])

    def test_rejects_external_copy_selected_by_loader(self) -> None:
        shutil.copyfile(self.root / "libleaf.so", self.root.parent / "libleaf.so")
        with patch.dict(os.environ, LD_LIBRARY_PATH=str(self.root.parent)):
            with self.assertRaisesRegex(ValueError, "libleaf"):
                check_elf(self.root, self.host, [self.tool])

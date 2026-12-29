# SPDX-License-Identifier: Apache-2.0
"""Exercise publication against an in-memory GitHub Release."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from build_common.publish_versioned import publish


class PublicationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(
            patch.dict(
                os.environ,
                GH_TOKEN="fixture",
                GITHUB_REPOSITORY="example/tools",
                GITHUB_SHA="a" * 40,
            )
        )
        client = self.enterContext(patch("build_common.releases.subprocess"))
        client.run.side_effect = self.request
        self.release: dict[str, Any] = {}
        self.assets: list[dict[str, Any]] = []
        self.nightly: list[dict[str, Any]] = []
        self.content: dict[int, bytes] = {}
        self.downloads: list[int] = []
        self.tag_sha = ""
        self.writes: list[str] = []
        self.interrupt = ""

    def request(
        self, cmd: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        url = urlsplit(cmd[-1])
        result: object
        if cmd[0] == "curl":
            self.assertEqual(url.path, "/repos/example/tools/releases/1/assets")
            fields = parse_qs(url.query)
            name = fields["name"][0]
            if name == self.interrupt:
                return subprocess.CompletedProcess(cmd, 1, "", "upload interrupted")
            data = Path(cmd[cmd.index("--upload-file") + 1]).read_bytes()
            self.writes.append(name)
            result = dict(
                id=len(self.assets) + 1,
                name=name,
                state="uploaded",
                size=len(data),
                digest="sha256:" + sha256(data).hexdigest(),
            )
            self.assets.append(result)
        elif "--method" in cmd:
            method = cmd[cmd.index("--method") + 1]
            self.writes.append(method)
            changes = dict(arg.split("=", 1) for arg in cmd if "=" in arg)
            if method == "POST":
                self.assertEqual(changes["draft"], "true")
                self.release = dict(changes, id=1, draft=True, prerelease=False)
            else:
                self.assertEqual(method, "PATCH")
                self.assertTrue(self.release["draft"])
                self.assertEqual(changes["draft"], "false")
                self.release.update(body=changes["body"], draft=False)
                self.tag_sha = self.release["target_commitish"]
            result = self.release
        elif url.path.endswith("/releases/tags/latest"):
            result = dict(id=2, tag_name="latest", draft=False, prerelease=True)
        elif url.path.endswith("/releases/2/assets"):
            result = [self.nightly[:1], self.nightly[1:]]
        elif "/releases/assets/" in url.path:
            asset_id = int(url.path.split("/")[-1])
            self.downloads.append(asset_id)
            kwargs["stdout"].write(self.content[asset_id])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        elif "/git/ref/tags/" in url.path:
            if not self.tag_sha:
                return subprocess.CompletedProcess(cmd, 1, "", "Not Found (HTTP 404)")
            self.assertEqual(unquote(url.path.split("/")[-1]), self.release["tag_name"])
            result = {"object": {"type": "commit", "sha": self.tag_sha}}
        elif url.path.endswith("/releases"):
            result = [[{"tag_name": "latest"}], [self.release] if self.release else []]
        else:
            self.assertTrue(url.path.endswith("/releases/1/assets"))
            result = [self.assets[:1], self.assets[1:]]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(result), "")

    def file(self, name: str, data: bytes = b"") -> str:
        data = data or name.encode()
        asset_id = 100 + len(self.nightly)
        self.content[asset_id] = data
        self.nightly.append(
            dict(
                id=asset_id,
                name=name,
                size=len(data),
                state="uploaded",
                digest="sha256:" + sha256(data).hexdigest(),
            )
        )
        return name

    def test_select_exact_version_and_verify_bytes_before_upload(self) -> None:
        self.file("cmake-3.22.1.zip")
        selected = self.file("cmake-3.31.6.zip", b"verified")
        self.content[101] = b"modified"
        with self.assertRaises(ValueError):
            publish("3.31.6", "1", "", [selected])
        self.assertTrue(self.release["draft"])
        self.assertEqual(self.assets, [])
        self.content[101] = b"verified"
        publish("3.31.6", "1", "", [selected])
        self.assertEqual(self.downloads, [101, 101])
        self.assertEqual([a["name"] for a in self.assets], [selected])
        self.assertEqual(self.assets[0]["digest"], self.nightly[1]["digest"])

    def test_wrong_package_version_blocks_the_whole_batch_before_writes(self) -> None:
        first = self.file("linux.zip", b"1.0")
        second = self.file("macos.zip", b"0.9")
        directory = self.enterContext(TemporaryDirectory())
        verifier = Path(directory) / "check version"
        verifier.write_text('#!/bin/sh\ntest -z "$GH_TOKEN" && grep -Fxq 1.0 "$1"\n')
        verifier.chmod(0o755)
        with self.assertRaises(subprocess.CalledProcessError):
            publish("1.0", "1", "", [first, second], str(verifier))
        self.assertEqual(self.writes, [])
        self.nightly.pop()
        self.file(second, b"1.0")
        self.downloads.clear()
        publish("1.0", "1", "", [first, second], str(verifier))
        self.assertEqual(self.downloads, [100, 101])
        self.assertEqual(self.writes, ["POST", first, second, "PATCH"])

    def test_incomplete_or_ambiguous_batch_cannot_create_release(self) -> None:
        name = self.file("sdk.zip")
        for batch in ([name, name], [name, "missing.zip"], ["*.zip"]):
            with self.assertRaises(ValueError):
                publish("1", "1", "", batch)
        self.nightly[0]["digest"] = None
        with self.assertRaises(ValueError):
            publish("1", "1", "", [name])
        self.assertEqual(self.writes, [])

    def test_corrupt_upload_cannot_publish_even_on_retry(self) -> None:
        archive = self.file("sdk.zip")
        with patch.object(Path, "read_bytes", return_value=b"corrupt"):
            with self.assertRaises(ValueError):
                publish("1", "1", "source", [archive])
        self.assertTrue(self.release["draft"])
        self.writes.clear()
        with self.assertRaises(ValueError):
            publish("1", "1", "source", [archive])
        self.assertEqual(self.writes, [])

    def test_append_retains_original_tag_and_skips_matching_files(self) -> None:
        common = self.file("stubs.jar")
        tools = [self.file(f"{tool}-linux.tar.gz") for tool in ("clang", "lldb")]
        publish("21+2", "1", "source", [common])
        self.assertEqual(self.release["tag_name"], "v21+2-1")
        self.assertEqual(self.release["body"], "source")
        self.writes.clear()
        os.environ["GITHUB_SHA"] = "b" * 40
        publish("21+2", "1", "source", [common, *tools])
        publish("21+2", "1", "source", [*tools, common])
        self.assertEqual(self.writes, tools)
        self.assertEqual(self.downloads, [100, 101, 102])
        self.assertEqual(self.tag_sha, "a" * 40)

    def test_late_conflict_prevents_every_upload(self) -> None:
        old, new = self.file("sdk.zip"), self.file("extra.zip")
        publish("1", "1", "source", [old])
        self.writes.clear()
        self.nightly[0]["digest"] = "sha256:" + sha256(b"changed").hexdigest()
        with self.assertRaises(ValueError):
            publish("1", "1", "source", [new, old])
        with self.assertRaises(ValueError):
            publish("1", "1", "other source", [new])
        self.tag_sha = "b" * 40
        with self.assertRaises(ValueError):
            publish("1", "1", "source", [new])
        self.assertEqual(self.writes, [])

    def test_interrupted_draft_requires_the_complete_original_batch(self) -> None:
        first, second = self.file("platform.zip"), self.file("stubs.jar")
        self.interrupt = second
        with self.assertRaises(RuntimeError):
            publish("37", "1", "source", [first, second])
        self.assertTrue(self.release["draft"])
        self.interrupt = ""
        self.writes.clear()
        with self.assertRaises(ValueError):
            publish("37", "1", "source", [first])
        publish("37", "1", "source", [second, first])
        self.assertEqual(self.writes, [second, "PATCH"])
        self.assertFalse(self.release["draft"])

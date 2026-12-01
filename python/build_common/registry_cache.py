# SPDX-License-Identifier: Apache-2.0
"""Resolve, restore and populate OCI input caches through ORAS."""

import json
from pathlib import Path
import re
import subprocess
from typing import cast


class RegistryCache:
    def __init__(self, auth: list[str], *, password: str | None = None) -> None:
        self.auth = auth
        self.password = password

    def resolve(self, reference: str) -> str | None:
        result = subprocess.run(
            ["oras", "manifest", "fetch", "--descriptor", *self.auth, reference],
            input=self.password,
            text=True,
            capture_output=True,
        )
        if result.returncode:
            failure = result.stderr.strip()
            if failure.casefold().endswith(": not found") or re.search(
                r"\b(?:MANIFEST_UNKNOWN|NAME_UNKNOWN)\b", failure, re.IGNORECASE
            ):
                return None
            raise RuntimeError(f"Could not look up {reference}: {failure}")
        digest = cast(object, json.loads(result.stdout).get("digest"))
        if not isinstance(digest, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", digest
        ):
            raise ValueError(f"Invalid manifest digest for {reference}: {digest}")
        return digest

    def pull(self, reference: str, destination: Path) -> None:
        print(f"Restore {reference}", flush=True)
        subprocess.run(
            ["oras", "pull", *self.auth, "--output", destination, reference],
            input=self.password,
            text=True,
            check=True,
        )

    def publish_missing(
        self,
        reference: str,
        directory: Path,
        layers: list[str],
        *,
        artifact_type: str,
        source_url: str,
    ) -> None:
        if self.resolve(reference) is not None:
            print(f"Reuse {reference} published by another job", flush=True)
            return
        print(f"Publish {reference}", flush=True)
        subprocess.run(
            [
                "oras",
                "push",
                *self.auth,
                "--artifact-type",
                artifact_type,
                "--annotation",
                f"org.opencontainers.image.source={source_url}",
                reference,
                *layers,
            ],
            cwd=directory,
            input=self.password,
            text=True,
            check=True,
        )

# SPDX-License-Identifier: Apache-2.0
"""Check SHA-256 values in JSON lock files."""

from argparse import ArgumentParser
import json
from pathlib import Path
import re


def check(value: object, path: str) -> None:
    if isinstance(value, dict):
        for key, entry in value.items():
            field = f"{path}.{key}"
            if key == "sha256" or key.endswith("_sha256"):
                if not isinstance(entry, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", entry
                ):
                    raise ValueError(
                        f"{field} must be 64 lowercase hexadecimal characters"
                    )
            else:
                check(entry, field)
    elif isinstance(value, list):
        for index, entry in enumerate(value):
            check(entry, f"{path}[{index}]")


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("locks", type=Path, nargs="+")
    args = parser.parse_args()
    for lock in args.locks:
        try:
            with lock.open(encoding="utf-8") as stream:
                check(json.load(stream), "$")
        except (OSError, ValueError) as error:
            parser.error(f"{lock}: {error}")


if __name__ == "__main__":
    main()

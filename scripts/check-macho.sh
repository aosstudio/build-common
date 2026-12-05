#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
export LC_ALL=C

if [[ $# -lt 3 || ! ${2:-} =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
    printf '%s\n' 'Usage: check-macho.sh ARCH MAX_MACOS_VERSION FILE...' >&2
    exit 2
fi

expected_arch=$1
max_version=$2
shift 2

for file in "$@"; do
    arch=$(xcrun lipo -archs "$file")
    build=$(xcrun vtool -show-build "$file")
    if [[ $arch != "$expected_arch" ]] ||
            ! awk -v max_version="$max_version" '
                BEGIN { split(max_version, maximum, ".") }
                $1 == "cmd" {
                    legacy_macos = ($2 == "LC_VERSION_MIN_MACOSX")
                    macos = 0
                }
                $1 == "platform" { macos = ($2 == "MACOS") }
                ((macos && $1 == "minos") || (legacy_macos && $1 == "version")) &&
                        $2 ~ /^[0-9]+\.[0-9]+(\.[0-9]+)?$/ {
                    split($2, version, ".")
                    for (i = 1; i <= 3; i++) {
                        difference = version[i] - maximum[i]
                        if (difference != 0) break
                    }
                    compatible = (difference <= 0)
                }
                END { exit !compatible }
            ' <<< "$build"; then
        printf 'Expected %s Mach-O with a macOS deployment target of %s or earlier in %s\n%s\n' \
            "$expected_arch" "$max_version" "$file" "$build" >&2
        exit 1
    fi
done

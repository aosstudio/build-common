#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
export LC_ALL=C

require_note=false
if [[ ${1:-} == --require-note ]]; then
    require_note=true
    shift
fi
if [[ $# == 0 || ( $require_note == true && ( $# != 1 || ! -f $1 ) ) ]]; then
    printf '%s\n' 'Usage: check-x86-64-baseline.sh PATH... or check-x86-64-baseline.sh --require-note FILE' >&2
    exit 2
fi

find -H "$@" -type f -print0 | while IFS= read -r -d '' file; do
    if ! IFS= read -r -N 4 magic < "$file" || [[ $magic != $'\x7fELF' ]]; then
        if [[ $require_note == true ]]; then
            printf 'Expected an ELF file: %s\n' "$file" >&2
            exit 1
        fi
        continue
    fi

    notes=$(readelf --notes -- "$file")
    if grep -Eq 'x86 ISA needed:.*x86-64-v[0-9]+' <<< "$notes"; then
        printf 'ELF requires a higher x86-64 ISA level: %s\n' "$file" >&2
        exit 1
    fi
    if [[ $require_note == true ]] &&
        ! grep -Exq '[[:space:]]*(Properties:[[:space:]]+)?x86 ISA needed: x86-64-baseline' <<< "$notes"; then
        printf 'ELF lacks the x86-64 baseline ISA note: %s\n' "$file" >&2
        exit 1
    fi
done

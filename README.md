# AOSStudio build tools

Shared build and release automation for AOSStudio component repositories, including verified downloads, Make checks, branch build caches, OCI input caches and Nightly publication.

On macOS, run `bash scripts/check-macho.sh arm64 12.0 path/to/binary` to verify a single-architecture Mach-O file and its minimum macOS version. Pass additional files to check them with the same architecture and version limit.

Licensed under the [Apache License 2.0](LICENSE).

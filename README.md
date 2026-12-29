# AOSStudio build tools

Shared build and release automation for AOSStudio component repositories, including verified downloads, Make checks, branch build caches, OCI input caches, Nightly builds and versioned releases.

Run `PYTHONPATH=python python3 -m build_common.native aarch64-windows /path/to/package /path/to/package/bin/tool.exe` to check an extracted package without executing it. Use an x86_64 or aarch64 host triplet ending in `-windows`, `-macos`, `-linux-gnu` or `-linux-musl`. The scan identifies loose PE, Mach-O and ELF binaries by content. Optional paths name required host binaries. Android device binaries are allowed only outside that required set. Use the platform checks below for deployment versions and Linux library resolution.

On macOS, run `bash scripts/check-macho.sh arm64 12.0 path/to/binary` to verify a single-architecture Mach-O file and its minimum macOS version. Pass additional files to check them with the same architecture and version limit.

On Linux, run `PYTHONPATH=python python3 -m build_common.elf x86_64-linux-gnu /path/to/sdk/platform-tools /path/to/sdk/platform-tools/adb` on the matching host with GNU readelf installed. Supply the extracted package root and one or more required host files. The checker also scans every loose ELF file under that root, including tools added by plugins. It checks the host ABI and glibc 2.38 limit and uses the host loader to catch libraries resolved outside the package.

The checker recognizes Android device binaries by their Android identification note and distinguishes NDK link stubs and startup objects in the Android API sysroot. Explicit host files and their dependencies always undergo host checks.

To bundle the Linux libraries for a staged toolchain, run `PYTHONPATH=python python3 -m build_common.linux_runtime install clang-tools x86_64-linux-gnu /path/to/stage` from this checkout. Substitute `lldb` or `jdk` for the other standalone packages. Run the same command with `verify` in place of `install` on the target host after extraction. Packaging needs Python 3.11 or later, GNU binutils, patchelf, curl, GNU tar and the corresponding decompressors. GNU targets also need dpkg-deb and Debian license texts.

The host tables under `linux-runtime` select packages by component. Each row records a repository path, notice owner and comma-separated component names. The installer downloads directly over HTTPS from the distribution mirrors and caches files by name. When updating the tables, verify packages against signed Debian or Alpine indexes. The GNU hosts use Debian Trixie and its LLVM backport. The host provides libc, the loader, libsystemd and libudev. The checker rejects bundled systemd libraries and verifies private resolution for the rest of each program’s dependency tree. For Alpine 3.24, check the archives and license paths in `musl-notices.tsv` against the corresponding Alpine source recipes. Review redistribution obligations when changing a library.

## Versioned releases

Use `actions/publish-versioned` from a pinned checkout in a trusted GitHub Actions job with `contents: write`. Serialize Nightly and versioned publication in the same concurrency group. Have the component workflow derive the expected filenames from its version lock and selected targets. Pass one exact Nightly filename per line, without paths or wildcards. The list can combine platform-independent files, multiple tools per host and Android target binaries.

```yaml
- uses: ./build-common/actions/publish-versioned
  if: github.ref == 'refs/heads/main' && inputs.build_revision != ''
  env:
    GH_TOKEN: ${{ github.token }}
  with:
    version: ${{ steps.metadata.outputs.version }}
    build_revision: ${{ inputs.build_revision }}
    notes: ${{ steps.metadata.outputs.notes }}
    assets: ${{ steps.metadata.outputs.assets }}
```

The action copies only the selected files from the `latest` tag. It checks each file’s size and SHA-256 before and after upload. The first batch creates `v<version>-<build_revision>`, starting at revision `1`. Supply stable release notes when source links are required. To resume an interrupted initial upload, rerun the same commit with the complete original batch.

For filenames that omit the version, set `verify_asset` to a trusted executable in the checkout. It receives the downloaded file path as its only argument and must leave the file unchanged. A nonzero exit stops publication before any draft creation or upload. Allow temporary space for all missing files. The action uploads the same verified downloads and skips files already present with matching size and digest.

Once published, a tag can receive missing files from later commits with the same source notes. Matching files are skipped. A changed file requires a new build revision.

Licensed under the [Apache License 2.0](LICENSE).

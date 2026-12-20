# AOSStudio build tools

Shared build and release automation for AOSStudio component repositories, including verified downloads, Make checks, branch build caches, OCI input caches, Nightly builds and versioned releases.

On macOS, run `bash scripts/check-macho.sh arm64 12.0 path/to/binary` to verify a single-architecture Mach-O file and its minimum macOS version. Pass additional files to check them with the same architecture and version limit.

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

Once published, a tag can receive missing files from later commits with the same source notes. Matching files are skipped. A changed file requires a new build revision.

Licensed under the [Apache License 2.0](LICENSE).

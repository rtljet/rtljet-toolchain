# RTLJet Toolchain

Curated, slim, user-space EDA + LLVM binary toolchain distributions for `rtljet` (`rtljet toolchain install`).

This repository contains **only** reproducible packaging scripts, clean-room smoke tests, and GitHub Actions workflows. Compiled binaries are published exclusively as GitHub Releases accompanied by `registry.json` and `SHA256SUMS.txt`.

## Supported Platforms & Contents

| Platform | Archive Format | Included Tools | Baseline |
| :--- | :--- | :--- | :--- |
| **`linux-x64`** | `.tar.xz` | `yosys` (with built-in `read_slang`), `yosys-abc`, `yosys-config`, `verilator`, `opt`, `llc`, `llvm-link`, `clang`, `llvm-nm` | Ubuntu 22.04 (`glibc 2.35`) clean-room verified |
| **`windows-x64`** | `.zip` | `yosys.exe` (with built-in `read_slang`), `yosys-abc.exe`, `verilator.exe` (full `--build` + VCD/FST), `g++.exe`, `gcc.exe`, `make.exe`, `ar.exe`, `nm.exe`, `opt.exe`, `llc.exe`, `llvm-link.exe`, `clang.exe`, `llvm-nm.exe` | Windows x64 (full B1+B2, DLL-isolated native `.exe` shims) |

- **Linux layout isolation**: OSS CAD Suite's private runtime libraries live under `opt/oss-cad-suite/` behind thin `bin/` wrappers, while LLVM binaries and libraries live at `bin/` and `lib/` — preventing private `glibc` collisions with host-linked LLVM binaries.
- **Windows layout isolation**: OSS CAD Suite (`opt/oss-cad-suite/`), LLVM (`opt/llvm/`), MSYS2 UCRT64 (`opt/ucrt64/`), and minimal POSIX make helpers (`opt/posix/`) each reside in isolated runtime directories behind native Win32 `.exe` shims in `bin/` — preventing MinGW/LLVM DLL conflicts and making compiled Verilator simulators (`V<top>.exe`) run standalone.
- **Security & Open-Source Compliance**: Every release includes `registry.json` (`schema_version: 1`) with pinned SHA-256 checksums, passes symlink-containment and clean-room synthesis/NVPTX64/Verilator smoke tests, embeds complete harvested third-party license texts and package SBOMs under `THIRD_PARTY_LICENSES/`, and publishes a companion `rtljet-toolchain-windows-x64-sources-<VERSION>.tar` archive (plus `SOURCES_MANIFEST.json`) containing the exact MSYS2 Corresponding Source (`*.src.tar.zst`) for all bundled GPL/LGPL components.

## Usage with `rtljet`

```bash
# Install directly from a release registry JSON URL
rtljet toolchain install --registry <RELEASE_REGISTRY_JSON_URL>

# Or install offline from a downloaded archive + pinned SHA-256
rtljet toolchain install \
  --from-archive rtljet-toolchain-linux-x64-<VERSION>.tar.xz \
  --sha256 <SHA256>
```

## Cutting a New Toolchain Release

1. Push this repository to `rtljet/rtljet-toolchain`.
2. Open **Actions -> Build & Release Toolchain -> Run workflow**.
3. Configure inputs:
   - `version`: Release tag (leave blank to default to UTC date `YYYY-MM-DD`).
   - `oss_cad_tag`: Upstream `YosysHQ/oss-cad-suite-build` tag (e.g. `latest` or `2026-12-25`).
   - `llvm_version`: Upstream `llvm/llvm-project` version (default `21.1.8`).
   - `publish_release`: Set `false` for a dry-run artifact build, or `true` to create the GitHub Release with `registry.json` and `SHA256SUMS.txt`.
4. If Cloudflare R2 secrets (`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `R2_PUBLIC_BASE_URL`) are configured, the release job automatically mirrors all binary archives, corresponding source bundles, `SOURCES_MANIFEST.json`, `SHA256SUMS.txt`, and CDN-rewritten `registry.json` to R2 and verifies HTTP 200 availability. To mirror an already-published GitHub Release without rebuilding, trigger **Actions -> Sync Release to Cloudflare R2**.
5. After publication, update `DEFAULT_TOOLCHAIN_VERSION` and pinned SHA-256 values in `rtljet`'s `src/rtljet/toolchain.py`.

## Licensing & Corresponding Source

The packaging scripts and workflows in this repository are licensed under [Apache-2.0](LICENSE).
Redistributed third-party binaries retain their respective upstream licenses; see [THIRD_PARTY_NOTICE.md](THIRD_PARTY_NOTICE.md).
Every GitHub Release ships complete harvested license texts inside each binary archive (`THIRD_PARTY_LICENSES/`) and publishes the exact corresponding MSYS2 source bundle (`rtljet-toolchain-windows-x64-sources-<VERSION>.tar`) alongside the binary assets to satisfy GPLv3/LGPL distribution obligations.

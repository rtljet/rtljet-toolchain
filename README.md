# RTLJet Toolchain

Curated, slim, user-space EDA + LLVM binary toolchain distributions for `rtljet` (`rtljet toolchain install`).

This repository contains **only** reproducible packaging scripts, clean-room smoke tests, and GitHub Actions workflows. Compiled binaries are published exclusively as GitHub Releases accompanied by `registry.json` and `SHA256SUMS.txt`.

## Supported Platforms & Contents

| Platform | Archive Format | Included Tools | Baseline |
| :--- | :--- | :--- | :--- |
| **`linux-x64`** | `.tar.xz` | `yosys` (with built-in `read_slang`), `yosys-abc`, `yosys-config`, `verilator`, `opt`, `llc`, `llvm-link`, `clang`, `llvm-nm` | Ubuntu 22.04 (`glibc 2.35`) clean-room verified |
| **`windows-x64`** | `.zip` | `yosys.exe` (with built-in `read_slang`), `yosys-abc.exe`, `opt.exe`, `llc.exe`, `llvm-link.exe`, `clang.exe` | Windows x64 (self-contained DLLs in `bin/`) |

- **Linux layout isolation**: OSS CAD Suite's private runtime libraries live under `opt/oss-cad-suite/` behind thin `bin/` wrappers, while LLVM binaries and libraries live at `bin/` and `lib/` — preventing private `glibc` collisions with host-linked LLVM binaries.
- **Windows layout**: Required runtime DLLs are co-located in `bin/` alongside `.exe` binaries so tools launch with no extra DLL search paths.
- **Security**: Every release includes `registry.json` (`schema_version: 1`) with pinned SHA-256 checksums, and every archive passes symlink-containment and clean-room synthesis/NVPTX64 codegen smoke tests before upload.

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
   - `include_windows_clang`: Whether to include `clang.exe` in the Windows zip (default `true`, for `RefModel.from_c` / `ActorModel.from_c`).
   - `publish_release`: Set `false` for a dry-run artifact build, or `true` to create the GitHub Release with `registry.json` and `SHA256SUMS.txt`.
4. After publication, update `DEFAULT_TOOLCHAIN_VERSION` and pinned SHA-256 values in `rtljet`'s `src/rtljet/toolchain.py`.

## Licensing

The packaging scripts and workflows in this repository are licensed under [Apache-2.0](LICENSE).
Redistributed third-party binaries retain their respective upstream licenses; see [THIRD_PARTY_NOTICE.md](THIRD_PARTY_NOTICE.md).

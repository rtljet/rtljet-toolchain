# Third-Party Notices

`rtljet-toolchain` releases redistribute unmodified, trimmed subsets of prebuilt binaries from the following open-source upstream projects. Exact upstream tags and archive SHA-256 digests used for a given build are recorded inside each release archive in `.rtljet-toolchain-upstream.json`.

## 1. OSS CAD Suite (`YosysHQ/oss-cad-suite-build`)

- **Upstream**: https://github.com/YosysHQ/oss-cad-suite-build
- **Components redistributed**:
  - **Yosys** (including `yosys`, `yosys-config`, `share/yosys/`): ISC License — https://github.com/YosysHQ/yosys
  - **ABC** (`yosys-abc`): MIT-style License — https://github.com/berkeley-abc/abc
  - **yosys-slang / slang** (`read_slang` built-in frontend): MIT License — https://github.com/povik/yosys-slang and https://github.com/MikePopoloski/slang
  - **Verilator** *(Linux archive only; `verilator`, `verilator_bin`, `share/verilator/`)*: GNU Lesser General Public License v3.0 (LGPL-3.0) or Artistic License 2.0 — https://github.com/verilator/verilator
  - **Bundled runtime libraries** (required shared libraries / DLLs shipped with OSS CAD Suite): retain their respective upstream licenses as shipped in the OSS CAD Suite distribution.

## 2. LLVM Project (`llvm/llvm-project`)

- **Upstream**: https://github.com/llvm/llvm-project
- **License**: Apache License v2.0 with LLVM Exceptions (`Apache-2.0 WITH LLVM-exception`)
- **Components redistributed**:
  - **Linux**: `opt`, `llc`, `llvm-link`, `clang`, `llvm-nm` and required LLVM runtime shared libraries (if dynamically linked).
  - **Windows**: `opt.exe`, `llc.exe`, `llvm-link.exe`, `clang.exe` (and freestanding Clang resource headers) and required runtime DLLs.

Each release archive includes a `THIRD_PARTY_LICENSES/` directory containing this notice and any upstream license files extracted from the source distributions.

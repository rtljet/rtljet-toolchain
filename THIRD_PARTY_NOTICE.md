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
  - **Windows**: `opt.exe`, `llc.exe`, `llvm-link.exe`, `clang.exe`, `llvm-nm.exe` (and freestanding Clang resource headers) and required runtime DLLs.

## 3. MSYS2 UCRT64 / MinGW-w64 & GNU Tools *(Windows full archive)*

- **Upstream**: https://www.msys2.org/ and https://github.com/msys2/MINGW-packages
- **Components redistributed**:
  - **Verilator** (`verilator_bin.exe`, `share/verilator/`): LGPL-3.0 OR Artistic-2.0 — https://github.com/verilator/verilator
  - **GCC / Binutils / MinGW-w64 UCRT64** (`g++.exe`, `gcc.exe`, `ar.exe`, `nm.exe`, `ld.exe`, `as.exe`, headers & runtime libraries): GPL-3.0 with GCC Runtime Library Exception / ZPL-2.1 / MIT
  - **GNU Make** (`mingw32-make.exe` / `make.exe`): GPL-3.0 — https://www.gnu.org/software/make/
  - **zlib / lz4 / zstd** (`libz.a`, `liblz4.a`, `libzstd.a` and headers for FST waveform tracing): Zlib / BSD-2-Clause / BSD-3-Clause Licenses
  - **MSYS2 minimal shell utilities** (`sh.exe`, `cat.exe`, `xargs.exe`, `rm.exe`, `mkdir.exe`, `uname.exe`, `msys-2.0.dll`): GPL-3.0 / LGPL-3.0 / Cygwin License — https://github.com/msys2/MSYS2-packages

## 4. Bundled License Texts & Corresponding Source Archives

Each binary release archive embeds a `THIRD_PARTY_LICENSES/` directory containing:

- `LICENSE` and `THIRD_PARTY_NOTICE.md` (this file)
- `CORRESPONDING_SOURCE.md` (exact upstream tags, SHA-256 provenance, companion source bundle pointer, and GPL/LGPL written offer)
- `BUNDLED_RUNTIME_LIBS.txt` (complete inventory of every `.so` / `.dll` shipped inside the archive)
- `oss-cad-suite/` and `llvm/` upstream license texts (plus `common-licenses/` on Linux)
- `MSYS2_PACKAGES.json`, `MSYS2_PACKAGES.txt`, and `msys2/<package>/` license texts harvested directly from the installed MSYS2 pacman database *(Windows archive)*

To satisfy GPLv3 / LGPL Corresponding Source obligations for redistributed MSYS2 / GNU / Verilator binaries, every GitHub Release of `rtljet/rtljet-toolchain` publishes a companion **`rtljet-toolchain-windows-x64-sources-<VERSION>.tar`** bundle and **`SOURCES_MANIFEST.json`** alongside the binary archives. This bundle contains the exact upstream MSYS2 `*.src.tar.zst` archives (sources, patches, and `PKGBUILD` build scripts) corresponding to every installed MSYS2 package included in the Windows archive.

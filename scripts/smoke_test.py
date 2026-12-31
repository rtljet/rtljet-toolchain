#!/usr/bin/env python3
"""Clean-room verification suite for staged rtljet-toolchain trees (Linux & Windows)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_SAMPLE_SV = """\
module tiny_cnt (
    input  logic       clk,
    input  logic       rst_n,
    input  logic       en,
    output logic [7:0] q
);
    always_ff @(posedge clk) begin
        if (!rst_n)
            q <= 8'h00;
        else if (en)
            q <= q + 8'h01;
    end
endmodule
"""

_SAMPLE_NVPTX_LL = """\
target datalayout = "e-i64:64-i128:128-v16:16-v32:32-n16:32:64"
target triple = "nvptx64-nvidia-cuda"

define ptx_kernel void @smoke_kernel(ptr addrspace(1) %out, i32 %val) {
entry:
  %inc = add i32 %val, 1
  store i32 %inc, ptr addrspace(1) %out, align 4
  ret void
}
"""

_SAMPLE_LINK_A = """\
define i32 @helper_add(i32 %x) {
  %r = add i32 %x, 42
  ret i32 %r
}
"""

_SAMPLE_LINK_B = """\
declare i32 @helper_add(i32)
define i32 @main_fn(i32 %x) {
  %r = call i32 @helper_add(i32 %x)
  ret i32 %r
}
"""

_SAMPLE_FREESTANDING_C = """\
#include <stdint.h>
uint32_t smoke_ref_step(uint32_t a, uint32_t b) {
    return (a + b) ^ UINT32_C(0x5a5a5a5a);
}
"""

_SAMPLE_HOST_MODEL_LL = """\
define i32 @smoke_host_add(i32 %a, i32 %b) {
entry:
  %sum = add i32 %a, %b
  ret i32 %sum
}
"""

_SAMPLE_VERILATOR_TB_CPP = """\
#include <cstdint>
#include <cstdio>
#include <memory>
#include "Vtiny_cnt.h"
#include "verilated.h"
#include "verilated_fst_c.h"

extern "C" uint32_t smoke_host_add(uint32_t a, uint32_t b);

int main(int argc, char** argv) {
    auto ctx = std::make_unique<VerilatedContext>();
    ctx->commandArgs(argc, argv);
    ctx->traceEverOn(true);
    auto dut = std::make_unique<Vtiny_cnt>(ctx.get(), "tiny_cnt");
    auto tfp = std::make_unique<VerilatedFstC>();
    dut->trace(tfp.get(), 99);
    tfp->open("wave.fst");

    uint64_t t = 0;
    dut->clk = 0;
    dut->rst_n = 0;
    dut->en = 0;
    dut->eval();
    tfp->dump(t++);

    for (int cyc = 0; cyc < 7; ++cyc) {
        dut->rst_n = (cyc >= 2) ? 1 : 0;
        dut->en = (cyc >= 2) ? 1 : 0;
        dut->clk = 1;
        dut->eval();
        tfp->dump(t++);
        dut->clk = 0;
        dut->eval();
        tfp->dump(t++);
    }
    tfp->close();

    __int128 wide_check = static_cast<__int128>(dut->q) * static_cast<__int128>(3);
    uint32_t host_val = smoke_host_add(static_cast<uint32_t>(dut->q), 7u);
    std::printf("OK q=%u wide=%u host=%u\\n",
                static_cast<unsigned>(dut->q),
                static_cast<unsigned>(wide_check),
                static_cast<unsigned>(host_val));
    if (dut->q != 5 || wide_check != 15 || host_val != 12) {
        return 2;
    }
    return 0;
}
"""

_GLIBC_VER_RE = re.compile(r"GLIBC_(\d+)\.(\d+)")


def _clean_env(bin_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if sys.platform == "win32":
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        env["SystemRoot"] = sys_root
        env["WINDIR"] = sys_root
        env["COMSPEC"] = os.environ.get("COMSPEC", rf"{sys_root}\System32\cmd.exe")
        env["TEMP"] = os.environ.get("TEMP", tempfile.gettempdir())
        env["TMP"] = os.environ.get("TMP", tempfile.gettempdir())
        env["PYTHON3"] = Path(sys.executable).as_posix()
        env["PATH"] = f"{bin_dir};{sys_root}\\System32;{sys_root}"
    else:
        env["HOME"] = os.environ.get("HOME", "/tmp")
        env["TMPDIR"] = os.environ.get("TMPDIR", "/tmp")
        env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    return env


def _bare_windows_env() -> dict[str, str]:
    """Minimal OS-only environment (NO toolchain bin in PATH) to prove standalone V<top>.exe execution."""
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    return {
        "SystemRoot": sys_root,
        "WINDIR": sys_root,
        "COMSPEC": os.environ.get("COMSPEC", rf"{sys_root}\System32\cmd.exe"),
        "TEMP": os.environ.get("TEMP", tempfile.gettempdir()),
        "TMP": os.environ.get("TMP", tempfile.gettempdir()),
        "PATH": f"{sys_root}\\System32;{sys_root}",
    }


def _run(cmd: list[str], *, env: dict[str, str], cwd: Path, label: str) -> subprocess.CompletedProcess[str]:
    print(f"[smoke] {label}: {' '.join(cmd)}")
    proc = subprocess.run(cmd, env=env, cwd=str(cwd), capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Smoke check '{label}' failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _verify_symlinks_contained(tc_root: Path) -> None:
    root_res = tc_root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_res, followlinks=False):
        dp = Path(dirpath)
        for name in (*dirnames, *filenames):
            p = dp / name
            if not p.is_symlink():
                continue
            raw_target = os.readlink(p)
            if os.path.isabs(raw_target):
                raise RuntimeError(f"Absolute symlink forbidden inside archive: {p} -> {raw_target!r}")
            target = p.resolve()
            try:
                target.relative_to(root_res)
            except ValueError as exc:
                raise RuntimeError(
                    f"Symlink escapes toolchain root: {p.relative_to(root_res)} -> {raw_target!r}"
                ) from exc


def _check_linux_glibc_ceiling(tc_root: Path, max_glibc: tuple[int, int] | None) -> None:
    bin_dir = tc_root / "bin"
    max_seen: tuple[int, int] = (0, 0)
    max_tool = ""
    for tool in ("opt", "llc", "llvm-link", "clang", "llvm-nm"):
        p = bin_dir / tool
        if not p.is_file():
            continue
        proc = subprocess.run(["readelf", "-V", str(p)], capture_output=True, text=True, check=False)
        for m in _GLIBC_VER_RE.finditer(proc.stdout):
            ver = (int(m.group(1)), int(m.group(2)))
            if ver > max_seen:
                max_seen = ver
                max_tool = tool
    print(f"[smoke] Max LLVM GLIBC requirement: GLIBC_{max_seen[0]}.{max_seen[1]} (from {max_tool})")
    if max_glibc is not None and max_seen > max_glibc:
        raise RuntimeError(
            f"LLVM binary '{max_tool}' requires GLIBC_{max_seen[0]}.{max_seen[1]}, "
            f"exceeding ceiling GLIBC_{max_glibc[0]}.{max_glibc[1]}"
        )


def _verify_compliance_files(tc_root: Path, *, platform: str, expect_verilator: bool) -> None:
    lic_dir = tc_root / "THIRD_PARTY_LICENSES"
    if not lic_dir.is_dir():
        raise RuntimeError(f"Missing THIRD_PARTY_LICENSES/ directory under {tc_root}")
    for req_name in ("LICENSE", "THIRD_PARTY_NOTICE.md", "CORRESPONDING_SOURCE.md", "BUNDLED_RUNTIME_LIBS.txt"):
        p = lic_dir / req_name
        if not p.is_file() or p.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty compliance file: {p}")

    if platform == "windows-x64" and expect_verilator:
        sbom_json = lic_dir / "MSYS2_PACKAGES.json"
        sbom_txt = lic_dir / "MSYS2_PACKAGES.txt"
        msys2_lic_dir = lic_dir / "msys2"
        if not sbom_json.is_file() or not sbom_txt.is_file():
            raise RuntimeError(f"Missing MSYS2 package SBOM files in {lic_dir}")
        pkgs = json.loads(sbom_json.read_text(encoding="utf-8"))
        if not isinstance(pkgs, list) or not pkgs:
            raise RuntimeError(f"MSYS2_PACKAGES.json must be a non-empty list: {sbom_json}")
        lic_files = [p for p in msys2_lic_dir.rglob("*") if p.is_file()] if msys2_lic_dir.is_dir() else []
        if not lic_files:
            raise RuntimeError(f"Expected harvested MSYS2 license files under {msys2_lic_dir}")
        print(f"[smoke] Compliance OK: {len(pkgs)} MSYS2 packages tracked, {len(lic_files)} license files bundled")
    else:
        print(f"[smoke] Compliance OK: THIRD_PARTY_LICENSES verified for {platform}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tc-root", required=True, type=Path)
    ap.add_argument("--platform", required=True, choices=("linux-x64", "windows-x64"))
    ap.add_argument("--expect-verilator", action="store_true")
    ap.add_argument("--max-glibc", default=None, help="Optional max GLIBC version on Linux, e.g. 2.35")
    args = ap.parse_args(argv)

    tc_root = args.tc_root.resolve()
    bin_dir = tc_root / "bin"
    if not bin_dir.is_dir():
        raise RuntimeError(f"Missing bin/ directory under {tc_root}")

    _verify_symlinks_contained(tc_root)
    _verify_compliance_files(tc_root, platform=args.platform, expect_verilator=args.expect_verilator)

    ext = ".exe" if args.platform == "windows-x64" else ""
    env = _clean_env(bin_dir)

    yosys = str(bin_dir / f"yosys{ext}")
    opt = str(bin_dir / f"opt{ext}")
    llc = str(bin_dir / f"llc{ext}")
    llvm_link = str(bin_dir / f"llvm-link{ext}")
    clang = str(bin_dir / f"clang{ext}")

    with tempfile.TemporaryDirectory(prefix="rtljet_tc_smoke_") as td:
        td_p = Path(td)
        sv = td_p / "tiny_cnt.sv"
        sv.write_text(_SAMPLE_SV, encoding="utf-8")
        sv_posix = sv.as_posix()
        word_json = (td_p / "word.json").as_posix()
        bs_json = (td_p / "bs.json").as_posix()

        # 1. Yosys built-in read_slang check
        p_slang = _run([yosys, "-q", "-p", "slang_version"], env=env, cwd=td_p, label="yosys slang_version")
        print(f"  -> {p_slang.stdout.strip() or '(ok)'}")

        # 2. Yosys word synthesis (exercises share/yosys techmap)
        _run(
            [
                yosys,
                "-q",
                "-p",
                f"read_slang --top tiny_cnt {sv_posix}; hierarchy -check -top tiny_cnt; proc; opt; write_json {word_json}",
            ],
            env=env,
            cwd=td_p,
            label="yosys word synth",
        )
        assert Path(word_json).stat().st_size > 100

        # 3. Yosys bitsliced synthesis (exercises yosys-abc!)
        _run(
            [
                yosys,
                "-q",
                "-p",
                f"read_slang --top tiny_cnt {sv_posix}; hierarchy -check -top tiny_cnt; proc; flatten; techmap; abc -lut 3; write_json {bs_json}",
            ],
            env=env,
            cwd=td_p,
            label="yosys bitsliced abc -lut 3",
        )
        assert Path(bs_json).stat().st_size > 100

        # 4. LLVM opt + llc NVPTX64 codegen
        ll_in = td_p / "kernel.ll"
        ll_opt = td_p / "kernel_O3.ll"
        ptx_out = td_p / "kernel.ptx"
        ll_in.write_text(_SAMPLE_NVPTX_LL, encoding="utf-8")
        _run([opt, "-O3", "-S", str(ll_in), "-o", str(ll_opt)], env=env, cwd=td_p, label="llvm opt -O3")
        _run(
            [llc, "-march=nvptx64", "-mcpu=sm_89", str(ll_opt), "-o", str(ptx_out)],
            env=env,
            cwd=td_p,
            label="llvm llc nvptx64",
        )
        ptx_txt = ptx_out.read_text(encoding="utf-8")
        if ".visible .entry smoke_kernel" not in ptx_txt:
            raise RuntimeError("llc NVPTX64 output missing '.visible .entry smoke_kernel'")

        # 5. llvm-link
        la = td_p / "a.ll"
        lb = td_p / "b.ll"
        lout = td_p / "linked.ll"
        la.write_text(_SAMPLE_LINK_A, encoding="utf-8")
        lb.write_text(_SAMPLE_LINK_B, encoding="utf-8")
        _run([llvm_link, "-S", str(la), str(lb), "-o", str(lout)], env=env, cwd=td_p, label="llvm-link")

        # 6. Platform-specific checks
        if args.platform == "linux-x64":
            verilator = str(bin_dir / "verilator")
            llvm_nm = str(bin_dir / "llvm-nm")
            _run([verilator, "--version"], env=env, cwd=td_p, label="verilator --version")
            _run([verilator, "--cc", "-Mdir", str(td_p / "vobj"), str(sv)], env=env, cwd=td_p, label="verilator --cc")
            _run([clang, "--version"], env=env, cwd=td_p, label="clang --version")
            c_in = td_p / "ref_smoke.c"
            c_ll = td_p / "ref_smoke.ll"
            c_in.write_text(_SAMPLE_FREESTANDING_C, encoding="utf-8")
            _run(
                [
                    clang,
                    "-O2",
                    "-S",
                    "-emit-llvm",
                    "--target=nvptx64-nvidia-cuda",
                    "-ffreestanding",
                    "-fno-builtin",
                    str(c_in),
                    "-o",
                    str(c_ll),
                ],
                env=env,
                cwd=td_p,
                label="clang freestanding nvptx64 IR",
            )
            if "smoke_ref_step" not in c_ll.read_text(encoding="utf-8"):
                raise RuntimeError("clang NVPTX64 IR output missing 'smoke_ref_step'")
            _run([llvm_nm, "--version"], env=env, cwd=td_p, label="llvm-nm --version")
            max_glibc = None
            if args.max_glibc:
                parts = args.max_glibc.split(".")
                max_glibc = (int(parts[0]), int(parts[1]))
            _check_linux_glibc_ceiling(tc_root, max_glibc)
        else:
            _run([clang, "--version"], env=env, cwd=td_p, label="clang.exe --version")
            c_in = td_p / "ref_smoke.c"
            c_ll = td_p / "ref_smoke.ll"
            c_in.write_text(_SAMPLE_FREESTANDING_C, encoding="utf-8")
            _run(
                [
                    clang,
                    "-O2",
                    "-S",
                    "-emit-llvm",
                    "--target=nvptx64-nvidia-cuda",
                    "-ffreestanding",
                    "-fno-builtin",
                    str(c_in),
                    "-o",
                    str(c_ll),
                ],
                env=env,
                cwd=td_p,
                label="clang.exe freestanding nvptx64 IR",
            )
            if "smoke_ref_step" not in c_ll.read_text(encoding="utf-8"):
                raise RuntimeError("clang.exe NVPTX64 IR output missing 'smoke_ref_step'")

            if args.expect_verilator:
                verilator = str(bin_dir / "verilator.exe")
                gxx = str(bin_dir / "g++.exe")
                make_exe = str(bin_dir / "make.exe")
                llvm_nm = str(bin_dir / "llvm-nm.exe")
                nm_exe = str(bin_dir / "nm.exe")

                _run([verilator, "--version"], env=env, cwd=td_p, label="verilator.exe --version")
                _run([gxx, "--version"], env=env, cwd=td_p, label="g++.exe --version")
                _run([make_exe, "--version"], env=env, cwd=td_p, label="make.exe --version")
                _run([llvm_nm, "--version"], env=env, cwd=td_p, label="llvm-nm.exe --version")
                _run([nm_exe, "--version"], env=env, cwd=td_p, label="nm.exe --version")

                # Compile freestanding MinGW COFF Host .o via clang.exe & audit zero undefined symbols
                host_ll = td_p / "host_model.ll"
                host_obj = td_p / "host_model.o"
                host_ll.write_text(_SAMPLE_HOST_MODEL_LL, encoding="utf-8")
                _run(
                    [
                        clang,
                        "-O2",
                        "-c",
                        "-x",
                        "ir",
                        "--target=x86_64-w64-mingw32",
                        "-mno-stack-arg-probe",
                        "-fno-builtin",
                        str(host_ll),
                        "-o",
                        str(host_obj),
                    ],
                    env=env,
                    cwd=td_p,
                    label="clang.exe host_model.o (mingw32 COFF)",
                )
                p_nm = _run([llvm_nm, "-u", "-P", str(host_obj)], env=env, cwd=td_p, label="llvm-nm -u -P")
                if p_nm.stdout.strip():
                    raise RuntimeError(f"Expected 0 undefined symbols in host_model.o, got:\n{p_nm.stdout}")

                # Full Verilator C++ + FST trace + __int128 + Host .o link + standalone execution
                tb_cpp = td_p / "tb_smoke.cpp"
                tb_cpp.write_text(_SAMPLE_VERILATOR_TB_CPP, encoding="utf-8")
                vobj = td_p / "vobj"
                _run(
                    [
                        verilator,
                        "--cc",
                        "--exe",
                        "--build",
                        "--trace-fst",
                        "-Wno-fatal",
                        "--top-module",
                        "tiny_cnt",
                        "--Mdir",
                        vobj.as_posix(),
                        sv_posix,
                        tb_cpp.as_posix(),
                        host_obj.as_posix(),
                    ],
                    env=env,
                    cwd=td_p,
                    label="verilator.exe --build --trace-fst + host_model.o",
                )
                sim_exe = vobj / "Vtiny_cnt.exe"
                if not sim_exe.is_file():
                    sim_exe = vobj / "Vtiny_cnt"
                if not sim_exe.is_file():
                    raise RuntimeError(f"Expected built Verilator simulator binary under {vobj}")

                # Execute compiled simulator in an OS-only PATH (NO toolchain DLLs in PATH!)
                p_sim = _run([str(sim_exe)], env=_bare_windows_env(), cwd=td_p, label="standalone Vtiny_cnt.exe")
                print(f"  -> {p_sim.stdout.strip()}")
                if "OK q=5 wide=15 host=12" not in p_sim.stdout:
                    raise RuntimeError(f"Unexpected Vtiny_cnt.exe output: {p_sim.stdout!r}")
                fst_path = td_p / "wave.fst"
                if not fst_path.is_file() or fst_path.stat().st_size < 64:
                    raise RuntimeError(f"Expected non-empty FST waveform at {fst_path}")

    print(f"[smoke] ALL CHECKS PASSED for {args.platform} ({tc_root})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

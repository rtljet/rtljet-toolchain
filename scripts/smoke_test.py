#!/usr/bin/env python3
"""Clean-room verification suite for staged rtljet-toolchain trees (Linux & Windows)."""

from __future__ import annotations

import argparse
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
        env["PATH"] = f"{bin_dir};{sys_root}\\System32;{sys_root}"
    else:
        env["HOME"] = os.environ.get("HOME", "/tmp")
        env["TMPDIR"] = os.environ.get("TMPDIR", "/tmp")
        env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    return env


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tc-root", required=True, type=Path)
    ap.add_argument("--platform", required=True, choices=("linux-x64", "windows-x64"))
    ap.add_argument("--expect-clang", action="store_true")
    ap.add_argument("--max-glibc", default=None, help="Optional max GLIBC version on Linux, e.g. 2.35")
    args = ap.parse_args(argv)

    tc_root = args.tc_root.resolve()
    bin_dir = tc_root / "bin"
    if not bin_dir.is_dir():
        raise RuntimeError(f"Missing bin/ directory under {tc_root}")

    _verify_symlinks_contained(tc_root)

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
        elif args.expect_clang:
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

    print(f"[smoke] ALL CHECKS PASSED for {args.platform} ({tc_root})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

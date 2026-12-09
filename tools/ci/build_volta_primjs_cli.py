#!/usr/bin/env python3
# Copyright 2026 Volta Contributors. All rights reserved.
# Licensed under the Apache License Version 2.0 that can be found in the
# LICENSE file in the root directory of this source tree.
"""Build, audit, and smoke-test the standalone Volta PrimJS host CLI (`qjs`)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

ROOT_DIR = Path(__file__).resolve().parents[2]

INCLUDE_DIRS = [
    ".",
    "src",
    "src/interpreter",
    "src/interpreter/quickjs/include",
    "src/gc",
]

CC_PATTERNS = [
    "src/basic/log/logging.cc",
    "src/basic/log/primjs_logging.cc",
    "src/gc/*.cc",
    "src/interpreter/quickjs/source/*.cc",
    "testing/quickjs/compiler/qjs.cc",
]

MAC_EMBEDDED_ASM = "src/interpreter/primjs/interp/mac/embedded.S"
CALL_STUB_CC = "src/interpreter/primjs/interp/call_stub.cc"

REQUIRED_ES2022_MARKERS = [
    "replaceAll must be called with a global RegExp",
    "findLastIndex",
    "findLast",
    "hasOwn",
]

SMOKE_JS = r"""
const checks = [];
const proto = { inherited: 1 };
const obj = Object.create(proto);
obj.own = 2;
checks.push(["Object.hasOwn", Object.hasOwn(obj, "own") === true && Object.hasOwn(obj, "inherited") === false]);
checks.push(["Array.at", [10, 20, 30].at(-1) === 30]);
checks.push(["String.at", "volta".at(-1) === "a"]);
checks.push(["TypedArray.at", new Int32Array([5, 6, 7]).at(-2) === 6]);
checks.push(["String.replaceAll", "a-b-a".replaceAll("a", "x") === "x-b-x"]);
checks.push(["Array.findLast", [1, 2, 3, 4].findLast(x => x % 2 === 1) === 3]);
checks.push(["Array.findLastIndex", [1, 2, 3, 4].findLastIndex(x => x % 2 === 1) === 2]);
checks.push(["TypedArray.findLast", new Uint8Array([1, 2, 3, 4]).findLast(x => x % 2 === 1) === 3]);
checks.push(["TypedArray.findLastIndex", new Uint8Array([1, 2, 3, 4]).findLastIndex(x => x % 2 === 1) === 2]);
for (const [name, ok] of checks) {
  if (!ok) throw new Error("ES2022 check failed: " + name);
}
let microtaskOk = false;
Promise.resolve(42).then((v) => {
  microtaskOk = v === 42;
  if (!microtaskOk) throw new Error("Promise check failed");
  print("VOLTA_PRIMJS_CLI_OK:" + checks.length);
});
"""


def run(cmd: list[str], cwd: Path | None = None, capture: bool = False) -> str:
    res = subprocess.run(
        cmd,
        cwd=str(cwd or ROOT_DIR),
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    return res.stdout if capture else ""


def collect_sources(with_snapshot: bool) -> list[str]:
    files: set[str] = set()
    for pat in CC_PATTERNS:
        for match in glob.glob(str(ROOT_DIR / pat)):
            files.add(os.path.relpath(match, ROOT_DIR))
    if with_snapshot:
        files.add(CALL_STUB_CC)
    return sorted(files)


def build_macos_binary(arch: str, out_path: Path, build_dir: Path) -> None:
    sysroot = run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], capture=True).strip()
    clangxx = run(["xcrun", "--sdk", "macosx", "--find", "clang++"], capture=True).strip()
    clang = run(["xcrun", "--sdk", "macosx", "--find", "clang"], capture=True).strip()

    use_snapshot = arch == "arm64"
    sources = collect_sources(use_snapshot)

    obj_dir = build_dir / f"objs-macos-{arch}"
    if obj_dir.exists():
        shutil.rmtree(obj_dir)
    obj_dir.mkdir(parents=True, exist_ok=True)

    inc_flags = [f"-I{ROOT_DIR / d}" for d in INCLUDE_DIRS]
    defs = [
        "-DOS_OSX=1",
        '-DCONFIG_VERSION="2019-09-10"',
        "-DLYNX_SIMPLIFY=1",
        "-DQJS_UNITTEST",
        "-DENABLE_LEPUSNG",
        "-DNDEBUG=1",
    ]
    if use_snapshot:
        defs += [
            "-DENABLE_PRIMJS_SNAPSHOT",
            "-DENABLE_COMPATIBLE_MM",
            "-DENABLE_TRACING_GC",
            "-DENABLE_VIRTUAL_STACK=1",
        ]

    base_cmd = [
        clangxx,
        "-c",
        "-std=gnu++17",
        "-O3",
        "-fno-strict-aliasing",
        "-Wall",
        "-Wno-shorten-64-to-32",
        "-Wno-unused-function",
        "-Wno-unused-variable",
        "-Wno-unused-private-field",
        "-Wno-unused-but-set-variable",
        "-Wno-sign-compare",
        "-Wno-c99-designator",
        "-Wno-reorder-init-list",
        "-Wno-unknown-warning-option",
        "-isysroot",
        sysroot,
        "-arch",
        arch,
        "-mmacosx-version-min=12.0",
        *inc_flags,
        *defs,
    ]

    jobs: list[tuple[list[str], Path]] = []
    for idx, rel in enumerate(sources):
        obj_path = obj_dir / f"{idx:03d}_{Path(rel).stem}.o"
        jobs.append(([*base_cmd, str(ROOT_DIR / rel), "-o", str(obj_path)], obj_path))

    if use_snapshot:
        asm_obj = obj_dir / "999_mac_embedded.o"
        jobs.append(
            (
                [
                    clang,
                    "-c",
                    "-x",
                    "assembler-with-cpp",
                    "-isysroot",
                    sysroot,
                    "-arch",
                    arch,
                    "-mmacosx-version-min=12.0",
                    "-DENABLE_PRIMJS_SNAPSHOT",
                    str(ROOT_DIR / MAC_EMBEDDED_ASM),
                    "-o",
                    str(asm_obj),
                ],
                asm_obj,
            )
        )

    max_workers = max(2, min(os.cpu_count() or 4, 8))
    print(f"Compiling {len(jobs)} units for macOS/{arch} (snapshot={use_snapshot})...")
    objs: list[Path] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(run, cmd, ROOT_DIR, True): (cmd, obj) for cmd, obj in jobs}
        for fut in as_completed(futs):
            cmd, obj = futs[fut]
            try:
                fut.result()
            except subprocess.CalledProcessError as exc:
                print(f"COMPILE FAILED: {' '.join(cmd)}")
                if exc.stdout:
                    print(exc.stdout)
                if exc.stderr:
                    print(exc.stderr)
                raise
            objs.append(obj)

    objs.sort()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            clangxx,
            "-isysroot",
            sysroot,
            "-arch",
            arch,
            "-mmacosx-version-min=12.0",
            "-lpthread",
            "-ldl",
            *[str(o) for o in objs],
            "-o",
            str(out_path),
        ]
    )

    if use_snapshot:
        nm_out = run(["xcrun", "nm", "--defined-only", str(out_path)], capture=True)
        for sym in ("primjs_dispatch_table", "JS_NewRuntime_GC", "LEPUS_SetMaxStackSize"):
            if sym not in nm_out:
                raise RuntimeError(f"Missing required symbol {sym} in {out_path}")

    run(["xcrun", "strip", "-x", str(out_path)])

    raw = out_path.read_bytes()
    missing = [m for m in REQUIRED_ES2022_MARKERS if m.encode("utf-8") not in raw]
    if missing:
        raise RuntimeError(f"Missing ES2022 markers in {out_path}: {missing}")

    lipo_out = run(["xcrun", "lipo", "-archs", str(out_path)], capture=True).strip()
    if arch not in lipo_out.split():
        raise RuntimeError(f"Unexpected archs '{lipo_out}' for {out_path} (expected {arch})")
    print(f"Built & verified {out_path} ({out_path.stat().st_size:,} bytes, arch={lipo_out})")


def smoke_test_binary(bin_path: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="primjs-cli-smoke-") as td:
        script_path = Path(td) / "smoke.js"
        script_path.write_text(SMOKE_JS, encoding="utf-8")
        out = run([str(bin_path), "--max-stack-size=262144", str(script_path)], capture=True)
        if "VOLTA_PRIMJS_CLI_OK:9" not in out:
            raise RuntimeError(f"Unexpected smoke output from {bin_path}: {out!r}")
        print(f"Smoke test passed on {bin_path}: {out.strip()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Volta PrimJS macOS arm64 CLI")
    parser.add_argument(
        "--output",
        default="dist-cli/primjs-cli-macos-arm64",
        help="Output executable path",
    )
    parser.add_argument(
        "--build-dir",
        default="out/volta-cli-build",
        help="Temporary build directory",
    )
    args = parser.parse_args()

    out_path = (ROOT_DIR / args.output).resolve()
    build_dir = (ROOT_DIR / args.build_dir).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    build_macos_binary("arm64", out_path, build_dir)

    host_arch = platform.machine().lower()
    if host_arch == "arm64":
        smoke_test_binary(out_path)
    else:
        smoke_bin = build_dir / f"primjs-cli-host-{host_arch}"
        build_macos_binary(host_arch, smoke_bin, build_dir)
        smoke_test_binary(smoke_bin)


if __name__ == "__main__":
    main()

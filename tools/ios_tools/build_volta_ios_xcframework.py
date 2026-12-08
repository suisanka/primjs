#!/usr/bin/env python3
# Copyright 2026 Volta Contributors. All rights reserved.
# Licensed under the Apache License Version 2.0 that can be found in the
# LICENSE file in the root directory of this source tree.
"""Build, verify, and package prebuilt Volta PrimJS iOS XCFramework CocoaPods zip."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import zipfile


ROOT_DIR = Path(__file__).resolve().parents[2]

INCLUDE_DIRS = [
    ".",
    "src",
    "src/interpreter",
    "src/interpreter/quickjs/include",
    "src/gc",
    "src/napi",
    "src/napi/common",
    "src/napi/env",
    "src/napi/internal",
    "src/napi/quickjs",
    "src/napi/jsc",
    "src/napi/adapter",
]

CC_PATTERNS = [
    "src/basic/log/logging.cc",
    "src/basic/log/primjs_logging.cc",
    "src/gc/*.cc",
    "src/interpreter/quickjs/**/*.cc",
    "src/interpreter/primjs/interp/call_stub.cc",
    "src/napi/*.cc",
    "src/napi/common/*.cc",
    "src/napi/env/*.cc",
    "src/napi/quickjs/*.cc",
    "src/napi/jsc/*.cc",
    "src/napi/adapter/js_native_api_adapter.cc",
    "src/napi/adapter/weak_napi_host_generator.cc",
]

IOS_EMBEDDED_ASM = "src/interpreter/primjs/interp/ios/embedded.S"
MAC_EMBEDDED_ASM = "src/interpreter/primjs/interp/mac/embedded.S"

HEADER_PATTERNS = [
    "src/basic/log/logging.h",
    "src/gc/*.h",
    "src/inspector/interface.h",
    "src/interpreter/quickjs/include/*.h",
    "src/napi/*.h",
    "src/napi/common/*.h",
    "src/napi/env/*.h",
    "src/napi/internal/*.h",
    "src/napi/quickjs/*.h",
    "src/napi/jsc/*.h",
    "src/napi/adapter/js_native_api_adapter.h",
    "src/napi/adapter/primjs_weak_node_api_provider.h",
    "src/napi/adapter/weak_node_api_host.h",
]

REQUIRED_EXPORTED_SYMBOLS = [
    # Core QuickJS / LepusNG C APIs used by Lynx
    "_LEPUS_NewRuntimeWithMode",
    "_LEPUS_FreeRuntime",
    "_LEPUS_NewContext",
    "_LEPUS_FreeContext",
    "_LEPUS_Eval",
    "_LEPUS_Eval2",
    "_LEPUS_EvalBinary",
    "_LEPUS_EvalFunction",
    "_LEPUS_Call",
    "_LEPUS_CallConstructor",
    "_LEPUS_GetGlobalObject",
    "_LEPUS_GetPropertyStr",
    "_LEPUS_SetPropertyStr",
    "_LEPUS_GetPrimjsVersion",
    "_LEPUS_RunGC",
    "_LEPUS_IsGCMode",
    "_LEPUS_IsGCModeRT",
    "_LEPUS_WriteObject",
    "_RegisterPrimJSCallbacks",
    "_RegisterLepusRefCallbacks",
    "_js_profile_take_heap_snapshot_flags",
    "_js_profile_take_heap_snapshot_for_slot",
    "_js_profile_free_heap_snapshot",
    "_lre_compile",
    "_lre_exec",
    "_unicode_from_utf8",
    # HandleScope C++ symbols used by Lynx
    "__ZN11HandleScopeC1EP12LEPUSContext",
    "__ZN11HandleScopeD1Ev",
    # NAPI C & C++ APIs used by Lynx
    "_napi_new_env",
    "_napi_free_env",
    "_napi_attach_quickjs",
    "_napi_detach_quickjs",
    "_napi_attach_jsc",
    "_napi_detach_jsc",
    "_napi_attach_runtime_with_configuration",
    "_napi_detach_runtime",
    "_napi_setup_loader",
    "_PrimJSGetWeakNodeApiRawPtrHost",
    "__ZN4Napi6Object3NewEP10napi_env__",
    "__ZN4Napi11HandleScopeC1ENS_3EnvE",
    "__ZN4Napi11HandleScopeD1Ev",
]

REQUIRED_ES2022_MARKERS = [
    "replaceAll must be called with a global RegExp",
    "findLastIndex",
    "findLast",
    "hasOwn",
]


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


def sdk_path(sdk: str) -> str:
    return run(["xcrun", "--sdk", sdk, "--show-sdk-path"], capture=True).strip()


def collect_sources() -> list[str]:
    files: set[str] = set()
    for pat in CC_PATTERNS:
        for match in glob.glob(str(ROOT_DIR / pat), recursive=True):
            files.add(os.path.relpath(match, ROOT_DIR))
    return sorted(files)


def collect_headers() -> list[str]:
    files: set[str] = set()
    for pat in HEADER_PATTERNS:
        for match in glob.glob(str(ROOT_DIR / pat), recursive=True):
            files.add(os.path.relpath(match, ROOT_DIR))
    return sorted(files)


def compile_slice(
    sdk: str,
    arch: str,
    min_ios_flag: str,
    build_dir: Path,
    cc_sources: list[str],
    enable_arm64_snapshot: bool,
) -> Path:
    sysroot = sdk_path(sdk)
    clangxx = run(["xcrun", "--sdk", sdk, "--find", "clang++"], capture=True).strip()
    clang = run(["xcrun", "--sdk", sdk, "--find", "clang"], capture=True).strip()

    obj_dir = build_dir / f"objs-{sdk}-{arch}"
    if obj_dir.exists():
        shutil.rmtree(obj_dir)
    obj_dir.mkdir(parents=True, exist_ok=True)

    inc_flags = [f"-I{ROOT_DIR / d}" for d in INCLUDE_DIRS]
    common_defs = [
        "-DOS_IOS=1",
        "-DENABLE_CODECACHE",
        "-DENABLE_VIRTUAL_STACK=1",
        "-DENABLE_LEPUSNG",
        "-DLYNX_SIMPLIFY=0",
        "-DNDEBUG=1",
    ]
    if enable_arm64_snapshot:
        common_defs += [
            "-DENABLE_PRIMJS_SNAPSHOT",
            "-DENABLE_COMPATIBLE_MM",
        ]

    base_cxx_flags = [
        clangxx,
        "-c",
        "-std=gnu++17",
        "-O3",
        "-fno-strict-aliasing",
        "-fPIC",
        "-fvisibility=default",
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
        min_ios_flag,
        *inc_flags,
        *common_defs,
    ]

    jobs: list[tuple[list[str], Path]] = []
    for idx, rel in enumerate(cc_sources):
        obj_path = obj_dir / f"{idx:03d}_{Path(rel).stem}.o"
        jsc_def = (
            "-DJSC_OBJC_API_ENABLED=0"
            if rel.startswith("src/napi/jsc/")
            else "-DJSC_OBJC_API_ENABLED=1"
        )
        cmd = [*base_cxx_flags, jsc_def, str(ROOT_DIR / rel), "-o", str(obj_path)]
        jobs.append((cmd, obj_path))

    if enable_arm64_snapshot:
        asm_obj = obj_dir / "999_embedded.o"
        asm_cmd = [
            clang,
            "-c",
            "-x",
            "assembler-with-cpp",
            "-isysroot",
            sysroot,
            "-arch",
            arch,
            min_ios_flag,
            "-DENABLE_PRIMJS_SNAPSHOT",
            str(ROOT_DIR / IOS_EMBEDDED_ASM),
            "-o",
            str(asm_obj),
        ]
        jobs.append((asm_cmd, asm_obj))

    max_workers = max(2, min(os.cpu_count() or 4, 8))
    print(f"Compiling {len(jobs)} units for {sdk}/{arch} (snapshot={enable_arm64_snapshot}) using {max_workers} threads...")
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
    lib_path = build_dir / f"libPrimJS-{sdk}-{arch}.a"
    run(["xcrun", "libtool", "-static", "-o", str(lib_path), *[str(o) for o in objs]])
    print(f"Built {lib_path} ({lib_path.stat().st_size:,} bytes)")
    return lib_path


def write_framework_bundle(
    fw_dir: Path,
    binary_src: Path,
    platform_name: str,
    short_version: str,
    headers: list[str],
) -> None:
    if fw_dir.exists():
        shutil.rmtree(fw_dir)
    headers_dir = fw_dir / "Headers"
    headers_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(binary_src, fw_dir / "PrimJS")

    for rel in headers:
        # Strip leading "src/" inside Headers/ so includes like "gc/collector.h" and
        # "napi/napi.h" work cleanly from PrimJS.framework/Headers.
        inner = rel[len("src/"):] if rel.startswith("src/") else rel
        dst = headers_dir / inner
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT_DIR / rel, dst)

    plist_data = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": "PrimJS",
        "CFBundleIdentifier": "org.lynxsdk.PrimJS",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "PrimJS",
        "CFBundlePackageType": "FMWK",
        "CFBundleShortVersionString": short_version,
        "CFBundleVersion": short_version,
        "MinimumOSVersion": "12.0",
        "CFBundleSupportedPlatforms": [platform_name],
    }
    with (fw_dir / "Info.plist").open("wb") as f:
        plistlib.dump(plist_data, f)


def audit_slice_binary(binary_path: Path, arch: str, expect_snapshot: bool) -> dict[str, object]:
    out_global = run(
        ["xcrun", "nm", "-arch", arch, "-gU", "--defined-only", str(binary_path)],
        capture=True,
    )
    exported: set[str] = set()
    for line in out_global.splitlines():
        parts = line.strip().split()
        if parts:
            exported.add(parts[-1])

    missing_syms = sorted(s for s in REQUIRED_EXPORTED_SYMBOLS if s not in exported)
    if missing_syms:
        raise RuntimeError(
            f"Slice {binary_path} ({arch}) missing required exported symbols: {missing_syms}"
        )

    out_all = run(
        ["xcrun", "nm", "-arch", arch, "--defined-only", str(binary_path)],
        capture=True,
    )
    has_dispatch_table = "primjs_dispatch_table" in out_all
    if expect_snapshot and not has_dispatch_table:
        raise RuntimeError(
            f"Slice {binary_path} ({arch}) missing primjs_dispatch_table from embedded.S!"
        )

    raw_bytes = binary_path.read_bytes()
    missing_markers = [
        m for m in REQUIRED_ES2022_MARKERS if m.encode("utf-8") not in raw_bytes
    ]
    if missing_markers:
        raise RuntimeError(
            f"Slice {binary_path} ({arch}) missing ES2022 markers: {missing_markers}"
        )

    return {
        "arch": arch,
        "exported_symbol_count": len(exported),
        "required_symbols_verified": len(REQUIRED_EXPORTED_SYMBOLS),
        "has_primjs_dispatch_table": has_dispatch_table,
        "es2022_markers_verified": len(REQUIRED_ES2022_MARKERS),
    }


def run_host_es2022_smoke_test(build_dir: Path, cc_sources: list[str]) -> None:
    """Compile PrimJS QuickJS on macOS arm64 host and execute all 7 ES2022 builtins in RC + GC modes."""
    sysroot = sdk_path("macosx")
    clangxx = run(["xcrun", "--sdk", "macosx", "--find", "clang++"], capture=True).strip()
    clang = run(["xcrun", "--sdk", "macosx", "--find", "clang"], capture=True).strip()
    host_arch = os.uname().machine

    quickjs_sources = [
        rel
        for rel in cc_sources
        if not rel.startswith("src/napi/")
    ]
    obj_dir = build_dir / "host-smoke-objs"
    if obj_dir.exists():
        shutil.rmtree(obj_dir)
    obj_dir.mkdir(parents=True, exist_ok=True)

    inc_flags = [f"-I{ROOT_DIR / d}" for d in INCLUDE_DIRS]
    defs = [
        "-DOS_OSX=1",
        "-DENABLE_LEPUSNG",
        "-DLYNX_SIMPLIFY=0",
        "-DNDEBUG=1",
    ]
    use_snapshot = host_arch == "arm64"
    if use_snapshot:
        defs += [
            "-DENABLE_PRIMJS_SNAPSHOT",
            "-DENABLE_COMPATIBLE_MM",
            "-DENABLE_VIRTUAL_STACK=1",
        ]

    base_cmd = [
        clangxx,
        "-c",
        "-std=gnu++17",
        "-O2",
        "-fno-strict-aliasing",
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
        host_arch,
        *inc_flags,
        *defs,
    ]

    jobs: list[tuple[list[str], Path]] = []
    for idx, rel in enumerate(quickjs_sources):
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
                    host_arch,
                    "-DENABLE_PRIMJS_SNAPSHOT",
                    str(ROOT_DIR / MAC_EMBEDDED_ASM),
                    "-o",
                    str(asm_obj),
                ],
                asm_obj,
            )
        )

    smoke_cpp = build_dir / "es2022_smoke.cc"
    smoke_cpp.write_text(
        r"""
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "quickjs/include/quickjs.h"

static void run_mode(const char* label, uint32_t mode) {
  LEPUSRuntime* rt = LEPUS_NewRuntimeWithMode(mode);
  if (!rt) {
    std::fprintf(stderr, "[%s] LEPUS_NewRuntimeWithMode failed\n", label);
    std::exit(1);
  }
  LEPUSContext* ctx = LEPUS_NewContext(rt);
  if (!ctx) {
    std::fprintf(stderr, "[%s] LEPUS_NewContext failed\n", label);
    std::exit(1);
  }
  const char* script = R"JS(
    (function() {
      const checks = [];
      const proto = { inherited: 1 };
      const obj = Object.create(proto);
      obj.own = 2;
      checks.push(['Object.hasOwn own', Object.hasOwn(obj, 'own') === true]);
      checks.push(['Object.hasOwn inherited', Object.hasOwn(obj, 'inherited') === false]);
      checks.push(['Array.prototype.at', [10, 20, 30].at(-1) === 30 && [10, 20, 30].at(0) === 10]);
      checks.push(['String.prototype.at', 'volta'.at(-1) === 'a' && 'volta'.at(1) === 'o']);
      checks.push(['TypedArray.prototype.at', new Int32Array([5, 6, 7]).at(-2) === 6]);
      checks.push(['String.prototype.replaceAll', 'a-b-a'.replaceAll('a', 'x') === 'x-b-x']);
      checks.push(['Array.prototype.findLast', [1, 2, 3, 4, 5].findLast(x => x % 2 === 0) === 4]);
      checks.push(['Array.prototype.findLastIndex', [1, 2, 3, 4, 5].findLastIndex(x => x % 2 === 0) === 3]);
      checks.push(['TypedArray.prototype.findLast', new Uint8Array([1, 2, 3, 4]).findLast(x => x % 2 === 0) === 4]);
      checks.push(['TypedArray.prototype.findLastIndex', new Uint8Array([1, 2, 3, 4]).findLastIndex(x => x % 2 === 0) === 3]);
      for (const [name, ok] of checks) {
        if (!ok) throw new Error('ES2022 check failed: ' + name);
      }
      return 'OK:' + checks.length;
    })();
  )JS";
  LEPUSValue val = LEPUS_Eval(ctx, script, std::strlen(script), "<es2022-smoke>", LEPUS_EVAL_TYPE_GLOBAL);
  if (LEPUS_IsException(val)) {
    LEPUSValue exc = LEPUS_GetException(ctx);
    const char* err = LEPUS_ToCString(ctx, exc);
    std::fprintf(stderr, "[%s] Exception: %s\n", label, err ? err : "<unknown>");
    if (!LEPUS_IsGCMode(ctx)) {
      if (err) LEPUS_FreeCString(ctx, err);
      LEPUS_FreeValue(ctx, exc);
    }
    std::exit(1);
  }
  const char* str = LEPUS_ToCString(ctx, val);
  if (!str || std::strcmp(str, "OK:10") != 0) {
    std::fprintf(stderr, "[%s] Unexpected result: %s\n", label, str ? str : "<null>");
    std::exit(1);
  }
  std::fprintf(stdout, "[%s] Verified %s (GCMode=%d)\n", label, str,
               LEPUS_IsGCMode(ctx) ? 1 : 0);
  if (!LEPUS_IsGCMode(ctx)) {
    LEPUS_FreeCString(ctx, str);
    LEPUS_FreeValue(ctx, val);
  }
  LEPUS_FreeContext(ctx);
  LEPUS_FreeRuntime(rt);
}

int main() {
  run_mode("RC", 0);
  run_mode("GC", 1);
  return 0;
}
"""
    )
    smoke_obj = obj_dir / "998_es2022_smoke.o"
    jobs.append(([*base_cmd, str(smoke_cpp), "-o", str(smoke_obj)], smoke_obj))

    max_workers = max(2, min(os.cpu_count() or 4, 8))
    print(f"Building macOS/{host_arch} host ES2022 smoke test ({len(jobs)} units)...")
    objs: list[Path] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(run, cmd, ROOT_DIR, True): (cmd, obj) for cmd, obj in jobs}
        for fut in as_completed(futs):
            cmd, obj = futs[fut]
            try:
                fut.result()
            except subprocess.CalledProcessError as exc:
                print(f"HOST SMOKE COMPILE FAILED: {' '.join(cmd)}")
                if exc.stdout:
                    print(exc.stdout)
                if exc.stderr:
                    print(exc.stderr)
                raise
            objs.append(obj)

    smoke_bin = build_dir / "es2022_smoke"
    run(
        [
            clangxx,
            "-isysroot",
            sysroot,
            "-arch",
            host_arch,
            "-lc++",
            *[str(o) for o in sorted(objs)],
            "-o",
            str(smoke_bin),
        ]
    )
    out = run([str(smoke_bin)], capture=True)
    print(out.strip())
    if "[RC] Verified OK:10" not in out or "[GC] Verified OK:10" not in out:
        raise RuntimeError(f"Host ES2022 smoke test did not pass both RC and GC modes:\n{out}")


def generate_podspec(version: str, release_tag: str, repo: str, zip_name: str) -> str:
    return f"""# Prebuilt Volta PrimJS iOS XCFramework Podspec
# Built from {repo}@volta-4.5 (ES2022 builtins enabled)

Pod::Spec.new do |s|
  s.name                  = 'PrimJS'
  s.version               = '{version}'
  s.summary               = 'Volta custom PrimJS (QuickJS + NAPI) prebuilt iOS XCFramework with ES2022 builtins.'
  s.description           = 'Prebuilt Release iOS XCFramework (device arm64 + simulator arm64/x86_64) for Volta PrimJS with Object.hasOwn, Array/String/TypedArray.prototype.at, String.prototype.replaceAll, and Array.prototype.findLast/findLastIndex.'
  s.homepage              = 'https://github.com/{repo}'
  s.license               = {{ :type => 'MIT' }}
  s.author                = {{ 'Volta Contributors' => 'volta@buildvolta.dev' }}
  s.source                = {{ :http => 'https://github.com/{repo}/releases/download/{release_tag}/{zip_name}' }}
  s.ios.deployment_target = '12.0'
  s.static_framework      = true
  s.requires_arc          = false
  s.libraries             = 'c++'
  s.frameworks            = 'JavaScriptCore'
  s.vendored_frameworks   = 'PrimJS/Frameworks/PrimJS.xcframework'
  s.preserve_paths        = 'PrimJS/Headers/**/*'
  s.pod_target_xcconfig   = {{
    'HEADER_SEARCH_PATHS' => '"${{PODS_TARGET_SRCROOT}}/PrimJS/Headers" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/interpreter" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/interpreter/quickjs/include" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/gc" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi/common" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi/env" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi/quickjs" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi/jsc" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi/adapter" "${{PODS_TARGET_SRCROOT}}/PrimJS/Headers/src/napi/internal"'
  }}
  s.default_subspecs      = 'quickjs'

  s.subspec 'log' do |sp|
    sp.vendored_frameworks = 'PrimJS/Frameworks/PrimJS.xcframework'
    sp.preserve_paths      = 'PrimJS/Headers/src/basic/log/*.h'
  end

  s.subspec 'quickjs' do |sp|
    sp.dependency     'PrimJS/log'
    sp.preserve_paths = [
      'PrimJS/Headers/src/interpreter/quickjs/include/*.h',
      'PrimJS/Headers/src/gc/*.h',
    ]
  end

  s.subspec 'quickjs_debugger' do |sp|
    sp.dependency     'PrimJS/quickjs'
    sp.preserve_paths = 'PrimJS/Headers/src/inspector/*.h'
  end

  s.subspec 'quickjs_heapprofiler' do |sp|
    sp.dependency 'PrimJS/quickjs_debugger'
  end

  s.subspec 'quickjs_profiler' do |sp|
    sp.dependency 'PrimJS/quickjs_debugger'
  end

  s.subspec 'napi' do |sp|
    sp.subspec 'core' do |ssp|
      ssp.vendored_frameworks = 'PrimJS/Frameworks/PrimJS.xcframework'
      ssp.preserve_paths      = [
        'PrimJS/Headers/src/napi/*.h',
        'PrimJS/Headers/src/napi/common/*.h',
        'PrimJS/Headers/src/napi/internal/*.h',
      ]
    end

    sp.subspec 'env' do |ssp|
      ssp.dependency     'PrimJS/napi/core'
      ssp.preserve_paths = 'PrimJS/Headers/src/napi/env/*.h'
    end

    sp.subspec 'quickjs' do |ssp|
      ssp.dependency     'PrimJS/napi/env'
      ssp.dependency     'PrimJS/quickjs'
      ssp.preserve_paths = 'PrimJS/Headers/src/napi/quickjs/*.h'
    end

    sp.subspec 'jsc' do |ssp|
      ssp.dependency     'PrimJS/napi/env'
      ssp.dependency     'PrimJS/log'
      ssp.dependency     'PrimJS/quickjs'
      ssp.frameworks     = 'JavaScriptCore'
      ssp.preserve_paths = 'PrimJS/Headers/src/napi/jsc/*.h'
    end

    sp.subspec 'adapter' do |ssp|
      ssp.dependency     'PrimJS/napi/core'
      ssp.dependency     'PrimJS/napi/env'
      ssp.preserve_paths = 'PrimJS/Headers/src/napi/adapter/*.h'
    end
  end
end
"""


def create_deterministic_zip(stage_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(stage_dir.rglob("*")):
            if path.is_file():
                arcname = path.relative_to(stage_dir).as_posix()
                zf.write(path, arcname)


def sha256sum(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--repo", default="suisanka/primjs")
    parser.add_argument("--output-dir", default="dist-ios")
    parser.add_argument("--skip-host-smoke", action="store_true")
    args = parser.parse_args()

    out_dir = (ROOT_DIR / args.output_dir).resolve()
    build_dir = out_dir / "build"
    stage_dir = out_dir / "stage"
    for d in (build_dir, stage_dir):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    cc_sources = collect_sources()
    headers = collect_headers()
    print(f"Collected {len(cc_sources)} C++ sources and {len(headers)} public headers.")

    # 1. Compile all 3 iOS slices
    dev_arm64 = compile_slice(
        sdk="iphoneos",
        arch="arm64",
        min_ios_flag="-mios-version-min=12.0",
        build_dir=build_dir,
        cc_sources=cc_sources,
        enable_arm64_snapshot=True,
    )
    sim_arm64 = compile_slice(
        sdk="iphonesimulator",
        arch="arm64",
        min_ios_flag="-mios-simulator-version-min=12.0",
        build_dir=build_dir,
        cc_sources=cc_sources,
        enable_arm64_snapshot=True,
    )
    sim_x86_64 = compile_slice(
        sdk="iphonesimulator",
        arch="x86_64",
        min_ios_flag="-mios-simulator-version-min=12.0",
        build_dir=build_dir,
        cc_sources=cc_sources,
        enable_arm64_snapshot=False,
    )

    # 2. Merge simulator slices into a universal static archive
    sim_universal = build_dir / "libPrimJS-iphonesimulator-universal.a"
    run(["xcrun", "lipo", "-create", str(sim_arm64), str(sim_x86_64), "-output", str(sim_universal)])

    # 3. Assemble static PrimJS.framework bundles for device and simulator
    short_version = args.version.split("-")[0]
    dev_fw = build_dir / "iphoneos" / "PrimJS.framework"
    sim_fw = build_dir / "iphonesimulator" / "PrimJS.framework"
    write_framework_bundle(dev_fw, dev_arm64, "iPhoneOS", short_version, headers)
    write_framework_bundle(sim_fw, sim_universal, "iPhoneSimulator", short_version, headers)

    # 4. Create PrimJS.xcframework inside flat-root stage/PrimJS/Frameworks/
    xcframework_path = stage_dir / "PrimJS" / "Frameworks" / "PrimJS.xcframework"
    xcframework_path.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            "xcodebuild",
            "-create-xcframework",
            "-framework",
            str(dev_fw),
            "-framework",
            str(sim_fw),
            "-output",
            str(xcframework_path),
        ]
    )

    # 5. Stage preserved C/C++ headers under stage/PrimJS/Headers/src/...
    for rel in headers:
        dst = stage_dir / "PrimJS" / "Headers" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT_DIR / rel, dst)

    # 6. Write flat-root PrimJS.podspec
    zip_name = f"primjs-ios-pods-{args.release_tag}.zip"
    podspec_path = stage_dir / "PrimJS.podspec"
    podspec_path.write_text(
        generate_podspec(args.version, args.release_tag, args.repo, zip_name),
        encoding="utf-8",
    )

    # 7. Audit symbols + ES2022 builtins across ALL 3 slices inside the final XCFramework
    dev_bin = xcframework_path / "ios-arm64" / "PrimJS.framework" / "PrimJS"
    sim_bin = xcframework_path / "ios-arm64_x86_64-simulator" / "PrimJS.framework" / "PrimJS"
    audits = {
        "ios-arm64": audit_slice_binary(dev_bin, "arm64", expect_snapshot=True),
        "ios-arm64-simulator": audit_slice_binary(sim_bin, "arm64", expect_snapshot=True),
        "ios-x86_64-simulator": audit_slice_binary(sim_bin, "x86_64", expect_snapshot=False),
    }

    # 8. Execute real ES2022 JS tests on macOS host (both RC and GC engines)
    if not args.skip_host_smoke:
        run_host_es2022_smoke_test(build_dir, cc_sources)

    # 9. Package flat-root zip and manifest
    zip_path = out_dir / zip_name
    create_deterministic_zip(stage_dir, zip_path)
    zip_sha256 = sha256sum(zip_path)

    manifest = {
        "repo": args.repo,
        "sha": os.environ.get("GITHUB_SHA", ""),
        "ref": os.environ.get("GITHUB_REF", ""),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "release_tag": args.release_tag,
        "version": args.version,
        "archive": zip_name,
        "bytes": zip_path.stat().st_size,
        "sha256": zip_sha256,
        "podspecs": ["PrimJS.podspec"],
        "subspecs": [
            "log",
            "quickjs",
            "quickjs_debugger",
            "quickjs_heapprofiler",
            "quickjs_profiler",
            "napi/core",
            "napi/env",
            "napi/quickjs",
            "napi/jsc",
            "napi/adapter",
        ],
        "slices": audits,
        "es2022_host_smoke_verified": not args.skip_host_smoke,
    }
    manifest_path = out_dir / "primjs-ios-build-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()

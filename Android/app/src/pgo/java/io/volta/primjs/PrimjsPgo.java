// Copyright 2026 The Lynx Authors. All rights reserved.
// Licensed under the Apache License Version 2.0 that can be found in the
// LICENSE file in the root directory of this source tree.
package io.volta.primjs;

public final class PrimjsPgo {
  static {
    System.loadLibrary("quick");
  }

  private PrimjsPgo() {}

  public static native int flush(String path);

  public static int flushNapi(String path) {
    System.loadLibrary("napi");
    return nativeFlushNapi(path);
  }

  private static native int nativeFlushNapi(String path);
}

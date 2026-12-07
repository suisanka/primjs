// Copyright 2026 The Lynx Authors. All rights reserved.
// Licensed under the Apache License Version 2.0 that can be found in the
// LICENSE file in the root directory of this source tree.

#ifdef VOLTA_PGO_GENERATE
#include <jni.h>

extern "C" {
void __llvm_profile_set_filename(const char *name);
int __llvm_profile_write_file(void);

JNIEXPORT jint JNICALL
Java_io_volta_primjs_PrimjsPgo_nativeFlushNapi(JNIEnv *env, jclass /*clazz*/,
                                               jstring path) {
  if (path == nullptr) {
    return -1;
  }
  const char *c_path = env->GetStringUTFChars(path, nullptr);
  if (c_path == nullptr) {
    return -2;
  }
  __llvm_profile_set_filename(c_path);
  int rc = __llvm_profile_write_file();
  env->ReleaseStringUTFChars(path, c_path);
  return static_cast<jint>(rc);
}
}  // extern "C"
#endif  // VOLTA_PGO_GENERATE

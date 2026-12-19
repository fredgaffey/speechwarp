#!/bin/sh
# Copies the Swift package's Kokoro sources (bindings/swift/Sources/SpeechwarpVoiceKokoro) into this package for its iOS
# build. An npm package holds only its own folder. Runs before packing (`yarn prepare`); the copy is not committed.
# Android needs no copy: it uses the Maven artifact io.github.fredgaffey:speechwarp-voice-kokoro.
#
# The engine is compiled only with the condition Kokoro (the Swift package's trait), and imports ONNX Runtime as the
# Swift package names it, OnnxRuntimeBindings; the CocoaPod of the same library is the module onnxruntime_objc, so
# the copies say that instead. Nothing else in them changes.
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
root=$(cd "$here/../../.." && pwd)

# Installed from npm: the copies are already in the package.
[ -f "$root/include/speechwarp.h" ] || exit 0

out="$here/ios/vendor"
rm -rf "$out"
mkdir -p "$out"
for file in "$root"/bindings/swift/Sources/SpeechwarpVoiceKokoro/*.swift; do
  sed -e 's/canImport(OnnxRuntimeBindings)/canImport(onnxruntime_objc)/' \
      -e 's/^import OnnxRuntimeBindings$/import onnxruntime_objc/' "$file" > "$out/$(basename "$file")"
done

cp "$root/LICENSE" "$root/NOTICE" "$here/"

# ONNX Runtime's own download host is gone: Microsoft's 1.20.0 pods, as vendored in third_party (VENDORED.md there),
# go in the package so an app's Podfile can use them (see README).
ort="$here/ios/onnxruntime"
rm -rf "$ort"
mkdir -p "$ort"
src="$root/third_party/onnxruntime-swift-package-manager"
cp -R "$src/objectivec" "$ort/"
cp "$src/LICENSE" "$src/VENDORED.md" "$src/onnxruntime-c.podspec.json" "$src/onnxruntime-objc.podspec.json" "$ort/"

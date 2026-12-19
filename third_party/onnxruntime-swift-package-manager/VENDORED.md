# Vendored: Microsoft's onnxruntime-swift-package-manager 1.20.0

Microsoft removed `github.com/microsoft/onnxruntime-swift-package-manager` (and the rest of the ONNX Runtime
repositories) from GitHub in November 2026, and `download.onnxruntime.ai`, where its binaries lived, now fails
TLS. This is Microsoft's package at tag 1.20.0 (commit 12ce737, 2024-11-27), MIT licensed (LICENSE), taken from
a Swift Package Manager cache made on 2026-10-11, before the removal. Only `.github`, `.pipelines` and `.config`
were dropped. 1.20.0 is kept because it is the last release that asks for no more than iOS 13 and macOS 11.

The one change: the two binary URLs in Package.swift point at speechwarp.pebnum.com/vendor/, where the same files
(cached from download.onnxruntime.ai on 2026-10-11) are served. **The checksums are Microsoft's own, unchanged**,
so SwiftPM refuses any file that is not byte-for-byte Microsoft's release:

- pod-archive-onnxruntime-c-1.20.0.zip              50891a8aadd17d4811acb05ed151ba6c394129bb3ab14e843b0fc83a48d450ff
- pod-archive-onnxruntime-extensions-c-0.13.0.zip   346522d1171d4c99cb0908fa8e4e9330a4a6aad39cd83ce36eb654437b33e6b5

If Microsoft restores an official source, depend on it again and delete this folder.

## CocoaPods (React Native, Flutter)

The CocoaPods specs for ONNX Runtime 1.20.0 still exist on trunk but download from the dead host. This folder
also holds replacements, used from a Podfile:

    pod 'onnxruntime-c', :podspec => '<path to this folder>/onnxruntime-c.podspec.json'
    pod 'onnxruntime-objc', :path => '<path to this folder>', :modular_headers => true

- `onnxruntime-c.podspec.json`: Microsoft's spec with only the source changed, to the same file on
  speechwarp.pebnum.com/vendor/ and with Microsoft's checksum as `sha256`, which CocoaPods checks.
- `onnxruntime-objc.podspec.json`: Microsoft's spec, Core subspec only, built from `objectivec/` here (the same
  1.20.0 sources the pod archive held), so it downloads nothing.

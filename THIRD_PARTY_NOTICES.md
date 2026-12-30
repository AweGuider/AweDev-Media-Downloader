# Third-Party Notices

This project can package third-party tools so the Windows EXE works without a local developer setup. This file is not legal advice; verify the exact bundled versions before publishing a release artifact.

## Python Packages

| Component | Current requirement | License / notice |
| --- | --- | --- |
| `yt-dlp` | `yt-dlp[default,curl-cffi]>=2026.8.19` | Unlicense. Some upstream release formats can include differently licensed bundled code; this app packages the Python package, not the standalone upstream executable. |
| `yt-dlp-ejs` | `yt-dlp-ejs>=0.8.0` | Unlicense, with prebuilt wheel contents also including MIT and ISC licensed code. |
| `certifi` | Certificate bundle used by the download engine | MPL-2.0. In-app engine updates retain the original PyPI wheels and their notices. |
| `packaging` | Version and compatibility checks | Apache-2.0 or BSD-2-Clause. |
| `curl-cffi` | Installed through the `yt-dlp` extra | MIT license. Provides browser impersonation support used by volatile extractors such as TikTok. |
| `Instaloader` | `instaloader>=4.16` | MIT license. Used for public Instagram picture, video-post, and carousel extraction. |
| `Pillow` | `Pillow>=11.0.0` | Historical Permission Notice and Disclaimer license. Used for thumbnail preview image decoding and resizing. |
| `pywebview` | `pywebview>=6.2.1,<7` | BSD-3-Clause. Local desktop UI hosted by the Microsoft Edge WebView2 Runtime on Windows. Include the WebView2 SDK notices and the licenses for pythonnet, clr-loader, Bottle and proxy-tools when packaging. |
| `RapidOCR` | `rapidocr==3.9.2` | Apache License 2.0. Used only by the separately distributed optional OCR component. Its bundled PaddleOCR-derived model files are also distributed under Apache License 2.0; include RapidOCR's package and model notices. |
| `ONNX Runtime` | `onnxruntime==1.30.0` | MIT license. CPU inference runtime used only by the optional OCR component. |
| `PyInstaller` | `pyinstaller>=6.21.0` | GPLv2-or-later with PyInstaller's bootloader exception for distributing bundled applications. Build-time dependency. |

## Runtime Binaries

| Component | How it is used | License / notice |
| --- | --- | --- |
| `ffmpeg` / `ffprobe` | Bundled into the release EXE by `build_exe_latest.bat` when found on `PATH`. | FFmpeg is usually LGPL, but builds configured with GPL options are GPL. If using the Gyan.dev full build shown in local testing, treat the bundled FFmpeg binaries as GPL-covered and include the license files/notices from that exact distribution. |
| Deno | Preferred JavaScript runtime bundled by `build_exe_latest.bat` when available. | MIT license. Include Deno's license text or notice when bundling the binary. |
| Node.js | Fallback JavaScript runtime bundled by `build_exe_latest.bat` when Deno is unavailable. | MIT license for Node.js plus notices for included third-party dependencies. Include Node's license file/notices when bundling the binary. |
| `whisper.cpp` | CPU speech-recognition runtime used only by the separately distributed optional transcription component. | MIT license. Include the license from the exact packaged release. |
| OpenAI Whisper model weights | Multilingual `base` model converted and quantized for `whisper.cpp`. | MIT license. Include the Whisper model license with the component. |
| Silero VAD model | Voice activity detection used before Whisper inference. | MIT license. Include the model project's license with the component. |

## Release Requirement

Before attaching a ZIP or EXE to a public GitHub release, include the third-party license files/notices that match the exact bundled binaries. This matters most for `ffmpeg`/`ffprobe`, because the license obligations depend on the build configuration. The optional OCR ZIP must also include the RapidOCR, PaddleOCR model, ONNX Runtime, and transitive dependency notices produced by its final build environment. The optional transcription ZIP must include the exact `whisper.cpp`, Whisper model, Silero VAD, and binary dependency notices.

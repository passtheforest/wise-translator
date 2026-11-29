#!/bin/bash
cd "$(dirname "$0")"
if [ ! -f "./mac_audio_tap" ]; then
  echo "macOS 오디오 캡처 도우미를 컴파일합니다..."
  swiftc -O -parse-as-library mac_audio_tap.swift -o mac_audio_tap -framework ScreenCaptureKit -framework CoreMedia -framework AVFoundation -framework Foundation
fi
exec ./.venv/bin/python main.py

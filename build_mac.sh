#!/bin/bash
# macOS용 '슬기로운 소리번역기.app'을 만들고 WiseTranslator-macOS.zip으로 묶습니다.
# 사용: ./build_mac.sh [파이썬 경로]   (PySide6, requests, pyinstaller가 설치된 파이썬)
set -euo pipefail
cd "$(dirname "$0")"
PY="${1:-python3}"
APP_NAME="슬기로운 소리번역기"
# 앱 안 실행 파일 이름은 영문이어야 서명이 깨지지 않음 (한글이면 codesign 검사 실패)
EXE_NAME="SoundTranslator"
VERSION=$("$PY" -c "import config; print(config.APP_VERSION)")

echo "▶ 소리 도우미(mac_audio_tap) 컴파일"
swiftc -O -parse-as-library mac_audio_tap.swift -o mac_audio_tap \
  -framework ScreenCaptureKit -framework CoreMedia -framework AVFoundation \
  -framework Foundation -framework CoreGraphics -framework CoreAudio -framework AudioToolbox

echo "▶ 앱 묶기 (v$VERSION)"
rm -rf build dist
"$PY" -m PyInstaller --noconfirm --windowed \
  --name "$EXE_NAME" \
  --icon icon.icns \
  --add-data "icon.png:." \
  --add-binary "mac_audio_tap:." \
  --osx-bundle-identifier com.passtheforest.soundtranslator \
  main.py

mv "dist/$EXE_NAME.app" "dist/$APP_NAME.app"
PLIST="dist/$APP_NAME.app/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$VERSION" "$PLIST"
plutil -replace CFBundleVersion -string "$VERSION" "$PLIST"
plutil -replace CFBundleDisplayName -string "$APP_NAME" "$PLIST"
plutil -replace CFBundleName -string "$APP_NAME" "$PLIST"
plutil -replace LSMinimumSystemVersion -string "13.0" "$PLIST"
plutil -replace NSHighResolutionCapable -bool true "$PLIST"
# 시스템 오디오 녹음 권한 창에 보일 설명 (없으면 macOS가 권한을 묻지 않고 막음)
plutil -replace NSAudioCaptureUsageDescription -string "컴퓨터에서 나오는 소리를 듣고 실시간 한국어 자막을 만들기 위해 필요합니다." "$PLIST"
# Dock에 아이콘을 두지 않고 메뉴 막대에만 둠
plutil -replace LSUIElement -bool true "$PLIST"

# Info.plist를 고쳤으니 다시 서명 (개발자 인증서가 없으면 임시 서명)
codesign --force --deep --sign "${MAC_SIGN_IDENTITY:--}" "dist/$APP_NAME.app"
codesign --verify --deep --strict "dist/$APP_NAME.app"
echo "  서명 확인 완료"

echo "▶ 압축"
(cd dist && ditto -c -k --sequesterRsrc --keepParent "$APP_NAME.app" ../WiseTranslator-macOS.zip)
ls -la WiseTranslator-macOS.zip

@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv_win\Scripts\python.exe" (
    echo [1/3] 윈도우용 가상환경을 생성합니다...
    python -m venv .venv_win
    if errorlevel 1 (
        echo.
        echo [오류] Python 3.10~3.12가 설치되어 있지 않거나 PATH에 없습니다.
        echo https://www.python.org/downloads/ 에서 설치 시 "Add Python to PATH"를 체크해 주세요.
        pause
        exit /b 1
    )
    echo [2/3] 필수 패키지(PySide6, PyAudioWPatch, requests)를 설치합니다...
    .venv_win\Scripts\python.exe -m pip install --upgrade pip
    .venv_win\Scripts\python.exe -m pip install PySide6 requests PyAudioWPatch
)

echo [3/3] 슬기로운 실시간 자막 번역기를 실행합니다...
start "" .venv_win\Scripts\pythonw.exe main.py

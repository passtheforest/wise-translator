@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv_win\Scripts\python.exe" (
    python -m venv .venv_win
    .venv_win\Scripts\python.exe -m pip install --upgrade pip
    .venv_win\Scripts\python.exe -m pip install -r requirements.txt
)

.venv_win\Scripts\python.exe -m pip install pyinstaller
.venv_win\Scripts\pyinstaller.exe --noconfirm --windowed --name "슬기로운소리번역기" --icon icon.ico --add-data "icon.png;." main.py

echo.
echo 빌드 완료! dist\슬기로운소리번역기\슬기로운소리번역기.exe 파일을 사용하시면 됩니다.
pause

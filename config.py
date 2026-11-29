import json
import os
import platform
import shutil
from pathlib import Path

APP_VERSION = "1.2.1"
# GitHub 저장소를 만든 뒤 "아이디/저장소이름" 형식으로 채워두면 자동 업데이트가 동작합니다.
DEFAULT_GITHUB_REPO = ""

APP_DIR = Path(__file__).resolve().parent


def get_user_data_dir() -> Path:
    """업데이트 시 API 키와 용어집이 유지되도록 OS 표준 사용자 설정 폴더 사용."""
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif system == "Darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    data_dir = base / "WiseTranslator"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


USER_DATA_DIR = get_user_data_dir()
CONFIG_PATH = USER_DATA_DIR / "config.json"
LEGACY_CONFIG_PATH = APP_DIR / "config.json"
LOGS_DIR = USER_DATA_DIR / "meeting_logs"

DEFAULT_GLOSSARY = "\n".join([
    "decree=선언문",
    "decrees=선언문",
    "디크리=선언문",
    "Mighty I AM Presence=위대한 I AM 현존",
    "I AM Presence=I AM 현존",
    "Presence=현존",
    "Ascended Masters=상승 마스터",
    "Ascended Master=상승 마스터",
    "Ascended Host=상승한 무리",
    "Ascension=상승",
    "Violet Consuming Flame=정화하는 보라색 불꽃",
    "Tube of Light=빛의 관",
    "Higher Mental Body=상위 멘탈체",
    "Electronic Body=전자체",
    "Great Central Sun=위대한 중심 태양",
    "Sacred Fire=신성한 불꽃",
    "Life Stream=생명류",
    "Law of Forgiveness=용서의 법칙",
    "Law of Grace=은총의 법칙",
    "Saint Germain=세인트저메인",
    "\"I AM\" Activity=\"I AM\" 활동",
    "I AM Activity=\"I AM\" 활동",
    "I AM 존재=I AM 현존",
    "나는 있다=I AM",
])

DEFAULT_CONFIG = {
    "engine": "gemini_only",       # "gemini_only" | "gemini_deepl"
    "gemini_api_key": "",
    "deepl_api_key": "",
    "source_lang": "English",
    "font_size": 24,
    "show_english": True,
    "overlay_opacity": 82,         # 40 ~ 95 (%)
    "glossary": DEFAULT_GLOSSARY,
    "github_repo": DEFAULT_GITHUB_REPO,
    "github_token": "",
}


def load_config() -> dict:
    # 예전 앱 폴더에 config.json이 있었다면 사용자 폴더로 1회 자동 이관
    if not CONFIG_PATH.exists() and LEGACY_CONFIG_PATH.exists():
        try:
            shutil.copy2(LEGACY_CONFIG_PATH, CONFIG_PATH)
        except Exception:
            pass

    if not CONFIG_PATH.exists():
        return dict(DEFAULT_CONFIG)
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        merged = dict(DEFAULT_CONFIG)
        merged.update(data)
        if not merged.get("github_repo") and DEFAULT_GITHUB_REPO:
            merged["github_repo"] = DEFAULT_GITHUB_REPO
        return merged
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

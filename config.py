import datetime
import json
import os
import platform
import shutil
from pathlib import Path

APP_VERSION = "1.3.3"
BILLING_URL = "https://aistudio.google.com/billing"
USD_TO_KRW = 1400.0
# GitHub 저장소를 만든 뒤 "아이디/저장소이름" 형식으로 채워두면 자동 업데이트가 동작합니다.
DEFAULT_GITHUB_REPO = "passtheforest/wise-translator"

GEMINI_MODELS = [
    ("Gemini 3.5 Flash-Lite (초고속 · 최저가 · 추천)", "gemini-3.5-flash-lite"),
    ("Gemini 3.8 Flash (빠름 · 고품질 번역)", "gemini-3.8-flash"),
    ("Gemini 4 Hydrogen (최신 4세대 · 최고 품질)", "gemini-4-hydrogen"),
]
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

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
USAGE_PATH = USER_DATA_DIR / "usage_stats.json"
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
    "gemini_model": DEFAULT_GEMINI_MODEL,
    "deepl_api_key": "",
    "source_lang": "auto",         # "auto" = 말하는 언어 자동 감지 (한국어는 그대로 자막)
    "lang_v2": True,
    "font_size": 20,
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
        # v1.3.2: 예전 기본값 '영어 고정'을 한 번 '자동 감지'로 바꿈 (한국어 영상을 억지로 영어로 듣던 문제)
        if not data.get("lang_v2"):
            merged["source_lang"] = "auto"
            merged["lang_v2"] = True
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


def estimate_cost_usd(model: str, prompt_tokens: int, output_tokens: int) -> float:
    """모델별 100만 토큰당 단가(USD)를 적용해 예상 비용을 계산합니다."""
    m = (model or "").lower()
    if "flash-lite" in m:
        in_rate, out_rate = 0.30, 2.50
    elif "4-neon" in m:
        in_rate, out_rate = 3.00, 15.00
    elif "4-carbon" in m or "4-argon" in m:
        in_rate, out_rate = 2.00, 10.00
    elif "4-hydrogen" in m:
        in_rate, out_rate = 1.50, 7.50
    elif "pro" in m:
        in_rate, out_rate = 2.00, 12.00
    else:
        # gemini-3.8-flash / 3.6-flash 및 기타 기본
        in_rate, out_rate = 0.75, 3.75
    return (prompt_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0


def _empty_usage(month_key: str) -> dict:
    return {
        "month": month_key,
        "requests": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
    }


def load_usage() -> dict:
    month_key = datetime.datetime.now().strftime("%Y-%m")
    if not USAGE_PATH.exists():
        return _empty_usage(month_key)
    try:
        data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        if data.get("month") != month_key:
            return _empty_usage(month_key)
        merged = _empty_usage(month_key)
        merged.update(data)
        return merged
    except Exception:
        return _empty_usage(month_key)


def record_usage(model: str, prompt_tokens: int, output_tokens: int) -> dict:
    usage = load_usage()
    usage["requests"] = int(usage.get("requests", 0)) + 1
    usage["prompt_tokens"] = int(usage.get("prompt_tokens", 0)) + int(prompt_tokens or 0)
    usage["output_tokens"] = int(usage.get("output_tokens", 0)) + int(output_tokens or 0)
    usage["cost_usd"] = float(usage.get("cost_usd", 0.0)) + estimate_cost_usd(
        model, int(prompt_tokens or 0), int(output_tokens or 0)
    )
    USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    USAGE_PATH.write_text(json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8")
    return usage


def reset_usage() -> dict:
    month_key = datetime.datetime.now().strftime("%Y-%m")
    usage = _empty_usage(month_key)
    USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    USAGE_PATH.write_text(json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8")
    return usage

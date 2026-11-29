import base64
import json
import re
from typing import List, Tuple
import requests


def parse_glossary(glossary_text: str) -> List[Tuple[str, str]]:
    entries: List[Tuple[str, str]] = []
    if not glossary_text:
        return entries
    for raw_line in glossary_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        src, dst = line.split("=", 1)
        src, dst = src.strip(), dst.strip()
        if src and dst:
            entries.append((src, dst))
    entries.sort(key=lambda x: len(x[0]), reverse=True)
    return entries


def has_batchim(word: str) -> bool:
    if not word:
        return False
    code = ord(word[-1])
    if code < 0xAC00 or code > 0xD7A3:
        return False
    return (code - 0xAC00) % 28 != 0


def apply_glossary_post_process(text: str, entries: List[Tuple[str, str]]) -> str:
    if not text or not entries:
        return text

    result = text
    for src, dst in entries:
        is_ascii = bool(re.match(r"^[a-zA-Z0-9\s_-]+$", src))
        escaped = re.escape(src)
        pattern_str = rf"\b{escaped}(?![a-zA-Z0-9_])" if is_ascii else escaped
        flags = re.IGNORECASE if is_ascii else 0
        batchim = has_batchim(dst)

        josa_map = {
            "은": "은" if batchim else "는",
            "는": "은" if batchim else "는",
            "이": "이" if batchim else "가",
            "가": "이" if batchim else "가",
            "을": "을" if batchim else "를",
            "를": "을" if batchim else "를",
            "과": "과" if batchim else "와",
            "와": "과" if batchim else "와",
            "으로": "으로" if batchim else "로",
            "로": "으로" if batchim else "로",
        }

        def replacer(match: re.Match) -> str:
            josa = match.group(2)
            if not josa:
                return dst
            return dst + josa_map.get(josa, josa)

        result = re.sub(
            rf"({pattern_str})(은|는|이|가|을|를|과|와|으로|로)?",
            replacer,
            result,
            flags=flags,
        )
    return result


def _escape_xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _unescape_xml(s: str) -> str:
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def translate_with_deepl(text: str, api_key: str) -> str:
    api_key = api_key.strip()
    if not api_key:
        raise ValueError("DeepL API 키가 설정되지 않았습니다.")

    endpoint = (
        "https://api-free.deepl.com/v2/translate"
        if api_key.endswith(":fx")
        else "https://api.deepl.com/v2/translate"
    )
    protected = re.sub(r"\bI AM\b", "<x>I AM</x>", _escape_xml(text))

    resp = requests.post(
        endpoint,
        headers={
            "Authorization": f"DeepL-Auth-Key {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "text": [protected],
            "target_lang": "KO",
            "tag_handling": "xml",
            "ignore_tags": ["x"],
        },
        timeout=15,
    )

    if not resp.ok:
        if resp.status_code == 403:
            raise RuntimeError("DeepL API 키가 올바르지 않습니다 (403).")
        if resp.status_code == 456:
            raise RuntimeError("DeepL 무료 사용량(월 50만 자)을 초과했습니다 (456).")
        raise RuntimeError(f"DeepL API 오류 ({resp.status_code}): {resp.text[:200]}")

    data = resp.json()
    raw = data["translations"][0]["text"]
    cleaned = re.sub(r"</?x>", "", raw)
    return _unescape_xml(cleaned).strip()


def transcribe_and_translate_audio(
    wav_bytes: bytes,
    cfg: dict,
    recent_context: List[str],
) -> Tuple[str, str]:
    """
    WAV 오디오 바이트를 받아 (원문_영어, 번역_한국어) 튜플을 반환.
    음성이 없거나 잡음만 있는 경우 ("", "") 반환.
    """
    gemini_key = (cfg.get("gemini_api_key") or "").strip()
    if not gemini_key:
        raise ValueError("Gemini API 키가 필요합니다. [설정]에서 API 키를 입력해 주세요.")

    engine = cfg.get("engine", "gemini_only")
    source_lang = cfg.get("source_lang", "English")
    entries = parse_glossary(cfg.get("glossary", ""))

    glossary_block = ""
    if entries:
        lines = [f"- {src} -> {dst}" for src, dst in entries[:40]]
        glossary_block = "Mandatory terminology glossary:\n" + "\n".join(lines)

    context_block = ""
    if recent_context:
        context_block = "Recent conversation context (for continuity only, do NOT re-transcribe):\n" + "\n".join(
            f"- {c}" for c in recent_context[-2:]
        )

    need_ko_from_gemini = (engine != "gemini_deepl")

    if need_ko_from_gemini:
        instruction = (
            f"Listen to the audio clip (spoken language: {source_lang}).\n"
            "1) Transcribe the spoken words accurately in the original language into 'en'.\n"
            "2) Translate it into natural, clear, conversational Korean suitable for live meeting subtitles into 'ko'.\n"
            "If the audio contains only silence, background noise, breathing, or unintelligible sounds with no speech, "
            "return {\"en\": \"\", \"ko\": \"\"}.\n"
            f"{glossary_block}\n{context_block}\n"
            "Respond ONLY with a JSON object: {\"en\": \"...\", \"ko\": \"...\"}."
        )
    else:
        instruction = (
            f"Listen to the audio clip (spoken language: {source_lang}).\n"
            "Transcribe the spoken words accurately in the original language into 'en'.\n"
            "If there is only silence or noise with no speech, return {\"en\": \"\"}.\n"
            f"{context_block}\n"
            "Respond ONLY with a JSON object: {\"en\": \"...\"}."
        )

    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={requests.utils.quote(gemini_key)}"
    )

    audio_b64 = base64.b64encode(wav_bytes).decode("ascii")
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": instruction},
                    {
                        "inline_data": {
                            "mime_type": "audio/wav",
                            "data": audio_b64,
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
        },
    }

    resp = requests.post(endpoint, json=payload, timeout=25)
    if not resp.ok:
        if resp.status_code in (400, 403):
            raise RuntimeError(f"Gemini API 키 또는 요청 오류 ({resp.status_code}): {resp.text[:200]}")
        if resp.status_code == 429:
            raise RuntimeError("Gemini API 요청 한도 초과 (429). 잠시 후 자동 재시도합니다.")
        raise RuntimeError(f"Gemini API 오류 ({resp.status_code}): {resp.text[:200]}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return "", ""
    parts = candidates[0].get("content", {}).get("parts") or []
    raw_text = "".join(p.get("text", "") for p in parts).strip()
    if not raw_text:
        return "", ""

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if not m:
            return "", ""
        parsed = json.loads(m.group(0))

    en_text = (parsed.get("en") or "").strip()
    if not en_text:
        return "", ""

    if need_ko_from_gemini:
        ko_text = (parsed.get("ko") or "").strip()
    else:
        deepl_key = (cfg.get("deepl_api_key") or "").strip()
        ko_text = translate_with_deepl(en_text, deepl_key)

    ko_text = apply_glossary_post_process(ko_text, entries)
    return en_text, ko_text

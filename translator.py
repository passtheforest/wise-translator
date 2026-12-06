import base64
import json
import re
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import List, Tuple
import requests
from config import record_usage

_thread_local = threading.local()


def _get_http_session() -> requests.Session:
    """스레드별 HTTP Keep-Alive 세션을 재사용해 TLS 재연결 지연(0.3~0.5초)을 제거합니다."""
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        _thread_local.session = sess
    return sess


class CreditExhaustedError(RuntimeError):
    """Gemini 선불 크레딧 소진 또는 결제/할당량 제한 시 발생."""


class RateLimitError(RuntimeError):
    """429·5xx: 잠깐 쉬었다가 다시 보내야 하는 경우."""


class ApiKeyError(RuntimeError):
    """API 키가 틀렸거나 막혔을 때 (400 API_KEY_INVALID, 401, 403)."""


class ModelNotFoundError(RuntimeError):
    """설정된 모델 이름이 더 이상 없을 때 (404)."""


# 측정해 보면 대부분 1~2.5초 안에 오지만, 가끔 10초 넘게 걸리는 응답이 섞여 자막이 밀립니다.
# 그래서 HEDGE_AFTER초 안에 답이 없으면 같은 요청을 한 번 더 보내고 먼저 온 답을 씁니다.
HEDGE_AFTER = 3.0
REQUEST_TIMEOUT = 9.0
_hedge_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gemini")
_NO_THINKING_CONFIG: set = set()


def _post_once(endpoint: str, payload: dict) -> requests.Response:
    return _get_http_session().post(endpoint, json=payload, timeout=REQUEST_TIMEOUT)


def _post_hedged(endpoint: str, payload: dict) -> requests.Response:
    first = _hedge_pool.submit(_post_once, endpoint, payload)
    done, _ = wait([first], timeout=HEDGE_AFTER)
    if done:
        return first.result()
    second = _hedge_pool.submit(_post_once, endpoint, payload)
    futures = [first, second]
    last_exc: Exception | None = None
    while futures:
        done, pending = wait(futures, timeout=REQUEST_TIMEOUT + 1, return_when=FIRST_COMPLETED)
        if not done:
            break
        for f in done:
            futures.remove(f)
            try:
                return f.result()
            except Exception as exc:  # 한쪽이 실패해도 다른 쪽을 기다림
                last_exc = exc
    raise last_exc or TimeoutError("Gemini 응답 시간 초과")


def _is_credit_exhausted(status_code: int, body_text: str) -> bool:
    lower = (body_text or "").lower()
    if status_code in (402, 403, 429):
        keywords = ("prepaid", "credit", "balance", "billing", "payment")
        if any(k in lower for k in keywords):
            return True
    return False


_EXCLUDED_MODEL_KEYWORDS = (
    "embedding",
    "transcribe",
    "omni",
    "nano",
    "banana",
    "customtools",
    "aqa",
    "imagen",
    "veo",
    "tts",
    "robotics",
    "computer-use",
    "deep-research",
    "live",
    "native-audio",
    "image",
)


def fetch_available_gemini_models(api_key: str) -> List[Tuple[str, str]]:
    """
    Google Gemini API에서 현재 사용 가능한 generateContent 모델 목록을 실시간 조회합니다.
    반환값: [(표시이름, 모델ID), ...]
    """
    api_key = (api_key or "").strip()
    if not api_key:
        raise ValueError("Gemini API 키를 먼저 입력해 주세요.")

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models"
        f"?key={requests.utils.quote(api_key)}&pageSize=100"
    )
    resp = requests.get(url, timeout=12)
    if not resp.ok:
        raise RuntimeError(f"모델 목록 조회 실패 ({resp.status_code}): {resp.text[:160]}")

    data = resp.json()
    raw_models = data.get("models") or []
    results: List[Tuple[str, str]] = []
    seen = set()

    for m in raw_models:
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        full_name = m.get("name") or ""
        model_id = full_name.replace("models/", "").strip()
        lower_id = model_id.lower()
        if not model_id or "gemini" not in lower_id:
            continue
        if any(kw in lower_id for kw in _EXCLUDED_MODEL_KEYWORDS):
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        display_name = (m.get("displayName") or model_id).strip()
        label = f"{display_name} ({model_id})" if display_name.lower() != lower_id else model_id
        results.append((label, model_id))

    # 최신 세대/버전(숫자 높은 순)이 위로 오도록 정렬
    def sort_key(item: Tuple[str, str]):
        mid = item[1].lower()
        nums = [int(n) for n in re.findall(r"\d+", mid)[:2]]
        major = nums[0] if len(nums) > 0 else 0
        minor = nums[1] if len(nums) > 1 else 0
        is_latest = 1 if "latest" in mid else 0
        is_preview = 0 if ("preview" in mid or "exp" in mid) else 1
        return (-major, -minor, -is_latest, -is_preview, mid)

    results.sort(key=sort_key)
    return results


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
    source_lang = cfg.get("source_lang", "auto") or "auto"
    auto_lang = source_lang == "auto"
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

    if auto_lang:
        lang_line = (
            "First identify the spoken language yourself (it may be English, Korean, Japanese, or anything else). "
            "Never assume it is English.\n"
        )
        en_rule = "Transcribe ALL spoken words exactly, in the language actually spoken, into 'en' (the field name is fixed; it may contain any language).\n"
        ko_rule = (
            "Into 'ko': if the speech is already Korean, write the same Korean sentence cleaned up (do NOT translate or paraphrase). "
            "Otherwise translate it into natural, clear, conversational Korean suitable for live subtitles.\n"
        )
    else:
        lang_line = f"Spoken language: {source_lang}.\n"
        en_rule = "Transcribe ALL spoken words accurately in the original language into 'en'.\n"
        ko_rule = "Translate it into natural, clear, conversational Korean suitable for live subtitles into 'ko'.\n"

    if need_ko_from_gemini:
        instruction = (
            "Listen carefully to the audio clip. " + lang_line +
            "There may be background music or video sound effects; focus on the human speech.\n"
            "1) " + en_rule +
            "2) " + ko_rule +
            "Only if there is NO human speech at all (pure silence or only music/noise), "
            "return {\"en\": \"\", \"ko\": \"\"}.\n"
            f"{glossary_block}\n{context_block}\n"
            "Respond ONLY with a JSON object: {\"en\": \"...\", \"ko\": \"...\"}."
        )
    else:
        instruction = (
            "Listen carefully to the audio clip. " + lang_line +
            "Focus on human speech even if background music is present.\n" + en_rule +
            "Only if there is NO human speech at all, return {\"en\": \"\"}.\n"
            f"{context_block}\n"
            "Respond ONLY with a JSON object: {\"en\": \"...\"}."
        )

    model = (cfg.get("gemini_model") or "gemini-3.5-flash-lite").strip()
    if model == "gemini-2.5-flash":
        model = "gemini-3.5-flash-lite"

    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{requests.utils.quote(model)}:generateContent?key={requests.utils.quote(gemini_key)}"
    )

    audio_b64 = base64.b64encode(wav_bytes).decode("ascii")
    gen_config = {
        "responseMimeType": "application/json",
        "temperature": 0.1,
    }
    # flash-lite는 thinking 자체가 없고, 일반 Flash(3.5~3.8)는 thinkingBudget=0으로 속도 2~5배 향상
    if "flash" in model.lower() and "flash-lite" not in model.lower():
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}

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
        "generationConfig": gen_config,
    }

    if model in _NO_THINKING_CONFIG:
        gen_config.pop("thinkingConfig", None)

    resp = _post_hedged(endpoint, payload)
    # 일부 모델에서 thinkingConfig를 지원하지 않아 400이 나면 제거 후 1회 재시도 (이후로는 처음부터 빼고 보냄)
    if resp.status_code == 400 and "thinkingConfig" in gen_config:
        _NO_THINKING_CONFIG.add(model)
        gen_config.pop("thinkingConfig", None)
        resp = _post_hedged(endpoint, payload)
    if not resp.ok:
        if _is_credit_exhausted(resp.status_code, resp.text):
            raise CreditExhaustedError(
                f"Gemini 선불 크레딧이 모두 소진되었거나 결제 확인이 필요합니다 ({resp.status_code})."
            )
        if resp.status_code == 404:
            raise ModelNotFoundError(
                f"선택한 Gemini 모델({model})을 쓸 수 없습니다. [설정]에서 '목록 새로고침' 후 다른 모델을 골라 주세요."
            )
        body = resp.text or ""
        if resp.status_code in (401, 403) or (resp.status_code == 400 and "API_KEY" in body.upper()):
            raise ApiKeyError(f"Gemini API 키 오류 ({resp.status_code}): {body[:300]}")
        if resp.status_code == 400:
            raise RuntimeError(f"Gemini 요청 오류 (400): {body[:300]}")
        if resp.status_code in (429, 500, 502, 503, 504):
            raise RateLimitError(f"Gemini 서버가 바쁩니다 ({resp.status_code}). 잠시 쉬었다가 이어갑니다.")
        raise RuntimeError(f"Gemini API 오류 ({resp.status_code}): {resp.text[:200]}")

    data = resp.json()
    usage_meta = data.get("usageMetadata") or {}
    p_tok = int(usage_meta.get("promptTokenCount") or 0)
    c_tok = int(usage_meta.get("candidatesTokenCount") or 0) + int(usage_meta.get("thoughtsTokenCount") or 0)
    if p_tok > 0 or c_tok > 0:
        try:
            record_usage(model, p_tok, c_tok)
        except Exception:
            pass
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
        try:
            parsed = json.loads(m.group(0))
        except json.JSONDecodeError:
            return "", ""
    if not isinstance(parsed, dict):
        return "", ""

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

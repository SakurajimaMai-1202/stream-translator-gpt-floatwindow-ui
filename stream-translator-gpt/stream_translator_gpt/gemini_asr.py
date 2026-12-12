"""Shared Gemini Interactions REST client. No model runtime imports."""
import base64
import io
import json
import re
import wave
from urllib.parse import urlsplit

import httpx


DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta"
LANGUAGES = {
    "ja": "ja-JP", "ko": "ko-KR", "en": "en-US", "yue": "yue-Hant-HK",
    "zh": "cmn-Hans-CN", "zh-cn": "cmn-Hans-CN", "zh-hans": "cmn-Hans-CN",
    "zh-tw": "cmn-Hant-TW", "zh-hant": "cmn-Hant-TW",
}


def normalize_base(value):
    value = value.strip() if isinstance(value, str) else ""
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and url.username is None
                and url.port != 0 and not re.search(r"[\s\\?#]", value)):
            value = value.rstrip("/")
            # A bare host (e.g. a gateway root) would 404 on /interactions; add the API version.
            return value + "/v1beta" if not urlsplit(value).path else value
    except ValueError:
        pass
    return DEFAULT_BASE


def parse_vocabulary(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        value = parsed if isinstance(parsed, list) else value.splitlines()
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(v.strip()[:60] for v in value if isinstance(v, str) and v.strip()))[:100]


def wav_bytes(pcm, rate=16000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(pcm)
    return buffer.getvalue()


class AsrError(Exception):
    def __init__(self, category, message, warning=False):
        self.category = category
        self.warning = warning
        super().__init__("Gemini 雲端 ASR：" + message)


def classify(response, model, key, audio):
    status = response.status_code
    if status == 429:
        return AsrError("quota", "已超過配額（HTTP 429），請稍後再試", True)
    if status >= 500:
        return AsrError("server", f"伺服器錯誤（HTTPStatusError HTTP {status}）", True)
    detail = ""
    try:
        payload = response.json()
        if isinstance(payload, list) and payload:
            payload = payload[0]  # the Interactions endpoint wraps errors in a list
        error = payload["error"]
        detail = str(error.get("message") or "")
        invalid = ("API_KEY_INVALID" in str(error) or
                   re.search(r"api key (?:is )?(?:not valid|invalid)|invalid api key", detail, re.I))
    except (ValueError, KeyError, TypeError, AttributeError):
        invalid = False
    if status in (401, 403) or (status == 400 and invalid):
        category, message = "key", "金鑰無效或沒有權限"
    elif status == 404:
        category, message = "model", f"找不到模型 {model}"
    else:
        category, message = "request", f"請求被拒絕（HTTP {status}）"

    def sanitize(text):
        text = text.replace(audio, "[音訊]").replace(key, "[已遮蔽]")
        text = re.sub(r"[A-Za-z0-9+/]{40,}={0,2}", "[已遮蔽]", text)
        return " ".join(text.split())[:200]

    return AsrError(category, sanitize(message) + ("：" + sanitize(detail) if detail else ""))


class GeminiClient:
    def __init__(self, base_url=None, proxy=None):
        self.url = normalize_base(base_url) + "/interactions"
        self.client = httpx.Client(timeout=15, proxy=proxy or None)

    def close(self):
        self.client.close()

    def transcribe(self, model, key, wav, language="", vocabulary=None):
        if not key:
            raise AsrError("key", "需要 Google API 金鑰")
        code = (language or "").strip().lower().replace("_", "-")
        hint = LANGUAGES.get(code, code if re.fullmatch("[a-z]{2,3}", code) else None)
        config = {}
        if hint:
            config["language_codes"] = [hint]
        if vocabulary:
            config["custom_vocabulary"] = vocabulary
        audio = base64.b64encode(wav).decode("ascii")
        response = self.client.post(self.url, headers={"x-goog-api-key": key}, json={
            "model": model,
            "input": [{"type": "audio", "mime_type": "audio/wav", "data": audio}],
            "generation_config": {"transcription_config": config},
        })
        if response.status_code != 200:
            raise classify(response, model, key, audio)
        data = response.json() if response.content else {}
        return "".join(
            item.get("text") or ""
            for step in data.get("steps") or [] if step.get("type") == "model_output"
            for item in step.get("content") or [] if item.get("type") == "text"
        )


def asr_error(exc):
    if isinstance(exc, AsrError):
        return exc
    name = type(exc).__name__
    return AsrError(name, f"轉錄請求失敗（{name}）", True)

import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from config import settings

_RETRY_IN_RE = re.compile(r"retry\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*s", re.I)
_THINK_RE = re.compile(r"<think>.*?</think>", re.I | re.S)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.I | re.S)


class AIRateLimitError(RuntimeError):
    """Signalisiert, dass alle konfigurierten KI-Anbieter ihr Limit erreicht haben."""


def is_free_openrouter_model(model_id: str) -> bool:
    """Prueft, ob eine OpenRouter-Modell-ID garantiert $0/Token kostet."""
    m = (model_id or "").strip().lower()
    return m == "openrouter/free" or m.endswith(":free")


def extract_json_payload(raw_text: str) -> Dict[str, Any]:
    """
    Extrahiert ein JSON-Objekt robust aus Modellantworten
    (entfernt <think>-Bloecke, Markdown-Codefences und eventuellen Begleittext).
    """
    if not raw_text:
        raise ValueError("Leere KI-Antwort")

    text = _THINK_RE.sub("", raw_text).strip()

    # 1. Direktversuch
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"results": parsed}
    except json.JSONDecodeError:
        pass

    # 2. Markdown-Codeblock ```json ... ```
    for m in _FENCE_RE.finditer(text):
        candidate = m.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"results": parsed}
        except json.JSONDecodeError:
            continue

    # 3. Aeusserstes {...} oder [...] herausschneiden
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        try:
            parsed = json.loads(text[first_brace : last_brace + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    first_brack = text.find("[")
    last_brack = text.rfind("]")
    if first_brack != -1 and last_brack > first_brack:
        try:
            parsed = json.loads(text[first_brack : last_brack + 1])
            if isinstance(parsed, list):
                return {"results": parsed}
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Konnte kein valides JSON aus KI-Antwort parsen: {text[:180]}")


class LLMRouter:
    """
    Zweistufiger KI-Router fuer V5.2:
      - Primaer: Google Gemini (`gemini-3.5-flash-lite`)
      - Automatischer Fallback: OpenRouter mit kuratierter `:free`-Modellkette
    Ohne neue Python-Abhaengigkeiten (nutzt `google-genai` + `requests`).
    """

    def __init__(self, gemini_client: Any = None, http_session: Optional[requests.Session] = None) -> None:
        self.provider_mode = settings.ai_provider  # "auto" | "gemini" | "openrouter"
        self._gemini_client = gemini_client
        self._session = http_session or requests.Session()
        self._last_gemini_ts: float = 0.0
        self._last_openrouter_ts: float = 0.0
        self.gemini_exhausted: bool = False
        self.openrouter_exhausted: bool = False
        self.stats: Dict[str, Any] = {
            "gemini_calls": 0,
            "openrouter_calls": 0,
            "failover_triggered": False,
            "models_used": [],
        }

    def has_gemini(self) -> bool:
        return bool(self._gemini_client is not None or settings.gemini_api_key)

    def has_openrouter(self) -> bool:
        return bool(settings.openrouter_api_key and self._allowed_openrouter_models())

    def _allowed_openrouter_models(self) -> List[str]:
        models = list(settings.openrouter_models or [])
        if settings.openrouter_free_only:
            filtered = [m for m in models if is_free_openrouter_model(m)]
            dropped = [m for m in models if not is_free_openrouter_model(m)]
            if dropped:
                print(
                    f"  [OpenRouter-Schutz] Ignoriere kostenpflichtige Modelle "
                    f"(OPENROUTER_FREE_ONLY=true): {', '.join(dropped)}"
                )
            return filtered
        return models

    def _get_gemini_client(self) -> Any:
        if self._gemini_client is None:
            from google import genai
            self._gemini_client = genai.Client(api_key=settings.gemini_api_key)
        return self._gemini_client

    def _record_model(self, label: str) -> None:
        if label not in self.stats["models_used"]:
            self.stats["models_used"].append(label)

    def describe_mode(self) -> str:
        if self.provider_mode == "openrouter":
            return f"openrouter ({len(self._allowed_openrouter_models())} Modelle)"
        if self.provider_mode == "gemini":
            return f"gemini ({settings.gemini_model})"
        fb = (
            f"OpenRouter-Fallback ({len(self._allowed_openrouter_models())} :free-Modelle)"
            if self.has_openrouter()
            else "kein OpenRouter-Key gesetzt"
        )
        return f"auto (Gemini {settings.gemini_model} -> {fb})"

    def _call_gemini(self, prompt: str, can_failover: bool) -> Dict[str, Any]:
        if self._last_gemini_ts > 0 and settings.gemini_delay_sec > 0:
            wait_gap = settings.gemini_delay_sec - (time.monotonic() - self._last_gemini_ts)
            if wait_gap > 0:
                time.sleep(wait_gap)

        client = self._get_gemini_client()
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=settings.gemini_model,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                self._last_gemini_ts = time.monotonic()
                parsed = extract_json_payload(response.text or "")
                self.stats["gemini_calls"] += 1
                self._record_model(f"gemini:{settings.gemini_model}")
                return parsed
            except Exception as exc:
                self._last_gemini_ts = time.monotonic()
                last_exc = exc
                msg = str(exc)
                msg_l = msg.lower()
                is_429 = "429" in msg_l or "resource_exhausted" in msg_l
                is_transient = any(code in msg_l for code in ("503", "500", "unavailable"))

                if is_429:
                    # Wenn OpenRouter als Fallback bereitsteht -> sofort umschalten statt 55s warten!
                    if can_failover:
                        self.gemini_exhausted = True
                        raise AIRateLimitError(f"Gemini 429 -> Failover: {msg[:140]}") from exc
                    if "per day" in msg_l or "perday" in msg_l:
                        self.gemini_exhausted = True
                        raise AIRateLimitError(f"Gemini Tageslimit erreicht: {msg[:160]}") from exc
                    match = _RETRY_IN_RE.search(msg)
                    wait_s = float(match.group(1)) + 2.0 if match else 18.0
                    if attempt == 0 and wait_s <= settings.gemini_max_retry_wait_sec:
                        print(f"  [Gemini 429] Warte {wait_s:.0f}s vor erneutem Versuch...")
                        time.sleep(wait_s)
                        continue
                    self.gemini_exhausted = True
                    raise AIRateLimitError(f"Gemini Rate-Limit (429): {msg[:160]}") from exc

                if is_transient and attempt == 0:
                    time.sleep(3.0)
                    continue
                if can_failover:
                    raise AIRateLimitError(f"Gemini Fehler -> Failover: {msg[:140]}") from exc
                raise

        if last_exc:
            raise last_exc
        return {}

    def _call_openrouter_once(
        self,
        model_id: str,
        prompt: str,
        use_json_format: bool = True,
    ) -> requests.Response:
        if self._last_openrouter_ts > 0 and settings.openrouter_delay_sec > 0:
            wait_gap = settings.openrouter_delay_sec - (time.monotonic() - self._last_openrouter_ts)
            if wait_gap > 0:
                time.sleep(wait_gap)

        payload: Dict[str, Any] = {
            "model": model_id,
            "messages": [
                {
                    "role": "system",
                    "content": "Antworte ausschliesslich mit validem JSON ohne Markdown und ohne Zusatztext.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,
        }
        if use_json_format:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {settings.openrouter_api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/elektro-reselling-agent",
            "X-Title": "Elektro-Reselling Agent V5.2",
        }
        resp = self._session.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=settings.openrouter_timeout_sec,
        )
        self._last_openrouter_ts = time.monotonic()
        return resp

    def _call_openrouter(self, prompt: str) -> Dict[str, Any]:
        models = self._allowed_openrouter_models()
        if not models:
            raise AIRateLimitError("OpenRouter hat keine freigegebenen Modelle.")

        last_error = ""
        for model_id in models:
            try:
                resp = self._call_openrouter_once(model_id, prompt, use_json_format=True)

                # Manche freien Modelle lehnen response_format=json_object mit 400 ab -> 1x ohne versuchen
                if resp.status_code == 400 and "response_format" in (resp.text or "").lower():
                    resp = self._call_openrouter_once(model_id, prompt, use_json_format=False)

                if resp.status_code == 402:
                    self.openrouter_exhausted = True
                    raise AIRateLimitError(
                        f"OpenRouter 402 (Key-Limit oder Guthaben pruefen): {resp.text[:160]}"
                    )

                if resp.status_code == 401:
                    self.openrouter_exhausted = True
                    raise AIRateLimitError("OpenRouter 401: OPENROUTER_API_KEY ungueltig.")

                if resp.status_code == 429:
                    body_l = (resp.text or "").lower()
                    # Account-weites Tageslimit -> nicht weitere Modelle durchprobieren
                    if any(k in body_l for k in ("per-day", "per day", "daily", "free-models-per-day")):
                        self.openrouter_exhausted = True
                        raise AIRateLimitError(f"OpenRouter Tageslimit (429): {resp.text[:160]}")
                    last_error = f"{model_id} 429 upstream"
                    print(f"  [OpenRouter] {model_id} temporaer 429 -> naechstes Modell...")
                    continue

                if resp.status_code in (404, 502, 503, 504):
                    last_error = f"{model_id} HTTP {resp.status_code}"
                    print(f"  [OpenRouter] {model_id} HTTP {resp.status_code} -> naechstes Modell...")
                    continue

                resp.raise_for_status()
                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    last_error = f"{model_id} leere choices"
                    continue
                content = (choices[0].get("message") or {}).get("content") or ""
                parsed = extract_json_payload(content)
                used_model = data.get("model") or model_id
                self.stats["openrouter_calls"] += 1
                self._record_model(f"openrouter:{used_model}")
                return parsed
            except AIRateLimitError:
                raise
            except Exception as exc:
                last_error = f"{model_id}: {exc}"
                print(f"  [OpenRouter-Hinweis] {model_id} fehlgeschlagen ({str(exc)[:90]}) -> naechstes Modell...")
                continue

        self.openrouter_exhausted = True
        raise AIRateLimitError(f"Alle OpenRouter-Modelle erschoepft ({last_error[:140]})")

    def generate_json(self, prompt: str) -> Tuple[Dict[str, Any], str]:
        """
        Fuehrt einen JSON-Prompt ueber den aktiven Provider aus und gibt `(payload, provider_used)` zurueck.
        Schaltet im `auto`-Modus nahtlos von Gemini auf OpenRouter um.
        """
        if self.provider_mode == "openrouter":
            if self.openrouter_exhausted or not self.has_openrouter():
                raise AIRateLimitError("OpenRouter nicht konfiguriert oder erschoepft.")
            return self._call_openrouter(prompt), "openrouter"

        if self.provider_mode == "gemini":
            if self.gemini_exhausted or not self.has_gemini():
                raise AIRateLimitError("Gemini nicht konfiguriert oder erschoepft.")
            return self._call_gemini(prompt, can_failover=False), "gemini"

        # --- auto-Modus: Gemini primaer -> OpenRouter Fallback ---
        can_fb = self.has_openrouter() and not self.openrouter_exhausted
        if self.has_gemini() and not self.gemini_exhausted:
            try:
                return self._call_gemini(prompt, can_failover=can_fb), "gemini"
            except AIRateLimitError as exc:
                if can_fb:
                    if not self.stats["failover_triggered"]:
                        print(f"  [KI-Failover] {exc} -> schalte fuer diesen Lauf auf OpenRouter um!")
                        self.stats["failover_triggered"] = True
                    return self._call_openrouter(prompt), "openrouter"
                raise

        if can_fb:
            if not self.stats["failover_triggered"] and self.has_gemini():
                self.stats["failover_triggered"] = True
            return self._call_openrouter(prompt), "openrouter"

        raise AIRateLimitError("Weder Gemini noch OpenRouter verfuegbar/frei.")

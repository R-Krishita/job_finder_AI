import logging
import time
from typing import Any, Dict, List, Optional
import httpx
from config.settings import settings

logger = logging.getLogger(__name__)

_DISCOVERED_GEMINI_CACHE: Optional[List[str]] = None


def has_any_llm_key() -> bool:
    """Return True if at least one LLM provider API key is configured."""
    return bool(settings.GEMINI_API_KEY or settings.OPENAI_API_KEY or settings.ANTHROPIC_API_KEY)


def _provider_has_key(model_name: str) -> bool:
    m = model_name.lower()
    if m.startswith("gemini/"):
        return bool(settings.GEMINI_API_KEY)
    if m.startswith("anthropic/") or "claude" in m:
        return bool(settings.ANTHROPIC_API_KEY)
    if m.startswith("gpt-") or m.startswith("o1") or m.startswith("o3") or m.startswith("openai/"):
        return bool(settings.OPENAI_API_KEY)
    return has_any_llm_key()


def discover_active_gemini_models() -> List[str]:
    """Query Google's live models list so retired 404 models auto-heal without code changes."""
    global _DISCOVERED_GEMINI_CACHE
    if _DISCOVERED_GEMINI_CACHE is not None:
        return _DISCOVERED_GEMINI_CACHE
    if not settings.GEMINI_API_KEY:
        return []

    discovered: List[str] = []
    try:
        resp = httpx.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": settings.GEMINI_API_KEY},
            timeout=8.0,
        )
        if resp.status_code == 200:
            import re
            scored: List[tuple[tuple[int, int, int], str]] = []
            for item in resp.json().get("models", []):
                methods = item.get("supportedGenerationMethods") or []
                name = item.get("name", "")  # e.g. "models/gemini-3.5-flash-lite"
                low = name.lower()
                if "generateContent" not in methods or "flash" not in low:
                    continue
                if any(skip in low for skip in ("preview", "exp", "omni", "image", "audio", "tts", "live")):
                    continue
                m = re.search(r"gemini-(\d+)(?:\.(\d+))?-flash", low)
                if not m:
                    continue
                major, minor = int(m.group(1)), int(m.group(2) or 0)
                is_lite = 1 if "lite" in low else 0
                scored.append(((major, minor, is_lite), name.replace("models/", "gemini/")))
            scored.sort(reverse=True)
            discovered = [model_id for _, model_id in scored[:6]]
    except Exception as e:
        logger.debug(f"Could not discover active Gemini models: {e}")

    _DISCOVERED_GEMINI_CACHE = discovered
    return discovered


def _candidate_models() -> List[str]:
    raw = [settings.LLM_MODEL] + [
        m.strip() for m in (settings.LLM_FALLBACK_MODELS or "").split(",") if m.strip()
    ]
    seen = set()
    candidates: List[str] = []
    for m in raw:
        if m not in seen and _provider_has_key(m):
            seen.add(m)
            candidates.append(m)
    return candidates


def complete_llm(
    messages: List[Dict[str, str]],
    response_format: Optional[Dict[str, str]] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
) -> str:
    """
    Call LiteLLM across configured primary + fallback models with retry on 503
    and dynamic Gemini model discovery on 404 model retirements.
    """
    import litellm
    litellm.drop_params = True
    litellm.suppress_debug_info = True
    for noisy_logger in ("LiteLLM", "LiteLLM Proxy", "LiteLLM Router"):
        logging.getLogger(noisy_logger).setLevel(logging.ERROR)

    candidates = _candidate_models()
    if not candidates:
        raise RuntimeError("No LLM API keys configured for candidate models.")

    last_error: Optional[Exception] = None
    tried = set()
    idx = 0

    while idx < len(candidates):
        model = candidates[idx]
        idx += 1
        if model in tried:
            continue
        tried.add(model)

        kwargs: Dict[str, Any] = {"model": model, "messages": messages, "timeout": 30}
        if response_format:
            kwargs["response_format"] = response_format
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if temperature is not None:
            kwargs["temperature"] = temperature

        for attempt in range(2):
            try:
                res = litellm.completion(**kwargs)
                return res.choices[0].message.content
            except Exception as e:
                last_error = e
                err_str = str(e).lower()
                if "404" in err_str or "not found" in err_str or "no longer available" in err_str:
                    logger.warning(f"Model {model} unavailable (404). Discovering active Gemini models...")
                    for fresh in discover_active_gemini_models():
                        if fresh not in tried and fresh not in candidates:
                            candidates.append(fresh)
                    break  # Move immediately to next model
                if ("503" in err_str or "unavailable" in err_str or "429" in err_str) and attempt == 0:
                    time.sleep(1.5)
                    continue
                logger.warning(f"Model {model} failed ({type(e).__name__}); trying next fallback.")
                break

    raise last_error or RuntimeError("All configured LLM models failed.")

"""Async LLM client with dynamic Groq & Gemini model discovery, cooldowns, and fallback chain."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, NamedTuple

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_shared_client: httpx.AsyncClient | None = None

GROQ_FALLBACK_MODELS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
    "llama-3.1-8b-instant",
)

_GROQ_EXCLUDED_SUBSTRINGS = (
    "whisper",
    "orpheus",
    "prompt-guard",
    "safeguard",
    "guard",
    "tts",
    "audio",
    "embed",
    "allam",
    "vision",
)

GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.5-pro",
    "gemini-flash-lite-latest",
)

_GEMINI_EXCLUDED_SUBSTRINGS = (
    "embedding",
    "aqa",
    "imagen",
    "veo",
    "tts",
    "audio",
    "live",
    "robotics",
    "computer-use",
    "image",
    "vision",
    "gemma",
    "learnlm",
    "transcribe",
    "nano-banana",
    "customtools",
    "omni",
    "gemini-4-",
)


class LLMError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class ModelOutputError(LLMError):
    """HTTP 200 completed response whose body was not valid JSON."""

    def __init__(self, previous_output: str) -> None:
        self.previous_output = previous_output
        super().__init__("Model returned invalid JSON")


class ProviderResult(NamedTuple):
    text: str
    model: str
    provider: str


def _key_tag(api_key: str) -> str:
    """Collision-free short identifier (keys from the same vendor share long prefixes like AQ.Ab8RN6)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def set_shared_client(client: httpx.AsyncClient | None) -> None:
    global _shared_client
    _shared_client = client


def _is_usable_groq_model(model_id: str) -> bool:
    low = model_id.lower()
    if any(bad in low for bad in _GROQ_EXCLUDED_SUBSTRINGS):
        return False
    return bool(low)


def _rank_groq_model(model_id: str) -> tuple[int, int, str]:
    if model_id in GROQ_FALLBACK_MODELS:
        return (0, GROQ_FALLBACK_MODELS.index(model_id), model_id)
    low = model_id.lower()
    if "gpt-oss-120b" in low:
        tier = 0
    elif "qwen" in low:
        tier = 1
    elif "gpt-oss-20b" in low:
        tier = 2
    elif "llama" in low:
        tier = 3
    else:
        tier = 4
    return (1, tier, model_id)


def _is_usable_gemini_model(model_id: str, methods: list[str]) -> bool:
    if "generateContent" not in methods:
        return False
    low = model_id.lower()
    if not low.startswith("gemini-"):
        return False
    if any(bad in low for bad in _GEMINI_EXCLUDED_SUBSTRINGS):
        return False
    return True


def _rank_gemini_model(model_id: str) -> tuple[int, int, str]:
    if model_id in GEMINI_FALLBACK_MODELS:
        return (0, GEMINI_FALLBACK_MODELS.index(model_id), model_id)
    low = model_id.lower()
    is_preview = "preview" in low or "exp" in low
    if "flash-lite" in low:
        tier = 1
    elif "flash" in low:
        tier = 0
    elif "pro" in low:
        tier = 2
    else:
        tier = 3
    return (2 if is_preview else 1, tier, model_id)


class DynamicModelSelector:
    """Dynamically discovers available models for a provider and fails over on errors."""

    def __init__(
        self,
        provider_name: str,
        fallback_models: tuple[str, ...],
        discovery_ttl: float = 1800.0,
    ) -> None:
        self.provider_name = provider_name
        self.fallback_models = fallback_models
        self._discovery_ttl = discovery_ttl
        self._discovered: dict[str, tuple[float, list[str]]] = {}
        self._cooldown_until: dict[str, float] = {}
        self._last_good: dict[str, str] = {}

    def reset(self) -> None:
        self._discovered.clear()
        self._cooldown_until.clear()
        self._last_good.clear()

    def _cd_key(self, key_tag: str, model: str) -> str:
        return f"{key_tag}|{model}"

    def mark_success(self, key_tag: str, model: str) -> None:
        self._cooldown_until.pop(self._cd_key(key_tag, model), None)
        self._last_good[key_tag] = model

    def mark_failure(self, key_tag: str, model: str, status_code: int | None = None) -> None:
        # 404/400 -> dead/unsupported model (30m cooldown); 429/5xx -> temporary cooldown
        ttl = 1800.0 if status_code in (400, 404) else (25.0 if self.provider_name == "groq" else 60.0)
        self._cooldown_until[self._cd_key(key_tag, model)] = time.monotonic() + ttl
        if self._last_good.get(key_tag) == model:
            self._last_good.pop(key_tag, None)

    async def discover(
        self, base_url: str, api_key: str, *, timeout: float = 2.0, connect_timeout: float = 1.5
    ) -> list[str]:
        cache_key = f"{base_url.rstrip('/')}|{_key_tag(api_key)}"
        now = time.monotonic()
        cached = self._discovered.get(cache_key)
        if cached is not None and now - cached[0] < self._discovery_ttl:
            return cached[1]

        url = f"{base_url.rstrip('/')}/models"
        headers = (
            {"x-goog-api-key": api_key}
            if self.provider_name == "gemini"
            else {"Authorization": f"Bearer {api_key}"}
        )
        limits = httpx.Timeout(timeout, connect=min(connect_timeout, timeout))
        try:
            if _shared_client is not None:
                resp = await _shared_client.get(url, headers=headers, timeout=limits)
            else:
                async with httpx.AsyncClient(timeout=limits) as client:
                    resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:
                logger.warning("[%s] model discovery HTTP %d", self.provider_name, resp.status_code)
                return []
            data = resp.json()
            if not isinstance(data, dict):
                return []

            usable: list[str] = []
            if self.provider_name == "gemini":
                raw = data.get("models") or []
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("name", "")
                    methods = item.get("supportedGenerationMethods") or []
                    if isinstance(name, str) and isinstance(methods, list):
                        mid = name.removeprefix("models/")
                        if _is_usable_gemini_model(mid, methods):
                            usable.append(mid)
                ranked = sorted(set(usable), key=_rank_gemini_model)
            else:
                raw = data.get("data") or []
                for item in raw:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        mid = item["id"]
                        if _is_usable_groq_model(mid):
                            usable.append(mid)
                ranked = sorted(set(usable), key=_rank_groq_model)

            self._discovered[cache_key] = (now, ranked)
            if ranked:
                logger.info("[%s] discovered %d models; top=%s", self.provider_name, len(ranked), ranked[:5])
            return ranked
        except Exception as exc:
            logger.warning("[%s] model discovery skipped (%s)", self.provider_name, type(exc).__name__)
            return []

    async def candidates(
        self,
        configured_models: tuple[str, ...],
        api_key: str,
        base_url: str,
        remaining_budget: float,
        connect_timeout: float,
        *,
        preferred_first: str | None = None,
    ) -> list[str]:
        key_tag = _key_tag(api_key)
        cache_key = f"{base_url.rstrip('/')}|{key_tag}"
        now = time.monotonic()
        cached = self._discovered.get(cache_key)
        discovered: list[str] = []
        if cached is not None and now - cached[0] < self._discovery_ttl:
            discovered = cached[1]
        elif remaining_budget > 2.2:
            discovered = await self.discover(
                base_url,
                api_key,
                timeout=min(1.5, remaining_budget * 0.3),
                connect_timeout=min(1.2, connect_timeout),
            )

        ordered: list[str] = []

        def _push(m: str | None) -> None:
            if not m:
                return
            m = m.strip()
            if m and m.lower() != "auto" and m not in ordered:
                ordered.append(m)

        # 1. Previously working healthy model for this key
        last_ok = self._last_good.get(key_tag)
        if last_ok and self._cooldown_until.get(self._cd_key(key_tag, last_ok), 0.0) <= now:
            _push(last_ok)

        # 2. Explicitly configured preferred model(s) — filter out models absent from live discovery
        disc_set = set(discovered)
        if preferred_first and (not disc_set or preferred_first in disc_set):
            _push(preferred_first)
        for m in configured_models:
            if not disc_set or m in disc_set:
                _push(m)

        # 3. Dynamically discovered models (already ranked best/fastest first)
        for m in discovered:
            _push(m)

        # 4. Static curated fallback list if discovery returned nothing
        if not discovered:
            for m in self.fallback_models:
                _push(m)

        healthy = [m for m in ordered if self._cooldown_until.get(self._cd_key(key_tag, m), 0.0) <= now]
        cooled = [m for m in ordered if self._cooldown_until.get(self._cd_key(key_tag, m), 0.0) > now]
        return healthy + cooled


_groq_selector = DynamicModelSelector("groq", GROQ_FALLBACK_MODELS)
_gemini_selector = DynamicModelSelector("gemini", GEMINI_FALLBACK_MODELS)


def get_groq_selector() -> DynamicModelSelector:
    return _groq_selector


def get_gemini_selector() -> DynamicModelSelector:
    return _gemini_selector


async def warm_provider_models(settings: Settings | None = None) -> None:
    """Pre-discover available Groq and Gemini models at startup."""
    cfg = settings or get_settings()
    if cfg.groq_api_keys:
        await _groq_selector.discover(
            cfg.groq_base_url,
            cfg.groq_api_keys[0],
            timeout=3.0,
            connect_timeout=cfg.llm_connect_timeout_seconds,
        )
    if cfg.gemini_api_keys:
        await _gemini_selector.discover(
            cfg.gemini_base_url,
            cfg.gemini_api_keys[0],
            timeout=3.0,
            connect_timeout=cfg.llm_connect_timeout_seconds,
        )


def _strict_json(text: str) -> Any:
    def _no_dup_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in items:
            if k in out:
                raise ValueError("Duplicate JSON key")
            out[k] = v
        return out

    def _reject_const(_v: str) -> Any:
        raise ValueError("Non-finite JSON constant")

    data = json.loads(text, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const)
    try:
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Lone UTF-16 surrogate in JSON") from exc
    return data


def parse_json_text(raw: str) -> Any:
    cleaned = raw.strip()
    # Strip optional reasoning tags (e.g. Qwen <think>...</think>) before JSON extraction
    cleaned = re.sub(r"^<think>.*?</think>\s*", "", cleaned, flags=re.S | re.I).strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", cleaned, re.S | re.I)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return _strict_json(cleaned)
    except (ValueError, RecursionError):
        raise ModelOutputError(raw) from None


def _pluck(body: dict[str, Any], *path: Any) -> Any:
    cur: Any = body
    try:
        for key in path:
            cur = cur[key]
    except (KeyError, IndexError, TypeError):
        raise LLMError("Unexpected provider response shape") from None
    return cur


def _provider_chain(settings: Settings) -> list[tuple[str, int]]:
    configured = [
        p.strip().lower() for p in settings.provider_order.split(",") if p.strip()
    ]
    supported = ("groq", "gemini", "openai", "openrouter")
    key_counts = {
        "groq": len(settings.groq_api_keys),
        "gemini": len(settings.gemini_api_keys),
        "openai": len(settings.openai_api_keys),
        "openrouter": len(settings.openrouter_api_keys),
    }

    chain: list[tuple[str, int]] = []
    seen_slots: set[tuple[str, int]] = set()
    slots: dict[str, int] = {}

    for name in configured:
        if name not in supported:
            continue
        slot = slots.get(name, 0)
        pair = (name, slot)
        if pair not in seen_slots:
            chain.append(pair)
            seen_slots.add(pair)
        slots[name] = slot + 1

    # Ensure every configured key across every provider is included as extra fallback slots
    for name in supported:
        total_slots = max(key_counts[name], 1 if key_counts[name] > 0 else 0)
        if name == "groq":
            total_slots = max(total_slots, len(settings.groq_models) if settings.groq_api_keys else 0)
        for slot in range(total_slots):
            pair = (name, slot)
            if pair not in seen_slots:
                chain.append(pair)
                seen_slots.add(pair)
    return chain


def _resolve_slot(
    settings: Settings, name: str, slot: int
) -> tuple[str, str, str] | None:
    """Return (api_key, model, base_url) for a provider slot, or None if unconfigured."""
    if name == "groq":
        if not settings.groq_api_keys:
            return None
        key = settings.groq_api_keys[slot % len(settings.groq_api_keys)]
        model = settings.groq_models[slot % len(settings.groq_models)]
        return key, model, settings.groq_base_url
    if name == "gemini":
        if not settings.gemini_api_keys:
            return None
        key = settings.gemini_api_keys[slot % len(settings.gemini_api_keys)]
        return key, settings.gemini_model, settings.gemini_base_url
    if name == "openai":
        if not settings.openai_api_keys:
            return None
        key = settings.openai_api_keys[slot % len(settings.openai_api_keys)]
        return key, settings.openai_model, settings.openai_base_url
    if name == "openrouter":
        if not settings.openrouter_api_keys:
            return None
        key = settings.openrouter_api_keys[slot % len(settings.openrouter_api_keys)]
        return key, settings.openrouter_model, settings.openrouter_base_url
    return None


async def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    connect_timeout: float,
) -> dict[str, Any]:
    limits = httpx.Timeout(timeout, connect=min(connect_timeout, timeout))
    if _shared_client is not None:
        resp = await _shared_client.post(url, json=payload, headers=headers, timeout=limits)
    else:
        async with httpx.AsyncClient(timeout=limits) as client:
            resp = await client.post(url, json=payload, headers=headers)
    if resp.status_code >= 400:
        raise LLMError(f"HTTP {resp.status_code}", status_code=resp.status_code)
    return resp.json()


async def _call_openai_compat(
    provider: str,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float,
    connect_timeout: float,
    reasoning_effort: str = "",
) -> ProviderResult:
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if provider == "groq" and reasoning_effort and "gpt-oss" in model:
        payload["reasoning_effort"] = reasoning_effort

    body = await _post_json(
        f"{base_url.rstrip('/')}/chat/completions",
        payload,
        {"Authorization": f"Bearer {api_key}"},
        timeout,
        connect_timeout,
    )
    text = _pluck(body, "choices", 0, "message", "content")
    if not isinstance(text, str):
        raise LLMError("Empty provider message content")
    return ProviderResult(
        text=text,
        model=str(body.get("model") or model),
        provider=provider,
    )


async def _call_gemini(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float,
    connect_timeout: float,
) -> ProviderResult:
    gen_cfg: dict[str, Any] = {
        "temperature": 0,
        "response_mime_type": "application/json",
    }
    # Disable thinking overhead on Gemini 2.5/3.x Flash models (flash-lite rejects thinkingBudget=0)
    low = model.lower()
    if "flash" in low and "lite" not in low and any(v in low for v in ("-3.", "-3-", "-2.5-")):
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_cfg,
    }
    body = await _post_json(
        f"{base_url.rstrip('/')}/models/{model}:generateContent",
        payload,
        {"x-goog-api-key": api_key},
        timeout,
        connect_timeout,
    )
    text = _pluck(body, "candidates", 0, "content", "parts", 0, "text")
    if not isinstance(text, str):
        raise LLMError("Empty Gemini response content")
    return ProviderResult(
        text=text,
        model=str(body.get("modelVersion") or model),
        provider="gemini",
    )


async def generate_json(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Call the configured LLM fallback chain and return parsed JSON."""
    cfg = settings or get_settings()
    budget = timeout if timeout is not None else cfg.llm_attempt_timeout_seconds
    deadline = time.monotonic() + budget
    chain = _provider_chain(cfg)

    tried = 0
    tried_pairs: set[tuple[str, str, str]] = set()
    failures: list[str] = []

    for name, slot in chain:
        resolved = _resolve_slot(cfg, name, slot)
        if resolved is None:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0.15:
            break

        api_key, model, base_url = resolved
        key_tag = _key_tag(api_key)

        if name == "gemini":
            configured_gem = (cfg.gemini_model,) + cfg.gemini_models
            candidates = await _gemini_selector.candidates(
                configured_gem,
                api_key,
                base_url,
                remaining,
                cfg.llm_connect_timeout_seconds,
            )
            for gem_model in candidates[:3]:
                pair = ("gemini", key_tag, gem_model)
                if pair in tried_pairs:
                    continue
                rem = deadline - time.monotonic()
                if rem <= 0.15:
                    break
                tried_pairs.add(pair)
                tried += 1
                label = f"gemini#{slot + 1}({gem_model})"
                started = time.perf_counter()
                try:
                    call_timeout = min(rem, cfg.llm_attempt_timeout_seconds)
                    res = await _call_gemini(
                        base_url,
                        api_key,
                        gem_model,
                        system_prompt,
                        user_prompt,
                        call_timeout,
                        cfg.llm_connect_timeout_seconds,
                    )
                    parsed = parse_json_text(res.text)
                    if not isinstance(parsed, dict):
                        raise ModelOutputError(res.text)
                    _gemini_selector.mark_success(key_tag, gem_model)
                    logger.info("[llm] %s OK in %.2fs", label, time.perf_counter() - started)
                    return parsed
                except ModelOutputError:
                    raise
                except Exception as exc:
                    status = exc.status_code if isinstance(exc, LLMError) else None
                    _gemini_selector.mark_failure(key_tag, gem_model, status_code=status)
                    err_tag = f"HTTP{status}" if status else type(exc).__name__
                    failures.append(f"{label}:{err_tag}")
                    logger.warning(
                        "[llm] %s FAILED in %.2fs (%s); trying next Gemini model",
                        label,
                        time.perf_counter() - started,
                        err_tag,
                    )
            continue

        if name == "groq":
            candidates = await _groq_selector.candidates(
                cfg.groq_models,
                api_key,
                base_url,
                remaining,
                cfg.llm_connect_timeout_seconds,
                preferred_first=model,
            )
            for groq_model in candidates[:2]:
                pair = ("groq", key_tag, groq_model)
                if pair in tried_pairs:
                    continue
                rem = deadline - time.monotonic()
                if rem <= 0.15:
                    break
                tried_pairs.add(pair)
                tried += 1
                label = f"groq#{slot + 1}({groq_model})"
                started = time.perf_counter()
                try:
                    call_timeout = min(rem, cfg.llm_attempt_timeout_seconds)
                    res = await _call_openai_compat(
                        "groq",
                        base_url,
                        api_key,
                        groq_model,
                        system_prompt,
                        user_prompt,
                        call_timeout,
                        cfg.llm_connect_timeout_seconds,
                        reasoning_effort=cfg.groq_reasoning_effort,
                    )
                    parsed = parse_json_text(res.text)
                    if not isinstance(parsed, dict):
                        raise ModelOutputError(res.text)
                    _groq_selector.mark_success(key_tag, groq_model)
                    logger.info("[llm] %s OK in %.2fs", label, time.perf_counter() - started)
                    return parsed
                except ModelOutputError:
                    raise
                except Exception as exc:
                    status = exc.status_code if isinstance(exc, LLMError) else None
                    _groq_selector.mark_failure(key_tag, groq_model, status_code=status)
                    err_tag = f"HTTP{status}" if status else type(exc).__name__
                    failures.append(f"{label}:{err_tag}")
                    logger.warning(
                        "[llm] %s FAILED in %.2fs (%s); trying next Groq model",
                        label,
                        time.perf_counter() - started,
                        err_tag,
                    )
            continue

        pair = (name, key_tag, model)
        if pair in tried_pairs:
            continue
        tried_pairs.add(pair)
        tried += 1
        label = f"{name}#{slot + 1}({model})"
        started = time.perf_counter()

        try:
            call_timeout = min(remaining, cfg.llm_attempt_timeout_seconds)
            res = await _call_openai_compat(
                name,
                base_url,
                api_key,
                model,
                system_prompt,
                user_prompt,
                call_timeout,
                cfg.llm_connect_timeout_seconds,
            )
            parsed = parse_json_text(res.text)
            if not isinstance(parsed, dict):
                raise ModelOutputError(res.text)
            logger.info("[llm] %s OK in %.2fs", label, time.perf_counter() - started)
            return parsed
        except ModelOutputError:
            raise
        except Exception as exc:
            status = exc.status_code if isinstance(exc, LLMError) else None
            err_tag = f"HTTP{status}" if status else type(exc).__name__
            failures.append(f"{label}:{err_tag}")
            logger.warning(
                "[llm] %s FAILED in %.2fs (%s)",
                label,
                time.perf_counter() - started,
                err_tag,
            )
            continue

    if tried == 0:
        raise LLMError("No LLM provider API keys configured")
    raise LLMError("All LLM providers failed: " + ", ".join(failures))

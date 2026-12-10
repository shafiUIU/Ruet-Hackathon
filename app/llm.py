"""Async LLM client with provider fallback chain and pooled HTTP connections."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, NamedTuple

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_shared_client: httpx.AsyncClient | None = None


class LLMError(RuntimeError):
    pass


class ModelOutputError(LLMError):
    """HTTP 200 completed response whose body was not valid JSON."""

    def __init__(self, previous_output: str) -> None:
        self.previous_output = previous_output
        super().__init__("Model returned invalid JSON")


class ProviderResult(NamedTuple):
    text: str
    model: str
    provider: str


def set_shared_client(client: httpx.AsyncClient | None) -> None:
    global _shared_client
    _shared_client = client


def _strict_json(text: str) -> Any:
    def _reject_const(_v: str) -> Any:
        raise ValueError("Non-finite JSON constant")

    return json.loads(text, parse_constant=_reject_const)


def parse_json_text(raw: str) -> Any:
    cleaned = raw.strip()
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
    chain: list[tuple[str, int]] = []
    slots: dict[str, int] = {}

    for name in configured:
        if name not in supported:
            continue
        slot = slots.get(name, 0)
        chain.append((name, slot))
        slots[name] = slot + 1

    for name in supported:
        if name not in slots:
            chain.append((name, 0))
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
        if not settings.gemini_api_key:
            return None
        return settings.gemini_api_key, settings.gemini_model, settings.gemini_base_url
    if name == "openai":
        if not settings.openai_api_key:
            return None
        return settings.openai_api_key, settings.openai_model, settings.openai_base_url
    if name == "openrouter":
        if not settings.openrouter_api_key:
            return None
        return (
            settings.openrouter_api_key,
            settings.openrouter_model,
            settings.openrouter_base_url,
        )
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
        raise LLMError(f"HTTP {resp.status_code}")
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
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "response_mime_type": "application/json",
        },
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
    failures: list[str] = []

    for name, slot in chain:
        resolved = _resolve_slot(cfg, name, slot)
        if resolved is None:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0.15:
            break

        api_key, model, base_url = resolved
        tried += 1
        label = f"{name}#{slot + 1}({model})"
        started = time.perf_counter()

        try:
            call_timeout = min(remaining, cfg.llm_attempt_timeout_seconds)
            if name == "gemini":
                res = await _call_gemini(
                    base_url,
                    api_key,
                    model,
                    system_prompt,
                    user_prompt,
                    call_timeout,
                    cfg.llm_connect_timeout_seconds,
                )
            else:
                res = await _call_openai_compat(
                    name,
                    base_url,
                    api_key,
                    model,
                    system_prompt,
                    user_prompt,
                    call_timeout,
                    cfg.llm_connect_timeout_seconds,
                    reasoning_effort=cfg.groq_reasoning_effort,
                )
            parsed = parse_json_text(res.text)
            if not isinstance(parsed, dict):
                raise ModelOutputError(res.text)
            logger.info(
                "[llm] %s OK in %.2fs", label, time.perf_counter() - started
            )
            return parsed
        except ModelOutputError:
            raise
        except Exception as exc:
            err_name = type(exc).__name__
            failures.append(f"{label}:{err_name}")
            logger.warning(
                "[llm] %s FAILED in %.2fs (%s)",
                label,
                time.perf_counter() - started,
                err_name,
            )
            continue

    if tried == 0:
        raise LLMError("No LLM provider API keys configured")
    raise LLMError("All LLM providers failed: " + ", ".join(failures))

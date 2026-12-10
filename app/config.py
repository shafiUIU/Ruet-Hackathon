"""Environment configuration for Night Watch."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path


def _load_dotenv() -> None:
    """Minimal .env loader (never overwrites already-set process env vars)."""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


@dataclass(frozen=True)
class Settings:
    # Comma-separated fallback chain, tried left-to-right.
    # Repeating a provider selects its next slot (different model / key).
    provider_order: str
    groq_api_keys: tuple[str, ...]
    groq_models: tuple[str, ...]
    groq_base_url: str
    groq_reasoning_effort: str
    gemini_api_keys: tuple[str, ...]
    gemini_model: str
    gemini_models: tuple[str, ...]
    gemini_base_url: str
    openai_api_key: str
    openai_model: str
    openai_base_url: str
    openrouter_api_key: str
    openrouter_model: str
    openrouter_base_url: str
    compile_budget_seconds: float
    llm_attempt_timeout_seconds: float
    llm_connect_timeout_seconds: float
    max_sessions: int


@lru_cache
def get_settings() -> Settings:
    _load_dotenv()
    env = os.environ.get

    g_keys = tuple(k for k in (env("GROQ_API_KEY1", ""), env("GROQ_API_KEY2", ""), env("GROQ_API_KEY3", "")) if k)
    if not g_keys and env("GROQ_API_KEY", ""):
        g_keys = (env("GROQ_API_KEY", ""),)

    g_models = tuple(m for m in (env("GROQ_MODEL1", ""), env("GROQ_MODEL2", ""), env("GROQ_MODEL3", "")) if m)
    if not g_models:
        primary = env("GROQ_MODEL", "auto")
        fallback = env("GROQ_FALLBACK_MODEL", "")
        g_models = (primary, fallback) if fallback and fallback != primary else (primary,)

    gem_keys = tuple(
        k for k in (env("GEMINI_API_KEY1", ""), env("GEMINI_API_KEY2", ""), env("GEMINI_API_KEY3", "")) if k
    )
    if not gem_keys and env("GEMINI_API_KEY", ""):
        gem_keys = (env("GEMINI_API_KEY", ""),)

    gem_models_raw = env("GEMINI_MODELS", "")
    gem_models = tuple(m.strip() for m in gem_models_raw.split(",") if m.strip())

    return Settings(
        provider_order=env("PROVIDER_ORDER", "groq,groq,gemini,openai,openrouter"),
        groq_api_keys=g_keys,
        groq_models=g_models,
        groq_base_url=env("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
        groq_reasoning_effort=env("GROQ_REASONING_EFFORT", "low"),
        gemini_api_keys=gem_keys,
        gemini_model=env("GEMINI_MODEL", "auto"),
        gemini_models=gem_models,
        gemini_base_url=env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"),
        openai_api_key=env("OPENAI_API_KEY", ""),
        openai_model=env("OPENAI_MODEL", "gpt-4.1-mini"),
        openai_base_url=env("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        openrouter_api_key=env("OPENROUTER_API_KEY", ""),
        openrouter_model=env("OPENROUTER_MODEL", "openai/gpt-oss-120b"),
        openrouter_base_url=env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
        compile_budget_seconds=float(env("COMPILE_BUDGET_SECONDS", "6.8")),
        llm_attempt_timeout_seconds=float(env("LLM_ATTEMPT_TIMEOUT_SECONDS", "4.5")),
        llm_connect_timeout_seconds=float(env("LLM_CONNECT_TIMEOUT_SECONDS", "2.0")),
        max_sessions=int(env("MAX_SESSIONS", "2000")),
    )

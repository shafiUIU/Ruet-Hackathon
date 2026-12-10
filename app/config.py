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


def _collect_keys(base_name: str, multi_name: str) -> tuple[str, ...]:
    """Collect deduplicated API keys across BASE, BASE1..BASE10, and comma-separated MULTI."""
    env = os.environ.get
    raw_items: list[str] = []
    if env(multi_name, ""):
        raw_items.extend(part.strip() for part in env(multi_name, "").split(",") if part.strip())
    if env(base_name, "").strip():
        raw_items.append(env(base_name, "").strip())
    for i in range(1, 11):
        val = env(f"{base_name}{i}", "").strip()
        if val:
            raw_items.append(val)

    seen: set[str] = set()
    ordered: list[str] = []
    for k in raw_items:
        if k not in seen:
            seen.add(k)
            ordered.append(k)
    return tuple(ordered)


def _collect_models(base_name: str, fallback_name: str = "") -> tuple[str, ...]:
    env = os.environ.get
    raw_items: list[str] = []
    for i in range(1, 11):
        val = env(f"{base_name}{i}", "").strip()
        if val:
            raw_items.append(val)
    if env(base_name, "").strip():
        primary = env(base_name, "").strip()
        if primary.lower() != "auto" or not raw_items:
            raw_items.append(primary)
    if fallback_name and env(fallback_name, "").strip():
        raw_items.append(env(fallback_name, "").strip())

    seen: set[str] = set()
    ordered: list[str] = []
    for m in raw_items:
        if m not in seen:
            seen.add(m)
            ordered.append(m)
    return tuple(ordered)


@dataclass(frozen=True)
class Settings:
    # Comma-separated fallback chain, tried left-to-right.
    # Repeating a provider selects its next slot (different key / model), and any extra
    # configured keys/providers are automatically appended as additional fallback slots.
    provider_order: str
    groq_api_keys: tuple[str, ...]
    groq_models: tuple[str, ...]
    groq_base_url: str
    groq_reasoning_effort: str
    gemini_api_keys: tuple[str, ...]
    gemini_model: str
    gemini_models: tuple[str, ...]
    gemini_base_url: str
    openai_api_keys: tuple[str, ...]
    openai_model: str
    openai_base_url: str
    openrouter_api_keys: tuple[str, ...]
    openrouter_model: str
    openrouter_base_url: str
    compile_budget_seconds: float
    llm_attempt_timeout_seconds: float
    llm_connect_timeout_seconds: float
    max_sessions: int

    @property
    def openai_api_key(self) -> str:
        return self.openai_api_keys[0] if self.openai_api_keys else ""

    @property
    def openrouter_api_key(self) -> str:
        return self.openrouter_api_keys[0] if self.openrouter_api_keys else ""


@lru_cache
def get_settings() -> Settings:
    _load_dotenv()
    env = os.environ.get

    g_keys = _collect_keys("GROQ_API_KEY", "GROQ_API_KEYS")
    g_models = _collect_models("GROQ_MODEL", "GROQ_FALLBACK_MODEL") or ("auto",)

    gem_keys = _collect_keys("GEMINI_API_KEY", "GEMINI_API_KEYS")
    gem_models_raw = env("GEMINI_MODELS", "")
    gem_models = tuple(m.strip() for m in gem_models_raw.split(",") if m.strip())

    oai_keys = _collect_keys("OPENAI_API_KEY", "OPENAI_API_KEYS")
    or_keys = _collect_keys("OPENROUTER_API_KEY", "OPENROUTER_API_KEYS")

    return Settings(
        provider_order=env("PROVIDER_ORDER", "groq,groq,groq,gemini,gemini,gemini,openai,openrouter"),
        groq_api_keys=g_keys,
        groq_models=g_models,
        groq_base_url=env("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
        groq_reasoning_effort=env("GROQ_REASONING_EFFORT", "low"),
        gemini_api_keys=gem_keys,
        gemini_model=env("GEMINI_MODEL", "auto"),
        gemini_models=gem_models,
        gemini_base_url=env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"),
        openai_api_keys=oai_keys,
        openai_model=env("OPENAI_MODEL", "gpt-4.1-mini"),
        openai_base_url=env("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        openrouter_api_keys=or_keys,
        openrouter_model=env("OPENROUTER_MODEL", "openai/gpt-oss-120b"),
        openrouter_base_url=env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
        compile_budget_seconds=float(env("COMPILE_BUDGET_SECONDS", "5.4")),
        llm_attempt_timeout_seconds=float(env("LLM_ATTEMPT_TIMEOUT_SECONDS", "3.6")),
        llm_connect_timeout_seconds=float(env("LLM_CONNECT_TIMEOUT_SECONDS", "2.0")),
        max_sessions=int(env("MAX_SESSIONS", "0")),
    )

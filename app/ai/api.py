"""Запасной провайдер: обычный HTTP API одного из вендоров.

Сюда цепочка доходит, когда подписочный CLI не установлен, не авторизован или
исчерпал лимит. Путь платный, поэтому он последний.

Поддерживаются: openai (GPT), deepseek, qwen, selfhosted (любой
OpenAI-совместимый API: Ollama, vLLM, LM Studio…), gemini, anthropic.
Схема ответа передаётся текстом в системном промпте — единственный способ,
который одинаково работает у всех перечисленных, включая self-hosted модели.
"""
from __future__ import annotations

import json
import logging

import aiohttp

from ..config import settings
from .cli import AIError, parse_json, tail

log = logging.getLogger(__name__)

NAME = "api"

DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "deepseek": "deepseek-chat",
    "qwen": "qwen-plus",
    "selfhosted": "llama3.1",
    "gemini": "gemini-2.0-flash",
    "anthropic": "claude-sonnet-4-5",
}

OPENAI_COMPAT_BASE = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
}


def current_model() -> str:
    return settings.ai_model or DEFAULT_MODELS.get(settings.ai_provider, "")


def available() -> bool:
    if settings.ai_provider == "selfhosted":
        return bool(settings.ai_base_url)
    return bool(settings.ai_api_key)


async def complete_json(system: str, user: str, schema: dict) -> dict:
    system = (
        f"{system}\n\nОтвет — строго один JSON-объект по схеме, без пояснений и "
        f"без markdown-обёртки.\nСхема:\n{json.dumps(schema, ensure_ascii=False)}"
    )
    return parse_json(await complete_text(system, user), provider=NAME)


async def complete_text(system: str, user: str) -> str:
    provider = settings.ai_provider
    model = current_model()
    if provider in ("openai", "deepseek", "qwen", "selfhosted"):
        base = (
            settings.ai_base_url.rstrip("/")
            if provider == "selfhosted"
            else OPENAI_COMPAT_BASE[provider]
        )
        if not base:
            raise AIError(
                "для AI_PROVIDER=selfhosted нужен AI_BASE_URL",
                provider=NAME,
                retryable=False,
            )
        return await _openai_compat(base, model, system, user)
    if provider == "gemini":
        return await _gemini(model, system, user)
    if provider == "anthropic":
        return await _anthropic(model, system, user)
    raise AIError(f"неизвестный AI_PROVIDER: {provider}", provider=NAME, retryable=False)


async def _post_json(url: str, headers: dict, payload: dict) -> dict:
    timeout = aiohttp.ClientTimeout(total=settings.ai_timeout)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        async with http.post(url, headers=headers, json=payload) as r:
            body = await r.json(content_type=None)
            if r.status >= 400:
                raise AIError(
                    f"{NAME}: HTTP {r.status}: {tail(str(body))}",
                    provider=NAME,
                    retryable=r.status >= 500 or r.status == 429,
                )
            return body


async def _openai_compat(base: str, model: str, system: str, user: str) -> str:
    headers = {"Content-Type": "application/json"}
    if settings.ai_api_key:
        headers["Authorization"] = f"Bearer {settings.ai_api_key}"
    body = await _post_json(
        f"{base}/chat/completions",
        headers,
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        },
    )
    try:
        return body["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError) as e:
        raise AIError(f"{NAME}: неожиданный ответ {tail(str(body))}", provider=NAME) from e


async def _gemini(model: str, system: str, user: str) -> str:
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={settings.ai_api_key}"
    )
    body = await _post_json(
        url,
        {"Content-Type": "application/json"},
        {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        },
    )
    try:
        return body["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (KeyError, IndexError, TypeError) as e:
        raise AIError(
            f"{NAME}: неожиданный ответ Gemini {tail(str(body))}", provider=NAME
        ) from e


async def _anthropic(model: str, system: str, user: str) -> str:
    body = await _post_json(
        "https://api.anthropic.com/v1/messages",
        {
            "Content-Type": "application/json",
            "x-api-key": settings.ai_api_key,
            "anthropic-version": "2023-06-01",
        },
        {
            "model": model,
            "max_tokens": 8192,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "temperature": 0.2,
        },
    )
    try:
        return "".join(
            part["text"] for part in body["content"] if part.get("type") == "text"
        ).strip()
    except (KeyError, TypeError) as e:
        raise AIError(
            f"{NAME}: неожиданный ответ Anthropic {tail(str(body))}", provider=NAME
        ) from e

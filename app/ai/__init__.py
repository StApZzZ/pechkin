"""Цепочка ИИ-провайдеров: подписочный CLI на сервере, HTTP API — запасной.

Порядок задаётся переменной AI_CHAIN (по умолчанию `codex_cli,api`). Следующий
провайдер пробуется, только если предыдущий отказал: не установлен, не
авторизован, кончился лимит или ответил мусором. Наружу отдаётся результат и имя
сработавшего провайдера — оно уходит в лог, иначе «почему стало дорого»
выясняется только по счёту в конце месяца.
"""
from __future__ import annotations

import logging

from ..config import settings
from . import api, codex_cli
from .cli import AIError

log = logging.getLogger(__name__)

PROVIDERS = {
    codex_cli.NAME: codex_cli,
    api.NAME: api,
}

__all__ = ["AIError", "complete_json", "chain_status", "any_available", "describe"]


async def complete_json(system: str, user: str, schema: dict) -> tuple[dict, str]:
    """(разобранный ответ, имя провайдера). AIError — если отказали все."""
    errors: list[str] = []
    for name in settings.ai_providers:
        provider = PROVIDERS.get(name)
        if provider is None:
            log.warning("AI_CHAIN: неизвестный провайдер %r — пропускаю", name)
            continue
        if not provider.available():
            errors.append(f"{name}: недоступен")
            continue
        try:
            data = await provider.complete_json(system, user, schema)
        except AIError as e:
            log.warning("Провайдер %s отказал: %s", name, e)
            errors.append(str(e))
            continue
        except OSError as e:
            log.warning("Провайдер %s не запустился: %s", name, e)
            errors.append(f"{name}: {e}")
            continue
        return data, name
    raise AIError(
        "не отработал ни один ИИ-провайдер: " + ("; ".join(errors) or "цепочка пуста")
    )


def chain_status() -> list[tuple[str, bool]]:
    """(имя, доступен) по порядку цепочки — для лога и админки."""
    return [
        (name, bool(PROVIDERS[name].available()))
        for name in settings.ai_providers
        if name in PROVIDERS
    ]


def any_available() -> bool:
    return any(ok for _, ok in chain_status())


def describe() -> str:
    """Короткая строка о цепочке для админки."""
    parts = []
    for name, ok in chain_status():
        mark = "✅" if ok else "⏸"
        detail = ""
        if name == api.NAME and ok:
            detail = f" ({settings.ai_provider}/{api.current_model()})"
        elif name == codex_cli.NAME:
            if ok:
                detail = f" ({settings.codex_model})" if settings.codex_model else " (подписка)"
            else:
                detail = f" ({codex_cli.why_unavailable()})"
        parts.append(f"{mark} {name}{detail}")
    return ", ".join(parts) or "цепочка пуста"

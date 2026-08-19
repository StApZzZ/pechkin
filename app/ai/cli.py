"""Общая механика запуска CLI-агентов подпроцессом.

Взято из Summary-bot и подрезано под «Печкина»: провайдер здесь пока один
(Codex), но правила запуска те же и ломать их нельзя:

1. **Секреты не уезжают в подпроцесс.** В окружении бота лежат токен Telegram,
   строка подключения к базе и ключ API. В промпт едут заголовки чужих новостей
   — то есть текст, который бот не контролирует. Агенту всё это видеть незачем.
2. **Ключ API вычищается отдельно.** CLI, увидев OPENAI_API_KEY, молча уходит на
   поштучную оплату вместо подписки: ответы приходят, а счёт растёт ровно тот,
   от которого мы ушли. Осознанный переход оставлен флагом `use_api_key`.
3. **Рабочий каталог — пустая временная папка.** Агенту нечего читать рядом,
   кроме собственного промпта; вместе с read-only песочницей это защита от
   «а теперь прочитай файл рядом» в тексте новости.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..config import settings

log = logging.getLogger(__name__)

# Никогда не показываем агенту: это доступы, а не настройки.
SECRETS = (
    "BOT_TOKEN",
    "DATABASE_URL",
    "AI_API_KEY",
    "POSTGRES_PASSWORD",
    "POSTGRES_USER",
    "POSTGRES_DB",
)

# Причина отказа ищется в хвосте вывода, а не во всём потоке: codex печатает в
# stderr свой системный промпт целиком, и «401» с «rate limit» встречаются там
# сами по себе — на голых подстроках диагноз получается неверный.
_MATCH_WINDOW = 2000

_STATUS = r"(?:https?\s+|http[ /]|code[ :=]+|status[\"']?[ :=]+)"
_AUTH_RE = re.compile(
    r"not logged in|please run (?:codex|claude) (?:auth )?login|invalid api key"
    r"|authentication[_ ]error|oauth token (?:expired|invalid)|unauthorized"
    rf"|{_STATUS}401\b",
    re.IGNORECASE,
)
_LIMIT_RE = re.compile(
    r"usage limit|rate limit|quota exceeded|too many requests|overloaded"
    rf"|{_STATUS}429\b",
    re.IGNORECASE,
)


class AIError(RuntimeError):
    """Отказ одного провайдера. `retryable=False` — повторять бессмысленно,
    следующему в цепочке задачу можно отдавать сразу."""

    def __init__(self, message: str, *, provider: str = "", retryable: bool = True):
        super().__init__(message)
        self.provider = provider
        self.retryable = retryable


@dataclass(slots=True, frozen=True)
class Run:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def _diagnosis_window(self) -> str:
        return f"{self.stderr[-_MATCH_WINDOW:]}\n{self.stdout[-_MATCH_WINDOW:]}"

    @property
    def looks_unauthenticated(self) -> bool:
        return bool(_AUTH_RE.search(self._diagnosis_window))

    @property
    def looks_rate_limited(self) -> bool:
        return bool(_LIMIT_RE.search(self._diagnosis_window))

    @property
    def stderr_tail(self) -> str:
        return tail(self.stderr)


_gate: asyncio.Semaphore | None = None


def gate() -> asyncio.Semaphore:
    """Ограничитель одновременных запусков, создаётся лениво: на импорте модуля
    event loop ещё нет, а семафор от чужого цикла — редкий и неприятный баг.
    CLI-агент тяжёлый, а звать его могут сразу двое — сборщик и админ из лички.
    """
    global _gate
    if _gate is None:
        _gate = asyncio.Semaphore(max(1, settings.ai_concurrency))
    return _gate


def binary(name: str) -> str | None:
    return shutil.which(name) if name else None


def base_env(
    *, drop: Sequence[str] = (), extra: dict[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ)
    for key in (*SECRETS, *drop):
        env.pop(key, None)
    env["NO_COLOR"] = "1"
    for key, value in (extra or {}).items():
        if value:
            env[key] = value
        else:
            # Пустая переменная из .env для нас значит «по умолчанию», а для CLI
            # — каталог с именем «», в котором авторизации, конечно, нет.
            env.pop(key, None)
    return env


@contextmanager
def workdir(prefix: str):
    root = Path(settings.work_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


async def run(
    argv: list[str], *, stdin: str, env: dict[str, str], cwd: Path, timeout: float
) -> Run:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        cwd=str(cwd),
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode("utf-8")), timeout=timeout
        )
    except (TimeoutError, asyncio.TimeoutError):
        proc.kill()
        await proc.wait()
        raise AIError(f"{argv[0]}: таймаут {timeout:.0f} с", retryable=True) from None
    return Run(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=_decode(out),
        stderr=_decode(err),
    )


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


def parse_json(text: str, *, provider: str) -> dict:
    """JSON из ответа модели: схема схемой, а обёртку ```json иногда добавляют."""
    raw = _FENCE_RE.sub("", (text or "").strip()).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise AIError(
        f"ответ не разобрался как JSON: {raw[:300]!r}", provider=provider, retryable=True
    )


def strict_schema(node):
    """Приводит схему к strict-виду OpenAI: у каждого объекта обязаны быть
    `additionalProperties: false` и все свойства в `required`, иначе ответ —
    400 invalid_json_schema."""
    if isinstance(node, list):
        return [strict_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {k: strict_schema(v) for k, v in node.items()}
    if out.get("type") == "object" and isinstance(out.get("properties"), dict):
        out["additionalProperties"] = False
        out["required"] = list(out["properties"].keys())
    return out


def failure(run_: Run, *, provider: str) -> AIError:
    if run_.looks_unauthenticated:
        return AIError(
            f"{provider}: нет авторизации (нужен вход на сервере) — {run_.stderr_tail}",
            provider=provider,
            retryable=False,
        )
    if run_.looks_rate_limited:
        return AIError(
            f"{provider}: исчерпан лимит подписки — {run_.stderr_tail}",
            provider=provider,
            retryable=False,
        )
    return AIError(
        f"{provider}: код возврата {run_.returncode} — {run_.stderr_tail}",
        provider=provider,
        retryable=True,
    )


def _decode(raw: bytes | None) -> str:
    return raw.decode("utf-8", "replace") if raw else ""


def tail(text: str, limit: int = 600) -> str:
    if not text:
        return "(пусто)"
    return " ".join(text.split())[-limit:]

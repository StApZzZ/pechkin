"""Провайдер «Codex CLI на подписке ChatGPT».

Первый в цепочке: подписка уже оплачена, а раскладка новостей по темам —
работа регулярная и по объёму заметная, поштучно платить за неё незачем.
`codex login --device-auth` делается на сервере один раз, авторизация лежит в
примонтированном каталоге CODEX_HOME и переживает пересборку контейнера.

Особенности, унаследованные из Summary-bot (проверены на codex-cli 0.125+):

* Схема ответа обязана быть strict (`additionalProperties: false`, все поля в
  `required`), иначе API отвечает 400 invalid_json_schema. Приводим сами.
* Системного промпта у `codex exec` нет, поэтому правила и данные склеиваются в
  один текст на stdin. Именно на stdin: позиционный аргумент конфликтует с
  вариадическим `-i/--image`.
* Ответ читается из файла `-o`: в stdout он тоже есть, но вперемешку с ходом
  работы агента.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..config import settings
from . import cli

log = logging.getLogger(__name__)

NAME = "codex_cli"


def auth_file() -> Path:
    home = settings.codex_home or os.path.expanduser("~/.codex")
    return Path(home) / "auth.json"


def available() -> bool:
    """Есть бинарь и есть вход.

    Наличие входа проверяется по файлу авторизации, а не запуском: без него
    codex всё равно доходит до API, получает 401 и пять раз переподключается —
    полминуты и портянка в логе на каждой пачке новостей, хотя ответ известен
    заранее.
    """
    if cli.binary(settings.codex_bin) is None:
        return False
    if settings.codex_use_api_key:
        return True
    return auth_file().exists()


def why_unavailable() -> str:
    if cli.binary(settings.codex_bin) is None:
        return "не установлен"
    if not auth_file().exists():
        return "нет входа: ./scripts/codex_login.sh"
    return ""


async def complete_json(system: str, user: str, schema: dict) -> dict:
    exe = cli.binary(settings.codex_bin)
    if exe is None:
        raise cli.AIError(f"{NAME}: бинарь не найден", provider=NAME, retryable=False)

    env = cli.base_env(
        drop=() if settings.codex_use_api_key else ("OPENAI_API_KEY",),
        extra={"CODEX_HOME": settings.codex_home},
    )

    async with cli.gate():
        with cli.workdir("codex-") as work:
            schema_path = work / "schema.json"
            schema_path.write_text(
                json.dumps(cli.strict_schema(schema), ensure_ascii=False), "utf-8"
            )
            out_path = work / "answer.json"
            argv = [
                exe,
                "exec",
                "--cd",
                str(work),
                "--sandbox",
                settings.codex_sandbox,
                "--skip-git-repo-check",
                "--ephemeral",
                "--color",
                "never",
                "--output-schema",
                str(schema_path),
                "-o",
                str(out_path),
            ]
            if settings.codex_model:
                argv += ["--model", settings.codex_model]

            run = await cli.run(
                argv,
                stdin=f"{system}\n\n{user}",
                env=env,
                cwd=work,
                timeout=settings.ai_timeout,
            )
            answer = out_path.read_text("utf-8") if out_path.exists() else ""

    if not run.ok:
        raise cli.failure(run, provider=NAME)
    if not answer.strip():
        raise cli.AIError(
            f"{NAME}: пустой ответ — {run.stderr_tail}", provider=NAME, retryable=True
        )
    return cli.parse_json(answer, provider=NAME)


async def status() -> str:
    """Строка для диагностики: версия CLI и состояние входа."""
    exe = cli.binary(settings.codex_bin)
    if exe is None:
        return "не установлен"
    env = cli.base_env(
        drop=() if settings.codex_use_api_key else ("OPENAI_API_KEY",),
        extra={"CODEX_HOME": settings.codex_home},
    )
    with cli.workdir("codex-status-") as work:
        try:
            run = await cli.run(
                [exe, "login", "status"], stdin="", env=env, cwd=work, timeout=30
            )
        except cli.AIError as e:
            return str(e)
    answer = cli.tail(run.stdout or run.stderr, 200)
    return answer if run.ok else f"нет входа ({answer})"

"""Отчёт по воронке игрока: регистрация → голос → возврат → деньги.

Только чтение: скрипт не пишет в БД и не требует миграций. Считает по
существующим таблицам, поэтому работает и на исторических данных.

Использование:
    python -m scripts.funnel
    python -m scripts.funnel --days 90
    python -m scripts.funnel --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.funnel import (
    DEFAULT_WINDOW_DAYS,
    FunnelReport,
    collect_funnel,
    render_report,
    report_payload,
)


async def _collect(days: int) -> FunnelReport:
    """Открыть сессию приложения, прочитать отчёт и закрыть пул."""
    from app.db import SessionLocal, dispose_engine

    try:
        async with SessionLocal() as session:
            return await collect_funnel(session, window_days=days)
    finally:
        await dispose_engine()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="funnel",
        description="Воронка LOST HOWL по таблицам БД (только чтение).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help=f"окно в календарных днях (по умолчанию {DEFAULT_WINDOW_DAYS})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="машиночитаемый вывод",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    # Windows-консоль и pipe в кодировке локали роняют печать кириллицы.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    args = _build_parser().parse_args(argv)
    if args.days < 1:
        print("funnel: --days должен быть >= 1", file=sys.stderr)
        raise SystemExit(2)
    try:
        report = asyncio.run(_collect(args.days))
    except Exception as exc:
        print(f"funnel: не удалось прочитать БД: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if args.json:
        print(json.dumps(report_payload(report), ensure_ascii=False, indent=2))
    else:
        print(render_report(report))


if __name__ == "__main__":
    main()

"""Пульт кассет живёт по дню движка, а не по настенным часам.

После паузы движок отстаёт от календаря: день 43 при якоре 13 октября —
это 24 ноября, хотя на календаре может быть 9 декабря. Остаток плёнки и
«сегодняшняя» дорога обязаны считаться от якоря, иначе /panel врёт
хранителю про хвост и день кассеты.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

from app.handlers import panel as panel_mod
from app.models import RoundStatus


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    """Мини-сессия: один ответ на запрос последнего дня, без БД."""

    def __init__(self, row):
        self._row = row

    async def execute(self, *_args, **_kwargs):
        return _FakeResult(self._row)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


async def test_cassette_today_uses_open_round_day(monkeypatch) -> None:
    calls: list[int] = []

    async def _engine_day_date(_session, day_index: int) -> date:
        calls.append(day_index)
        return date(2026, 11, 24)

    monkeypatch.setattr(panel_mod, "engine_day_date", _engine_day_date)
    today = await panel_mod._cassette_today(
        _FakeSession((43, RoundStatus.OPEN))
    )
    assert today == date(2026, 11, 24)
    assert calls == [43]


async def test_cassette_today_uses_next_day_after_close(monkeypatch) -> None:
    calls: list[int] = []

    async def _engine_day_date(_session, day_index: int) -> date:
        calls.append(day_index)
        return date(2026, 11, 25)

    monkeypatch.setattr(panel_mod, "engine_day_date", _engine_day_date)
    today = await panel_mod._cassette_today(
        _FakeSession((43, RoundStatus.CLOSED))
    )
    assert today == date(2026, 11, 25)
    assert calls == [44]


async def test_cassette_today_without_rounds_is_calendar_today() -> None:
    today = await panel_mod._cassette_today(_FakeSession(None))
    assert today == datetime.now(UTC).date()


async def test_cassette_today_falls_back_when_anchor_is_broken(monkeypatch) -> None:
    async def _boom(_session, _day_index: int) -> date:
        raise ValueError("битый якорь")

    monkeypatch.setattr(panel_mod, "engine_day_date", _boom)
    today = await panel_mod._cassette_today(
        _FakeSession((43, RoundStatus.OPEN))
    )
    assert today == datetime.now(UTC).date()


async def test_cassette_menu_counts_film_from_engine_day(monkeypatch, session) -> None:
    """Пин показывает остаток плёнки по дню движка и предупреждает о дрейфе."""
    entry = next(
        item
        for item in panel_mod.list_cassettes()
        if item.file_name == "rat-last-feast-2026-10.json"
    )
    monkeypatch.setattr(panel_mod, "list_cassettes", lambda: [entry])
    monkeypatch.setattr(
        panel_mod, "get_next_cassette", AsyncMock(return_value=entry.file_name)
    )
    monkeypatch.setattr(
        panel_mod,
        "_cassette_today",
        AsyncMock(return_value=date(2026, 11, 24)),
    )
    monkeypatch.setattr(panel_mod, "datetime", _FixedDatetime)

    text = await panel_mod._cassette_menu_text(session)
    assert "осталось 7 дн." in text
    assert "1 дн. не сыграет" in text
    assert "Движок на дате 24.11 (календарь 09.12)" in text

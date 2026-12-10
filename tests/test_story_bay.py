"""Проигрыватель кассет: библиотека, выбор активной кассеты, провайдер.

Месяц в файле — только метка: кассета подходит любому месяцу, в котором
достаточно дней. Явное назначение в /panel сильнее; без него берётся кассета
с меткой текущего месяца, затем подходящая по числу дней. install_bay
регистрирует провайдера в rendering.plan_and_render; lifecycle зовёт ту же
точку входа, поэтому отдельных monkeypatch-патчей нет. uninstall снимает
регистрацию.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.db import SessionLocal
from app.rounds import rendering as rendering_mod
from app.story import bay
from app.story import editor as ed
from app.story.bay import (
    active_cassette,
    clear_pending_cassette,
    get_next_cassette,
    get_pending_cassette,
    install_bay,
    promote_pending_cassette,
    set_next_cassette,
    set_pending_cassette,
    uninstall_bay,
)


async def _plan_day(session, day_index: int, entropy: str | None = None) -> dict:
    """День кассеты через провайдера — как это делает движок.

    Провайдер получает готовую базу (шаблонный день) от движка и дополняет
    её сюжетом: сюжетный слой не строит шаблон сам.
    """
    from app.rounds.rendering import render_template_day

    base = await render_template_day(session, day_index, entropy=entropy)
    return await bay._plan_and_render(session, day_index, base, entropy=entropy)


def _day(index: int) -> dict:
    return {
        "day_index": index,
        "chapter_title": f"Глава {index}",
        "chapter_text": "Стая собирается у котла и смотрит на рельсы.",
        "dilemma": f"Что решит день {index}?",
        "cards": [
            {
                "position": 0,
                "title": f"Путь А {index}",
                "consequence": "Стая пошла путём А.",
                "tag": "care",
            },
            {
                "position": 1,
                "title": f"Путь Б {index}",
                "consequence": "Стая ушла путём Б.",
                "tag": "care",
            },
            {
                "position": 2,
                "title": f"Путь В {index}",
                "consequence": "Стая осталась.",
                "tag": "care",
            },
        ],
    }


def _write_cassette(
    directory, file_name: str, month: str | None, n_days: int, cassette_id: str
) -> None:
    payload = {
        "cassette_id": cassette_id,
        "title": f"Кассета {cassette_id}",
        "days": [_day(i) for i in range(1, n_days + 1)],
    }
    if month is not None:
        payload["month"] = month
    (directory / file_name).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


_FIXED_NOW = datetime(2026, 5, 11, 12, 0, tzinfo=UTC)


class _FakeDatetime:
    """Подмена app.story.bay.datetime: план дня видит фиксированное «сегодня»."""

    @classmethod
    def now(cls, tz=None):
        return _FIXED_NOW


@pytest.fixture(autouse=True)
def _bay_off_after_each_test():
    """Проигрыватель — глобальное состояние модуля: гасим после каждого теста."""
    yield
    if bay._patched:
        uninstall_bay()


@pytest.fixture(autouse=True)
async def _run_anchor(session):
    """Якорь забега: 5 мая 2026. День движения 7 → календарный 11 мая.

    Дата дня кассеты считается от якоря (начало сезона), а не от «сегодня»:
    после простоя движок догоняет пропущенные календарные дни, и «сегодня»
    указало бы на уже показанный контент.

    Якорь пишется ТОЙ ЖЕ сессией, что и тест: SQLite держит снимок
    открытой транзакции, и запись из чужой сессии тест не увидит.
    """
    from app.core.registry import RUN_START_KEY
    from app.models import WatcherState

    payload = json.dumps(
        {
            "key": "2026-05",
            "dom": 5,
            "start_iso": "2026-05-05T00:00:00+00:00",
        }
    )
    row = await session.get(WatcherState, RUN_START_KEY)
    if row is None:
        session.add(WatcherState(key=RUN_START_KEY, value=payload))
    else:
        row.value = payload
    await session.commit()


def test_install_registers_provider_and_uninstall_restores(tmp_path) -> None:
    _write_cassette(tmp_path, "may.json", "2026-05", 31, "may-kasseta")
    assert rendering_mod.get_plan_provider() is None
    assert install_bay(tmp_path) is True
    try:
        assert rendering_mod.get_plan_provider() is bay._plan_and_render
        # Повторная установка не регистрирует обёртку поверх обёртки.
        assert install_bay(tmp_path) is True
        assert rendering_mod.get_plan_provider() is bay._plan_and_render
    finally:
        uninstall_bay()
    assert rendering_mod.get_plan_provider() is None


async def test_plan_and_render_dispatches_registered_provider(
    session, tmp_path, monkeypatch
) -> None:
    """Движок зовёт провайдера через контракт, без патча модулей."""
    monkeypatch.setattr(bay, "datetime", _FakeDatetime)
    _write_cassette(tmp_path, "may.json", "2026-05", 31, "may-kasseta")
    await set_next_cassette(session, "may.json")
    assert install_bay(tmp_path) is True
    try:
        payload = await rendering_mod.plan_and_render(
            session, 7, entropy="100:deadbeef"
        )
        assert payload["chapter_title"] == "Глава 11"
        assert payload["rule_entropy"] == "100:deadbeef"
    finally:
        uninstall_bay()
    template = await rendering_mod.plan_and_render(session, 7, entropy="100:deadbeef")
    assert template["chapter_title"] == "День 7"


def test_rounds_package_has_no_plan_and_render_alias() -> None:
    """Пакетный алиас _plan_and_render удалён из app.rounds.

    Он остался бы нетронутым install_bay и обходил кассетный отсек —
    импорт из пакета обязан падать; работают только app.rounds.rendering
    (патчится) и app.story.bay (сама обёртка).
    """
    import app.rounds as rounds_pkg

    assert not hasattr(rounds_pkg, "_plan_and_render")


def test_install_skips_without_library_dir(tmp_path) -> None:
    missing = tmp_path / "net_takogo"
    assert install_bay(missing) is False
    assert rendering_mod.get_plan_provider() is None


def test_active_cassette_uses_label_then_days(tmp_path) -> None:
    _write_cassette(tmp_path, "okt.json", "2026-10", 31, "oct-kasseta")
    _write_cassette(tmp_path, "noj.json", "2026-11", 30, "nov-kasseta")
    # Метка текущего месяца сильнее простого совпадения длины.
    assert (
        active_cassette(date(2026, 10, 3), directory=tmp_path).cassette_id
        == "oct-kasseta"
    )
    assert (
        active_cassette(date(2026, 11, 15), directory=tmp_path).cassette_id
        == "nov-kasseta"
    )
    # Сентябрь (30 дней): метки нет, но ноябрьская кассета покрывает месяц.
    assert (
        active_cassette(date(2026, 9, 1), directory=tmp_path).cassette_id
        == "nov-kasseta"
    )
    # Февраль (28 дней): подходит любая, берём первую по алфавиту файла.
    assert (
        active_cassette(date(2027, 2, 1), directory=tmp_path).cassette_id
        == "nov-kasseta"
    )


def test_active_cassette_without_month_uses_days(tmp_path) -> None:
    """Метка необязательна: кассета без месяца играется по числу дней."""
    _write_cassette(tmp_path, "bez-mesyaca.json", None, 31, "no-month")
    assert (
        active_cassette(date(2026, 10, 3), directory=tmp_path).cassette_id
        == "no-month"
    )


def test_active_cassette_needs_enough_days(tmp_path) -> None:
    """Короткая кассета не закрывает длинный месяц; назначение сильнее."""
    _write_cassette(tmp_path, "korotkaya.json", None, 30, "short")
    today = date(2026, 10, 3)  # в октябре 31 день
    assert active_cassette(today, directory=tmp_path) is None
    assert (
        active_cassette(today, selected="korotkaya.json", directory=tmp_path).cassette_id
        == "short"
    )


def test_active_cassette_skips_exhausted_pin(tmp_path) -> None:
    """Отыгранная короткая кассета не держит хвост месяца: берётся другая."""
    _write_cassette(tmp_path, "short.json", None, 30, "short")
    _write_cassette(tmp_path, "long.json", None, 31, "long")
    today = date(2026, 12, 31)  # 31 декабря: у 30-дневной плёнки дня нет
    assert (
        active_cassette(today, selected="short.json", directory=tmp_path).cassette_id
        == "long"
    )


def test_selected_resolves_same_month(tmp_path) -> None:
    _write_cassette(tmp_path, "a.json", "2026-10", 31, "kasseta-a")
    _write_cassette(tmp_path, "b.json", "2026-10", 31, "kasseta-b")
    today = date(2026, 10, 3)
    assert active_cassette(today, directory=tmp_path).cassette_id == "kasseta-a"
    assert (
        active_cassette(today, selected="b.json", directory=tmp_path).cassette_id
        == "kasseta-b"
    )
    # Неизвестный выбор не ломает: берём первую по алфавиту.
    assert (
        active_cassette(today, selected="z.json", directory=tmp_path).cassette_id
        == "kasseta-a"
    )


async def test_plan_day_uses_active_cassette(
    session, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(bay, "datetime", _FakeDatetime)  # сегодня: 2026-05-11
    _write_cassette(tmp_path, "may.json", "2026-05", 31, "may-kasseta")
    await set_next_cassette(session, "may.json")
    assert install_bay(tmp_path) is True
    try:
        payload = await _plan_day(session, 7, entropy="100:deadbeef")
        # Контент кассеты поверх честного payload движка:
        assert payload["day_index"] == 7
        assert payload["rule_entropy"] == "100:deadbeef"
        assert payload["chapter_title"] == "Глава 11"  # 11 мая
        assert [card["position"] for card in payload["cards"]] == [0, 1, 2]
        assert payload["cards"][0]["title"] == "Путь А 11"
        assert payload["dilemma"] == "Что решит день 11?"  # 11 мая
    finally:
        uninstall_bay()


async def test_plan_day_clears_exhausted_pin(session, tmp_path) -> None:
    """Плёнка кончилась — пин снят, день берёт другая кассета или шаблон."""
    _write_cassette(tmp_path, "short.json", None, 30, "short")
    _write_cassette(tmp_path, "long.json", None, 31, "long")
    await set_next_cassette(session, "short.json")
    assert install_bay(tmp_path) is True
    try:
        # День движения 27 при якоре 5 мая — это 31 мая.
        rendered = await _plan_day(session, 27, entropy="100:deadbeef")
        assert await get_next_cassette(session) is None
        assert rendered["chapter_title"] == "Глава 31"  # длинная кассета
    finally:
        uninstall_bay()


async def test_pending_cassette_starts_on_first_of_next_month(
    session, tmp_path
) -> None:
    """План ждёт смены месяца: май доигрывает, 1 июня стартует новая с дня 1."""
    _write_cassette(tmp_path, "may.json", "2026-05", 31, "may-kasseta")
    _write_cassette(tmp_path, "jun.json", "2026-06", 30, "jun-kasseta")
    await set_next_cassette(session, "may.json")
    await set_pending_cassette(session, "jun.json", date(2026, 6, 1))
    assert install_bay(tmp_path) is True
    try:
        # День 27 при якоре 5 мая — это 31 мая: план ещё спит.
        may = await _plan_day(session, 27, entropy="100:deadbeef")
        assert may["chapter_title"] == "Глава 31"
        assert await get_next_cassette(session) == "may.json"
        assert await get_pending_cassette(session) == ("jun.json", date(2026, 6, 1))
        # День 28 — 1 июня: план применён, кассета играет с первого дня.
        jun = await _plan_day(session, 28, entropy="100:deadbeef")
        assert jun["chapter_title"] == "Глава 1"
        assert await get_next_cassette(session) == "jun.json"
        assert await get_pending_cassette(session) is None
    finally:
        uninstall_bay()


async def test_pending_cassette_catches_up_after_missed_first_day(
    session, tmp_path
) -> None:
    """Первый день пропущен — план применяется на первом же рендере после."""
    _write_cassette(tmp_path, "may.json", "2026-05", 31, "may-kasseta")
    _write_cassette(tmp_path, "jun.json", "2026-06", 30, "jun-kasseta")
    await set_next_cassette(session, "may.json")
    await set_pending_cassette(session, "jun.json", date(2026, 6, 1))
    assert install_bay(tmp_path) is True
    try:
        # День 29 — 2 июня: план применяется, кассета идёт с текущего дня.
        jun = await _plan_day(session, 29, entropy="100:deadbeef")
        assert jun["chapter_title"] == "Глава 2"
        assert await get_next_cassette(session) == "jun.json"
        assert await get_pending_cassette(session) is None
    finally:
        uninstall_bay()


async def test_dilemma_reaches_round_column(session, tmp_path, monkeypatch) -> None:
    """Полный мост «кассета → payload → колонка раунда» для блока дилеммы.

    Снимок дня, как глава: открытый пост не меняется от правки кассеты
    задним числом.
    """
    from app.rounds.materialization import _materialize_round

    monkeypatch.setattr(bay, "datetime", _FakeDatetime)  # сегодня: 2026-05-11
    days = [_day(i) for i in range(1, 32)]
    days[10]["dilemma"] = "К воде или за топливом?"
    payload = {
        "cassette_id": "may-dilemma",
        "month": "2026-05",
        "title": "Кассета с дилеммой",
        "days": days,
    }
    (tmp_path / "may-dilemma.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    await set_next_cassette(session, "may-dilemma.json")
    assert install_bay(tmp_path) is True
    try:
        rendered = await _plan_day(session, 7, entropy="100:deadbeef")
        assert rendered["dilemma"] == "К воде или за топливом?"
        round_row = await _materialize_round(session, rendered, latest=None)
        assert round_row.dilemma == "К воде или за топливом?"
    finally:
        uninstall_bay()


async def test_plan_day_falls_back_to_engine(
    session, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(bay, "datetime", _FakeDatetime)
    # Кассета на июнь, а «сегодня» май: месяц не совпал — движок живёт шаблоном.
    _write_cassette(tmp_path, "jun.json", "2026-06", 30, "jun-kasseta")
    install_bay(tmp_path)
    try:
        payload = await _plan_day(session, 7)
        assert payload["chapter_title"] == "День 7"
        assert len(payload["cards"]) == 3
    finally:
        uninstall_bay()


async def test_next_cassette_roundtrip(session) -> None:
    assert await get_next_cassette(session) is None
    await set_next_cassette(session, "may.json")
    assert await get_next_cassette(session) == "may.json"
    await set_next_cassette(session, "jun.json")
    assert await get_next_cassette(session) == "jun.json"
    await set_next_cassette(session, None)
    assert await get_next_cassette(session) is None


async def test_pending_cassette_roundtrip(session) -> None:
    assert await get_pending_cassette(session) is None
    await set_pending_cassette(session, "jun.json", date(2026, 6, 1))
    assert await get_pending_cassette(session) == ("jun.json", date(2026, 6, 1))
    await set_pending_cassette(session, "jul.json", date(2026, 7, 1))
    assert await get_pending_cassette(session) == ("jul.json", date(2026, 7, 1))
    await clear_pending_cassette(session)
    assert await get_pending_cassette(session) is None


async def test_pending_cassette_ignores_broken_json(session) -> None:
    """Битая запись плана не роняет пульт: плана просто нет."""
    from app.core.registry import STORY_CASSETTE_PENDING_KEY
    from app.models import WatcherState

    session.add(WatcherState(key=STORY_CASSETTE_PENDING_KEY, value="{не json"))
    await session.commit()
    assert await get_pending_cassette(session) is None


async def test_promote_pending_cassette_only_from_its_day(session) -> None:
    """До первого числа план спит; в свой день становится обычным пином."""
    await set_next_cassette(session, "may.json")
    await set_pending_cassette(session, "jun.json", date(2026, 6, 1))
    assert await promote_pending_cassette(session, date(2026, 5, 31)) is None
    assert await get_next_cassette(session) == "may.json"
    assert await get_pending_cassette(session) == ("jun.json", date(2026, 6, 1))
    assert await promote_pending_cassette(session, date(2026, 6, 1)) == "jun.json"
    assert await get_next_cassette(session) == "jun.json"
    assert await get_pending_cassette(session) is None
    # Повторный вызов идемпотентен: плана уже нет.
    assert await promote_pending_cassette(session, date(2026, 6, 2)) is None


async def test_engine_day_date_uses_run_anchor(session) -> None:
    """День 7 при якоре 5 мая — это 11 мая, а не настенное «сегодня»."""
    assert await bay.engine_day_date(session, 7) == date(2026, 5, 11)


def test_list_cassettes_reports_broken_files(tmp_path) -> None:
    _write_cassette(tmp_path, "ok.json", "2026-10", 31, "ok-kasseta")
    (tmp_path / "bad.json").write_text("{broken", encoding="utf-8")
    by_name = {entry.file_name: entry for entry in bay.list_cassettes(tmp_path)}
    assert by_name["ok.json"].cassette is not None
    assert by_name["ok.json"].errors == []
    assert by_name["bad.json"].cassette is None
    assert by_name["bad.json"].errors


async def test_editor_edit_picked_up_on_next_render(
    session, tmp_path, monkeypatch
) -> None:
    """Правка редактором (apply_cassette_file) видна проигрывателю по mtime."""
    monkeypatch.setattr(bay, "datetime", _FakeDatetime)  # сегодня: 2026-05-11
    _write_cassette(tmp_path, "may.json", "2026-05", 31, "may-kasseta")
    await set_next_cassette(session, "may.json")
    assert install_bay(tmp_path) is True
    try:
        before = await _plan_day(session, 7, entropy="100:deadbeef")
        assert before["chapter_title"] == "Глава 11"

        cassette = active_cassette(date(2026, 5, 11), directory=tmp_path)
        assert cassette is not None
        edited = ed.scenario_yaml(cassette).replace(
            "Глава 11", "Глава 11 (правка хранителя)"
        )
        ok, lines, _final = ed.apply_cassette_file(
            edited.encode("utf-8"), "may.json", "month", tmp_path
        )
        assert ok, lines

        after = await _plan_day(session, 7, entropy="100:deadbeef")
        assert after["chapter_title"] == "Глава 11 (правка хранителя)"
    finally:
        uninstall_bay()


async def test_plan_day_prepends_echo_of_yesterday_winner(
    session, tmp_path, monkeypatch
) -> None:
    """Эхо: следующий день «знает» канон вчерашнего победителя.

    День 11 (2026-05-11) открывает главу каноном дня 10 — consequence карты,
    уцелевшей по движку (StoryBeat.winning_text). Нет вчерашнего кадра/канона —
    эха нет.
    """
    from app.models import Round, RoundStatus, StoryBeat, WinRule

    monkeypatch.setattr(bay, "datetime", _FakeDatetime)  # сегодня: 2026-05-11
    # Эхо берётся у ПРЕДЫДУЩЕГО дня ДВИЖКА (day_index − 1): якорь даёт день 7
    # = 11 мая, значит предыдущий день движка — 6-й (это 10 мая по календарю).
    session.add(
        Round(
            day_index=6,
            status=RoundStatus.CLOSED,
            win_rule=WinRule.MAJORITY,
            chapter_title="Глава 10",
            chapter_text="Текст 10",
            opens_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
            voting_ends_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
            tally_ends_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
            winner_card=1,
        )
    )
    session.add(
        StoryBeat(
            day_index=6,
            winning_title="ход 10-1",
            winning_text="Стая пошла на тень.",
            win_rule="majority",
            vote_counts="{}",
        )
    )
    await session.commit()

    payload = {
        "cassette_id": "echo-kasseta",
        "month": "2026-05",
        "title": "Эхо",
        "days": [_day(i) for i in range(1, 32)],
    }
    (tmp_path / "may-echo.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    await set_next_cassette(session, "may-echo.json")
    assert install_bay(tmp_path) is True
    try:
        rendered = await _plan_day(session, 7, entropy="100:deadbeef")
        assert rendered["day_index"] == 7
        assert rendered["rule_entropy"] == "100:deadbeef"
        assert rendered["chapter_text"].startswith(
            "⏪ Вчерашний кадр: Стая пошла на тень."
        )
        assert "Стая собирается у котла" in rendered["chapter_text"]
    finally:
        uninstall_bay()


async def test_plan_day_echo_absent_without_yesterday_winner(
    session, tmp_path, monkeypatch
) -> None:
    """Нет закрытого кадра/канона за вчера — глава дня идёт без эха (fail-open)."""
    monkeypatch.setattr(bay, "datetime", _FakeDatetime)

    payload = {
        "cassette_id": "echo-kasseta",
        "month": "2026-05",
        "title": "Эхо",
        "days": [_day(i) for i in range(1, 32)],
    }
    (tmp_path / "may-echo.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    await set_next_cassette(session, "may-echo.json")
    assert install_bay(tmp_path) is True
    try:
        rendered = await _plan_day(session, 7, entropy="100:deadbeef")
        assert rendered["chapter_text"].startswith("Стая собирается у котла")
    finally:
        uninstall_bay()


async def test_day_diary_reads_cassette(session, tmp_path, monkeypatch) -> None:
    """Запись дневника дня читается из активной кассеты для рассылки в 17:00 UTC."""
    from types import SimpleNamespace

    monkeypatch.setattr(bay, "datetime", _FakeDatetime)  # сегодня: 2026-05-11
    payload = {
        "cassette_id": "diary-kasseta",
        "month": "2026-05",
        "title": "Дневник",
        "days": [{**_day(i), "diary": "Щенок записал: мама почти выздоровела."} for i in range(1, 32)],
    }
    (tmp_path / "may-diary.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    await set_next_cassette(session, "may-diary.json")
    assert install_bay(tmp_path) is True
    try:
        round_row = SimpleNamespace(
            day_index=11,
            opens_at=datetime(2026, 5, 11, 12, 0, tzinfo=UTC),
        )
        assert (
            await bay.day_diary(session, round_row)
            == "Щенок записал: мама почти выздоровела."
        )
        # Нет даты открытия — дневника нет (пусто, без ошибок).
        assert await bay.day_diary(session, SimpleNamespace(day_index=11, opens_at=None)) == ""
    finally:
        uninstall_bay()


async def test_shipped_cassettes_diary_resolves_by_day(session) -> None:
    """Дневники из ПОСТАВЛЕННЫХ кассет находятся по месяцу и дню.

    Синтетическая кассета выше проверяет механику, но не проверяет главное:
    что реальные файлы библиотеки вообще содержат дневники и что они находятся
    по месяцу и дню. Ошибка тут выглядит безобидно — JSON валиден, линтер молчит,
    а игрок просто не видит 📖-поста дневника в 17:00.
    """
    from types import SimpleNamespace

    library = Path(__file__).resolve().parents[1] / "app" / "story" / "cassettes"
    assert install_bay(library) is True
    try:
        # Октябрь 2026 — месяц, который играется прямо сейчас.
        found: dict[int, str] = {}
        for day_no in range(1, 32):
            round_row = SimpleNamespace(
                day_index=day_no,
                opens_at=datetime(2026, 10, day_no, 12, 0, tzinfo=UTC),
            )
            async with SessionLocal() as db:
                found[day_no] = await bay.day_diary(db, round_row)
    finally:
        uninstall_bay()

    assert found[4], "в октябрьской кассете нет дневника дня 4"
    assert "перекрёстке" in found[4]
    # Дней без записи быть должно — иначе это не дневник, а второй текст дня.
    empty = [day_no for day_no, text in found.items() if not text]
    assert len(empty) > 20, f"дневник стоит почти в каждом дне: пусто только {len(empty)}"
    # Частоты как у флагманской кассеты: единицы, а не каждый день.
    assert 4 <= len(found) - len(empty) <= 8

"""Хранилище кассет в базе (app/story/store.py): зеркало, гонка, fail-open.

Контракт, который здесь ловится:
- база — источник правды, диск — зеркало: bootstrap принимает каталог и
  выкладывает строки, sync сравнивает СОДЕРЖИМОЕ (не mtime — иначе зеркало
  переписывается каждый такт);
- гонка «деплой против правки»: строка без edited_at принимает файл из
  git, строка с edited_at побеждает деплой и ругается в лог;
- правка из /panel ставит edited_at; битое имя и битый файл не берутся;
- выключенный флаг STORY_CASSETTES_DB — честный no-op без базы.
"""

import json
import logging
from pathlib import Path

import pytest
from sqlalchemy import delete
from test_story_bay import _write_cassette

from app.config import settings
from app.db import SessionLocal
from app.models import StoryCassette
from app.story import store


@pytest.fixture(autouse=True)
async def _clean_story_rows():
    """Строки кассет живут в глобальной БД тестов: чистим вокруг каждого теста."""
    async with SessionLocal() as db:
        await db.execute(delete(StoryCassette))
        await db.commit()
    yield
    async with SessionLocal() as db:
        await db.execute(delete(StoryCassette))
        await db.commit()


@pytest.fixture
def library(tmp_path, monkeypatch):
    """Боевой режим хранилища в миниатюре: свой каталог, флаг включён."""
    directory = tmp_path / "cassettes"
    directory.mkdir()
    monkeypatch.setattr(settings, "story_cassettes_dir", str(directory))
    monkeypatch.setattr(settings, "story_cassettes_db", True)
    return directory


async def _row(name: str) -> tuple[str, object, str | None] | None:
    """(payload, edited_at, backup) по имени кассеты или None."""
    async with SessionLocal() as session:
        row = await session.get(StoryCassette, name)
        if row is None:
            return None
        return row.payload, row.edited_at, row.backup


async def test_bootstrap_seeds_catalog_and_mirrors_payload(library) -> None:
    """Первый запуск: файл уезжает в базу, зеркало совпадает с ней."""
    name = "store-seed-2099-01.json"
    _write_cassette(library, name, "2099-01", 31, "seed")

    result = await store.bootstrap()

    assert not result.failed
    assert result.written == 1
    payload, edited_at, _backup = await _row(name)
    assert edited_at is None  # провенанс: файл не правили
    assert (library / name).read_text(encoding="utf-8") == payload


async def test_bootstrap_adopts_repo_update_while_not_edited(library) -> None:
    """Контент-фикс из git доезжает в базу, пока строку не правили из /panel."""
    name = "store-repo-2099-02.json"
    _write_cassette(library, name, "2099-02", 28, "v1")
    await store.bootstrap()

    _write_cassette(library, name, "2099-02", 28, "v2")  # деплой с фиксом
    result = await store.bootstrap()

    assert not result.failed
    payload, edited_at, _backup = await _row(name)
    assert '"v2"' in payload
    assert edited_at is None


async def test_keeper_edit_survives_repo_deploy(library, caplog) -> None:
    """Правка хранителя переживает деплой: база побеждает и откатывает зеркало."""
    name = "store-keep-2099-03.json"
    _write_cassette(library, name, "2099-03", 31, "repo")
    await store.bootstrap()
    # Правка из /panel: файл на диске изменён, persist ставит edited_at.
    _write_cassette(library, name, "2099-03", 31, "holder")
    assert await store.persist(name)
    _payload, edited_at, _backup = await _row(name)
    assert edited_at is not None

    # Деплой вернул в каталог версию из репозитория.
    _write_cassette(library, name, "2099-03", 31, "repo")
    with caplog.at_level(logging.WARNING, logger="app.story.store"):
        result = await store.bootstrap()

    assert not result.failed
    payload, _edited, _backup = await _row(name)
    assert '"holder"' in payload, "деплой не имеет права откатывать правку"
    assert (library / name).read_text(encoding="utf-8") == payload, (
        "зеркало обязано откатиться к базе"
    )
    assert any("побеждает база" in record.getMessage() for record in caplog.records), (
        "расхождение с репозиторием обязано быть видно в логе для ручной сводки"
    )


async def test_sync_skips_identical_and_restores_tampered_file(library) -> None:
    """Синхронизация по содержимому: совпадает — не трогаем, портили — возвращаем."""
    name = "store-sync-2099-04.json"
    _write_cassette(library, name, "2099-04", 30, "sync")
    await store.bootstrap()
    path = library / name
    stamp = path.stat().st_mtime_ns

    idle = await store.sync_from_db()
    assert idle.written == 0, "без изменений зеркало не должно переписываться"
    assert path.stat().st_mtime_ns == stamp

    path.write_text('{"битая": "правка"}', encoding="utf-8")
    active = await store.sync_from_db()
    assert active.written == 1
    payload, _edited, _backup = await _row(name)
    assert path.read_text(encoding="utf-8") == payload


async def test_sync_reads_payloads_only_when_row_or_file_changed(
    library, monkeypatch
) -> None:
    """Минутный sync не тянет тела кассет, пока не изменился штамп или файл."""
    name = "store-meta-2099-11.json"
    _write_cassette(library, name, "2099-11", 30, "meta")
    initial = await store.bootstrap()
    assert initial.written == 1 and await _row(name) is not None

    reads = {"n": 0}
    real_content = store._row_content

    async def counting_content(file_name: str):
        reads["n"] += 1
        return await real_content(file_name)

    monkeypatch.setattr(store, "_row_content", counting_content)

    idle = await store.sync_from_db()
    assert idle.written == 0
    assert reads["n"] == 0, "неизменённая кассета не должна читаться из базы"

    # Порча файла меняет stat — тело перечитывается и зеркало восстанавливается.
    (library / name).write_text('{"битая": "правка"}', encoding="utf-8")
    active = await store.sync_from_db()
    assert active.written == 1
    assert reads["n"] == 1

    # Правка в базе меняет updated_at — тело читается снова (файл при этом
    # не трогаем: проверяем именно реакцию на штамп строки).
    payload = (library / name).read_text(encoding="utf-8")
    await store._upsert(name, payload, None, edited_at=None)
    changed = await store.sync_from_db()
    assert changed.written == 0  # диск уже совпадает с новой строкой
    assert reads["n"] == 2, "смена штампа обязана перечитать payload"


async def test_sync_cleans_stale_backup_and_keeps_foreign_json(library) -> None:
    """Сирота-слепок убирается, посторонний *.json (работа git) — нет."""
    name = "store-bak-2099-05.json"
    _write_cassette(library, name, "2099-05", 31, "bak")
    await store.bootstrap()
    stale_bak = library / f"{name}.bak"
    stale_bak.write_text("осиротевший слепок", encoding="utf-8")
    foreign = library / "foreign.json"
    foreign.write_text('{"принес": "git"}', encoding="utf-8")

    result = await store.sync_from_db()

    assert not stale_bak.exists()
    assert result.removed >= 1
    assert foreign.is_file(), "чужой файл каталога — не к зеркалу"
    assert await _row(name) is not None


async def test_persist_marks_edited_and_rejects_unsafe_name(library) -> None:
    """persist ставит edited_at; имя с выходом из каталога не трогает ничего."""
    name = "store-per-2099-06.json"
    _write_cassette(library, name, "2099-06", 30, "before")
    await store.bootstrap()
    _write_cassette(library, name, "2099-06", 30, "after")

    assert await store.persist(name)
    payload, edited_at, _backup = await _row(name)
    assert '"after"' in payload
    assert edited_at is not None

    assert await store.persist("../evil-2099-07.json") is False
    assert await _row("../evil-2099-07.json") is None
    assert not (library.parent / "evil-2099-07.json").exists()


async def test_persist_refuses_cassette_failing_contract(library) -> None:
    """Битая по контракту кассета не попадает в базу — источник правды.

    persist проверял только, что файл — читаемый JSON. Структурно битая
    кассета селилась в базу и оттуда зеркалом перезаписывала диск, оставаясь
    там навсегда: движок её отвергал, а «источник правды» хранил мусор.
    Приём диска (_adopt_disk) контракт проверяет — этот путь обязан тоже.
    """
    name = "store-badschema-2099-11.json"
    _write_cassette(library, name, "2099-11", 30, "broken")
    # Ломаем контракт: день повторяется, ряд day_index больше не 1..N.
    payload = json.loads((library / name).read_text(encoding="utf-8"))
    payload["days"][1]["day_index"] = 1
    (library / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    assert await store.persist(name) is False
    assert await _row(name) is None


async def test_broken_catalog_file_is_not_adopted(library) -> None:
    """Битый файл не селится в базе: ошибка честно в результате, строки нет."""
    (library / "store-broken-2099-08.json").write_text("{бито", encoding="utf-8")

    result = await store.bootstrap()

    assert result.failed
    assert await _row("store-broken-2099-08.json") is None


async def test_disabled_flag_turns_store_into_noop(library, monkeypatch) -> None:
    """STORY_CASSETTES_DB=false: ни базы, ни зеркала, persist — честный no-op."""
    monkeypatch.setattr(settings, "story_cassettes_db", False)
    name = "store-off-2099-09.json"
    _write_cassette(library, name, "2099-09", 30, "off")

    result = await store.bootstrap()

    assert (result.written, result.removed, result.failed) == (0, 0, False)
    assert await _row(name) is None
    assert await store.persist(name) is True
    # Ручной слепок при выключенном флаге — тоже честный no-op без базы.
    assert await store.persist_backup(name) is True


async def test_persist_backup_stores_snapshot_without_touching_edited_at(library) -> None:
    """Кнопка «Снять бэкап»: слепок уходит в базу, payload и edited_at не двигаются."""
    name = "store-snap-2099-10.json"
    _write_cassette(library, name, "2099-10", 31, "v1")
    await store.bootstrap()
    _write_cassette(library, name, "2099-10", 31, "edited")
    assert await store.persist(name)
    payload_before, edited_at, _bak = await _row(name)
    assert edited_at is not None
    (library / f"{name}.bak").write_text('{"слепок": true}', encoding="utf-8")

    assert await store.persist_backup(name)

    payload, edited_at_after, backup = await _row(name)
    assert payload == payload_before, "слепок — не правка: контент не меняется"
    assert edited_at_after == edited_at, "провенанс строки портить нельзя"
    assert backup == '{"слепок": true}'


async def test_persist_backup_seeds_row_for_untracked_file(library) -> None:
    """Файла ещё нет в базе — строка поднимается с диска, edited_at остаётся None."""
    name = "store-snap-2099-11.json"
    _write_cassette(library, name, "2099-11", 30, "seed")
    (library / f"{name}.bak").write_text("{}", encoding="utf-8")

    assert await store.persist_backup(name)

    payload, edited_at, backup = await _row(name)
    assert edited_at is None
    assert (library / name).read_text(encoding="utf-8") == payload
    assert backup == "{}"


async def test_persist_backup_refuses_missing_or_broken_snapshot(library) -> None:
    """Нет слепка или он не JSON — в базу не идёт, строка не трогается."""
    name = "store-snap-2099-12.json"
    _write_cassette(library, name, "2099-12", 31, "keep")
    await store.bootstrap()

    assert await store.persist_backup(name) is False  # слепка нет

    (library / f"{name}.bak").write_text("{бито", encoding="utf-8")
    assert await store.persist_backup(name) is False
    _payload, edited_at, backup = await _row(name)
    assert backup is None
    assert edited_at is None


async def test_delete_removes_file_backup_and_row(library) -> None:
    """Удаление из /panel убирает пару «файл + слепок + строка»: воскрешать нечем."""
    name = "store-del-2099-13.json"
    _write_cassette(library, name, "2099-10", 31, "del")
    await store.bootstrap()
    assert await _row(name) is not None, "предусловие: строка поднялась"
    (library / f"{name}.bak").write_text("{}", encoding="utf-8")

    result = await store.delete(name)

    assert (result.file_gone, result.row_gone) == (True, True)
    assert not (library / name).exists()
    assert not (library / f"{name}.bak").exists()
    assert await _row(name) is None


async def test_delete_keeps_row_when_file_not_removable(library, monkeypatch) -> None:
    """Диск не отдал файл — строку не трогаем: иначе sync вернёт файл обратно."""
    name = "store-del-2099-14.json"
    _write_cassette(library, name, "2099-11", 30, "stuck")
    await store.bootstrap()
    assert await _row(name) is not None, "предусловие: строка поднялась"

    def boom(self, *args, **kwargs):
        raise OSError("диск занят")

    monkeypatch.setattr(Path, "unlink", boom)

    result = await store.delete(name)

    assert result.file_gone is False
    assert (library / name).exists()
    assert await _row(name) is not None, "живая строка обязана остаться с файлом"


async def test_delete_with_disabled_flag_touches_only_file(library, monkeypatch) -> None:
    """STORY_CASSETTES_DB=false: источник правды — диск, строку не читаем."""
    name = "store-del-2099-15.json"
    _write_cassette(library, name, "2099-12", 31, "off")
    await store.bootstrap()
    assert await _row(name) is not None, "предусловие: строка поднялась"
    monkeypatch.setattr(settings, "story_cassettes_db", False)

    result = await store.delete(name)

    assert (result.file_gone, result.row_gone) == (True, True)
    assert not (library / name).exists()
    assert await _row(name) is not None, "выключенный флаг: базу не трогаем"


async def test_delete_rejects_unsafe_name(library) -> None:
    """Имя с выходом из каталога: ни файла, ни строки, без исключений."""
    outside = library.parent / "evil-2099-16.json"
    outside.write_text("{}", encoding="utf-8")

    result = await store.delete("../evil-2099-16.json")

    assert (result.file_gone, result.row_gone) == (False, False)
    assert outside.is_file()

"""Сервисы редактирования кассет: общее ядро компилятора/декомпилятора.

Общее для CLI (`scripts/cassette_tool.py`) и панели хранителя (`/cassette`):
единственный гейт — `app/story/schema.py::validate_payload`, остальное здесь
не дублирует контракт, а лишь форматирует и двигает данные.

Декомпиляция (кассета → человеку):
- `scenario_yaml` — весь месяц одним YAML-сценарием;
- `day_yaml` — фрагмент одного дня с меткой дороги (`# дорога: <road>`);
- `day_view_text` — человекочитаемый кадр для чтения в чате.

Компиляция (правки → кассета):
- `scenario_from_text` — YAML-сценарий → ValidationResult (гейт schema);
- `day_from_text` — фрагмент дня → (дорога, DayModel) с проверкой метки;
- `patch_cassette` — мерж одного дня в validated-кассету + общий гейт;
- `write_json` — атомарная запись JSON-эталона (нормализация дефолтами).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import yaml
from pydantic import ValidationError

from app.story.schema import (
    Cassette,
    DayModel,
    ValidationResult,
    validate_file,
    validate_payload,
)

_ROAD_HEADER = "# дорога: {road}"


def _safe_dump(payload: dict) -> str:
    return yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=120,
    )


def scenario_yaml(cassette: Cassette) -> str:
    """Полная кассета → YAML-сценарий (порядок ключей = контракту, defaults явные)."""
    return _safe_dump(cassette.model_dump(mode="json"))


def day_yaml(day: DayModel, road: str = "main") -> str:
    """Фрагмент одного дня: YAML дня + заголовок-метка дороги (для patch)."""
    body = _safe_dump(day.model_dump(mode="json"))
    return f"{_ROAD_HEADER.format(road=road)}\n{body}"


def day_view_text(cassette: Cassette, day: int, road: str = "main") -> str:
    """Человекочитаемый кадр одного дня на дороге (чтение в чате/терминале)."""
    item = cassette.day_for(day, road)
    if item is None:
        raise ValueError(
            f"дня {day} нет на дороге {road} "
            f"(месяц {cassette.month or 'без месяца'}, "
            f"дней на main: {len(cassette.days)})"
        )
    header = f"=== {cassette.month or 'без месяца'} · День {item.day_index}"
    if road != "main":
        header += f" · дорога {road}"
    header += " ==="
    lines = [header, item.chapter_title, "", item.chapter_text, ""]
    lines.append(f"(что предстоит решить) {item.dilemma}")
    lines.append("")
    for card in sorted(item.cards, key=lambda entry: entry.position):
        lines.append(f"[{card.position}] {card.title}")
        lines.append(f"    Канон, если уцелеет: {card.consequence}")
        lines.append("")
    if item.diary:
        lines.append(f"(дневник стаи) {item.diary}")
    return "\n".join(lines).rstrip()


def road_from_fragment(text: str) -> tuple[str, str]:
    """Дорога из заголовочного комментария фрагмента + тело без комментариев."""
    head: list[str] = []
    body: list[str] = []
    in_head = True
    for line in text.splitlines():
        if in_head and line.lstrip().startswith("#"):
            head.append(line)
            continue
        in_head = False
        body.append(line)
    road = "main"
    for line in head:
        if "дорога:" in line:
            road = line.split(":", 1)[1].strip()
    return road, "\n".join(body)


def scenario_from_text(text: str) -> ValidationResult:
    """YAML-сценарий → ValidationResult (тот же гейт, что у движка)."""
    try:
        payload = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return ValidationResult(cassette=None, errors=[f"не YAML: {exc}"])
    if not isinstance(payload, dict):
        return ValidationResult(cassette=None, errors=["корень YAML — объект кассеты"])
    return validate_payload(payload)


def _pydantic_lines(exc: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        for error in exc.errors()
    ]


def day_from_text(text: str) -> tuple[str, DayModel]:
    """Фрагмент дня → (дорога, день). ValueError — фрагмент не принят."""
    road, body_text = road_from_fragment(text)
    try:
        payload = yaml.safe_load(body_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"не YAML: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("фрагмент дня — это объект (dump --day N -o), а не список")
    try:
        return road, DayModel.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("\n".join(f"  - {line}" for line in _pydantic_lines(exc))) from exc


def replace_day(cassette_payload: dict, road: str, new_day: dict) -> bool:
    """Вставляет день в payload кассеты. False — день вне пределов дороги."""
    n = new_day["day_index"]
    if road == "main":
        if not 1 <= n <= len(cassette_payload["days"]):
            return False
        cassette_payload["days"][n - 1] = new_day
        return True
    for fork in cassette_payload["switch"]:
        if fork["to"] != road:
            continue
        offset = n - fork["at_day"]
        if not 0 <= offset < len(fork["days"]):
            return False
        fork["days"][offset] = new_day
        return True
    return False


def patch_cassette(cassette: Cassette, road: str, new_day: DayModel) -> ValidationResult:
    """Мерж одного дня в кассету + полный гейт целого месяца."""
    payload = cassette.model_dump(mode="json")
    if not replace_day(payload, road, new_day.model_dump(mode="json")):
        return ValidationResult(
            cassette=None,
            errors=[f"день {new_day.day_index} вне пределов дороги {road}"],
        )
    return validate_payload(payload)


def write_json(cassette: Cassette, path: Path) -> None:
    """Пишет JSON-эталон кассеты (нормализованный, атомарный)."""
    text = json.dumps(cassette.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _bullet(line: str) -> str:
    return f"  - {line}"


def _warnings(result: ValidationResult) -> list[str]:
    if not result.warnings:
        return []
    lines = ["Замечания:"]
    lines.extend(_bullet(warning) for warning in result.warnings)
    return lines


def _slug(value: str) -> str:
    """Безопасная часть имени файла: буквы/цифры, дефис и подчёркивание."""
    return "".join(
        ch if ch.isalnum() or ch in "-_" else "-" for ch in value.lower()
    ).strip("-")


def _derive_name(cassette: Cassette) -> str:
    """Имя файла новой кассеты: slug из cassette_id + необязательная метка месяца."""
    slug = _slug(cassette.cassette_id) or "kasseta"
    month = _slug(cassette.month or "")
    return f"{slug}-{month}.json" if month else f"{slug}.json"


def is_safe_cassette_name(file_name: str) -> bool:
    r"""Имя файла кассеты не выходит за пределы каталога библиотеки.

    Имена приходят из callback_data (то есть от клиента) и склеиваются с
    каталогом дальше через `directory / name`. Без этой проверки
    `../../../../etc/passwd` читал бы любой файл контейнера, а `restore` с тем
    же именем — писал бы в любой путь, где нашлось одноимённое `.bak`.

    Требование строгое: только базовое имя, только «.json», без «..». В
    библиотеке лежат плоские файлы `*.json`, поэтому проверка ничего не
    теряет. Символ «\» проверяем отдельно: на Windows он тоже разделитель,
    а Path.name его не считает.
    """
    if not file_name or file_name != Path(file_name).name:
        return False
    if "/" in file_name or "\\" in file_name or ".." in file_name:
        return False
    return file_name.endswith(".json")


def _validate_edit_name(file_name: str) -> str | None:
    """Имя файла кассеты приходит извне (callback_data/CLI) — проверяется здесь.

    Требование строгое: только базовое имя, только «.json», без «..». Имя
    `<new>` — плейсхолдер режима «новая кассета», пропускаем. Без этой
    проверки `../../../../etc/passwd` читал бы любой файл контейнера.
    """
    if file_name != "<new>" and not is_safe_cassette_name(file_name):
        return f"Недопустимое имя файла: {file_name}"
    return None


def _validate_new_cassette(
    text: str,
    directory: Path,
) -> tuple[bool, list[str], str | None, Cassette | None]:
    """Режим new: новая кассета целиком; имя из cassette_id и метки месяца."""
    result = scenario_from_text(text)
    if result.cassette is None:
        lines = ["Новая кассета не принят:", *(_bullet(e) for e in result.errors)]
        return False, lines, None, None
    cassette = result.cassette
    final_name = _derive_name(cassette)
    # Имя выводится из сценария, то есть из загруженного документа, и
    # потому требует той же гарантии, что и имя из callback_data.
    if not is_safe_cassette_name(final_name or ""):
        return (
            False,
            [f"Недопустимое имя файла по сценарию: {final_name}"],
            None,
            None,
        )
    if (directory / final_name).is_file():
        return (
            False,
            [f"Файл {final_name} уже есть — существующую плёнку не перезаписываем.",],
            final_name,
            None,
        )
    lines = [
        f"Новая кассета готова: {cassette.title} · "
        f"{cassette.month or 'без месяца'} · "
        f"{len(cassette.days)} дней → {final_name}.",
        *_warnings(result),
    ]
    return True, lines, final_name, cassette


def _validate_month_cassette(
    text: str, file_name: str
) -> tuple[bool, list[str], str | None, Cassette | None]:
    """Режим month: целый сценарий поверх существующей кассеты."""
    result = scenario_from_text(text)
    if result.cassette is None:
        lines = [f"Сценарий {file_name} не принят:", *(_bullet(e) for e in result.errors)]
        return False, lines, file_name, None
    cassette = result.cassette
    lines = [
        f"Сценарий {file_name} принят: {cassette.title} · "
        f"{cassette.month or 'без месяца'} · {len(cassette.days)} дней.",
        *_warnings(result),
    ]
    return True, lines, file_name, cassette


def _validate_day_fragment(
    text: str, path: Path, file_name: str
) -> tuple[bool, list[str], str | None, Cassette | None]:
    """Режим day: фрагмент одного дня (дорога и день читаются из текста)."""
    try:
        road, day = day_from_text(text)
    except ValueError as exc:
        return False, ["Фрагмент дня не принят:", f"  - {exc}"], file_name, None
    base = validate_file(path)
    if base.cassette is None:
        lines = [f"Кассета {file_name} сейчас не читается:", *(_bullet(e) for e in base.errors)]
        return False, lines, file_name, None
    result = patch_cassette(base.cassette, road, day)
    if result.cassette is None:
        lines = [
            f"Правка дня {day.day_index} дороги {road} не принята:",
            *(_bullet(e) for e in result.errors),
        ]
        return False, lines, file_name, None
    lines = [
        f"День {day.day_index} дороги {road} готов к записи в {file_name} · "
        f"{day.chapter_title}.",
        *_warnings(result),
    ]
    return True, lines, file_name, result.cassette


def validate_edit(
    data: bytes,
    file_name: str,
    mode: str,
    directory: Path,
) -> tuple[bool, list[str], str | None, Cassette | None]:
    """Проверка правки файлом без записи.

    mode: month — целый сценарий поверх существующей кассеты; day — фрагмент
    одного дня (дорога и день читаются из самого фрагмента); new — новая
    кассета (имя выводится из cassette_id и метки месяца, существующие не
    трогаются).
    Возвращает (ok, строки отчёта, конечное имя файла, кассета результата).
    """
    # Имя кассеты приходит извне, поэтому проверяется здесь, а не в
    # вызывающем коде: этот модуль используется и из CLI-инструмента.
    name_error = _validate_edit_name(file_name)
    if name_error is not None:
        return False, [name_error], None, None
    text = data.decode("utf-8-sig")
    if mode == "new":
        return _validate_new_cassette(text, directory)
    path = directory / file_name
    if not path.is_file():
        return False, [f"Кассеты {file_name} нет в библиотеке."], file_name, None
    if mode == "month":
        return _validate_month_cassette(text, file_name)
    if mode == "day":
        return _validate_day_fragment(text, path, file_name)
    return False, [f"Неизвестный режим правки: {mode!r}."], file_name, None


def _backup(path: Path) -> None:
    """Слепок текущего файла перед перезаписью (для Undo хранителя)."""
    if path.is_file():
        shutil.copy2(path, path.with_name(path.name + ".bak"))


def apply_cassette_file(
    data: bytes,
    file_name: str,
    mode: str,
    directory: Path,
    dry_run: bool = False,
) -> tuple[bool, list[str], str | None]:
    """Правка кассеты внешним файлом (месяц, день или новая кассета).

    Проверка всегда опережает запись: битая/невалидная правка ничего не меняет.
    Apply пишет атомарно и перед записью делает бэкап старого файла.
    dry_run=True — только проверка (`--check`/кнопка «Проверить»).
    Возвращает (ok, строки отчёта, конечное имя файла).
    """
    ok, lines, final_name, cassette = validate_edit(data, file_name, mode, directory)
    if not ok or cassette is None:
        return False, lines, final_name
    if dry_run:
        return True, [*lines, "Проверено — файл не изменён."], final_name
    # Конечное имя тоже проверяем: для mode=new оно выводится из сценария
    # (_derive_name), то есть приходит из загруженного документа, и потому
    # требует той же гарантии, что и имя из callback_data.
    if not is_safe_cassette_name(final_name or ""):
        return False, ["Недопустимое имя файла по сценарию — запись отменена."], None
    path = directory / (final_name or "")
    if mode != "new":
        _backup(path)
    write_json(cassette, path)
    return True, lines, final_name


def restore_backup(file_name: str, directory: Path) -> tuple[bool, list[str]]:
    """Откат кассеты к сохранённому бэкапу (Undo правки хранителя).

    Бэкап сперва валидируется: битый бэкап не трогает рабочую кассету.
    """
    # Отказ до любой работы с путями: функция пишет (shutil.copy2), поэтому
    # имя извне обязано быть проверено здесь.
    if not is_safe_cassette_name(file_name):
        return False, ["Недопустимое имя файла."]
    path = directory / file_name
    bak = directory / (file_name + ".bak")
    if not bak.is_file():
        return False, [f"Бэкапа {file_name}.bak нет — восстанавливать нечего."]
    result = validate_file(bak)
    if result.cassette is None:
        lines = [f"Бэкап {file_name}.bak нечитаем:", *(_bullet(e) for e in result.errors)]
        return False, lines
    shutil.copy2(bak, path)
    return True, [f"Кассета {file_name} восстановлена из {file_name}.bak."]


def snapshot_backup(file_name: str, directory: Path) -> tuple[bool, list[str]]:
    """Ручной слепок текущего состояния кассеты (точка отката без правки).

    Обычный слепок снимается автоматически перед каждой правкой из панели;
    кнопка «Снять бэкап» фиксирует состояние по требованию — например, перед
    изменением, которое придёт не из панели (деплой, правка руками). Слепок
    один, как и у «Вернуть бэкап»: прежний `.bak` перезаписывается.
    """
    if not is_safe_cassette_name(file_name):
        return False, ["Недопустимое имя файла."]
    path = directory / file_name
    if not path.is_file():
        return False, [f"Кассеты {file_name} нет в библиотеке — нечего запоминать."]
    had = path.with_name(path.name + ".bak").is_file()
    try:
        _backup(path)
    except OSError:
        return False, [f"Слепок {file_name}.bak не записался — нет доступа к файлу."]
    lines = [f"Слепок {file_name}.bak снят: текущее состояние зафиксировано."]
    if had:
        lines.append("Прежний слепок перезаписан.")
    return True, lines
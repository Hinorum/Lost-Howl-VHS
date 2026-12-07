"""Операционная наблюдаемость: снимок состояния для /health и алерты админу.

Всё, что раньше было видно только по логам, собирается в один JSON:
возраст последнего тика планировщика, курсор TON-watcher'а, глубина очереди
выплат, dead-letter хвост, текущий день. Аномалии (зависший watcher,
долгая очередь выплат, неустранимые failed) деликатно репортятся админу
не чаще раза в час на категорию — троттлинг живёт в watcher_state.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import NamedTuple, cast

from aiogram import Bot
from sqlalchemy import delete, func, select, text

from app.config import settings
from app.core.registry import (
    ALERT_ANNOUNCE_EMPTY_KEY,
    ALERT_BACKUP_KEY,
    ALERT_BALANCE_KEY,
    ALERT_CASSETTE_KEY,
    ALERT_DEAD_KEY,
    ALERT_DELIVERY_KEY,
    ALERT_DELIVERY_MISSING_KEY,
    ALERT_ENTROPY_KEY,
    ALERT_FEE_KEY,
    ALERT_LOCAL_TIE_KEY,
    ALERT_LOCK_LOST_KEY,
    ALERT_MIRROR_KEY,
    ALERT_OFFSITE_BACKUP_KEY,
    ALERT_PARSE_FAIL_KEY,
    ALERT_QUEUE_KEY,
    ALERT_REFUND_KEY,
    ALERT_SCAN_GAP_KEY,
    ALERT_STAKE_KEY,
    ALERT_STUCK_KEY,
    ALERT_TICK_FAIL_KEY,
    ALERT_TICK_KEY,
    ALERT_WATCHER_KEY,
    ANNOUNCE_EMPTY_DAY_KEY,
    BACKUP_LAST_OK_KEY,
    BEAT_KEY,
    LOCAL_TIE_PREFIX,
    LOCK_LOST_KEY,
    MONEY_MODE_KEY,
    OFFSITE_BACKUP_LAST_OK_KEY,
    OPS_ALERT_DIGEST_KEY,
    OPS_ALERT_TRACK_KEY,
    OPS_PROBLEMS_AT_KEY,
    OPS_PROBLEMS_KEY,
    PARSE_FAIL_COUNT_KEY,
    PARSE_FAIL_LAST_KEY,
    PAUSE_KEY,
    PAUSE_REASON_KEY,
    PAYOUT_HALT_KEY,
    PAYOUT_HALT_REASON_KEY,
    STUCK_TX_KEY,
    TICK_FAIL_KEY,
    TICK_FAIL_LAST_KEY,
    TICK_KEY,
)
from app.db import SessionLocal
from app.models import Income, Payout, Round, RoundStatus, Stake, WatcherState

logger = logging.getLogger(__name__)

PROCESS_START = time.time()

# Список проблем, набранный текущим проходом check_anomalies: тревога уходит
# первой, иначе аномалию не увидят ни /health, ни /ops.
_problems_in_flight: list[str] = []
# Проблема → категория её тревоги, собирается по ходу проверок.
_problem_entry: dict[str, dict] = {}
_DIGITS_RE = re.compile(r"\d+")

_ALERT_COOLDOWN = timedelta(hours=1)
# Недневные метки delivery:* (dm:..., whisper) судятся по возрасту строки:
# переписывает их только сама рассылка, а та может больше не прийти —
# аудитория опустела, вида больше нет, личная рассылка выключена. Окно
# 36ч = сутки + запас: все регулярные недневные виды ходят ежедневно и
# освежают updated_at (record_delivery), так что старше окна оказывается
# только метка, которую больше никто не переписывает. Для дней (суффикс —
# day_index) своё, более долгое окно: catchup в _drop_exhausted_days.
_DELIVERY_STALE_AFTER = timedelta(hours=36)
_WATCHER_STALE_AFTER = timedelta(minutes=30)
_QUEUE_OLD_AFTER = timedelta(minutes=30)
# Возврат ставки (refund) считается «застрявшим», когда ждёт отправки дольше
# этого окна: игрок остаётся с зависшими деньгами, хранителю нужно узнать.
_REFUND_OLD_AFTER = timedelta(minutes=30)
# Успешного бэкапа не было дольше суток — тревога. Дневной цикл с запасом:
# опоздание на несколько часов (простой процесса, неудачный деплой) должно
# успокоиться само, а молчащая неделя — нет.
_BACKUP_STALE_AFTER_HOURS = 26
# Перевод, который так и не подтвердился в срок — необработанная ставка.
# Порог — двойное окно подтверждения ставки из настроек.
_STAKE_CONFIRM_STALE_MULT = 2
# Тики идут каждые 15 секунд: тишина дольше пары минут — процесс болен.
_TICK_STALE_AFTER = timedelta(minutes=5)
# Столько тиков подряд должны упасть, прежде чем тревога полетит админу.
# Один-два сбоя — обычная жизнь (гонка с закрытием дня, мигрантом БД), а
# третье подряд означает, что расписание не работает вовсе.
_TICK_FAIL_ALERT_AFTER = 3
# Допуск сверки баланса казначея с БД: сгоревший газ исходящих переводов
# и мелкий ручной вывод не должны будить админа ложной тревогой.
_BALANCE_TOLERANCE_NANO = 50_000_000  # 0.05 Gram

# Виды корректировок казны: ручной вывод хранителя / ручное пополнение.
# Пишутся в Income (unit_ref «manual:<uuid>»), попадают в формулу сверки.
MANUAL_OUT_KIND = "manual_out"
MANUAL_IN_KIND = "manual_in"


def _now() -> datetime:
    return datetime.now(UTC)


def _age_seconds(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (_now() - moment).total_seconds())


async def _get_state(session, key: str) -> str | None:
    row = await session.get(WatcherState, key)
    return row.value if row is not None else None


async def _set_state(session, key: str, value: str) -> None:
    row = await session.get(WatcherState, key)
    if row is None:
        session.add(WatcherState(key=key, value=value))
    else:
        row.value = value
    await session.commit()


async def claim_once(session, key: str) -> bool:
    """Атомарная cross-process метка «работу беру я» (watcher_state, PK).

    INSERT ... ON CONFLICT DO NOTHING в той же транзакции, что и сама работа:
    получает True ровно один процесс (rowcount == 1), остальные — False и
    выходят, не дублируя эффект. Откат транзакции отменяет метку вместе с
    работой — «полу-меток» не бывает, и повторная попытка после падения
    разрешена.

    Семантика at-most-once для рассылок/выплат через общий примитив,
    переживающий рестарты и несколько реплик. SQLite и Postgres понимают
    ON CONFLICT DO NOTHING одинаково (см. comment в leaderboard).

    Fail-fast на длину ключа: SQLite НЕ проверяет длину VARCHAR, Postgres
    кидает StringDataRightTruncationError. Инцидент 2026-09-17 — маркер
    refund:<tx_hash> (71 символ) упал в колонку VARCHAR(64) и зациклил
    обработку навсегда, а локальные тесты на SQLite его пропускали. Здесь
    оба движка проверяют одно и то же ограничение из схемы модели, чтобы
    расхождение оставалось тестовой ошибкой, а не прод-инцидентом.
    """
    limit = WatcherState.key.type.length
    if len(key) > limit:
        raise ValueError(f"claim-ключ {key!r} длиннее колонки key ({limit}) — см. registry/add_marker")
    result = await session.execute(
        text(
            "INSERT INTO watcher_state (key, value) VALUES (:k, '') "
            "ON CONFLICT (key) DO NOTHING"
        ),
        {"k": key},
    )
    return result.rowcount == 1


async def mark_tick() -> None:
    """Планировщик отмечается УСПЕШНЫМ тиком: /health видит зависший процесс.

    Смысл «после работы, а не до» — главный инцидент наблюдаемости: битие,
    поставленное в начале тика, подтверждало живость того же цикла, который
    тут же падал в лог. Дни не открывались, а /health отвечал «ok», и тревога
    «планировщик не тикает» не могла сработать по построению. Теперь зависший
    цикл честно старый, и его видит и мониторинг, и check_anomalies.
    """
    async with SessionLocal() as session:
        await _set_state(session, TICK_KEY, _now().isoformat())
        if await _get_state(session, TICK_FAIL_KEY) is not None:
            # Успех стирает счётчик падений: иначе три разовые аварии за
            # месяц накопились бы до «падает» и кричали бы вхолостую.
            await session.execute(
                delete(WatcherState).where(
                    WatcherState.key.in_([TICK_FAIL_KEY, TICK_FAIL_LAST_KEY])
                )
            )
            await session.commit()


async def mark_tick_failed(exc: BaseException | str, bot: Bot | None = None) -> int:
    """Тик упал: счётчик подряд, текст ошибки, тревога при затяжном падении.

    Отдельная точка входа вместо тихого `logger.exception` в теле тика. Сама
    тревога идёт отсюда, а не из check_anomalies, потому что её единственный
    носитель — тот же упавший цикл, и полагаться на него нельзя. Кулдаун
    час, как у остальных тревог; biение при этом честно стареет и через
    5 минут поднимает вторую, независимую сигнализацию.
    """
    detail = (
        f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
    )[:300]
    count = 0
    try:
        async with SessionLocal() as session:
            raw = await _get_state(session, TICK_FAIL_KEY)
            try:
                count = int(raw or "0") + 1
            except ValueError:
                logger.debug("Счётчик падений тика не парсится (%r) — начинаем с нуля", raw)
                count = 1
            await _set_state(session, TICK_FAIL_KEY, str(count))
            await _set_state(session, TICK_FAIL_LAST_KEY, detail)
            if count < _TICK_FAIL_ALERT_AFTER or not await _throttled(
                session, ALERT_TICK_FAIL_KEY
            ):
                return count
        await notify_admins(
            bot,
            f"🚨 Главный тик падает {count} раз подряд: {detail}\n"
            "Дни не открываются и не закрываются, анонсы молчат — цикл повторяется "
            "каждые 15 секунд и падает снова. Степень: /health last_tick_age.\n"
            "Стоп-кран: /pause on (выплаты и watcher продолжат работать), "
            "дальше — по логам планировщика.",
        )
    except Exception:
        # Упавший тик не должен утащить за собой ещё и наблюдаемость.
        logger.exception("Не удалось записать падение главного тика")
    return count


def _scheduler_lock_held() -> bool:
    """Держит ли этот процесс лок планировщика.

    Лок нужен только на Postgres: на SQLite предполагается один процесс, и
    guard отдаёт True. Ошибка чтения не должна ронять снимок /health — в
    худшем случае поле покажет «lost», что видно и безопасно.
    """
    try:
        from app.scheduler_lock import scheduler_lock_held

        return scheduler_lock_held()
    except Exception:
        logger.debug("Не удалось прочитать состояние лока планировщика", exc_info=True)
        return False


async def _snapshot_counts(
    session,
) -> tuple[int, int, dict, dict, int, datetime | None]:
    """Очередь выплат и живые ставки из снимка /health.

    Возвращает (queue_count, dead_count, pending_by_kind, dead_by_kind,
    pending_stakes, oldest_pending): dead_letter_payouts — счётчик failed,
    oldest_payout_age считается по oldest_pending в /health.
    """
    queue_count = (
        await session.execute(
            select(func.count())
            .select_from(Payout)
            .where(Payout.status.in_(["pending", "sending"]))
        )
    ).scalar_one()
    oldest_pending = (
        await session.execute(
            select(func.min(Payout.created_at)).where(
                Payout.status.in_(["pending", "sending"])
            )
        )
    ).scalar_one()
    dead_count = (
        await session.execute(
            select(func.count()).select_from(Payout).where(Payout.status == "failed")
        )
    ).scalar_one()
    # Разбивка очереди по типу выплаты: призы игрокам против возвратов ставок
    # и долей казны. Именно здесь видно, сколько игроков не получили ставку
    # обратно, не ныряя в /payouts.
    pending_by_kind = {
        kind: count
        for kind, count in (
            await session.execute(
                select(Payout.kind, func.count())
                .where(Payout.status.in_(["pending", "sending"]))
                .group_by(Payout.kind)
            )
        ).all()
    }
    dead_by_kind = {
        kind: count
        for kind, count in (
            await session.execute(
                select(Payout.kind, func.count())
                .where(Payout.status == "failed")
                .group_by(Payout.kind)
            )
        ).all()
    }
    # Необработанные переводы: ставки, что увидели в цепочке, но ещё не
    # подтвердили по возрасту (или зависли). Прямой ответ на «сколько
    # переводов висит в необработанных». Читаем из БД всегда: свёрка
    # казны (/panel) обязана показывать правду и при выключенных деньгах.
    pending_stakes = (
        await session.execute(
            select(func.count()).select_from(Stake).where(Stake.status == "pending")
        )
    ).scalar_one()
    return queue_count, dead_count, pending_by_kind, dead_by_kind, pending_stakes, oldest_pending


async def _snapshot_health_state(session) -> tuple[str, int, list[str], float | None, list[dict]]:
    """Статус, счётчик тиковых падений и карта проблем для /health."""
    # Счётчик падений главного тика: битие может быть свежим (сбой короче 5 минут),
    # а цикл при этом не отработал ни разу. Текст последней ошибки в /health
    # не отдаём — эндпоинт бывает без токена.
    try:
        tick_failures = int(await _get_state(session, TICK_FAIL_KEY) or "0")
    except ValueError:
        tick_failures = 0
    # Вердикт последней проверки аномалий из кэша sweeper'а, а не результат
    # опроса мониторинга: /health не должен сам ходить в сеть.
    problems_raw = await _get_state(session, OPS_PROBLEMS_KEY)
    problems = _parse_problems(problems_raw)
    track = _load_track(await _get_state(session, OPS_ALERT_TRACK_KEY))
    keys = {_problem_key(problem) for problem in problems}
    # Честный статус: при живых проблемах (очередь выплат стоит, watcher
    # молчит) или серии падений тика /health не притворяется «ok» — статус
    # виден мониторингу и хранителю. HTTP-код остаётся 200: Render должен
    # считать процесс живым (деградация лечится, а не рестартивается).
    health_status = "degraded" if (problems or tick_failures > 0) else "ok"
    return (
        health_status,
        tick_failures,
        problems,
        _age_seconds(await _get_state(session, OPS_PROBLEMS_AT_KEY)),
        _detail([(key, track[key]) for key in sorted(track) if key in keys]),
    )


async def health_verdict() -> str:
    """Только вердикт для /ready: без тяжёлого снимка.

    /ready дёргает внешний watchdog раз в минуту. Полный snapshot() читает из
    внешней БД всю диагностику, включая последнюю строку Round с chapter_text
    и все id чатов/игроков ради аудитории; каждый такой ответ — исходящий
    трафик Render. Для кода 200/503 нужны только счётчик падений тика и кэш
    тревог, поэтому остальное здесь не читается.
    """
    async with SessionLocal() as session:
        status, *_rest = await _snapshot_health_state(session)
        return status


async def _snapshot_round(session) -> dict | None:
    """Последний раунд для /health: id, день, статус, окно голосования."""
    latest = (
        await session.execute(select(Round).order_by(Round.day_index.desc()).limit(1))
    ).scalar_one_or_none()
    if latest is None:
        return None
    return {
        "id": latest.id,
        "day_index": latest.day_index,
        "status": latest.status.value if isinstance(latest.status, RoundStatus) else str(latest.status),
        "voting_ends_at": latest.voting_ends_at.isoformat(),
    }


async def _snapshot_announce(session) -> dict:
    """Аудитория рассылки для /health: что должно было получить анонс дня.

    «Новости дня некому показать» обязано быть видно в /health и /ops без
    доступа к прод-базе: раньше единственный способ это узнать был
    SQL-запрос к чужому Postgres'у, а молчание рассылки выглядело как
    поломка кода.
    """
    from app.broadcast import announce_audience

    audience = await announce_audience()
    return {
        **audience,
        "total": audience["chats"] + audience["dm"],
        # День, чей анонс ушёл в пустоту и ещё не снят тревогу; None —
        # либо всё дошло, либо анонса ещё не было.
        "empty_day": await _get_state(session, ANNOUNCE_EMPTY_DAY_KEY) or None,
    }


def _snapshot_env() -> dict:
    """Диагностика окружения для /health: TON, сеть, кто ведёт игру."""
    return {
        "ton_enabled": bool(settings.ton_enabled),
        "ton_network": settings.active_network,
        # Кто ведёт игру: лок планировщик держит этот процесс или нет.
        # Раньше состояние лока было видно только в коде: оператор видел
        # «всё хорошо», а игру вёл второй инстанс.
        "scheduler_lock": "held" if _scheduler_lock_held() else "lost",
    }


async def snapshot(*, light: bool = False) -> dict:
    """Состояние игры одним словарём для /health (мониторинг Render/UptimeRobot).

    light=True — только операционные gauge для /metrics: без последней строки
    Round (с chapter_text) и без выгрузки id аудитории. Эти два чтения —
    самые тяжёлые в снимке, а метрикам они не нужны: /metrics скрейпит
    внешний сборщик, и каждый ответ БД уходит в трафик Render.
    """
    async with SessionLocal() as session:
        queue_count, dead_count, pending_by_kind, dead_by_kind, pending_stakes, oldest_pending = (
            await _snapshot_counts(session)
        )
        health_status, tick_failures, problems, problems_age, problem_details = (
            await _snapshot_health_state(session)
        )
        round_payload = None if light else await _snapshot_round(session)
        announce = None if light else await _snapshot_announce(session)
        env = _snapshot_env()

        oldest_payout_age: float | None = None
        if oldest_pending is not None:
            moment = oldest_pending if oldest_pending.tzinfo else oldest_pending.replace(tzinfo=UTC)
            oldest_payout_age = max(0.0, (_now() - moment).total_seconds())

        watcher_beat_age: float | None = None
        watcher_source: str | None = None
        if settings.ton_enabled:
            watcher_beat_age = _age_seconds(await _get_state(session, BEAT_KEY))
            # Локальный импорт: ton_watch тянет ставки/выплаты, ops должен
            # оставаться лёгким для /health при любых состояниях модулей.
            from app.ton_watch import SOURCE_KEY

            watcher_source = await _get_state(session, SOURCE_KEY)

        log_scrub_failures = 0
        # Счётчик сбоев краски: локальный импорт, чтобы ops не тянул модуль
        # логирования при старте (он ставит хендлеры на logging).
        try:
            from app.log_scrub import scrub_failures

            log_scrub_failures = int(scrub_failures())
        except Exception:
            log_scrub_failures = 0

        payload = {
            "status": health_status,
            "uptime_seconds": round(time.time() - PROCESS_START, 1),
            "last_tick_age": _age_seconds(await _get_state(session, TICK_KEY)),
            "tick_failures": tick_failures,
            "problems": problems,
            "problems_age": problems_age,
            # Сколько проблема держится и сколько раз её видели: «очередь стоит»
            # и «очередь стоит третий час» — разная срочность разбора.
            "problem_details": problem_details,
            "round": round_payload,
            "payout_queue": queue_count,
            "payout_pending_by_kind": pending_by_kind,
            "payout_dead_by_kind": dead_by_kind,
            "pending_stakes": pending_stakes,
            "oldest_payout_age": oldest_payout_age,
            "dead_letter_payouts": dead_count,
            "watcher_beat_age": watcher_beat_age,
            "watcher_source": watcher_source,
            # Счётчик сбоев краски: ненулевое значение означает, что запись
            # лога не прошла через форматтер и могла унести мнемонику в текст
            # записи. Ноль — единственное доказательство, доступное без
            # доступа к логам Render.
            "log_scrub_failures": log_scrub_failures,
            # Диагностика окружения: видно, что реально дошло до процесса.
            **env,
            # Аудитория рассылки — прямо в снимке. «Новости дня некому
            # показать» обязано быть видно в /health и /ops без доступа к
            # прод-базе: раньше единственный способ это узнать был
            # SQL-запрос к чужому Postgres'у, а молчание рассылки выглядело
            # как поломка кода.
            "announce_audience": announce,
        }
        if light:
            # Пустые ключи не отдаём: «лёгкий» снимок не должен выглядеть
            # полным — иначе следующий читатель решит, что день/аудитория
            # реально пусты.
            payload.pop("round", None)
            payload.pop("announce_audience", None)
        return payload


async def notify_admins(bot: Bot | None, text: str) -> None:
    """Разослать служебное сообщение всем хранителям; ошибки не мешают тику."""
    if bot is None or not settings.admin_id_set:
        return
    for admin_id in settings.admin_id_set:
        try:
            await bot.send_message(admin_id, text)
        except Exception as exc:
            logger.warning("Служебный алерт админу %s не доставлен: %s", admin_id, exc)


async def _throttled(session, key: str) -> bool:
    """True, если по этой категории пора кричать (кулдаун раз в час).

    Длинная аномалия уходит в часовую сводку, а не в поток одинаковых
    сообщений: пять разных проверок держат одно и то же состояние по часу —
    админ получал пять сообщений с разными формулировками вместо одного
    «всё ещё сломано, уже второй час». Свёртка включается после того, как
    сводка реально ушла; если рассылка не сработала, повтор остаётся.
    """
    raw = await _get_state(session, key)
    if raw:
        try:
            last = datetime.fromisoformat(raw)
        except ValueError:
            logger.debug("Кулдаун-метка %s не парсится (%r) — отсчёт заново", key, raw)
        else:
            if _now() - last < _ALERT_COOLDOWN:
                return False
            if await _sent_within(session, OPS_ALERT_DIGEST_KEY, _ALERT_COOLDOWN):
                # Час уже отчитался сводкой. Метку не двигаем: если сводка
                # потом отключится, повтор этой тревоги не потеряется.
                return False
    await _set_state(session, key, _now().isoformat())
    return True


async def _sent_within(session, key: str, window: timedelta) -> bool:
    """Метка времени лежит внутри окна. Битая метка — «не отправляли»."""
    raw = await _get_state(session, key)
    if not raw:
        return False
    try:
        return _now() - datetime.fromisoformat(raw) < window
    except ValueError:
        return False


def _load_track(raw: str | None) -> dict:
    """Разбор карты тревог. Мусор — пустая карта: пересчёт с нуля безопаснее
    выдуманной истории «проблема держится с какого-то момента»."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("Битый JSON карты тревог (%r) — начинаем с чистого", (raw or "")[:128])
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(key): item
        for key, item in value.items()
        if isinstance(item, dict) and item.get("since")
    }


def _problem_key(text: str) -> str:
    """Ключ проблемы, устойчивый к её собственной формулировке.

    Тексты аномалий меняются от цикла к циклу («очередь стоит 31 мин» →
    «очередь стоит 32 мин»), а сам факт аномалии остаётся тем же. Поэтому в
    ключе все числа — плейсхолдер: без этого «проблема» мигает, и ни
    восстановления, ни подсчёта часов не получить.
    """
    return _DIGITS_RE.sub("#", text.strip().lower())


def _tracked_text(entry: dict) -> str:
    return str(entry.get("text") or "")


def _tracked_since(entry: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(entry.get("since")))
    except (TypeError, ValueError):
        return None


def _humanize(seconds: float) -> str:
    """Длительность словами: «12 с», «14 мин», «2 ч 14 мин»."""
    if seconds < 60:
        return f"{int(seconds)} с"
    if seconds < 3600:
        return f"{int(seconds // 60)} мин"
    return f"{int(seconds // 3600)} ч {int((seconds % 3600) // 60)} мин"


def _human_ts(utime: object) -> str:
    """Unix-время в местном виде для тревоги: «12.10 21:34».

    Нужен для дыры окна входящих: границы читает человек, а не код.
    """
    try:
        moment = datetime.fromtimestamp(int(float(cast(float, utime))), tz=UTC)
    except (TypeError, ValueError, OSError):
        return "?"
    return moment.astimezone().strftime("%d.%m %H:%M")


async def _store_track(session, track: dict) -> None:
    raw = json.dumps(track, ensure_ascii=False)
    row = await session.get(WatcherState, OPS_ALERT_TRACK_KEY)
    if row is None:
        session.add(WatcherState(key=OPS_ALERT_TRACK_KEY, value=raw))
    else:
        row.value = raw
    await session.commit()


async def _clear_alert_stamp(session, alert_key: str | None) -> None:
    """Сбросить кулдаун тревоги: аномалия ушла сама и вернулась — это новое
    событие, и молчать о нём ещё час было бы худшей версией молчания."""
    if not alert_key:
        return
    row = await session.get(WatcherState, alert_key)
    if row is not None:
        await session.delete(row)
        await session.commit()


_DELIVERY_PROBLEM_PREFIX = "ни одно сообщение не доставлено: "


def _zero_delivery(value: str | None) -> bool:
    """Метка `delivery:*` = «<доставлено>/<попыток>» означает нулевую доставку.

    Тот же разбор, что у проверки 3.9: ноль только при живых попытках —
    «0/0» (пустая аудитория) метки не несёт вовсе, а битая строка не повод
    тревожить. Здесь и в проверке — одна формула, иначе «что такое ноль»
    разъехалось бы между тревогой и ручным снятием.
    """
    head, _, tail = (value or "").partition("/")
    try:
        return int(tail) > 0 and int(head) == 0
    except ValueError:
        return False


def _note_lists_kind(text: str, kind: str) -> bool:
    """Текст тревоги 3.9 перечисляет именно этот вид рассылки.

    Сравнение по токенам после «не доставлено:», а не по подстроке: иначе
    снятие `day:1` чистило бы запись тревоги для `day:11` и гасило бы
    чужую, живую беду.
    """
    if not text.startswith(_DELIVERY_PROBLEM_PREFIX):
        return False
    listed = text[len(_DELIVERY_PROBLEM_PREFIX):]
    return kind in {token.strip() for token in listed.split(",")}


async def zero_delivery_markers() -> list[tuple[str, str]]:
    """Текущие нулевые метки доставки: (вид, причина последнего прохода).

    Нужны админ-команде `/alerts_clear` без аргумента: хранителю, который
    не помнит точный вид из тревоги, сначала показывают, что застряло и с
    какой причиной, и только потом он снимает.
    """
    from app.broadcast import DELIVERY_KEY_PREFIX, DELIVERY_REASON_KEY_PREFIX

    async with SessionLocal() as session:
        marker_rows = (
            await session.execute(
                select(WatcherState).where(WatcherState.key.like(f"{DELIVERY_KEY_PREFIX}%"))
            )
        ).scalars().all()
        zeros = {
            row.key.removeprefix(DELIVERY_KEY_PREFIX): (row.value or "")
            for row in marker_rows
            if _zero_delivery(row.value)
        }
        if not zeros:
            return []
        reason_rows = (
            await session.execute(
                select(WatcherState).where(
                    WatcherState.key.like(f"{DELIVERY_REASON_KEY_PREFIX}%")
                )
            )
        ).scalars().all()
    reasons = {
        row.key.removeprefix(DELIVERY_REASON_KEY_PREFIX): (row.value or "")
        for row in reason_rows
    }
    return [(kind, reasons.get(kind, "")) for kind in sorted(zeros)]


async def clear_delivery_alert(kind: str) -> list[str]:
    """Ручное снятие застрявшей метки доставки и её тревоги.

    Инцидент 14.10.2026: `delivery:dm:vote-reminder` = «0/1» орал каждый
    час, и лечили это SQL-правкой в прод-БД. Возрастной фильтр (36 ч)
    снимает такое само, но ждать сутки — не выход: хранителю нужен ручной
    рычаг без доступа к базе.

    Снимает все три слоя, которыми держится тревога:
    * `delivery:<вид>` и `delivery_reason:<вид>` — факт «0 из N» и причина
      последнего прохода; без них проверка 3.9 проблему не видит;
    * запись в карте тревог — иначе часовая сводка повторяла бы
      «держится N ч» по проблеме, которой уже нет;
    * кулдаун `ALERT_DELIVERY_KEY` — но только если других нулевых меток
      не осталось: чужая живая тревога не должна из-за этой правки
      промолчать в следующий час.

    Возвращает список снятых ключей (пусто — снимать нечего).
    """
    from app.broadcast import DELIVERY_KEY_PREFIX, DELIVERY_REASON_KEY_PREFIX

    limit = WatcherState.key.type.length
    keys = (f"{DELIVERY_KEY_PREFIX}{kind}", f"{DELIVERY_REASON_KEY_PREFIX}{kind}")
    for key in keys:
        if len(key) > limit:
            raise ValueError(f"ключ {key!r} длиннее колонки key ({limit})")

    removed: list[str] = []
    async with SessionLocal() as session:
        for key in keys:
            row = await session.get(WatcherState, key)
            if row is not None:
                await session.delete(row)
                removed.append(key)
        if removed:
            await session.commit()

        track = _load_track(await _get_state(session, OPS_ALERT_TRACK_KEY))
        stale = [key for key, entry in track.items() if _note_lists_kind(_tracked_text(entry), kind)]
        if stale:
            for key in stale:
                track.pop(key)
            await _store_track(session, track)
            removed.append(OPS_ALERT_TRACK_KEY)

        others = (
            await session.execute(
                select(WatcherState).where(WatcherState.key.like(f"{DELIVERY_KEY_PREFIX}%"))
            )
        ).scalars().all()
        if not any(_zero_delivery(row.value) for row in others):
            await _clear_alert_stamp(session, ALERT_DELIVERY_KEY)
    return removed


async def _raise(session, bot, alert_key: str, problem: str, notice: str) -> None:
    """Единая точка тревоги: проблема в список + первое сообщение + учёт.

    Собирать это вручную в восьми местах — значит забыть учёт где-то одном,
    и карта тревог молча разъезжается с реальностью.
    """
    if problem in _problems_in_flight:
        # Та же аномалия уже в списке: две проверки о ней знают, а тревога и
        # кулдаун должны остаться одними.
        return
    _problems_in_flight.append(problem)
    if await _throttled(session, alert_key):
        await notify_admins(bot, notice)
    # Категория тревоги помнит, какой проблемой она стала: без этой связи
    # восстановление не знает, чей кулдаун сбрасывать, и повтор после
    # починки молчал бы ещё час.
    record = _problem_key(problem)
    entry = _problem_entry.get(record)
    if entry is not None:
        entry["alert"] = alert_key
    else:
        _problem_entry[record] = {"alert": alert_key}


async def _entropy_fallback_days(session, limit: int = 3) -> list[int]:
    """Номера последних дней, закон которых пришлось выбрать без сети.

    Берём только несколько самых свежих дней: глубокая история не нужна —
    важно «сейчас и вчера», а не «когда-нибудь упал TonAPI». Иначе тревога
    жила бы вечно из-за одного старого дня, и её перестали бы читать.
    """
    from app.models import Round

    result = await session.execute(
        select(Round.day_index, Round.rule_entropy)
        .order_by(Round.day_index.desc())
        .limit(limit)
    )
    return [
        int(day_index)
        for day_index, entropy in result.all()
        if day_index is not None and not entropy
    ]


async def _check_entropy_fallback(session, bot) -> None:
    """Тревога: последние дни выпали на локальный жребий, а не на блок TON.

    Список проблем и кулдаун ведёт _raise — здесь только решаем, тревожить ли.
    """
    days = await _entropy_fallback_days(session)
    if not days:
        return
    listed = ", ".join(str(day) for day in days)
    await _raise(
        session,
        bot,
        ALERT_ENTROPY_KEY,
        f"закон дня без энтропии сети (дни {listed})",
        f"⚠️ Жребий дня без блока TON: дни {listed} выпали на локальный жребий — "
        "игроки не могут пересчитать исход по эксплореру. Проверь доступ к "
        "TonAPI/Toncenter и TON_API_KEY/TONCENTER_API_KEY: /ton и логи TON.",
    )


async def _check_missing_cassette(session, bot) -> None:
    """Тревога: текущий или следующий месяц не покрыт ни одной кассетой.

    Метка `month` в файле не важна: месяц считается покрытым, если в
    какой-то валидной кассете достаточно дней, чтобы отыграть его целиком.
    Иначе движок тихо играет шаблоном («День N, сцена I/II/III»), и месяц
    сюжета просто исчезает без единого сигнала.
    """
    from app.story.bay import missing_cassette_months

    try:
        months = missing_cassette_months()
    except Exception:
        logger.debug("Библиотека кассет не прочитана", exc_info=True)
        return
    if not months:
        return
    listed = ", ".join(months)
    await _raise(
        session,
        bot,
        ALERT_CASSETTE_KEY,
        f"нет кассеты на месяц {listed}",
        f"⚠️ На месяц {listed} нет валидной кассеты, которая покрывает все "
        "его дни: месяц сюжета исчезнет целиком, движок будет играть "
        "шаблоном. Положи кассету в библиотеку (app/story/cassettes/) или "
        "назначь её через /panel.",
    )


async def _local_tie_days(session, limit: int = 3) -> list[int]:
    """Дни, ничья в которых решена локальной случайностью (сеть была недоступна).

    Такие дни не проверяются по блоку TON: исход честный (никто не знал его
    заранее), но непроверяемый. Для хранителя это важно знать отдельно от
    «закон дня без энтропии»: там выбирался ЗАКОН, здесь — победитель.
    """
    from app.models import Round

    result = await session.execute(
        select(Round.day_index)
        .where(Round.tie_entropy.like(f"{LOCAL_TIE_PREFIX}%"))
        .order_by(Round.day_index.desc())
        .limit(limit)
    )
    return [int(day_index) for day_index in result.scalars().all() if day_index is not None]


async def _check_local_tie(session, bot) -> None:
    """Тревога: ничью последних дней решили без сети.

    Исход не воспроизводится по эксплореру — в отличие от жребия по блоку.
    Значит, оператор должен знать, что такой день был, и почему сеть была
    недоступна в тот момент.
    """
    days = await _local_tie_days(session)
    if not days:
        return
    listed = ", ".join(str(day) for day in days)
    await _raise(
        session,
        bot,
        ALERT_LOCAL_TIE_KEY,
        f"жребий ничьей без сети (дни {listed})",
        f"⚠️ Ничью в днях {listed} решила локальная случайность: блок TON был "
        "недоступен, и исход не проверяется по эксплореру (он честный — его "
        "никто не знал заранее, — но непроверяемый). Проверь доступ к "
        "TonAPI/Toncenter и TON_API_KEY/TONCENTER_API_KEY.",
    )


async def _fee_growth(session) -> tuple[int, int] | None:
    """(настроенная, фактическая средняя) — если фактическая выше оценки.

    None — либо данных зеркала ещё нет, либо сеть не подорожала.
    """
    from app.core.fees import configured_fee_nano, realized_fee_nano

    configured = configured_fee_nano()
    realized = await realized_fee_nano(session)
    if realized is None or realized <= configured:
        return None
    return configured, realized


async def _check_fee_growth(session, bot) -> None:
    """Тревога: комиссия сети выросла, а оценка в настройках осталась прежней.

    Пока оценка ниже фактической, казна платит разницу: из пула вычиталась
    оценка, а сеть брала больше. Допуск сверки растёт вместе с числом
    выплат, поэтому расхождение может копиться днями и не попасть в
    сверку. Оператору поало обновить PAYOUT_FEE_GRAM.
    """
    from app.core.fees import FEE_ALERT_RATIO

    growth = await _fee_growth(session)
    if growth is None:
        return
    configured, realized = growth
    if realized < configured * FEE_ALERT_RATIO:
        return
    await _raise(
        session,
        bot,
        ALERT_FEE_KEY,
        f"комиссия сети выше оценки (оценка {configured / 1e9:.5f} Gram, "
        f"факт {realized / 1e9:.5f} Gram)",
        f"⚠️ Комиссия сети выросла: фактическая {realized / 1e9:.5f} Gram против "
        f"оценки {configured / 1e9:.5f} Gram (PAYOUT_FEE_GRAM). Казна платит "
        "разницу из своего остатка — обнови PAYOUT_FEE_GRAM.",
    )


async def _backup_age(session, key: str) -> tuple[float, datetime] | None:
    """Возраст успешной отметки бэкапа и её момент; None — метки нет/битая."""
    row = (
        await session.execute(
            select(WatcherState.value).where(WatcherState.key == key)
        )
    ).scalar_one_or_none()
    if not row:
        return None
    try:
        last_ok = datetime.fromisoformat(row)
    except ValueError:
        return None
    if last_ok.tzinfo is None:
        last_ok = last_ok.replace(tzinfo=UTC)
    return (_now() - last_ok).total_seconds() / 3600, last_ok


async def _check_local_backup(session, bot) -> None:
    """Локальный контур: отметку ставит backup_now после проверки файла.

    Копии лежат на эфемерном диске Render и не переживают деплой, поэтому
    единственное доказательство живости контура — отметка в БД.
    """
    local = await _backup_age(session, BACKUP_LAST_OK_KEY)
    if local is None:
        await _raise(
            session,
            bot,
            ALERT_BACKUP_KEY,
            "бэкап не подтверждён ни разу",
            "⚠️ Успешного ЛОКАЛЬНОГО бэкапа БД не зафиксировано ни разу с "
            "момента, как это стало проверяться. Либо джоба db-backup на "
            "Render не отрабатывает, либо каждый запуск падает. Без бэкапа "
            "восстановление после любой потери базы невозможно.\n"
            "Разбор: /ops (возраст задач), логи планировщика, наличие "
            "pg_dump в окружении.",
        )
        return
    age_h, last_ok = local
    if age_h >= _BACKUP_STALE_AFTER_HOURS:
        await _raise(
            session,
            bot,
            ALERT_BACKUP_KEY,
            f"нет успешного бэкапа {age_h:.0f} ч",
            # _human_ts ждёт unix-время; раньше сюда передавали сам datetime,
            # int() падал, и тревога честно врала «был ?» вместо даты.
            f"⚠️ Последний успешный ЛОКАЛЬНЫЙ бэкап БД был "
            f"{_human_ts(last_ok.timestamp())}, это {age_h:.0f} ч назад "
            f"(порог {_BACKUP_STALE_AFTER_HOURS} ч).\n"
            "Меряется pg_dump на Render (cron db-backup, в /ops — возраст "
            "задач): копии на эфемерном диске не переживают деплой, "
            "живёт только отметка в БД.\n"
            "Разбор: /ops (возраст задач cron db-backup), логи "
            "планировщика, наличие pg_dump в окружении.",
        )


async def _check_offsite_backup(session, bot) -> None:
    """Офсайтовый контур: отметку ставит GitHub Actions db-backup.

    Бот не видит сам workflow, но видит доказательство его успеха —
    отметку после публикации зашифрованного артефакта.
    """
    offsite = await _backup_age(session, OFFSITE_BACKUP_LAST_OK_KEY)
    if offsite is None:
        await _raise(
            session,
            bot,
            ALERT_OFFSITE_BACKUP_KEY,
            "офсайт-бэкап не подтверждён ни разу",
            "⚠️ Успешного ОФСАЙТОВОГО бэкапа (GitHub Actions → db-backup) "
            "не зафиксировано ни разу.\n"
            "Копии на диске Render деплой не переживают; восстановление после "
            "потери базы держится на ежедневном зашифрованном дампе в "
            "артефактах GitHub (30 суток).\n"
            "Проверь: Actions → db-backup — последний прогон должен быть "
            "зелёным; секреты SUPABASE_URL и BACKUP_PASSPHRASE; расписание "
            "workflow не отключено.\n"
            "Если проверка включена только что, отметки ещё нет: дождись "
            "ближайшего прогона (01:30 UTC) или запусти workflow вручную.",
        )
        return
    age_h, last_ok = offsite
    if age_h >= _BACKUP_STALE_AFTER_HOURS:
        await _raise(
            session,
            bot,
            ALERT_OFFSITE_BACKUP_KEY,
            f"нет офсайт-бэкапа {age_h:.0f} ч",
            f"⚠️ Последний успешный ОФСАЙТОВЫЙ бэкап (GitHub Actions → "
            f"db-backup) был {_human_ts(last_ok.timestamp())}, это "
            f"{age_h:.0f} ч назад (порог "
            f"{_BACKUP_STALE_AFTER_HOURS} ч).\n"
            "Копии на диске Render деплой не переживают; живая копия — "
            "зашифрованный артефакт GitHub (30 суток).\n"
            "Проверь: Actions → db-backup — последний прогон должен быть "
            "зелёным; секреты SUPABASE_URL и BACKUP_PASSPHRASE; расписание "
            "workflow не отключено.",
        )


async def _check_backup_freshness(session, bot) -> None:
    """Тревоги: успешного бэкапа не было слишком долго — локального и офсайтового.

    Про бэкапы не знала ни одна проверка: если pg_dump ломался, крон промахивался
    (дефолт misfire_grace_time в секунду), контейнер пересоздался не вовремя или
    workflow на стороне CI отключился, узнать об этом было нельзя. Бэкап, о
    котором никто не знает, что он сломан, — это отсутствие бэкапа.

    Два независимых контура: локальный (отметка backup_now) и офсайтовый
    (отметка GitHub Actions db-backup). Проверки независимы сознательно:
    локальный диск и GitHub ломаются по разным причинам, и свежая копия одного
    контура не должна скрывать смерть другого. Неизвестно (отметки нет вовсе)
    считаем проблемой: свежий процесс без отметки — это как раз случай «бэкап
    ни разу не удался».
    """
    await _check_local_backup(session, bot)
    await _check_offsite_backup(session, bot)


def _detail(entries: list[tuple[str, dict]]) -> list[dict]:
    """Проблемы для /ops и снимка: текст, сколько держится, сколько раз видели."""
    return [
        {
            "text": _tracked_text(entry),
            "seen": int(entry.get("seen") or 1),
            "age": _age_seconds(entry.get("since")),
        }
        for _key, entry in entries
    ]


def _held_seconds(entry: dict, moment: datetime) -> float:
    """Сколько секунд проблема держится по своей метке since."""
    since = _tracked_since(entry)
    return (moment - since).total_seconds() if since is not None else 0.0


def _next_alert_entry(
    problem: str, previous: dict[str, dict], stamp: str
) -> tuple[str, dict]:
    """Запись трека по текущей проблеме: новая либо продолжение прежней."""
    key = _problem_key(problem)
    # Категория тревоги записана этой же веткой проверки (_raise). Подставляем
    # её сюда: вердикт «проблема держалась 2 часа» должен уметь погасить
    # кулдаун именно этой тревоги.
    alert_key = str(_problem_entry.get(key, {}).get("alert") or "")
    entry = previous.get(key)
    if entry is None:
        return key, {"text": problem, "since": stamp, "seen": 1, "alert": alert_key}
    # Текст берём свежий: «32 мин» полезнее допотопного «31 мин».
    return key, {
        **entry,
        "text": problem,
        "seen": int(entry.get("seen") or 1) + 1,
        "alert": alert_key or entry.get("alert", ""),
    }


async def _announce_recovered(
    session, bot, previous: dict[str, dict], current: dict[str, dict], moment: datetime
) -> None:
    """Проблемы, ушедшие после ≥2 проверок: «аномалия ушла сама» + сброс кулдауна."""
    for key, entry in previous.items():
        if key in current:
            continue
        if int(entry.get("seen") or 1) < 2:
            # Проблема, замеченная один раз и исчезнувшая до следующего прохода, —
            # не «починка», а всплеск. Сообщение «ушла сама» о нём было бы шумом
            # в личке, а кулдаун и так свежий.
            continue
        text = _tracked_text(entry) or key
        await notify_admins(
            bot,
            f"✅ Аномалия ушла сама: {text} (держалась "
            f"{_humanize(_held_seconds(entry, moment))}, "
            "замечена в прошлых проверках).",
        )
        await _clear_alert_stamp(session, entry.get("alert"))


async def _announce_digest(
    session, bot, now: dict[str, dict], moment: datetime, stamp: str
) -> None:
    """Сводка повторов раз в час: только проблемы, пережившие >1 проверку."""
    repeated = [
        (key, entry)
        for key, entry in now.items()
        if int(entry.get("seen") or 1) > 1 and entry.get("alert")
    ]
    if not repeated or await _sent_within(
        session, OPS_ALERT_DIGEST_KEY, _ALERT_COOLDOWN
    ):
        return
    await _set_state(session, OPS_ALERT_DIGEST_KEY, stamp)
    lines = [
        f"• {_tracked_text(entry)} — держится {_humanize(_held_seconds(entry, moment))}"
        for _key, entry in sorted(repeated, key=lambda pair: str(pair[1].get("since")))
    ]
    await notify_admins(
        bot,
        f"🔁 Аномалии без изменений ({len(repeated)}):\n" + "\n".join(lines),
    )


async def _settle_alerts(session, bot, problems: list[str]) -> None:
    """Восстановление и сводка: чем закончилась аномалия и как долго живёт.

    Раньше тревога была только входом события: ушла аномалия — тишина, и
    хранитель не знал, что починилось сам (и продолжал чинить то, что уже
    работает), а затянувшееся состояние приходило повтором раз в час с
    меняющимся числом минут вместо «держится второй час».
    """
    previous = _load_track(await _get_state(session, OPS_ALERT_TRACK_KEY))
    moment = _now()
    stamp = moment.isoformat()
    now: dict[str, dict] = {}
    for problem in problems:
        key, entry = _next_alert_entry(problem, previous, stamp)
        now[key] = entry
    await _announce_recovered(session, bot, previous, now, moment)
    # Сводка — раз в час и только по тем, кто пережил больше одной проверки:
    # первое сообщение о новой аномалии уже отправлено веткой выше.
    await _announce_digest(session, bot, now, moment, stamp)
    await _store_track(session, now)


def _load_only_stuck(raw: str | None) -> dict:
    """Разбор JSON stuck-списка watcher'а без импорта ton_watch (loop-безопасно).

    Пустой/битый JSON — пустой словарь: отсутствие записей не тревога.
    """
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except (ValueError, TypeError):
        logger.debug("Битый stuck-JSON (%r) — начинаем с чистого списка", (raw or "")[:128])
    return {}


def _parse_problems(raw: str | None) -> list[str]:
    """Снимок проблем из JSON. Мусор — пустой список: он не повод тревожить."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("Битый JSON снимка аномалий (%r) — список пуст", (raw or "")[:128])
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


async def _store_problems(session, problems: list[str]) -> None:
    """Кэш вердикта проверок для /health и /ops (одна транзакция на оба ключа)."""
    for key, value in (
        (OPS_PROBLEMS_KEY, json.dumps(problems, ensure_ascii=False)),
        (OPS_PROBLEMS_AT_KEY, _now().isoformat()),
    ):
        row = await session.get(WatcherState, key)
        if row is None:
            session.add(WatcherState(key=key, value=value))
        else:
            row.value = value
    await session.commit()


async def problems_snapshot() -> tuple[list[str], float | None, list[dict]]:
    """(проблемы, возраст снимка в секундах, подробности) из кэша sweeper'а.

    Без сети и без пересчёта: /health опрашивают мониторингом постоянно, а
    check_anomalies ходит в БД и (при TON) в зеркало. Возраст снимка —
    отдельный сигнал: он растёт, если сам sweeper перестал ходить. Подробности
    отвечают на вопрос «а давно оно?» — из карты тревог, без похода в БД.
    """
    async with SessionLocal() as session:
        raw = await _get_state(session, OPS_PROBLEMS_KEY)
        age = _age_seconds(await _get_state(session, OPS_PROBLEMS_AT_KEY))
        track = _load_track(await _get_state(session, OPS_ALERT_TRACK_KEY))
    problems = _parse_problems(raw)
    details = _detail([(key, track[key]) for key in track if key in {_problem_key(p) for p in problems}])
    return problems, age, details


async def _drop_exhausted_days(session, kinds: list[str]) -> list[str]:
    """Отсекает из тревоги метки дней, вышедших за окно догона.

    Восстановители досылают только недавние дни (catchup_cutoff): закрытый
    день старше окна не дослать никогда, и его «0 доставлено» остаётся
    записью в watcher_state, а не тревогой. Без этой границы каждый заваленный
    деплоем день орал бы вечно: метка живёт вечно и никто её не перезаписывает.
    Суффикс вида «day:34» / «results:35» — day_index; виды без числового
    суффикса (dm:..., whisper) к дням не относятся и не фильтруются. Раунд не
    найден — метка остаётся: неизвестно, старая ли она.
    """
    from app.rounds import catchup_cutoff

    indexes: set[int] = set()
    for kind in kinds:
        _, _, suffix = kind.rpartition(":")
        if suffix.isdigit():
            indexes.add(int(suffix))
    if not indexes:
        return kinds
    found = (
        await session.execute(
            select(Round.day_index, Round.opens_at).where(Round.day_index.in_(indexes))
        )
    ).all()
    cutoff = catchup_cutoff()
    ages: dict[int, datetime] = {}
    for day_index, opens_at in found:
        if opens_at.tzinfo is None:
            opens_at = opens_at.replace(tzinfo=UTC)
        ages[day_index] = opens_at
    kept: list[str] = []
    for kind in kinds:
        _, _, suffix = kind.rpartition(":")
        if suffix.isdigit() and int(suffix) in ages and ages[int(suffix)] < cutoff:
            continue
        kept.append(kind)
    return kept


async def _check_scheduler_tick(session, bot) -> None:
    """Trevogi: tik planirshchika ne vyklyuchayetsya ili poteryan lok planirshchik."""
    tick_age = _age_seconds(await _get_state(session, TICK_KEY))
    if tick_age is None:
        note = "планировщик ни разу не выполнялся"
        await _raise(
            session,
            bot,
            ALERT_TICK_KEY,
            note,
            f"⚠️ {note.capitalize()}. Дни не переключаются, смотрите логи сервиса.",
        )
    elif tick_age > _TICK_STALE_AFTER.total_seconds():
        note = f"планировщик не тикает {int(tick_age // 60)} мин"
        await _raise(
            session,
            bot,
            ALERT_TICK_KEY,
            note,
            f"⚠️ {note.capitalize()}. Дни не переключаются, смотрите логи сервиса.",
        )
    # 0b. Лок планировщика потерян — этот инстанс больше не ведёт игру.
    # Лок живёт на физическом соединении с Postgres и может умереть сам
    # (сбой сети, рестарт PG, pgbouncer): на сервере он освобождается
    # сразу, и второй инстанс берёт его. Тик это замечает и замирает
    # (иначе два процесса вели бы один день), а метку оставляет нам —
    # поднять тревогу отсюда, с кулдауном и сводкой.
    lock_lost_at = await _get_state(session, LOCK_LOST_KEY)
    if lock_lost_at:
        note = "лок планировщика потерян — игру ведёт другой процесс"
        await _raise(
            session,
            bot,
            ALERT_LOCK_LOST_KEY,
            note,
            "⚠️ Лок планировщика потерян: этот инстанс больше не ведёт игру — "
            "лок у другого процесса (старый билд или зомби после деплоя). "
            "Проверьте, сколько инстансов на этой базе, и остановите лишние: "
            "два тикающих процесса ведут один день (двойные анонсы и выплаты).",
        )
    # 1. Watcher не завершает успешные циклы — ставки перестают находиться.
    # Сердцебиение ставит каждый цикл с живым TonAPI, даже если переводов
    # нет: тишина в цепочке — здоровье, а не простой. Курсор для этого
    # не годится: он двигается только переводами.




async def _check_watcher_beat(session, bot) -> None:
    """Watcher не завершает успешные циклы — ставки перестают находиться."""
    if not settings.ton_enabled:
        return
    from app.ton_watch import BEAT_KEY

    beat_age = _age_seconds(await _get_state(session, BEAT_KEY))
    watcher_note: str | None = None
    if beat_age is None:
        watcher_note = "watcher ещё ни разу не завершал цикл"
    elif beat_age > _WATCHER_STALE_AFTER.total_seconds():
        watcher_note = f"watcher молчит {int(beat_age // 60)} мин"
    if watcher_note is not None:
        await _raise(
            session,
            bot,
            ALERT_WATCHER_KEY,
            watcher_note,
            f"⚠️ TON-watcher отстаёт: {watcher_note}. Ставки копятся необработанными.",
        )


async def _check_watcher_scan_gap(session, bot) -> None:
    """Проход не вычитал окно входящих целиком — бюджет страниц кончился.

    Цикл при этом «здоровый» (сердцебиение стоит, новые переводы обработаны),
    поэтому без этой проверки дыра была бы видна только в логах. Курсор при
    этом встаёт на дно прочитанного, то есть непрочитанная часть окна
    догоняется следующими циклами; если backlog не тает — нужен либо больший
    WATCH_MAX_PAGES, либо ручной разбор.
    """
    if not settings.ton_enabled:
        return
    from app.ton_watch import _read_scan_gap

    gap = await _read_scan_gap(session)
    if gap and gap.get("floor") is not None and gap.get("since") is not None:
        gap_note = (
            f"непрочитанное окно входящих: курсор {_human_ts(gap['since'])} → "
            f"прочитано до {_human_ts(gap['floor'])}"
        )
        await _raise(
            session,
            bot,
            ALERT_SCAN_GAP_KEY,
            gap_note,
            "⚠️ Входящие в окне не дочитаны: ниже прочитанной границы переводы "
            f"ещё не обработаны (окно {_human_ts(gap['since'])} — "
            f"{_human_ts(gap['floor'])}). Курсор стоит на границе покрытия, бюджет "
            "страниц поднят; если так дольше 15 минут — подними WATCH_MAX_PAGES "
            "или разбери окно через /incoming и /adjust.",
        )


async def _check_watcher_parse_fail(session, bot) -> None:
    """Парсер провайдера роняет item'ы — тревога, пока счётчик ненулевой.

    Счётчик лежит в watcher_state вместе с parse_fail_last (хеш, utime,
    время) — /blockchain видит детали. Сбрасывается успешным циклом без
    потерь; пока ненулевой — стоит алерт, чтобы «битый item» не уходил молча
    через фильтры. Раньше ошибка парсера возвращала None и сливалась с jetton/
    старыми/пустыми item'ами: один разломанный перевод казался чистой
    страницей, курсор уезжал за него — деньги терялись.
    """
    if not settings.ton_enabled:
        return
    parse_fail_raw = await _get_state(session, PARSE_FAIL_COUNT_KEY)
    parse_fail_count = (
        int(parse_fail_raw) if parse_fail_raw and parse_fail_raw.isdigit() else 0
    )
    last_raw = await _get_state(session, PARSE_FAIL_LAST_KEY)
    last_note = ""
    if last_raw:
        try:
            import json as _json

            payload = _json.loads(last_raw)
            if isinstance(payload, dict):
                last_note = (
                    f" (последний: hash={payload.get('tx_hash')!s}, "
                    f"utime={_human_ts(payload.get('utime'))})"
                )
        except (ValueError, TypeError) as exc:
            # Поле могло пострадать от старой версии бота или миграции;
            # счётчик важнее sample'а, тревогу глушить нельзя.
            logger.debug("parse_fail_last не разобран: %s", exc)
    if parse_fail_count > 0:
        await _raise(
            session,
            bot,
            ALERT_PARSE_FAIL_KEY,
            f"парсер отбросил {parse_fail_count} item'ов",
            f"⚠️ Парсер TonAPI/Toncenter отбросил {parse_fail_count} item'ов с исключением "
            f"за цикл{last_note}. Это значит: один или несколько переводов НЕ стали "
            "ставками — проверь лог и /blockchain до сброса счётчика.",
        )


async def _check_watcher(session, bot) -> None:
    """Trevogi TON-watcher: tik, neprochitannoe okno, padayushchii parser."""
    await _check_watcher_beat(session, bot)
    await _check_watcher_scan_gap(session, bot)
    await _check_watcher_parse_fail(session, bot)
    # 2. Очередь выплат старше получаса — казначей застрял или сеть лежит.




async def _check_queue_backlog(session, bot) -> None:
    """Очередь выплат стоит дольше порога — тревога казначейскому контуру.

    Самая частая причина «деньги в казне не уходят»: очередь не двигается.
    Причина конкретнее, чем «стоит»: TON выключен или нет мнемоники казначея.
    """
    oldest = (
        await session.execute(
            select(func.min(Payout.created_at)).where(
                Payout.status.in_(["pending", "sending"]),
                Payout.amount_nanotons > 0,
            )
        )
    ).scalar_one()
    if oldest is not None:
        moment = oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)
        age_min = int((_now() - moment).total_seconds() // 60)
        if age_min >= _QUEUE_OLD_AFTER.total_seconds() // 60:
            reason = ""
            if not settings.ton_enabled:
                reason = " Причина: TON выключен (TON_ENABLED=false), ретраи не идут."
            elif not settings.active_treasury_mnemonic:
                reason = " Причина: нет мнемоники казначея для активной сети (TREASURY_TESTNET_MNEMONIC?)."
            await _raise(
                session,
                bot,
                ALERT_QUEUE_KEY,
                f"очередь выплат стоит {age_min} мин",
                f"⚠️ Очередь выплат не двигается {age_min} мин.{reason} Проверь казначея/сеть.",
            )


# 3. Dead-letter выплаты существуют — деньги ждут ручного разбора.
async def _check_dead_letter(session, bot) -> None:
    """Dead-letter выплаты существуют — деньги ждут ручного разбора."""
    dead = (
        await session.execute(
            select(Payout.id, Payout.last_error).where(Payout.status == "failed").limit(20)
        )
    ).all()
    if dead:
        reasons = [f"#{row_id} {reason}" for row_id, reason in dead[:2] if reason]
        reason_note = f": {'; '.join(reasons)}" if reasons else ""
        await _raise(
            session,
            bot,
            ALERT_DEAD_KEY,
            f"dead-letter выплат: {len(dead)}",
            "⚠️ Есть безнадёжные выплаты (failed после всех ретраев): "
            f"{', '.join(str(row_id) for row_id, _r in dead[:10])}{reason_note}. "
            "Разбор: /payouts → /payout <id> retry|spam перед сбросом игры.",
        )


# 3b. Возврат ставки (refund) висит неотправленным: игрок не получил
#     деньги обратно. Отдельный целевой алерт, а не общий «очередь стоит».
async def _check_refund_backlog(session, bot) -> None:
    """Возврат ставки (refund) висит неотправленным: игрок не получил деньги обратно."""
    oldest_refund = (
        await session.execute(
            select(func.min(Payout.created_at)).where(
                Payout.kind == "refund",
                Payout.status.in_(["pending", "sending"]),
                Payout.amount_nanotons > 0,
            )
        )
    ).scalar_one()
    refund_dead = (
        await session.execute(
            select(func.count())
            .select_from(Payout)
            .where(Payout.kind == "refund", Payout.status == "failed")
        )
    ).scalar_one()
    if oldest_refund is not None:
        moment = (
            oldest_refund
            if oldest_refund.tzinfo
            else oldest_refund.replace(tzinfo=UTC)
        )
        age_min = int((_now() - moment).total_seconds() // 60)
        if age_min >= _REFUND_OLD_AFTER.total_seconds() // 60:
            tail = ""
            if refund_dead:
                tail = f" Плюс {refund_dead} безнадёжных возврата (failed)."
            await _raise(
                session,
                bot,
                ALERT_REFUND_KEY,
                f"возврат ставки ждёт {age_min} мин",
                "⚠️ Возврат ставки не доставлен: игрок не получил деньги "
                f"обратно уже {age_min} мин.{tail} Разбор: /payouts",
            )


# 3c. Необработанные переводы-ставки висят дольше двойного окна
#     подтверждения — ставки копятся, никто не получает ни статус, ни
#     возврат. Прямой ответ на «сколько переводов не обработано».
async def _check_stale_stakes(session, bot) -> None:
    """Необработанные переводы-ставки висят дольше двойного окна подтверждения."""
    if settings.ton_enabled:
        stale_threshold = settings.stake_confirm_seconds * _STAKE_CONFIRM_STALE_MULT
        oldest_stake = (
            await session.execute(
                select(func.min(Stake.created_at)).where(Stake.status == "pending")
            )
        ).scalar_one()
        if oldest_stake is not None:
            moment = (
                oldest_stake
                if oldest_stake.tzinfo
                else oldest_stake.replace(tzinfo=UTC)
            )
            if (_now() - moment).total_seconds() >= stale_threshold:
                pending_stakes_count = (
                    await session.execute(
                        select(func.count())
                        .select_from(Stake)
                        .where(Stake.status == "pending")
                    )
                ).scalar_one()
                await _raise(
                    session,
                    bot,
                    ALERT_STAKE_KEY,
                    f"ставок не обработано: {pending_stakes_count}",
                    "⚠️ Переводы-ставки не обрабатываются: "
                    f"{pending_stakes_count} висят без подтверждения дольше "
                    "положенного. /stakes",
                )


# 3d. Stuck-список watcher'а непуст — сбойные переводы зависли в казне.
#     Авто-лечение точит их само, но пока запись живёт, админ должен
#     видеть, что деньги не затерялись молча (инцидент Kote: 1 G казны
#     висел из-за схема-бага, а сообщения не приходило).
async def _check_stuck_transfers(session, bot) -> None:
    """Stuck-список watcher'а непуст — сбойные переводы зависли в казне."""
    if settings.ton_enabled:
        stuck_row = await session.get(WatcherState, STUCK_TX_KEY)
        stuck = _load_only_stuck(stuck_row.value if stuck_row is not None else None)
        if stuck:
            stuck_count = len(stuck)
            await _raise(
                session,
                bot,
                ALERT_STUCK_KEY,
                f"сбойных переводов в stuck: {stuck_count} (в т.ч. брошенных: "
                f"{sum(1 for r in stuck.values() if isinstance(r, dict) and r.get('reported'))})",
                "⚠️ Сбойные переводы не обработаны: "
                f"{stuck_count} в stuck-списке (watcher_state[{STUCK_TX_KEY}]). "
                "Авто-лечение запущено, но записи дольше часа требуют "
                "взгляда: /blockchain",
            )


async def _check_payouts(session, bot) -> None:
    """Тревоги казначейского контура: очередь, dead-letter, возвраты, ставки, stuck."""
    await _check_queue_backlog(session, bot)
    await _check_dead_letter(session, bot)
    await _check_refund_backlog(session, bot)
    await _check_stale_stakes(session, bot)
    await _check_stuck_transfers(session, bot)


# 4. Сверка баланса казначея с учётом БД. Две беды разного рода:
#    дефицит под очередь (пополни — и всё уйдёт само) и расхождение
#    с ожиданиями (ручной вывод, потерянные средства, чужой доступ).
# 3.9. Рассылка прошла, а не дошла. Метки delivery:* пишут
#      «доставлено/попыток» на каждой рассылке; раньше их не существовало,
#      поэтому день, ушедший пустым, был неотличим от доставленного всем.
#      Тревога только на НУЛЕ: частичные потери — норма (заблокировавшие
#      бота, чаты без прав), порог по доле кричал бы без причины.
#      Почему не доставлено — в delivery_reason:* (кладётся только вместе
#      с нулём): факт «не дошло» по логам не разобрать, а причина
#      (kicked против сети на Render) решает, куда идти.


async def _lost_deliveries(session) -> dict[str, datetime]:
    """Дни, для которых рассылка обещана, но не дошла: lost deliveries.

    Метка delivery:<kind>:<day> = «отправлено/попыток»; нулевой «отправлено»
    с ненулевой «попыток» — день, где доставка не прошла. Дни стареют из
    тревоги (окно догона) и выпадают из lost; не-дневные метки живут дольше.
    """
    from app.rounds import utc_aware
    rows = (
        await session.execute(
            select(WatcherState).where(WatcherState.key.like("delivery:%"))
        )
    ).scalars().all()
    lost: dict[str, datetime] = {}
    for row in rows:
        head, _, tail = (row.value or "").partition("/")
        try:
            if int(tail) > 0 and int(head) == 0:
                lost[row.key.removeprefix("delivery:")] = utc_aware(row.updated_at)
        except ValueError:
            logger.debug("Метка доставки %s не разобрана: %r", row.key, row.value)
    if lost:
        # День старше окна догона из тревоги уходит: дослать его нельзя,
        # а метка живёт вечно — см. _drop_exhausted_days.
        lost = {
            kind: lost[kind]
            for kind in await _drop_exhausted_days(session, list(lost))
        }
        # Недневный вид (суффикс после «:» — не day_index) старше окна:
        # тревогу несёт уже одна память строки. Переписывает такую метку
        # только сама рассылка, а та проходит лишь при живой аудитории
        # (все проголосовали, личка выключена, вид снят) — так застрял
        # dm:vote-reminder = 0/1 и орал каждый час. Дни судит catchup
        # в _drop_exhausted_days: у них своё, более долгое окно жизни.
        stale_before = _now() - _DELIVERY_STALE_AFTER
        lost = {
            kind: stamp
            for kind, stamp in lost.items()
            if kind.rpartition(":")[2].isdigit() or stamp >= stale_before
        }

    return lost


async def _delivery_lost_alert(session, bot, lost) -> None:
    """Рассылка не дошла: тревога по lost-дням и причины из delivery_reason:*."""
    if not lost or bot is None:
        return
    shown = sorted(lost)[:4]
    note = "ни одно сообщение не доставлено: " + ", ".join(shown)
    from app.broadcast import DELIVERY_REASON_KEY_PREFIX

    cause_rows = (
        await session.execute(
            select(WatcherState).where(
                WatcherState.key.in_(
                    [f"{DELIVERY_REASON_KEY_PREFIX}{kind}" for kind in shown]
                )
            )
        )
    ).scalars().all()
    causes = {
        row.key.removeprefix(DELIVERY_REASON_KEY_PREFIX): (row.value or "")
        for row in cause_rows
    }
    with_cause = [kind for kind in shown if causes.get(kind)]
    cause_line = ""
    if with_cause:
        cause_line = "Причины последнего прохода:\n" + "\n".join(
            f"• {kind} — {causes[kind]}" for kind in with_cause
        ) + "\n"
    await _raise(
        session,
        bot,
        ALERT_DELIVERY_KEY,
        note,
        f"⚠️ Рассылка не дошла: {note}.\n{cause_line}"
        "Проверьте права бота в чатах и /health.",
    )



async def _delivery_missing_alert(session, bot) -> None:
    """Последний закрытый день без метки доставки: рассылка могла не дойти."""
    if bot is not None:
        last_closed = (
            await session.execute(
                select(Round)
                .where(Round.status == RoundStatus.CLOSED, Round.results_at.is_not(None))
                .order_by(Round.day_index.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if last_closed is not None:
            seen = (
                await session.execute(
                    select(WatcherState).where(
                        WatcherState.key.like("delivery:%"),
                        WatcherState.key.like(f"%:{last_closed.day_index}"),
                    )
                )
            ).scalars().all()
            if not seen:
                note = f"у дня {last_closed.day_index} нет отметки о доставке"
                await _raise(
                    session,
                    bot,
                    ALERT_DELIVERY_MISSING_KEY,
                    note,
                    f"⚠️ {note.capitalize()}. Рассылка могла не дойти ни разу — "
                    "смотрите логи и права бота в чатах.",
                )


async def _check_delivery(session, bot) -> None:
    """Тревоги доставки: рассылка не дошла; у закрытого дня нет метки."""
    if bot is not None:
        lost = await _lost_deliveries(session)
        if lost:
            await _delivery_lost_alert(session, bot, lost)
        await _delivery_missing_alert(session, bot)


async def _check_announce_empty(session, bot) -> None:
    """Trevogi: anons novogo dnya ukhol v pustomu."""
    empty_day = await _get_state(session, ANNOUNCE_EMPTY_DAY_KEY)
    if empty_day is not None:
        from app.broadcast import announce_audience_size, set_announce_empty_marker

        if await announce_audience_size() > 0:
            await set_announce_empty_marker(None)
        else:
            note = (
                f"анонс дня {empty_day} не дошёл ни до кого: нет активных чатов "
                "и подписчиков лички"
            )
            await _raise(
                session,
                bot,
                ALERT_ANNOUNCE_EMPTY_KEY,
                note,
                f"⚠️ Новость дня {empty_day} не увидел никто — рассылать некому. "
                "Добавь бота в нужный чат (или напиши в нём любую команду — "
                "первое сообщение привяжет чат само) и попроси игроков "
                "/start в личке (иначе бот не сможет им писать).",
            )





async def _check_treasury(session, bot) -> None:
    """Trevogi: balans kassaneeva vs ozhidaya BD; rassinhronizatsiya zerkala."""
    if settings.ton_enabled and settings.active_treasury_address:
        balance_note = await _treasury_balance_anomaly(session)
        if balance_note is not None:
            await _raise(
                session,
                bot,
                ALERT_BALANCE_KEY,
                balance_note,
                f"⚠️ Казначей: {balance_note}. Детали: /treasury и /payouts.\n"
                "Это был твой ручной перевод — закрой расхождение: /adjust",
            )
        # 4b. Зеркало казны: ежедневная сверка «в ноль». Тождество измеряется
        # зеркалом на каждом цикле синка (без сети здесь — читаем результат из
        # watcher_state), поэтому сбой виден сразу, без маскировки допуском на
        # газ: Σ движений зеркала должна равняться живому балансу ровно.
        mirror_note = await _treasury_mirror_anomaly(session)
        if mirror_note is not None:
            await _raise(session, bot, ALERT_MIRROR_KEY, mirror_note, mirror_note + " Разбор: /treasury")
    # 5. Честность жребия. Закон дня выводится из энтропии мастерчейна TON
    #    (root_hash % 3), и каждый игрок может пересчитать исход по блоку в
    #    эксплорере. Когда энтропия недоступна (оба индексатора молчат), день
    #    уходит на локальный secrets-жребий: он не подделываем и не может быть
    #    пересчитан игроком. Формально это «фолбэк, чтобы день не завис»,
    #    фактически — исход перестал быть проверяемым, и в этом надо жить.

async def check_anomalies(bot: Bot | None) -> list[str]:
    """Fоbornye provery raz v minyutnyy tsik obsledovaniya; vozvodyat list problem."""
    problems = _problems_in_flight
    problems.clear()
    _problem_entry.clear()
    async with SessionLocal() as session:
        await _check_scheduler_tick(session, bot)
        if settings.ton_enabled:
            await _check_watcher(session, bot)
        await _check_payouts(session, bot)
    if bot is not None:
        await _check_delivery(session, bot)
    await _check_announce_empty(session, bot)
    if settings.ton_enabled and settings.active_treasury_address:
        await _check_treasury(session, bot)
    if settings.ton_enabled:
        await _check_entropy_fallback(session, bot)
        await _check_local_tie(session, bot)
        await _check_fee_growth(session, bot)
    await _check_missing_cassette(session, bot)
    await _check_backup_freshness(session, bot)
    await _settle_alerts(session, bot, problems)
    # Снимок для /health и /ops. Кэш, а не пересчёт на каждый опрос: одно и то
    # же «что сломано» отвечают и мониторинг, и команда хранителя.
    await _store_problems(session, problems)
    return list(problems)


class TreasuryDrift(NamedTuple):
    """Снимок сверки «баланс цепочки ↔ ожидания БД» одним объектом."""

    balance_nanotons: int
    expected_nanotons: int
    unpaid_nanotons: int
    tolerance_nanotons: int

    @property
    def drift_nanotons(self) -> int:
        """Положительный — на цепи МЕНЬШЕ ожиданий (вывод/пропажа),
        отрицательный — больше (незаметное пополнение)."""
        return self.expected_nanotons - self.balance_nanotons

    @property
    def beyond_tolerance(self) -> bool:
        return abs(self.drift_nanotons) > self.tolerance_nanotons


async def _treasury_balance() -> int | None:
    """Баланс казначея в нанотонах; None — оба индексатора молчат."""
    from app.ton_pay import fetch_account_state

    try:
        balance, _status, _source = await fetch_account_state()
    except Exception as exc:
        logger.warning("Баланс казначея для сверки не прочитан: %s", exc)
        return None
    return balance


async def _treasury_payout_sums(session, network: str) -> tuple[int, int, int]:
    """Сумма очереди, сумма и число уже отправленных выплат."""
    unpaid = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(Payout.amount_nanotons), 0)).where(
                    Payout.status.in_(["pending", "sending"]),
                    Payout.network == network,
                )
            )
        ).scalar_one()
    )
    sent = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(Payout.amount_nanotons), 0)).where(
                    Payout.status == "sent", Payout.network == network,
                )
            )
        ).scalar_one()
    )
    sent_count = int(
        (
            await session.execute(
                select(func.count()).select_from(Payout).where(
                    Payout.status == "sent", Payout.network == network,
                )
            )
        ).scalar_one()
    )
    return unpaid, sent, sent_count


async def _treasury_income_sums(session, network: str) -> tuple[int, int, int]:
    """Входящие казны: ставки/revote, ручные пополнения, ручные выводы."""
    revotes = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(Income.amount_nanotons), 0)).where(
                    Income.kind == "ton",
                    Income.network == network,
                )
            )
        ).scalar_one()
    )
    manual_in = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(Income.amount_nanotons), 0)).where(
                    Income.kind == MANUAL_IN_KIND,
                    Income.network == network,
                )
            )
        ).scalar_one()
    )
    manual_out = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(Income.amount_nanotons), 0)).where(
                    Income.kind == MANUAL_OUT_KIND,
                    Income.network == network,
                )
            )
        ).scalar_one()
    )
    return revotes, manual_in, manual_out


async def treasury_expected_state(session) -> TreasuryDrift | None:
    """Баланс цепочки против ожиданий БД; None — баланс недоступен.

    Ожидаемый остаток = все входящие переводы казны (ставки и revote-оплата,
    это строки Income kind="ton") + ручные пополнения − ручные выводы − все
    выплаты (sent уже ушли, pending/sending ещё уйдут). Допуск покрывает
    сгоревший газ исходящих переводов.

    ВАЖНО: подтверждённые ставки отдельно НЕ суммируем — каждый входящий
    перевод уже создаёт строку Income kind="ton" (ton_watch._ledger_incoming /
    _process_revote), и ставка дважды посчиталась бы (двойной учёт 1 Gram —
    неправдоподобные «пропажи» на ровном месте).
    """
    balance = await _treasury_balance()
    if balance is None:
        return None
    network = settings.active_network
    unpaid, sent, sent_count = await _treasury_payout_sums(session, network)
    revotes, manual_in, manual_out = await _treasury_income_sums(session, network)
    expected = revotes + manual_in - manual_out - sent - unpaid
    # Газ сгорает на каждом исходящем переводе; допуск = база + запас по числу.
    from app.ton_utils import to_nano

    tolerance = _BALANCE_TOLERANCE_NANO + sent_count * 2 * to_nano(settings.payout_fee_gram)
    return TreasuryDrift(
        balance_nanotons=balance,
        expected_nanotons=expected,
        unpaid_nanotons=unpaid,
        tolerance_nanotons=tolerance,
    )


async def _treasury_balance_anomaly(session) -> str | None:
    """Сравнивает баланс цепочки с ожиданиями БД. None — всё сходится.

    Две беды разного рода: дефицит под очередь выплат (пополни казначея)
    и расхождение с ожиданиями (ручной вывод или пропажа — закрывается
    командой /adjust). TON-строки Income размечены сетью (network), поэтому
    сверка идёт по активному контуру mainnet/testnet без смешения меток.
    """
    state = await treasury_expected_state(session)
    if state is None:
        return None
    if state.balance_nanotons < state.unpaid_nanotons:
        return (
            f"баланса {state.balance_nanotons / 1e9:.4f} Gram не хватит на очередь выплат "
            f"({state.unpaid_nanotons / 1e9:.4f} Gram) — пополни казначея"
        )
    if state.balance_nanotons + state.tolerance_nanotons < state.expected_nanotons:
        return (
            f"баланс {state.balance_nanotons / 1e9:.4f} Gram ниже ожиданий БД "
            f"(~{state.expected_nanotons / 1e9:.4f} Gram): ручной вывод или пропажа средств? "
            f"Закрыть расхождение: /adjust"
        )
    return None


async def _treasury_mirror_anomaly(session) -> str | None:
    """Ежедневная сверка «в ноль»: зеркало казны против цепочки. None — всё сходится.

    Читает результат тождества, который синк зеркала кладёт в watcher_state
    каждым циклом (без лишнего запроса к индексатору здесь). Расхождение
    «Σ движений ≠ живой баланс» — инцидент, который прежний допуск на газ
    мог маскировать неделями. Замерший синк — тревога в ЛЮБОМ состоянии:
    у не-выстроенного зеркала это «бутстрап остановился», у выстроенного —
    «протухший CHECK» (последний «зелёный» результат устарел, расхождение
    может расти без контроля). Живой бутстрап — тихая работа, не тревога.
    """
    from app.treasury_mirror import treasury_mirror_stats

    stats = await treasury_mirror_stats(session)
    bootstrapped = stats["bootstrapped"]
    beat_age: float | None = None
    beat_iso = stats.get("beat_iso")
    if beat_iso:
        beat_age = _age_seconds(beat_iso)
    if beat_age is None or beat_age > _WATCHER_STALE_AFTER.total_seconds():
        if bootstrapped:
            return (
                "зеркало казны не обновляется: синк замер при выстроенном "
                "зеркале — последняя сверка устарела, смотри /treasury"
            )
        return "зеркало казны не выстроено и циклы не идут — индексаторы молчат?"
    if not bootstrapped:
        return None  # бутстрап идёт: тихая работа, не тревога
    check = stats["check"]
    if not check:
        return "зеркало казны: тождество ещё не измерено"
    if check.get("exact") is True:
        return None
    diff = int(check.get("diff_nanotons") or 0)
    return (
        f"зеркало казны расходится с цепочкой на {diff / 1e9:+.4f} Gram: "
        "∑ движений ≠ живой баланс"
    )


async def record_manual_adjustment(
    session,
    kind: str,
    amount_nanotons: int,
    note: str = "",
) -> Income:
    """Корректировка казны: «это был мой ручной вывод» либо «пропажа/пополнение».

    Пишет строку в Income-леджер (unit_ref «manual:<uuid>» — уникальность
    бесплатно), после чего формула ожиданий в treasury_expected_state
    сходится с реальностью и часовой алерт замолкает сам.
    """
    if kind not in {MANUAL_OUT_KIND, MANUAL_IN_KIND}:
        raise ValueError(f"Неизвестный вид корректировки: {kind}")
    amount = int(amount_nanotons)
    if amount <= 0:
        raise ValueError("Сумма корректировки должна быть положительной")
    row = Income(
        kind=kind,
        amount_nanotons=amount,
        player_id=None,
        round_id=None,
        network=settings.active_network,
        unit_ref=f"manual:{uuid.uuid4().hex}",
        note=(note or "")[:200],
    )
    session.add(row)
    await session.commit()
    logger.info(
        "Корректировка казны: %s %.4f Gram (%s)", kind, amount / 1e9, note or "без комментария"
    )
    return row


# ---------- Пауза игры (стоп-кран хранителя) ----------


async def is_game_paused(session) -> bool:
    """True, пока игра остановлена командой /pause или кнопкой пропажи."""
    return bool(await _get_state(session, PAUSE_KEY))


async def paused_reason(session) -> str | None:
    """Причина паузы (для пульта и сообщений игрокам) или None."""
    reason = await _get_state(session, PAUSE_REASON_KEY)
    return reason or None


async def set_game_paused(session, paused: bool, reason: str = "") -> bool:
    """Включает/снимает паузу. Возвращает True, если состояние изменилось.

    Повторная установка того же состояния — no-op: двойное нажатие кнопки
    не рассылает игрокам второе уведомление и не затирает причину.
    """
    if paused == await is_game_paused(session):
        return False
    if paused:
        await _set_state(session, PAUSE_KEY, _now().isoformat())
        if reason:
            await _set_state(session, PAUSE_REASON_KEY, reason[:200])
    else:
        await _set_state(session, PAUSE_KEY, "")
        await _set_state(session, PAUSE_REASON_KEY, "")
    logger.info("Пауза игры: %s (%s)", "включена" if paused else "снята", reason or "—")
    return True


# ---------- Kill switch исходящих выплат (/halt-payouts) ----------


async def is_payouts_halted(session) -> bool:
    """True, пока отправка исходящих выплат остановлена командой /halt-payouts.

    Пауза игры СЮДА НЕ входит: /pause останавливает дни и возвращает
    входящие, но очередь выплат продолжает разгребаться — деньги игроков
    идут дальше. Здесь останавливается отправка как таковая.
    """
    return bool(await _get_state(session, PAYOUT_HALT_KEY))


async def payout_halt_reason(session) -> str | None:
    """Причина остановки выплат (для /payouts и логов диспетчера) или None."""
    reason = await _get_state(session, PAYOUT_HALT_REASON_KEY)
    return reason or None


async def set_payouts_halted(session, halted: bool, reason: str = "") -> bool:
    """Включает/снимает kill switch. Возвращает True, если состояние изменилось.

    Повторная установка того же состояния — no-op: двойной /halt-payouts не
    затирает уже записанную причину на «вручную».
    """
    if halted == await is_payouts_halted(session):
        return False
    if halted:
        await _set_state(session, PAYOUT_HALT_KEY, _now().isoformat())
        if reason:
            await _set_state(session, PAYOUT_HALT_REASON_KEY, reason[:200])
    else:
        await _set_state(session, PAYOUT_HALT_KEY, "")
        await _set_state(session, PAYOUT_HALT_REASON_KEY, "")
    logger.warning(
        "Исходящие выплаты: %s (%s)",
        "ОСТАНОВЛЕНЫ" if halted else "разрешены",
        reason or "—",
    )
    return True


# ---------- Версия игры: со ставками / без ставок (рубильник хранителя) ----------


async def money_mode_enabled(session) -> bool:
    """True = денежная версия (ставки TON, платная смена выбора).

    Рубильник из /panel живёт в watcher_state; отсутствие ключа = включено.
    Реальные дни снимают РЕЖИМ в Round.money_mode на своё открытие, поэтому
    переключение вступает в силу со следующего дня, а не посреди текущего.
    """
    return await _get_state(session, MONEY_MODE_KEY) != "0"


async def set_money_mode(session, enabled: bool) -> bool:
    """Переключает версию игры. True, если состояние реально изменилось —
    повторный тап той же кнопки не рассылает лишних подтверждений."""
    if enabled == await money_mode_enabled(session):
        return False
    await _set_state(session, MONEY_MODE_KEY, "1" if enabled else "0")
    logger.info(
        "Версия игры: %s",
        "денежная (ставки + смена выбора за плату)" if enabled else "без ставок",
    )
    return True

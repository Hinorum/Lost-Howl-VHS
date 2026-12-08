"""Воронка игрока: регистрация → первый голос → возврат → деньги.

Считается по уже существующим таблицам (`players`, `votes`, `stakes`), без
отдельного трекинга и без записи. Поэтому отчёт можно построить задним числом
за любой период: события не нужно было собирать заранее.

D1/D7 — это голос ровно через 1/7 календарных дней после регистрации (UTC),
а не «заходил когда-нибудь». В знаменателе только зрелые когорты: игрок,
зарегистрировавшийся вчера, ещё не мог вернуться на D7 и не должен выглядеть
отвалившимся.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Player, Stake, Vote

DEFAULT_WINDOW_DAYS = 30
_STAKE_COUNTED_STATUS = "confirmed"


@dataclass(frozen=True)
class PlayerActivity:
    """Минимум об игроке для воронки: когда пришёл, когда голосовал, был ли кошелёк."""

    player_id: int
    registered_on: date
    vote_days: frozenset[date]
    has_wallet: bool = False


@dataclass(frozen=True)
class FunnelReport:
    """Сырые числа окна. Проценты считает `rates`, а не сама сводка."""

    window_days: int
    since: date
    until: date
    registered: int
    voted_ever: int
    voted_same_day: int
    d1_returned: int
    d1_cohort: int
    d7_returned: int
    d7_cohort: int
    wallets: int
    staked: int


@dataclass(frozen=True)
class FunnelRates:
    """Доли в [0, 1]; None — знаменатель пуст, а не «ноль процентов»."""

    voted_ever: float | None
    voted_same_day: float | None
    d1: float | None
    d7: float | None
    wallets: float | None
    staked: float | None


def _as_utc(value: datetime) -> datetime:
    """SQLite отдаёт naive datetime; трактуем его как UTC, а не как локальное время."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def rates(report: FunnelReport) -> FunnelRates:
    """Доли от своих знаменателей: регистрации, зрелой когорты D1/D7."""
    return FunnelRates(
        voted_ever=_rate(report.voted_ever, report.registered),
        voted_same_day=_rate(report.voted_same_day, report.registered),
        d1=_rate(report.d1_returned, report.d1_cohort),
        d7=_rate(report.d7_returned, report.d7_cohort),
        wallets=_rate(report.wallets, report.registered),
        staked=_rate(report.staked, report.registered),
    )


def summarize(
    activities: Iterable[PlayerActivity],
    staked_ids: set[int] | frozenset[int],
    *,
    now: datetime,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> FunnelReport:
    """Свернуть активности в отчёт окна. Чистая функция — без БД и часов."""
    if window_days < 1:
        raise ValueError("window_days должен быть >= 1")
    today = _as_utc(now).date()
    since = today - timedelta(days=window_days - 1)
    cohort = [item for item in activities if item.registered_on >= since]
    d1_ready = today - timedelta(days=1)
    d7_ready = today - timedelta(days=7)
    d1_cohort = [item for item in cohort if item.registered_on <= d1_ready]
    d7_cohort = [item for item in cohort if item.registered_on <= d7_ready]
    return FunnelReport(
        window_days=window_days,
        since=since,
        until=today,
        registered=len(cohort),
        voted_ever=sum(1 for item in cohort if item.vote_days),
        voted_same_day=sum(
            1 for item in cohort if item.registered_on in item.vote_days
        ),
        d1_returned=sum(
            1
            for item in d1_cohort
            if item.registered_on + timedelta(days=1) in item.vote_days
        ),
        d1_cohort=len(d1_cohort),
        d7_returned=sum(
            1
            for item in d7_cohort
            if item.registered_on + timedelta(days=7) in item.vote_days
        ),
        d7_cohort=len(d7_cohort),
        wallets=sum(1 for item in cohort if item.has_wallet),
        staked=sum(1 for item in cohort if item.player_id in staked_ids),
    )


async def collect_funnel(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> FunnelReport:
    """Прочитать окно из БД и свернуть в отчёт. Только SELECT, без записи."""
    moment = _as_utc(now) if now is not None else datetime.now(UTC)
    if window_days < 1:
        raise ValueError("window_days должен быть >= 1")
    since = moment.date() - timedelta(days=window_days - 1)
    cutoff = datetime.combine(since, time.min, tzinfo=UTC)
    player_rows = (
        await session.execute(
            select(Player.id, Player.created_at, Player.wallet_address)
            .where(Player.created_at >= cutoff)
            .order_by(Player.id)
        )
    ).all()
    player_ids = [int(row[0]) for row in player_rows]
    votes_by_player: dict[int, set[date]] = {}
    staked_ids: set[int] = set()
    if player_ids:
        vote_rows = (
            await session.execute(
                select(Vote.player_id, Vote.created_at).where(
                    Vote.player_id.in_(player_ids)
                )
            )
        ).all()
        for player_id, created_at in vote_rows:
            votes_by_player.setdefault(int(player_id), set()).add(
                _as_utc(created_at).date()
            )
        stake_rows = (
            await session.execute(
                select(Stake.player_id)
                .where(
                    Stake.player_id.in_(player_ids),
                    Stake.status == _STAKE_COUNTED_STATUS,
                )
                .distinct()
            )
        ).scalars().all()
        staked_ids = {int(player_id) for player_id in stake_rows}
    activities = [
        PlayerActivity(
            player_id=int(player_id),
            registered_on=_as_utc(created_at).date(),
            vote_days=frozenset(votes_by_player.get(int(player_id), set())),
            has_wallet=bool(wallet_address),
        )
        for player_id, created_at, wallet_address in player_rows
    ]
    return summarize(
        activities, staked_ids, now=moment, window_days=window_days
    )


def _pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "—"


def render_report(report: FunnelReport) -> str:
    """Человеческий отчёт для терминала. Без таблиц: копируется в чат как есть."""
    share = rates(report)
    return "\n".join(
        [
            "LOST HOWL · воронка игрока",
            f"Окно: {report.window_days} дн. ({report.since} — {report.until}), UTC",
            "",
            f"Зарегистрировались: {report.registered}",
            f"Проголосовали хотя бы раз: {report.voted_ever} ({_pct(share.voted_ever)})",
            f"  в день регистрации: {report.voted_same_day} "
            f"({_pct(share.voted_same_day)} от регистраций)",
            f"Вернулись на D1: {report.d1_returned} из {report.d1_cohort} ({_pct(share.d1)})",
            f"Вернулись на D7: {report.d7_returned} из {report.d7_cohort} ({_pct(share.d7)})",
            f"Привязали кошелёк: {report.wallets} ({_pct(share.wallets)})",
            f"Поставили хотя бы раз: {report.staked} ({_pct(share.staked)})",
            "",
            "D1/D7 — голос ровно через 1/7 дней после регистрации; "
            "в знаменателе только зрелые когорты.",
        ]
    )


def report_payload(report: FunnelReport) -> dict[str, object]:
    """JSON-представление: числа, даты ISO и доли отдельным блоком."""
    return {
        "window_days": report.window_days,
        "since": report.since.isoformat(),
        "until": report.until.isoformat(),
        "registered": report.registered,
        "voted_ever": report.voted_ever,
        "voted_same_day": report.voted_same_day,
        "d1_returned": report.d1_returned,
        "d1_cohort": report.d1_cohort,
        "d7_returned": report.d7_returned,
        "d7_cohort": report.d7_cohort,
        "wallets": report.wallets,
        "staked": report.staked,
        "rates": asdict(rates(report)),
    }

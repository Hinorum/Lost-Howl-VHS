from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from app.funnel import (
    PlayerActivity,
    collect_funnel,
    rates,
    render_report,
    report_payload,
    summarize,
)
from app.models import Player, Round, RoundStatus, Stake, Vote, WinRule

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _activity(
    player_id: int,
    registered_on: date,
    vote_days: list[date],
    *,
    wallet: bool = False,
) -> PlayerActivity:
    return PlayerActivity(
        player_id=player_id,
        registered_on=registered_on,
        vote_days=frozenset(vote_days),
        has_wallet=wallet,
    )


def test_summarize_counts_mature_cohorts_and_money() -> None:
    """D1/D7 не судят вчерашних и сегодняшних: их срок ещё не наступил."""
    activities = [
        _activity(
            1,
            date(2026, 11, 28),
            [date(2026, 11, 28), date(2026, 11, 29), date(2026, 12, 5)],
            wallet=True,
        ),
        _activity(2, date(2026, 12, 1), [date(2026, 12, 1)]),
        _activity(3, date(2026, 12, 8), [date(2026, 12, 8)]),
        _activity(4, date(2026, 12, 7), []),
        # Старше окна: в отчёт не попадает.
        _activity(5, date(2026, 10, 1), [date(2026, 10, 1)]),
    ]

    report = summarize(activities, {1}, now=NOW, window_days=30)

    assert report.since == date(2026, 11, 9)
    assert report.until == date(2026, 12, 8)
    assert report.registered == 4
    assert report.voted_ever == 3
    assert report.voted_same_day == 3
    # D1: зрелые — 28.11, 01.12 и 07.12; вернулся только первый.
    assert (report.d1_returned, report.d1_cohort) == (1, 3)
    # D7: зрелые — 28.11 и 01.12; на седьмой день вернулся только первый.
    assert (report.d7_returned, report.d7_cohort) == (1, 2)
    assert report.wallets == 1
    assert report.staked == 1

    share = rates(report)
    assert share.voted_ever == 0.75
    assert share.d1 == 1 / 3
    assert share.d7 == 0.5


def test_window_must_be_positive() -> None:
    with pytest.raises(ValueError):
        summarize([], set(), now=NOW, window_days=0)


async def test_collect_rejects_empty_window(session) -> None:
    with pytest.raises(ValueError):
        await collect_funnel(session, now=NOW, window_days=0)


def test_summarize_empty_window_has_undefined_rates() -> None:
    report = summarize([], set(), now=NOW)

    assert report.registered == 0
    assert (report.d1_returned, report.d1_cohort) == (0, 0)
    assert rates(report).d1 is None
    assert "—" in render_report(report)


def test_render_and_payload_expose_the_same_numbers() -> None:
    report = summarize(
        [
            _activity(
                1,
                date(2026, 11, 28),
                [date(2026, 11, 28), date(2026, 11, 29)],
                wallet=True,
            ),
            _activity(2, date(2026, 11, 30), []),
            _activity(3, date(2026, 12, 5), []),
        ],
        {1},
        now=NOW,
    )

    text = render_report(report)
    assert "Зарегистрировались: 3" in text
    assert "Вернулись на D1: 1 из 3 (33.3%)" in text

    payload = report_payload(report)
    assert payload["since"] == "2026-11-09"
    assert payload["registered"] == 3
    assert payload["rates"]["d1"] == 1 / 3


def _round(day_index: int) -> Round:
    moment = datetime(2026, 12, 1, tzinfo=UTC)
    return Round(
        day_index=day_index,
        status=RoundStatus.CLOSED,
        win_rule=WinRule.MAJORITY,
        chapter_title=f"День {day_index}",
        chapter_text="Текст дня",
        opens_at=moment,
        voting_ends_at=moment + timedelta(hours=1),
        tally_ends_at=moment + timedelta(hours=2),
        winner_card=0,
    )


async def test_collect_reads_existing_tables(session) -> None:
    """Интеграция с БД: регистрации, голоса и подтверждённые ставки."""
    players = [
        Player(id=101, created_at=datetime(2026, 11, 28, 10, tzinfo=UTC), wallet_address="EQp1"),
        Player(id=102, created_at=datetime(2026, 12, 1, 10, tzinfo=UTC)),
        Player(id=103, created_at=datetime(2026, 12, 8, 9, tzinfo=UTC)),
        Player(id=104, created_at=datetime(2026, 10, 1, 10, tzinfo=UTC)),
    ]
    rounds = [_round(1), _round(2), _round(3)]
    session.add_all([*players, *rounds])
    await session.flush()

    session.add_all(
        [
            Vote(
                round_id=rounds[0].id,
                player_id=101,
                card_position=0,
                created_at=datetime(2026, 11, 28, 11, tzinfo=UTC),
            ),
            Vote(
                round_id=rounds[1].id,
                player_id=101,
                card_position=1,
                created_at=datetime(2026, 11, 29, 11, tzinfo=UTC),
            ),
            Vote(
                round_id=rounds[2].id,
                player_id=101,
                card_position=2,
                created_at=datetime(2026, 12, 5, 11, tzinfo=UTC),
            ),
            Vote(
                round_id=rounds[0].id,
                player_id=102,
                card_position=0,
                created_at=datetime(2026, 12, 1, 11, tzinfo=UTC),
            ),
            Vote(
                round_id=rounds[1].id,
                player_id=103,
                card_position=1,
                created_at=datetime(2026, 12, 8, 10, tzinfo=UTC),
            ),
            # Вне окна: не должно попасть ни в одну когорту.
            Vote(
                round_id=rounds[0].id,
                player_id=104,
                card_position=0,
                created_at=datetime(2026, 10, 1, 11, tzinfo=UTC),
            ),
            Stake(
                round_id=rounds[0].id,
                player_id=101,
                amount_nanotons=1_000_000_000,
                tx_hash="tx-confirmed",
                status="confirmed",
            ),
            # Pending — ещё не ставка: конверсию не завышаем.
            Stake(
                round_id=rounds[1].id,
                player_id=102,
                amount_nanotons=1_000_000_000,
                tx_hash="tx-pending",
                status="pending",
            ),
        ]
    )
    await session.commit()

    report = await collect_funnel(session, now=NOW, window_days=30)

    assert report.registered == 3
    assert report.voted_ever == 3
    assert report.voted_same_day == 3
    assert (report.d1_returned, report.d1_cohort) == (1, 2)
    assert (report.d7_returned, report.d7_cohort) == (1, 2)
    assert report.wallets == 1
    assert report.staked == 1

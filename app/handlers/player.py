# Онбординг и ежедневная игра: старт, карты дня, счёт и голосование.
# Сюжетные команды (/lore, /calling, /best, нюх, квиз памяти) сняты вместе
# со слоем сюжета — ядро: голосование, ставки и выплаты.
from __future__ import annotations

import html
import logging
from datetime import UTC, datetime

from aiogram import F
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.broadcast import CARD_POSITIONS, POSITIONS, cards_keyboard, scene_label, status_text
from app.config import settings
from app.db import SessionLocal
from app.models import LeaderboardClaim, RoundStatus
from app.rounds import get_active_round, get_latest_round
from app.style import (
    day_mark,
    hint_mark,
    ok_mark,
    path_mark,
    warn_mark,
)
from app.ton_utils import from_nano, to_nano
from app.voting import cast_vote, change_vote, get_vote, upsert_player
from app.weeks import human_claim_period

from .common import _DYOR_TEXT, _ensure_round, _personal_keyboard, router

logger = logging.getLogger(__name__)


def _commands_help() -> list[str]:
    """Справочный блок команд — общий для /start."""
    lines = [
        "<b>Команды Стаи</b>",
        "/start — вставить кассету: как играть и памятка",
        "/today — кадр дня: варианты и выбор",
        "/score — карточка Стаи: титул, серия и голоса за неделю и месяц",
    ]
    if settings.revote_enabled and settings.ton_enabled:
        # В бесплатной версии /change безусловно отказывает (topup) — не рекламируем.
        lines.append("/change — перемотать кадр (Gram)")
    if settings.ton_enabled:
        from app.style import pct_text as _pct_text

        lines.append("/wallet — кошелёк · /stake — поставить Gram на кадр")
        lines.append("/top — копилки и лидеры")
        lines.append("/fund — Фонд Стаи: баланс и журнал")
        pool_pct = settings.prize_pool_pct
        pool_high_pct = pool_pct + settings.referral_pct
        lines.append(
            f"\n💰 Фонд дня: {_pct_text(pool_pct)}–{_pct_text(pool_high_pct)}% — "
            "угадавшим кадр. Детали — /stake; копилки и награды за приглашённых — "
            "/top и /invite."
        )
    lines.append("/invite — позвать в стаю: ссылка и награда за приведённых")
    return lines


async def _invite_text(user, bot) -> str | None:
    """Текст «плёнки наград»: ссылка, счётчик, копилка. None — приглашения выключены."""
    from app.referrals import (
        invited_count,
        referral_link,
        referral_pot_balance,
        resolve_bot_username,
    )

    username = await resolve_bot_username(bot)
    link = referral_link(user.id, username)
    if not link:
        return None
    count = await invited_count(user.id)
    balance = await referral_pot_balance(user.id)
    threshold_nano = to_nano(settings.referral_min_payout_gram)
    if balance <= 0:
        status = "Пока копилка пуста: награда капает с подтверждённых ставок приведённых."
    elif balance >= threshold_nano:
        status = (
            "🎁 Порог выплаты пройден — придёт на подтверждённый кошелёк "
            "автоматически в ближайшей финализации дня."
        )
    else:
        need = from_nano(threshold_nano - balance)
        status = f"🌸 До выплаты не хватает {need:g} Gram — копилка докапает с новых ставок."
    earned = from_nano(balance)
    return (
        f"🐾 <b>Твоя плёнка наград</b>\n\n"
        f"Ссылка в стаю:\n{link}\n\n"
        "Кто придёт по ней — тот войдёт следом за тобой.\n"
        f"Приведено: {count}\n"
        f"В копилке: {earned:g} Gram "
        f"(автовыплата от {settings.referral_min_payout_gram:g} Gram)\n\n"
        f"{status}"
    )


@router.message(Command("invite", "referral"))
async def cmd_invite(message: Message) -> None:
    """Личная ссылка приглашения, счётчик приведённых и копилка наград.

    Команда /referral — тот же хендлер: обе вели на одну страницу, объединены.
    """
    if message.chat.type != ChatType.PRIVATE:
        return
    caller = message.from_user
    if caller is None:
        return
    text = await _invite_text(caller, getattr(message, "bot", None))
    if text is None:
        await message.answer("🧭 Приглашения в стаю пока не открыты — приходи чуть позже.")
        return
    await message.answer(text, parse_mode=ParseMode.HTML)


def _start_intro_text(uid: str) -> str:
    """Первый экран /start: мир и один шаг — открыть сегодняшний кадр.

    Экономика и памятка команд живут на втором экране (`_start_help_text`):
    на входе игрок должен увидеть историю, а не правила ставок.
    """
    lines = [
        f"{day_mark(uid)} <b>{settings.world_name}</b>",
        "",
        "Перед тобой видеомагнитофон LOST HOWL — неофициальный VHS-архив "
        "по мотивам «Lost Dogs: The Way».",
        "",
        "Каждый день — один кадр из трёх. Что уцелеет, решает стая.",
    ]
    if settings.ton_enabled:
        lines.append(
            "Голос — бесплатный. Gram — только если сам захочешь поставить на кадр."
        )
    lines += [
        "",
        "Сегодняшний кадр уже в лотке. Открой его и выбери сцену.",
    ]
    return "\n".join(lines)


def _start_help_text() -> str:
    """Второй экран /start: правила дня, расписание и памятка команд."""
    lines = [
        "<b>Как устроен LOST HOWL</b>",
        "",
        "Раз в месяц хранитель ставит в лоток кассету. Что внутри — не знает никто:",
        "её мог написать кто угодно, даже ты.",
        "",
        "Каждый день — один кадр из трёх. Жребий дня решает,",
        "какой из них уцелеет и поедет в сценарий дальше.",
        "",
    ]
    if settings.ton_enabled:
        lines += [
            "Выбор — голосом или ставкой Gram: в день Большинства уцелевает",
            "кадр с самой большой суммой Gram, в день Меньшинства — с самой",
            "малой, в день Середины — со средней.",
            "🐾 <b>Как поставить Gram — /stake.</b> Голос решает ничьи и ведёт "
            "лидерборд недели и месяца.",
        ]
    else:
        lines += [
            "Выбор — голосом: в день Большинства уцелевает кадр с наибольшим",
            "числом голосов, в день Меньшинства — с наименьшим, в день",
            "Середины — со средним.",
            "🐾 Кадр выбирают кнопкой под картой дня — до конца дня.",
        ]
    lines += [
        "",
        "Итог дня и новый кадр придут сразу после закрытия.",
        "",
    ]
    lines.extend(_commands_help())
    if settings.ton_enabled:
        lines.append(f"\n⚠️ {_DYOR_TEXT}")
    return "\n".join(lines)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    async with SessionLocal() as session:
        player = await upsert_player(session, message.from_user)
        await _record_start_referral(session, message)
        keyboard = await _start_keyboard(session, player)
    uid = str(message.from_user.id) if message.from_user else "0"
    await message.answer(
        _start_intro_text(uid),
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


async def _record_start_referral(session, message: Message) -> None:
    """Фиксирует пришедшего по чужой ссылке один раз; всё побочное — молча.

    Порядок: upsert_player уже создал строку, так что приглашающий существует
    в таблице. Отказы (самоссылка, подделка, повтор) не должны мешать /start.
    """
    try:
        from app.referrals import parse_referral_arg, record_referral

        caller = message.from_user
        if caller is None or caller.id <= 0:
            return
        get_args = getattr(message, "get_args", None)
        if callable(get_args):
            arg = (get_args() or "").strip()
        else:
            parts = (message.text or "").split(maxsplit=1)
            arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            return
        referrer_id = parse_referral_arg(arg)
        if referrer_id is None:
            return
        await record_referral(session, referrer_id=referrer_id, referred_id=caller.id)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Реферальный переход не записан")


# Быстрые действия — одни и те же на пульте и на карточке Стаи: одна марка
# на смысл, состав собирается из этого кортежа, а не дублируется по коду.
_QUICK_ACTIONS: tuple[tuple[tuple[str, str], ...], ...] = (
    (("💰 Кошелёк", "menu:wallet"), ("💸 Ставка", "stake:view")),
    (("🏆 Копилки", "menu:top"), ("🏦 Фонд", "menu:fund")),
)


def _quick_rows() -> list[list[InlineKeyboardButton]]:
    return [
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
        for row in _QUICK_ACTIONS
    ]


def _menu_keyboard() -> InlineKeyboardMarkup:
    """Пульт LOST HOWL: кнопки-действия вместо вызова команд слепым меню.

    Сами действия — уже существующие колбэки, где их хватает (карточка
    Стаи, ставка — с приватным окном в группе), или короткие menu:* сценарии.
    """
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="▶️ Сегодня", callback_data="menu:today"),
            InlineKeyboardButton(text="🏅 Карточка Стаи", callback_data="score:view"),
        ],
        *_quick_rows(),
        [
            InlineKeyboardButton(text="📨 Позвать в стаю", callback_data="menu:invite"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _start_keyboard(session, player) -> InlineKeyboardMarkup:
    """Первый экран /start: открыть кадр, объяснение и претензии на призы.

    Полный пульт живёт на втором экране («Как это работает»): на входе —
    один главный шаг, а не шесть равноправных кнопок. Кнопки Claim появляются
    только у игроков, попавших в ничью за призовые места закрытого периода,
    пока окно заявок открыто (приз ещё не роздан).
    """
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ Открыть сегодняшний кадр", callback_data="menu:today"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📖 Как это работает", callback_data="menu:howto"
                )
            ],
        ]
    )
    buttons: list[InlineKeyboardButton] = []
    if settings.leaderboard_claim_enabled:
        from app.leaderboard import _claim_window_players

        for kind, text, data in (
            ("week", "🎟 Заявить приз недели", "claim:week"),
            ("month", "🎟 Заявить приз месяца", "claim:month"),
        ):
            tied_players, _period = await _claim_window_players(session, kind)
            if player.id in tied_players:
                buttons.append(InlineKeyboardButton(text=text, callback_data=data))
        if buttons:
            markup.inline_keyboard.append(buttons)
    return markup


@router.callback_query(F.data == "claim:week")
async def on_claim_week(callback: CallbackQuery) -> None:
    await _on_claim(callback, "week")


@router.callback_query(F.data == "claim:month")
async def on_claim_month(callback: CallbackQuery) -> None:
    await _on_claim(callback, "month")


async def _claim_window_state(
    session, kind: str
) -> tuple[dict | None, list[int], str]:
    """Окно Claim: (window, tied_player_ids, period); окна нет — пусто.

    Дублирующий check здесь — защита от hand-craft callback: период берётся
    из окна, а не из текущей даты, а битые данные окна (_load_claim_window)
    возвращают None и тап отклоняется.
    """
    from app.leaderboard import _load_claim_window

    window = await _load_claim_window(session, kind)
    if window is None:
        return None, [], ""
    return window, list(window.get("players") or []), window.get("period") or ""


def _claim_opened_at(window: dict | None) -> datetime | None:
    """opened_at окна Claim (ISO) → aware datetime; битый/нет — None.

    Битый opened_at окно чинит по-своему (settle перезапускает таймер), поэтому
    здесь просто не считаем дедлайн прошедшим.
    """
    if window is None:
        return None
    try:
        opened_at = datetime.fromisoformat(str(window.get("opened_at") or ""))
        if opened_at.tzinfo is None:
            opened_at = opened_at.replace(tzinfo=UTC)
        return opened_at
    except (ValueError, TypeError):
        return None


def _claim_deadline_passed(opened_at: datetime | None, claim_window_hours: int) -> bool:
    """Дедлайн Claim: opened_at + claim_window_hours; без opened_at/часов — не наступил."""
    if opened_at is None or claim_window_hours <= 0:
        return False
    return (datetime.now(UTC) - opened_at).total_seconds() >= claim_window_hours * 3600


def _claim_confirm_text(kind: str, period: str) -> str:
    """Текст подтверждения претензии: при равенстве верных путей и ставок Gram
    заявившийся позже (или не заявившийся вовсе) выше молчаливого соперника."""
    human = human_claim_period(kind, period)
    if kind == "week":
        return (
            f"Заявка на копилку недели ({human}) принята: при равенстве верных "
            "путей и ставок Gram ты выше тех, кто заявился позже (или не заявился вовсе)."
        )
    return (
        f"Заявка на копилку месяца ({human}) принята: при равенстве верных "
        "путей и ставок Gram ты выше тех, кто заявился позже (или не заявился вовсе)."
    )


def _claim_already_answered() -> str:
    """Ответ на повторную/неудачную запись претензии: место уже учтено."""
    return "Место уже заявлено: твоя претензия учтена (раньше — выше)."


async def _on_claim(callback: CallbackQuery, kind: str) -> None:
    """Претензия на место лидерборда: решает ничьи по времени Claim.

    Кнопка видна только tied-игрокам, пока окно Claim открыто (приз не
    распределён из-за ничьей). Дублирующий check здесь — защита от hand-craft
    callback: период берётся из окна, а не из текущей даты. После дедлайна
    claim_window_hours заявки закрыты — поздняя претензия не переставляет
    молчаливого соперника. Кошелёк обязателен,
    иначе приз физически некуда отправить. Идемпотентно:
    unique(player_id, kind, period) — повторный тап не заводит вторую запись.
    """
    if callback.from_user is None:
        await callback.answer()
        return

    async with SessionLocal() as session:
        window, tied_players, period = await _claim_window_state(session, kind)
        player = await upsert_player(session, callback.from_user)
        if not period or not tied_players or player.id not in tied_players:
            await callback.answer(
                "Сейчас нет открытых заявок: приз этого периода уже распределён "
                "или ничьей среди лидеров нет.",
                show_alert=True,
            )
            return
        opened_at = _claim_opened_at(window)
        if _claim_deadline_passed(opened_at, settings.claim_window_hours):
            await callback.answer(
                f"Заявки закрыты: дедлайн {settings.claim_window_hours}ч прошёл — "
                "приз решится по заявкам, поданным вовремя.",
                show_alert=True,
            )
            return
        if not player.wallet_address:
            await callback.answer(
                "Сначала привяжи кошелёк — без него приз не уйдёт.", show_alert=True
            )
            return
        confirm = _claim_confirm_text(kind, period)
        existing = await session.scalar(
            select(LeaderboardClaim.id).where(
                LeaderboardClaim.player_id == player.id,
                LeaderboardClaim.kind == kind,
                LeaderboardClaim.period == period,
            )
        )
        if existing is not None:
            await callback.answer(_claim_already_answered(), show_alert=True)
            return
        session.add(
            LeaderboardClaim(
                player_id=player.id,
                kind=kind,
                period=period,
                claimed_at=datetime.now(UTC),
            )
        )
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            await callback.answer(_claim_already_answered(), show_alert=True)
            return
    await callback.answer(confirm, show_alert=True)


@router.message(Command("today"))
async def cmd_today(message: Message) -> None:
    round_row = await _ensure_round()
    await message.answer(
        await status_text(round_row, show_title=True),
        parse_mode=ParseMode.HTML,
        reply_markup=cards_keyboard(round_row.id, cards=round_row.cards),
    )


def _score_scene_label(vote, round_row) -> str:
    """Название сцены дня: не наш текст — из кассеты, с HTML-экранированием."""
    if vote is None or round_row is None:
        return "—"
    name = next((c.title for c in round_row.cards if c.position == vote.card_position), None)
    if name is None:
        return f"{POSITIONS[vote.card_position]}."
    escaped = html.escape(name, quote=False)
    return f"{POSITIONS[vote.card_position]}. «{escaped}»"


def _score_choice(user, vote, round_row) -> str:
    """Персональный блок выбора дня: нет выбора / «твой» / «вчерашний»."""
    if vote is None:
        return f"{hint_mark(str(user.id))} Сегодня ты ещё не сделал выбор дня."
    if round_row is not None and round_row.status in (RoundStatus.OPEN, RoundStatus.TALLYING):
        return f"{path_mark('care', str(user.id))} Твой выбор: {_score_scene_label(vote, round_row)}"
    return f"Вчера твой выбор: {_score_scene_label(vote, round_row)}"


def _score_personal_lines(
    player, invited: int, stake_line: str | None, ton_enabled: bool
) -> list[str]:
    """Личные строки карточки: кошелёк, ставка дня, приглашённые в стаю."""
    personal: list[str] = []
    if ton_enabled:
        if player.wallet_address:
            state = "подтверждён" if player.wallet_verified else "ждёт подтверждения"
            personal.append(f"💰 Кошелёк: привязан ({state})")
        else:
            personal.append("💰 Кошелёк: не привязан — /wallet в личке")
        if stake_line:
            personal.append(f"💸 {stake_line}")
    if invited:
        personal.append(f"🐾 Приведено в стаю: {invited}")
    return personal


def _score_prize_line(ton_enabled: bool) -> str | None:
    """Строка о копилках топ-3 недели/месяца; без TON — нет."""
    if not ton_enabled:
        return None
    w_pcts = "/".join(
        part.strip() for part in settings.weekly_prize_pcts.split(",") if part.strip()
    )
    m_pcts = "/".join(
        part.strip() for part in settings.monthly_prize_weights.split(",") if part.strip()
    )
    return (
        f"🏆 Топ-3 верных сцен недели и месяца делят копилки Gram "
        f"(доли недели {w_pcts}, месяца {m_pcts})"
    )


def _score_ladder_lines() -> list[str]:
    """Лестница титулов: по три ступени за строку, ·-разделение."""
    from app.streaks import TITLES

    ladder = [f"{t.correct_needed} {t.emoji} {t.name}" for t in TITLES[1:]]
    lines: list[str] = []
    for i in range(0, len(ladder), 3):
        lines.append(" · ".join(ladder[i : i + 3]))
    return lines


async def _score_text(user) -> str:
    """Единый экран Стаи: выбор дня, титул, серия, голоса и личный блок.

    Одна карточка для /score (и /rank): выбор дня, прогресс и голоса за
    неделю и месяц, затем личные данные (кошелёк, ставка дня, приведённые в стаю).
    В группе сюда не показываем — только приватный поп-ап _score_short.
    """
    from app.handlers.wallet import _today_stake_line
    from app.referrals import invited_count
    from app.streaks import calc_rank, streak_lines, title_for_streak

    async with SessionLocal() as session:
        player = await upsert_player(session, user)
        round_row = await get_active_round(session) or await get_latest_round(session)
        vote = await get_vote(session, round_row.id, player.id) if round_row else None
        rank = await calc_rank(session, player.id)
        stake_line = await _today_stake_line(session, player.id)

    invited = await invited_count(user.id)
    personal = _score_personal_lines(player, invited, stake_line, settings.ton_enabled)

    title = title_for_streak(player.current_streak)
    lines = [
        f"{title.emoji} <b>{title.name}</b> — титул Стаи: растёт за серию верных сцен",
        _score_choice(user, vote, round_row),
        "",
        *streak_lines(player),
        "",
        f"📅 Голосов на неделе: {rank['week_votes']} · верных: {rank['week_correct']}",
        f"🗓 Голосов в месяце: {rank['month_votes']} · верных: {rank['month_correct']}",
    ]
    prize = _score_prize_line(settings.ton_enabled)
    if prize is not None:
        lines.append(prize)
    lines.append("")
    lines.append("🐾 Лестница титулов (верных сцен подряд):")
    ladder = _score_ladder_lines()
    for i in range(0, len(ladder), 3):
        lines.append(" · ".join(ladder[i : i + 3]))
    if personal:
        lines.append("")
        lines.extend(personal)
    return "\n".join(lines)


async def _score_short(user) -> str:
    """Компактная карточка для окна колбэка: лимит Telegram — 200 символов."""
    from app.streaks import calc_rank, title_for_streak

    async with SessionLocal() as session:
        player = await upsert_player(session, user)
        rank = await calc_rank(session, player.id)

    title = title_for_streak(player.current_streak)
    return (
        f"{title.emoji} {title.name}\n"
        f"🔥 Серия: {player.current_streak} · Лучшая: {player.best_streak}\n"
        f"📅 Голосов на неделе: {rank['week_votes']} · верных: {rank['week_correct']}\n"
        f"🗓 Голосов в месяце: {rank['month_votes']} · верных: {rank['month_correct']}"
    )


def _score_keyboard() -> InlineKeyboardMarkup:
    """Быстрые действия с карточки Стаи — те же марки, что на пульте."""
    return InlineKeyboardMarkup(inline_keyboard=_quick_rows())


@router.message(Command("score", "rank"))
async def cmd_score(message: Message) -> None:
    """Карточка Стаи: титул, серия и голоса.

    Команда /rank — тот же хендлер: обе вели на одну карточку, объединены.
    """
    if message.chat.type != ChatType.PRIVATE:
        # В группе личные цифры не показываем: только кнопка с приватным окном.
        await message.answer(
            "Твой счёт увидишь только ты — нажми кнопку.",
            reply_markup=_personal_keyboard("score:view", "🏅 Мой счёт"),
        )
        return
    await message.answer(
        await _score_text(message.from_user),
        parse_mode=ParseMode.HTML,
        reply_markup=_score_keyboard(),
    )


@router.callback_query(F.data == "score:view")
async def on_score_view(callback: CallbackQuery) -> None:
    if callback.message is not None and callback.message.chat.type == ChatType.PRIVATE:
        await callback.message.answer(
            await _score_text(callback.from_user),
            parse_mode=ParseMode.HTML,
            reply_markup=_score_keyboard(),
        )
        await callback.answer()
        return
    # Окно колбэка не рендерит HTML и держит лимит 200 символов — отдаём
    # заранее собранную компактную карточку без разметки.
    await callback.answer(await _score_short(callback.from_user), show_alert=True)


@router.callback_query(F.data == "noop")
async def on_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("menu:"))
async def on_menu(callback: CallbackQuery) -> None:
    """Пульт LOST HOWL: сценарии кнопок, не покрытые готовыми колбэками."""
    data = callback.data or ""
    action = data.split(":", 1)[1] if ":" in data else ""
    handler = {
        "today": _menu_today,
        "howto": _menu_howto,
        "wallet": _menu_wallet,
        "top": _menu_top,
        "fund": _menu_fund,
        "invite": _menu_invite,
    }.get(action)
    if handler is None:
        await callback.answer()
        return
    try:
        await handler(callback)
    except Exception:
        logger.exception("Кнопка меню %s упала", action)
        await callback.answer("Что-то щёлкнуло — попробуй ещё раз.", show_alert=True)


async def _menu_today(callback: CallbackQuery) -> None:
    """▶️ Сегодня — повтор дневного поста с кнопками голосования (где угодно)."""
    if callback.message is None:
        await callback.answer()
        return
    round_row = await _ensure_round()
    await callback.message.answer(
        await status_text(round_row, show_title=True),
        parse_mode=ParseMode.HTML,
        reply_markup=cards_keyboard(round_row.id, cards=round_row.cards),
    )
    await callback.answer()


async def _menu_howto(callback: CallbackQuery) -> None:
    """📖 Как это работает — правила и полный пульт со второго экрана /start."""
    if callback.message is None:
        await callback.answer()
        return
    await callback.message.answer(
        _start_help_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=_menu_keyboard(),
    )
    await callback.answer()


async def _menu_wallet(callback: CallbackQuery) -> None:
    """💰 Кошелёк: в личке открывает диалог привязки, в группе — направляет."""
    if callback.message is None or callback.from_user is None:
        await callback.answer()
        return
    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer(
            "Кошелёк — личное: открой профиль бота, нажми Start — там кнопка в пульте.",
            show_alert=True,
        )
        return
    from app.handlers.wallet import _wallet_bind_prompt, _wallet_view_safe

    from .common import _dialog_start

    async with SessionLocal() as session:
        player = await upsert_player(session, callback.from_user)
        if not player.wallet_address:
            await _dialog_start(callback.from_user.id)
            await callback.message.answer(
                _wallet_bind_prompt(), parse_mode=ParseMode.HTML
            )
            await callback.answer()
            return
    await callback.message.answer(
        await _wallet_view_safe(callback.from_user), parse_mode=ParseMode.HTML
    )
    await callback.answer()


async def _menu_top(callback: CallbackQuery) -> None:
    """🏆 Копилки недели и месяца — публичный пост."""
    if callback.message is None:
        await callback.answer()
        return
    from app.handlers.wallet import _top_text

    await callback.message.answer(await _top_text())
    await callback.answer()


async def _menu_fund(callback: CallbackQuery) -> None:
    """🐾 Фонд Стаи — публичный пост с журналом."""
    if callback.message is None:
        await callback.answer()
        return
    from app.handlers.wallet import _fund_text

    await callback.message.answer(await _fund_text(), parse_mode=ParseMode.HTML)
    await callback.answer()


async def _menu_invite(callback: CallbackQuery) -> None:
    """🐾 Позвать в стаю — карточка приглашения (та же, что /invite)."""
    if callback.message is None or callback.from_user is None:
        await callback.answer()
        return
    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer(
            "Приглашения — личное: открой профиль бота и нажми Start — там кнопка в пульте.",
            show_alert=True,
        )
        return
    text = await _invite_text(callback.from_user, getattr(callback, "bot", None))
    if text is None:
        await callback.answer("🧭 Приглашения в стаю пока не открыты.", show_alert=True)
        return
    await callback.message.answer(text, parse_mode=ParseMode.HTML)
    await callback.answer()


async def _parse_vote_selection(callback: CallbackQuery) -> tuple[int, int] | None:
    """Разбор и валидация callback_data голосования: (round_id, position).

    None — ошибка уже отвечена игроку через callback.answer(...).
    """
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer("Некорректный выбор.", show_alert=True)
        return None
    _, raw_round_id, raw_position = parts
    try:
        round_id = int(raw_round_id)
        position = int(raw_position)
    except ValueError:
        await callback.answer("Некорректный выбор.", show_alert=True)
        return None
    if position not in CARD_POSITIONS:
        # POSITIONS[position] ниже бросил бы IndexError (а отрицательный индекс
        # молча взял бы чужую сцену) и оставил кнопку со спиннером. cast_vote и
        # change_vote такие позиции всё равно отвергают — отвечаем тем же.
        await callback.answer(
            f"{warn_mark('invalid')} Такого варианта нет в кадре дня.",
            show_alert=True,
        )
        return None
    return round_id, position


async def _vote_throttle_hold(session, user_id: int) -> bool:
    """Голос игрока блокирует троттлинг (для админа bypass'а не нужен)."""
    from app.handlers.wallet import _wallet_throttled

    if user_id in settings.admin_id_set:
        return False
    return await _wallet_throttled(session, user_id, "vote_cd")


async def _vote_throttle_reply(session, callback: CallbackQuery, round_id: int) -> None:
    """Троттлинг голосования: отвечаем игроку его текущим (или отсутствующим) выбором."""
    player = await upsert_player(session, callback.from_user)
    round_row = await get_active_round(session)
    if round_row is None or round_row.id != round_id:
        await callback.answer("Этот день уже закрыт.", show_alert=True)
        return
    current = await get_vote(session, round_row.id, player.id)
    if current is None:
        await callback.answer(
            f"{hint_mark('wallet-throttle')} Голос ещё не принят — подожди немного.",
            show_alert=True,
        )
        return
    # Отвечаем тем, что игрок уже выбрал: троттлинг не должен
    # выглядеть как «выбор потерялся».
    held = scene_label(
        {card.position: card.title for card in round_row.cards},
        current.card_position,
    )
    await callback.answer(
        f"{hint_mark('wallet-throttle')} Твой выбор: {held}. "
        "Подожди немного, чтобы сменить.",
        show_alert=True,
    )


async def _cast_player_vote(
    session, round_row, player_id: int, position: int
) -> tuple[str, str]:
    """Кладёт голос игрока и возвращает (result, outcome).

    outcome заполнен только при already+грант: списание и перемотка пути.
    """
    result = await cast_vote(session, round_row, player_id, position)
    outcome = ""
    if result == "already":
        # Есть оплаченный грант — списываем и меняем путь прямо здесь.
        # Флаг REVOTE_ENABLED закрывает ПРОДАЖУ перемотки, а не уже
        # оплаченное право: игрок заплатил, и его грант не должен
        # замерзать до закрытия дня (тогда он сгорает, а деньги остаются
        # в казне без возврата).
        vote = await get_vote(session, round_row.id, player_id)
        current_position: int | None = vote.card_position if vote else None
        if (
            round_row.status == RoundStatus.OPEN
            and current_position is not None
            and current_position != position
        ):
            outcome = await change_vote(session, round_row, player_id, position)
    return result, outcome


async def _send_vote_dm(session, callback: CallbackQuery, player, round_row, label: str) -> None:
    """Подтверждение выбора в личку отдельным сообщением: по кнопке (в группе или личке)
    алерт исчезает, а «мой выбор дня» должно оставаться видимым до конца дня.

    Молчим, если игрок ещё не открывал диалог с ботом — алерт был и так показан.
    """
    if not settings.player_dm:
        return
    try:
        from app.handlers.wallet import _post_vote_stake_markup

        text = f"Твой выбор этого дня: {label}. Итоги — после закрытия сцены."
        markup = await _post_vote_stake_markup(session, player, round_row)
        if markup is not None:
            text += (
                "\n\n💳 Ставку на выбор вноси прямо здесь: кнопка кошелька "
                "откроет перевод с подставленным адресом, а «Скопировать "
                "адрес» пригодится для любого другого кошелька."
            )
        bot = callback.bot
        if bot is not None:
            await bot.send_message(
                callback.from_user.id,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
    except Exception as exc:
        logger.debug("Личное подтверждение выбора игроку %s не доставлено: %s", callback.from_user.id, exc)


@router.callback_query(F.data.startswith("vote:"))
async def on_vote(callback: CallbackQuery) -> None:
    """Голос игрока по кнопке дня.

    Декоратор обязан стоять здесь, а не на _parse_vote_selection: иначе
    роутер зовёт парсер, тот возвращает кортеж и голос молча не записывается.
    Регрессия уже случалась при выносе хелперов — кнопки переставали
    фиксировать выбор.
    """
    selection = await _parse_vote_selection(callback)
    if selection is None:
        return
    round_id, position = selection
    label = POSITIONS[position]
    async with SessionLocal() as session:
        if await _vote_throttle_hold(session, callback.from_user.id):
            await _vote_throttle_reply(session, callback, round_id)
            return
        player = await upsert_player(session, callback.from_user)
        round_row = await get_active_round(session)
        if round_row is None or round_row.id != round_id:
            await callback.answer("Этот день уже закрыт.", show_alert=True)
            return
        # Имя сцены выбора — чтобы игрок ВИДЕЛ, за что именно голосует
        # («Выбор I. «Вскрыть крышу»»), а не абстрактную римскую цифру.
        label = scene_label(
            {card.position: card.title for card in round_row.cards}, position
        )
        result, outcome = await _cast_player_vote(session, round_row, player.id, position)
        if result == "ok":
            # Подтверждение выбора в личку отдельным сообщением: по кнопке
            # (в группе или личке) алерт исчезает, а «мой выбор дня» должно
            # оставаться видимым до конца дня. Молчим, если игрок ещё не
            # открывал диалог с ботом — алерт был и так показан.
            await _send_vote_dm(session, callback, player, round_row, label)
        if result == "already":
            if outcome == "ok":
                # Есть оплаченный грант — списываем и меняем путь прямо здесь.
                await callback.answer(
                    f"Грант списан. Выбор изменён на {label}.",
                    show_alert=True,
                )
                return
            if outcome == "no_grant":
                # Обещаем /change только когда он реально продаётся: в бесплатной
                # версии и в день без ставок команда безусловно отказывает.
                hint = "Твой выбор уже записан."
                if getattr(round_row, "money_mode", True) is False:
                    hint += " Сегодня версия без ставок — кадр не перемотать."
                elif settings.ton_enabled and settings.revote_enabled:
                    if callback.message is None or callback.message.chat.type != ChatType.PRIVATE:
                        hint = (
                            "Твой выбор уже записан. Перемотка кадра платная — "
                            "через личку бота: /change."
                        )
                    else:
                        hint = (
                            f"Твой выбор уже записан. Перемотать кадр — "
                            f"{settings.revote_ton:g} Gram, команда /change."
                        )
                await callback.answer(hint[:200], show_alert=True)
                return
        texts = {
            "ok": f"{ok_mark(str(round_id))} Выбор {label} принят. Итоги скрыты до конца дня.",
            "already": f"{hint_mark('already')} Ты уже сделал выбор сегодня.",
            "closed": f"{warn_mark('closed')} День закрыт — кадр фиксируется, итоги скоро.",
            "invalid": f"{warn_mark('invalid')} Такого варианта нет в кадре дня.",
        }
        await callback.answer(texts.get(result, "Неизвестный ответ."), show_alert=True)

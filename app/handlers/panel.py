# Пульт хранителя /panel: сводка дня, очереди выплат и кнопки действий.
from __future__ import annotations

import calendar
import io
import json
import logging
from datetime import UTC, date, datetime
from html import escape as html_escape
from pathlib import Path
from types import SimpleNamespace

from aiogram import F
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import func, select

from app.config import settings
from app.db import SessionLocal
from app.log_scrub import redact
from app.models import Payout, Round, RoundStatus, WatcherState
from app.story import store as story_store
from app.story.bay import (
    LibraryEntry,
    active_cassette_name,
    clear_edit_intent,
    clear_pending_cassette,
    default_cassettes_dir,
    engine_day_date,
    get_edit_intent,
    get_next_cassette,
    get_pending_cassette,
    list_cassettes,
    missing_cassette_months,
    set_edit_intent,
    set_next_cassette,
    set_pending_cassette,
    today_road,
)
from app.story.editor import (
    apply_cassette_file,
    day_view_text,
    day_yaml,
    restore_backup,
    scenario_yaml,
    snapshot_backup,
)
from app.story.narrative_lint import lint_groups
from app.story.schema import Cassette, validate_file
from app.ton_utils import from_nano

from .admin import (
    _ADJ_CONFIRM_WINDOW,
    _adjust_keyboard,
    _adjust_menu_text,
    cmd_advance,
)
from .common import _set_paused_and_broadcast, callback_message, require_admin, router
from .payout import (
    _payouts_text,
    _refunds_panel_text,
    _revenue_text,
    _stakes_panel_text,
)

logger = logging.getLogger(__name__)


async def _panel_confirm(key: str) -> bool:
    """Промежуточное подтверждение кнопок пульта (пауза/режим/завершение дня).

    Первый тап сохраняет отметку и возвращает False (хранитель увидит
    предупреждение), повторный в течение окна — True. Отметка живёт в
    watcher_state, как у корректировок казны: общая для процессов и переживает
    рестарт — на полпути между «первым и вторым тапом» день не потеряется.
    """
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        row = await session.get(WatcherState, key)
        pending = json.loads(row.value) if row is not None else None
        if pending is not None:
            try:
                created = datetime.fromisoformat(pending["created_at"])
            except (KeyError, TypeError, ValueError):
                created = None
            if created is not None:
                if created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                if (now - created).total_seconds() <= _ADJ_CONFIRM_WINDOW:
                    await session.delete(row)
                    await session.commit()
                    return True
        payload = json.dumps({"created_at": now.isoformat()}, ensure_ascii=False)
        if row is None:
            session.add(WatcherState(key=key, value=payload))
        else:
            row.value = payload
        await session.commit()
        return False


_PANEL_FOOTER = (
    "\n\n🕹 <b>Управление</b> (в личке):\n"
    "/advance — закрыть день досрочно и открыть следующий\n"
    "/today — превью поста игрока\n"
    "/incoming — журнал входящих переводов казначея\n"
    "/stakes — ставки дня · /payouts — очередь выплат (причина у каждой строки)\n"
    "/payout &lt;id&gt; retry|spam — ручной разбор долга\n"
    "/return &lt;id&gt; — ручной возврат ставки\n"
    "/treasury — казначей: баланс и пара ключей\n"
    "/blockchain — аудит блокчейн-контура (watcher, очередь, stuck, сверка)\n"
    "/alerts_clear &lt;вид&gt; — снять застрявшую метку рассылки и её тревогу\n"
    "/adjust — сверка казны: ручной вывод или пропажа средств ⚖️\n"
    "/fundout &lt;Gram&gt; &lt;причина&gt; — раздача Фонда Стаи\n"
    "/finalize — ручная финализация застрявших дней\n"
    "/refinalize — принудительная перефинализация\n"
    "/pause … /resume — стоп-кран игры (техработы) ⏸\n"
    "/revenue — касса (Gram)\n"
    "/resetgame confirm [keepstory] — полный сброс ⚠️\n"
    "/cassette — кассеты: библиотека и назначение «следующей» 📼\n"
)


async def _admin_panel_text(session=None) -> str:
    """Сводка состояния игры + подсказки по командам, одним сообщением."""
    _own_session = session is None
    if _own_session:
        session = SessionLocal()
        await session.__aenter__()
    try:
        return await _build_panel_text(session)
    finally:
        if _own_session:
            await session.__aexit__(None, None, None)


async def _panel_pause_line(session) -> str | None:
    """Строка паузы или None, если игра идёт либо статус не прочитался."""
    from app.ops import is_game_paused as _paused_flag
    from app.ops import paused_reason as _pause_reason

    try:
        if await _paused_flag(session):
            return (
                f"⏸ ИГРА НА ПАУЗЕ ({await _pause_reason(session) or 'техработы'}) "
                "— снять: /resume. Входящие переводы возвращаются автоматически."
            )
    except Exception:
        # Молчание здесь врало бы: пульт без строки «ИГРА НА ПАУЗЕ» выглядит
        # как работающая игра. Строка не показана — говорим в лог.
        logger.warning("Пульт: не удалось прочитать паузу — строка не показана", exc_info=True)
    return None


async def _panel_mode_line(session) -> str | None:
    """Строка режима ставок или None, если режим прочитать не удалось."""
    try:
        from app.ops import money_mode_enabled

        money_on = await money_mode_enabled(session)
    except Exception:
        logger.warning("Пульт: не удалось прочитать режим ставок", exc_info=True)
        return None
    return (
        "💰 Версия: <b>со ставками</b> и платной сменой выбора."
        if money_on
        else "🔰 Версия: <b>без ставок</b> (игра бесплатна, смена выбора закрыта)."
    )


def _panel_day_line(rnd: dict) -> str:
    closing = str(rnd.get("voting_ends_at", ""))[11:16]
    return f"День {rnd.get('day_index')} · {rnd.get('status')} · закрытие {closing} UTC"


async def _panel_bank_line(session, rnd: dict) -> str:
    from app.rounds import round_pot

    nano, bets = await round_pot(session, int(rnd.get("id") or 0))
    return f"💰 Банк дня: {nano / 1e9:.2f} Gram · ставок {bets}"


async def _panel_fund_line(session) -> str | None:
    """Строка Фонда Стаи: накопление хранителя, раздача вручную."""
    try:
        from app.models import PackFund as _Fund

        fund_nano = (
            await session.execute(
                select(func.coalesce(func.sum(_Fund.nanotons), 0))
            )
        ).scalar_one()
        # SUM(BigInteger) на Postgres приходит Decimal — приводим к int.
        return f"🐾 Фонд Стаи: {int(fund_nano or 0) / 1e9:.2f} Gram"
    except Exception:
        logger.warning("Строка Фонда Стаи в панели не собралась", exc_info=True)
        return None


async def _panel_votes_line(session) -> str | None:
    """Явка последнего закрытого дня; None — метрику собрать не удалось."""
    try:
        from app.models import Vote as _Vote

        last_closed = (
            await session.execute(
                select(Round.id)
                .where(Round.status == RoundStatus.CLOSED)
                .order_by(Round.day_index.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        votes_yesterday = 0
        if last_closed is not None:
            votes_yesterday = (
                await session.execute(
                    select(func.count())
                    .select_from(_Vote)
                    .where(_Vote.round_id == last_closed)
                )
            ).scalar_one()
        return f"📈 Вчера голосов: {votes_yesterday}"
    except Exception:
        logger.warning("Метрики суток для пульта не собраны", exc_info=True)
        return None


async def _panel_round_lines(session, rnd: dict) -> list[str]:
    """Строки дня и денег: день, банк, фонд, явка (только при включённом TON)."""
    lines = [_panel_day_line(rnd)]
    if not settings.ton_enabled:
        return lines
    lines.append(await _panel_bank_line(session, rnd))
    fund_line = await _panel_fund_line(session)
    if fund_line:
        lines.append(fund_line)
    votes_line = await _panel_votes_line(session)
    if votes_line:
        lines.append(votes_line)
    return lines


async def _panel_no_wallet_line(session) -> str | None:
    """Призы, ждущие кошелька игрока: диспетчер оживит их сам после /wallet."""
    try:
        no_wallet_count = (
            await session.execute(
                select(func.count()).select_from(Payout).where(
                    Payout.dest_address == "",
                    Payout.kind.in_(["prize", "refund"]),
                    Payout.player_id.isnot(None),
                    Payout.status.notin_(["sent", "dismissed"]),
                )
            )
        ).scalar_one()
    except Exception:
        # Счётчик исчез бы из пульта вместе с предупреждением о призах, которые
        # не уйдут: молчащий пульт в этом месте опаснее шумного.
        logger.warning("Пульт: не удалось посчитать призы без кошелька", exc_info=True)
        return None
    if not no_wallet_count:
        return None
    return (
        f"🪙 Призов без кошелька: {no_wallet_count} — уйдут сами, "
        "когда игрок привяжет адрес. Разбор: /payouts."
    )


async def _panel_payout_lines(session, snap: dict) -> list[str]:
    """Очередь выплат: сводка, разбивка по типу и призы без кошелька."""
    queue = snap.get("payout_queue")
    oldest = snap.get("oldest_payout_age")
    dead = snap.get("dead_letter_payouts")
    oldest_note = f", старейшая {int(oldest // 60)} мин" if oldest else ""
    lines = [f"💸 Выплаты: в очереди {queue}{oldest_note} · failed {dead}"]
    # Разбивка по типу: сколько игроков ждут приз, сколько — возврат ставки.
    pending_by_kind = snap.get("payout_pending_by_kind") or {}
    dead_by_kind = snap.get("payout_dead_by_kind") or {}
    p_refund = int(pending_by_kind.get("refund", 0))
    p_prize = int(pending_by_kind.get("prize", 0))
    p_other = max(0, int(queue or 0) - p_refund - p_prize)
    d_refund = int(dead_by_kind.get("refund", 0))
    parts = []
    if p_refund:
        parts.append(f"ждёт возвратов {p_refund}")
    if p_prize:
        parts.append(f"ждёт призов {p_prize}")
    if p_other:
        parts.append(f"долей {p_other}")
    if dead and d_refund:
        parts.append(f"failed-возвратов {d_refund}")
    if parts:
        lines.append(f"  · {', '.join(parts)}")
    no_wallet_line = await _panel_no_wallet_line(session)
    if no_wallet_line:
        lines.append(no_wallet_line)
    return lines


def _panel_stake_lines(snap: dict) -> list[str]:
    if not settings.ton_enabled:
        return []
    pending_stakes = snap.get("pending_stakes") or 0
    stakes_note = f"⏳ Переводов не обработано: {pending_stakes}"
    if not pending_stakes:
        stakes_note += " · всё обработано"
    return [stakes_note]


def _panel_watcher_line(snap: dict) -> str | None:
    if not settings.ton_enabled:
        return None
    return (
        f"👀 Watcher: {snap.get('watcher_source') or '—'}, "
        f"пульс {int(snap.get('watcher_beat_age') or 0)} с"
    )


async def _panel_pending_rows(session) -> list[str]:
    """Топ неотправленного — прямо в пульт, чтобы не ходить в /payouts за мелочами."""
    try:
        rows = (
            await session.execute(
                select(Payout)
                .where(Payout.status.notin_(["sent", "dismissed"]))
                .order_by(Payout.id.asc())
                .limit(3)
            )
        ).scalars().all() if session is not None else []
        lines: list[str] = []
        for row in rows:
            reason = f" — {row.last_error[:60]}" if getattr(row, "last_error", None) else ""
            lines.append(
                f"  #{row.id} {row.kind} {from_nano(row.amount_nanotons):.2f} G "
                f"{row.status}{reason}"
            )
        return lines
    except Exception:
        # Застрявшие выплаты должны быть видны и когда запрос к ним сорвался:
        # «пульт ничего не показал» здесь читается как «всё разослано».
        logger.warning("Пульт: не удалось показать зависшие выплаты", exc_info=True)
        return []


def _panel_alert_lines(snap: dict) -> list[str]:
    """Тик, падения и живые тревоги — то же, что видит /health."""
    lines: list[str] = []
    tick_age = snap.get("last_tick_age")
    if tick_age is not None and tick_age > 120:
        lines.append(f"⚠️ Тик отстаёт: {int(tick_age)} с — проверь логи.")
    # Падения тика и живые тревоги берутся из того же снимка, что и /health,
    # но владелец смотрит на пульт, а не на /health: без этих строк он видел
    # «пульт в порядке» при падающем тике и не знал, что именно тревожит.
    tick_fails = snap.get("tick_failures") or 0
    if tick_fails:
        lines.append(f"⚠️ Тик падал {tick_fails} раз подряд — последний цикл упал.")
    problems = snap.get("problems") or []
    if problems:
        # Список бывает длинным, а сообщение Telegram ограничено: берём голову
        # и честно говорим, сколько не показано, иначе выглядит так, будто
        # проблем ровно столько.
        shown = problems[:3]
        lines.append("🚨 Тревоги: " + " · ".join(shown))
        if len(problems) > len(shown):
            lines.append(f"…и ещё {len(problems) - len(shown)} — полный список в /ops.")
    return lines


async def _build_panel_text(session) -> str:
    """Внутренняя логика сборки текста пульта."""
    from app.ops import snapshot

    snap = await snapshot()
    lines = ["🎛 <b>ПУЛЬТ ХРАНИТЕЛЯ</b>"]
    pause_line = await _panel_pause_line(session)
    if pause_line:
        lines.append(pause_line)
    mode_line = await _panel_mode_line(session)
    if mode_line:
        lines.append(mode_line)
    rnd = snap.get("round") or {}
    lines.extend(await _panel_round_lines(session, rnd))
    lines.extend(await _panel_payout_lines(session, snap))
    lines.extend(_panel_stake_lines(snap))
    watcher_line = _panel_watcher_line(snap)
    if watcher_line:
        lines.append(watcher_line)
    lines.extend(await _panel_pending_rows(session))
    lines.extend(_panel_alert_lines(snap))
    return "\n".join(lines) + _PANEL_FOOTER


async def _panel_keyboard() -> InlineKeyboardMarkup:
    """Кнопочный пульт хранителя: обновление и безопасные действия.

    Кнопка стоп-крана живёт здесь же: подпись зависит от текущего
    состояния (пауза/работа), поэтому клавиатура пересобирается на каждый показ.
    """
    from app.ops import is_game_paused, money_mode_enabled

    async with SessionLocal() as session:
        paused = await is_game_paused(session)
        money_on = await money_mode_enabled(session)
    pause_button = (
        InlineKeyboardButton(text="▶️ Возобновить игру", callback_data="panel:resume")
        if paused
        else InlineKeyboardButton(text="⏸ Пауза игры", callback_data="panel:pause")
    )
    version_button = InlineKeyboardButton(
        text="🔰 Версия без ставок" if money_on else "💰 Версия со ставками",
        callback_data="panel:now" if money_on else "panel:money",
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="panel:view"),
                InlineKeyboardButton(text="💸 Выплаты", callback_data="panel:payouts"),
                InlineKeyboardButton(text="🎲 Ставки", callback_data="panel:stakes"),
            ],
            [
                InlineKeyboardButton(text="↩️ Вернуть ставку", callback_data="panel:refunds"),
                InlineKeyboardButton(text="🏛 Казначей", callback_data="panel:treasury"),
                InlineKeyboardButton(text="💰 Касса", callback_data="panel:revenue"),
            ],
            [
                InlineKeyboardButton(text="⚖️ Сверка казны", callback_data="panel:adjust"),
                pause_button,
                InlineKeyboardButton(text="📼 Кассеты", callback_data="panel:cassettes"),
            ],
            [
                version_button,
                InlineKeyboardButton(text="⏩ Завершить день", callback_data="panel:advance"),
            ],
        ]
    )


@router.message(Command("panel"), F.chat.type == ChatType.PRIVATE)
@require_admin("Пульт только для хранителя игры.")
async def cmd_panel(message: Message) -> None:
    async with SessionLocal() as session:
        text = await _admin_panel_text(session)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=await _panel_keyboard())


async def _panel_refresh(callback: CallbackQuery, message: Message) -> None:
    """Обновление текста панели (кнопка «Обновить» / возврат к /panel)."""
    async with SessionLocal() as session:
        text = await _admin_panel_text(session)
    try:
        await message.edit_text(
            text, parse_mode=ParseMode.HTML, reply_markup=await _panel_keyboard()
        )
    except TelegramBadRequest as exc:
        # Двойной тап «Обновить» — нормальный жест, а не ошибка:
        # Telegram отклоняет правку без изменений содержимого.
        if "message is not modified" in str(exc).lower():
            await callback.answer("Без изменений.")
            return
        raise
    await callback.answer("Обновлено.")


async def _panel_payouts(callback: CallbackQuery, message: Message) -> None:
    """Кнопка «Выплаты» на пульте: список с очередью."""
    await message.answer(await _payouts_text())
    await callback.answer("Список ниже.")


async def _panel_stakes(callback: CallbackQuery, message: Message) -> None:
    """Кнопка «Ставки» на пульте: необработанные ставки и статусы."""
    await message.answer(await _stakes_panel_text())
    await callback.answer("Ставки ниже.")


async def _panel_refunds(callback: CallbackQuery, message: Message) -> None:
    """Кнопка «Возвраты» на пульте: список возвратов."""
    await message.answer(await _refunds_panel_text())
    await callback.answer("Возвраты ниже.")


async def _panel_adjust(callback: CallbackQuery, message: Message) -> None:
    """Меню корректировок казны (/adjust): текст + клавиатура."""
    await message.answer(
        await _adjust_menu_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=_adjust_keyboard(),
    )
    await callback.answer()


async def _panel_money(callback: CallbackQuery, message: Message, action: str) -> None:
    """Переключение версии игры (со ставками / без) с двойным подтверждением."""
    from app.ops import set_money_mode

    want_money = action == "money"
    confirm = (
        (
            "Переключить в версию БЕЗ ставок? Ставки и платная смена "
            "выбора закроются со следующего дня; входящие переводы уйдут "
            "обратно. Нажми кнопку ещё раз для подтверждения."
        )
        if not want_money
        else (
            "Вернуть версию СО СТАВКАМИ?\n"
            "— ставки и платная смена выбора снова доступны со следующего дня."
            "\n\nНажми кнопку ещё раз для подтверждения."
        )
    )
    if not await _panel_confirm(
        f"panel_confirm:{callback.from_user.id}:{action}"
    ):
        await callback.answer(confirm, show_alert=True)
        return
    async with SessionLocal() as session:
        changed = await set_money_mode(session, want_money)
    if not changed:
        await callback.answer(
            "Версия уже установлена." if not want_money else "Версия уже активна.",
            show_alert=True,
        )
        return
    state_name = "со ставками и платной сменой выбора" if want_money else "без ставок"
    async with SessionLocal() as session:
        text = await _admin_panel_text(session)
    try:
        await message.edit_text(
            f"💰 Версия «{state_name}» включена со СЛЕДУЮЩЕГО дня.\n"
            "Текущий день живёт по своему режиму.\n\n"
            + text,
            parse_mode=ParseMode.HTML,
            reply_markup=await _panel_keyboard(),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            # Повторное нажатие привело к тому же тексту: Telegram
            # отвечает ошибкой, а менять нечего. Молчание уместно.
            pass
        else:
            raise
    await callback.answer("Готово.")


async def _panel_pause(callback: CallbackQuery, message: Message, action: str) -> None:
    """Стоп-кран с последствиями: первый тап предупреждает, повторный — делает."""
    want_paused = action == "pause"
    if not await _panel_confirm(
        f"panel_confirm:{callback.from_user.id}:{action}"
    ):
        confirm = (
            "Остановить игру: дни замрут, входящие переводы пойдут обратно "
            "с пометкой о техработах. Нажми кнопку ещё раз для подтверждения."
            if want_paused
            else "Возобновить игру? Новый день откроется сам в ближайший тик. "
            "Нажми кнопку ещё раз для подтверждения."
        )
        await callback.answer(confirm, show_alert=True)
        return
    changed, delivered = await _set_paused_and_broadcast(
        callback.bot, want_paused, "технические работы"
    )
    if not changed:
        await callback.answer(
            "Игра уже на паузе." if want_paused else "Игра и так идёт.",
            show_alert=True,
        )
        return
    chats = f" Анонс в {delivered} чат(ах)." if delivered else ""
    status_msg = "⏸ Игра остановлена." if want_paused else "▶️ Игра возобновляется."
    async with SessionLocal() as session:
        text = await _admin_panel_text(session)
    try:
        await message.edit_text(
            status_msg + chats + "\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=await _panel_keyboard(),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            # Повторное нажатие привело к тому же тексту: Telegram
            # отвечает ошибкой, а менять нечего. Молчание уместно.
            pass
        else:
            raise
    await callback.answer("Готово.")


async def _panel_treasury(callback: CallbackQuery, message: Message) -> None:
    """Кнопка «Казначей» на пульте: полный отчёт /treasury."""
    from app.ton_pay import treasury_diagnostics

    await message.answer(
        await treasury_diagnostics(), parse_mode=ParseMode.HTML
    )
    await callback.answer()


async def _panel_revenue(callback: CallbackQuery, message: Message) -> None:
    """Кнопка «Доход» на пульте: справочник выручки."""
    await message.answer(await _revenue_text())
    await callback.answer()


async def _panel_cassettes(callback: CallbackQuery, message: Message) -> None:
    """Кнопка «Кассеты» на пульте: меню библиотеки."""
    async with SessionLocal() as session:
        text = await _cassette_menu_text(session)
    await message.answer(
        text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard()
    )
    await callback.answer()


async def _panel_advance(callback: CallbackQuery, message: Message, action: str) -> None:
    """«advance»: досрочное закрытие с двойным подтверждением (action == advance:go — без подтверждения)."""
    if action != "advance:go":
        # Досрочное закрытие — действие с последствиями. Кнопка всегда
        # шлёт один и тот же callback_data, поэтому «нажми ещё раз»
        # фиксируется в памяти: второй тап в окне подтверждает.
        # (Раньше ветка ":go" была недостижима из UI — кнопка не могла
        # завершить день никогда, только просила «ещё раз» вечно.)
        if not await _panel_confirm(
            f"panel_confirm:{callback.from_user.id}:advance"
        ):
            await callback.answer(
                "Закрыть голосование досрочно и открыть следующий день? "
                "Нажми кнопку ещё раз для подтверждения.",
                show_alert=True,
            )
            return
    _answers: list[str] = []

    class _ShimMessage:
        """Лёгкий двойник Message: переиспользуем логику /advance."""

        chat = SimpleNamespace(type=ChatType.PRIVATE)
        text = "/advance"
        bot = callback.bot
        from_user = callback.from_user

        async def answer(self, text, *args, **kwargs):
            _answers.append(str(text))

    await cmd_advance(_ShimMessage())
    summary = "\n".join(_answers)[:3500] or "Готово."
    async with SessionLocal() as session:
        text = await _admin_panel_text(session)
    try:
        await message.edit_text(
            f"⏩ {summary}\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=await _panel_keyboard(),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            # Повторное нажатие привело к тому же тексту: Telegram
            # отвечает ошибкой, а менять нечего. Молчание уместно.
            pass
        else:
            raise
    await callback.answer("День переключён.")


@router.callback_query(F.data.startswith("panel:"))
@require_admin("Пульт только для хранителя.")
async def on_panel_action(callback: CallbackQuery) -> None:
    """Единая точка кнопок пульта: гейт хранителя + маршрутизация действий.

    Декораторы живут ИМЕННО здесь: при рефакторинге их однажды оставили на
    _panel_refresh, и роутер звал помощник напрямую. Аргумент message aiogram
    колбэку не подставляет — каждая кнопка пульта падала с TypeError и
    отвечала «Плёнка заело», а остальные действия были недоступны.
    """
    data = callback.data or ""
    action = data.split(":", 1)[1] if ":" in data else ""
    message = callback_message(callback)
    if message is None:
        # Кнопка от старого (недоступного) сообщения: править и отвечать
        # некуда. Это обычное состояние, а не ошибка.
        await callback.answer("Кнопка устарела — открой панель заново.", show_alert=True)
        return
    try:
        if action in {"view", "refresh"}:
            await _panel_refresh(callback, message)
            return
        if action == "payouts":
            await _panel_payouts(callback, message)
            return
        if action == "stakes":
            await _panel_stakes(callback, message)
            return
        if action == "refunds":
            await _panel_refunds(callback, message)
            return
        if action == "adjust":
            await _panel_adjust(callback, message)
            return
        if action in {"money", "now"}:
            # Версия игры: со ставками / без. Вступает со СЛЕДУЮЩЕГО дня —
            # текущий день живёт по своему снимку Round.money_mode.
            await _panel_money(callback, message, action)
            return
        if action in {"pause", "resume"}:
            # Стоп-кран с последствиями: первый тап предупреждает,
            # повторный тап той же кнопки в течение двух минут — делает.
            await _panel_pause(callback, message, action)
            return
        if action == "treasury":
            await _panel_treasury(callback, message)
            return
        if action == "revenue":
            await _panel_revenue(callback, message)
            return
        if action == "cassettes":
            await _panel_cassettes(callback, message)
            return
        if action in {"advance", "advance:go"}:
            await _panel_advance(callback, message, action)
            return
        await callback.answer("Неизвестное действие.", show_alert=True)
    except Exception as exc:
        logger.exception("Действие пульта %s не удалось", action)
        await callback.answer(f"Не получилось: {redact(str(exc))}", show_alert=True)


def _coverage_line(today: date) -> str:
    """Текущий и следующий месяц: закрыты ли они хоть одной кассетой."""
    missing = set(missing_cassette_months(today))
    year, month = today.year, today.month
    parts: list[str] = []
    for _ in range(2):
        key = f"{year:04d}-{month:02d}"
        parts.append(f"{key} {'❌ нет кассеты' if key in missing else '✓'}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return "Покрытие месяцев: " + " · ".join(parts)


async def _cassette_today(session) -> date:
    """Дата кассеты по дню движка, а не по настенным часам.

    После паузы движок отстаёт от календаря: день 43 при якоре 13 октября —
    это 24 ноября, хотя на календаре может быть 9 декабря. Остаток плёнки и
    «сегодняшняя» дорога обязаны считаться от дня движка, иначе пульт врёт
    хранителю про хвост и день кассеты.

    Закрытый последний день — значит, следующий откроется завтра по движку:
    для пульта «сегодня» — это будущий кадр, который вот-вот встанет в лоток.
    """
    latest = (
        await session.execute(
            select(Round.day_index, Round.status)
            .order_by(Round.day_index.desc())
            .limit(1)
        )
    ).first()
    if latest is None:
        return datetime.now(UTC).date()
    day_index = int(latest[0])
    if latest[1] != RoundStatus.OPEN:
        day_index += 1
    try:
        return await engine_day_date(session, day_index)
    except Exception:
        logger.warning("Дата кассеты не рассчитана — берём календарь", exc_info=True)
        return datetime.now(UTC).date()


def _next_month_first(today: date) -> date:
    """Первый день следующего игрового месяца — дата плана «⏭ 1-го»."""
    if today.month == 12:
        return date(today.year + 1, 1, 1)
    return date(today.year, today.month + 1, 1)


def _pin_line(
    today: date, next_name: str | None, entries: list[LibraryEntry]
) -> str:
    """Статус назначенной кассеты: сколько дней, до какого числа, где хвост."""
    if not next_name:
        return "Следующая: —"
    entry = next((item for item in entries if item.file_name == next_name), None)
    if entry is None:
        return f"Следующая: <b>{html_escape(next_name)}</b> · ⚠️ нет в библиотеке"
    cassette = entry.cassette
    if cassette is None:
        return f"Следующая: <b>{html_escape(next_name)}</b> · ⚠️ невалидна"
    total = len(cassette.days)
    month_days = calendar.monthrange(today.year, today.month)[1]
    playable = min(total, month_days)
    if today.day > total:
        timing = f"отыграна ({total} дн.) — пин снимется при следующем дне"
    elif today.day == total:
        timing = f"последний день ({total} дн.)"
    elif today.day == playable:
        timing = f"последний день месяца ({playable} дн.)"
    else:
        timing = f"{total} дн. · осталось {playable - today.day + 1} дн."
    line = f"Следующая: <b>{html_escape(cassette.title)}</b> · {timing}"
    if total < month_days:
        tail = month_days - total
        line += (
            f"\n   ⚠️ в этом месяце {month_days} дн.: хвост после плёнки — "
            f"{tail} дн. шаблона, если нет другой кассеты."
        )
    elif total > month_days:
        line += (
            f"\n   ⚠️ в этом месяце {month_days} дн., у плёнки {total}: "
            f"{total - month_days} дн. не сыграет — 1-го числа кассета начнётся заново."
        )
    return line


async def _cassette_menu_text(session) -> str:
    """Список библиотеки кассет: валидные файлы, назначение, замечания."""
    today = datetime.now(UTC).date()
    cassette_today = await _cassette_today(session)
    next_name = await get_next_cassette(session)
    pending = await get_pending_cassette(session)
    active_name = active_cassette_name(cassette_today, selected=next_name)
    entries = list_cassettes()
    lines = [
        "📼 <b>КАССЕТЫ</b>",
        _pin_line(cassette_today, next_name, entries),
        f"Сегодня играет: <b>{html_escape(active_name)}</b>"
        if active_name
        else "Сегодня играет: — (шаблон)",
    ]
    if cassette_today != today:
        lines.append(
            f"⏳ Движок на дате {cassette_today:%d.%m} (календарь {today:%d.%m}) — "
            "день плёнки идёт от якоря забега."
        )
    if pending is not None:
        pending_name, pending_from = pending
        pending_entry = next(
            (item for item in entries if item.file_name == pending_name), None
        )
        if pending_entry is None or pending_entry.cassette is None:
            lines.append(
                f"⏭ С {pending_from:%d.%m}: <b>{html_escape(pending_name)}</b> · "
                "⚠️ нет в библиотеке"
            )
        else:
            lines.append(
                f"⏭ С {pending_from:%d.%m}: "
                f"<b>{html_escape(pending_entry.cassette.title)}</b> — "
                "применится само в первый день игрового месяца."
            )
    lines.append(_coverage_line(today))
    if not entries:
        lines.append("Библиотека пуста: валидных кассет в каталоге нет.")
        return "\n".join(lines)
    for entry in entries:
        if entry.cassette is None:
            lines.append(
                f"❌ <b>{entry.file_name}</b> — невалидна: {'; '.join(entry.errors)}"
            )
            continue
        cassette = entry.cassette
        marks = []
        if entry.file_name == next_name:
            marks.append("🟢 назначена")
        if pending is not None and entry.file_name == pending[0]:
            marks.append(f"⏭ план с {pending[1]:%d.%m}")
        if entry.file_name == active_name:
            marks.append("▶ играется")
        flags = " · " + " · ".join(marks) if marks else ""
        month = cassette.month or "без месяца"
        lines.append(
            f"📖 {entry.file_name} · {html_escape(cassette.title)} · {month} "
            f"({len(cassette.days)} дней){flags}"
        )
        if entry.warnings:
            lines.append(f"   ⚠️ {'; '.join(entry.warnings)}")
        # Повествовательный линт (ротация/дубли/штампы) раньше жил только
        # в CLI, и редакционные замечания кассеты существовали вне бота.
        # Панель даёт счёт по разрядам и по одному примеру из каждого —
        # полный хвост по-прежнему в cassette_tool lint.
        groups = [(label, group) for label, group in lint_groups(cassette) if group]
        total = sum(len(group) for _label, group in groups)
        if total:
            counts = " · ".join(f"{label} {len(group)}" for label, group in groups)
            lines.append(f"   🧾 повествовательный линт: {total} замечаний ({counts})")
            shown: list[str] = [group[0] for _label, group in groups[:3]]
            for warning in shown:
                lines.append(f"     • {warning[:110]}")
            if total > len(shown):
                lines.append(
                    f"     … и ещё {total - len(shown)} (см. cassette_tool lint)"
                )
    lines.append(
        "\nКассета играется, если назначена «следующей»; иначе берётся кассета "
        "с меткой текущего месяца или подходящая по числу дней. Месяц в файле — "
        "только метка, календарь не проверяется. Пин снимается сам, когда у "
        "плёнки кончаются дни в текущем месяце; на новом месяце кассета "
        "начинается с первого дня, а дни сверх длины месяца не играют.\n"
        "⏭ 1-го — план: кассета станет следующей сама в первый день нового "
        "игрового месяца, текущая доиграет до смены."
    )
    return "\n".join(lines)


async def _cassette_keyboard() -> InlineKeyboardMarkup:
    """Кнопки назначения «следующей» кассеты и входа в её «Редактор плёнки»."""
    async with SessionLocal() as session:
        next_name = await get_next_cassette(session)
        pending = await get_pending_cassette(session)
    rows = []
    for entry in list_cassettes():
        if entry.cassette is None:
            continue
        mark = "🟢 " if entry.file_name == next_name else ""
        plan_mark = "⏭ " if pending is not None and entry.file_name == pending[0] else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{plan_mark}{entry.cassette.title}",
                    callback_data=f"cassette:set:{entry.file_name}",
                ),
                InlineKeyboardButton(
                    text="⏭ 1-го",
                    callback_data=f"cassette:later:{entry.file_name}",
                ),
                InlineKeyboardButton(
                    text="🎞",
                    callback_data=f"cassette:scene:{entry.file_name}",
                ),
                InlineKeyboardButton(
                    text="🗑",
                    callback_data=f"cassette:del:{entry.file_name}",
                ),
            ]
        )
    if pending is not None:
        rows.append(
            [InlineKeyboardButton(text="❌ Снять план", callback_data="cassette:lateroff")]
        )
    if next_name:
        rows.append(
            [InlineKeyboardButton(text="❌ Снять выбор", callback_data="cassette:clear")]
        )
    rows.append([_cb("➕ Новый месяц", "cassette:new")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _cb(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _scene_text(entry: LibraryEntry, status: str = "") -> str:
    """Шапка «Редактора плёнки»: что за кассета, контекст и как вернуть правки."""
    cassette = entry.cassette
    assert cassette is not None
    roads = " · ".join(["main"] + [fork.to for fork in cassette.switch])
    lines = [
        f"🎞 <b>Кассета: {html_escape(cassette.title)}</b>",
        f"Файл: {entry.file_name} · {cassette.month or 'без месяца'} · "
        f"{len(cassette.days)} дней",
        f"Дороги: {html_escape(roads)}",
    ]
    if status:
        lines.append(status)
    lines += [
        "",
        "Правки — через файл: скачай YAML, измени в любом текстовом редакторе "
        "и пришли документом. <b>Вернуть месяц</b> принимает целый сценарий, "
        "<b>Вернуть день</b> — один день (фрагмент); <b>Проверить</b> — только "
        "валидация без записи. Неисправный файл кассету не трогает.",
    ]
    return "\n".join(lines)


async def _scene_status(entry: LibraryEntry) -> str:
    """Контекст плёнки: назначена ли «следующей», играется ли, сегодняшняя дорога."""
    if entry.cassette is None:
        return ""
    lines: list[str] = []
    async with SessionLocal() as session:
        today = await _cassette_today(session)
        next_name = await get_next_cassette(session)
        active_name = active_cassette_name(today, selected=next_name)
        if entry.file_name == next_name:
            lines.append("🟢 назначена «следующей».")
        if entry.file_name == active_name:
            try:
                road, _dates = await today_road(session, entry.cassette, today)
            except Exception:
                road = "main"
            lines.append(f"▶ играется · сегодня день {today.day} · дорога {road}.")
    return "\n".join(lines)


def _scene_keyboard(
    file_name: str, awaiting: bool, has_backup: bool = False
) -> InlineKeyboardMarkup:
    """Кнопки редактора: скачать/вернуть/проверить месяц или день, минус отмена."""
    rows = [
        [_cb("📥 Скачать месяц (.yaml)", f"cassette:month:{file_name}")],
        [
            _cb("📥 Скачать день", f"cassette:pick:{file_name}:main:dl"),
            _cb("📄 Прочитать день", f"cassette:pick:{file_name}:main:view"),
        ],
        [
            _cb("📤 Вернуть месяц", f"cassette:edit:{file_name}:month"),
            _cb("🔎 Проверить месяц", f"cassette:check:{file_name}:month"),
        ],
        [
            _cb("📤 Вернуть день", f"cassette:edit:{file_name}:day"),
            _cb("🔎 Проверить день", f"cassette:check:{file_name}:day"),
        ],
    ]
    if awaiting:
        rows.append([_cb("⏹ Отменить загрузку", f"cassette:stop:{file_name}")])
    rows.append([_cb("💾 Снять бэкап", f"cassette:snapshot:{file_name}")])
    if has_backup:
        rows.append([_cb("🗄 Вернуть бэкап", f"cassette:restore:{file_name}")])
    rows.append([_cb("🔙 К библиотеке", "cassette:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _new_keyboard() -> InlineKeyboardMarkup:
    """Кнопки экрана «Новая кассета»: отмена загрузки или назад в библиотеку."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_cb("⏹ Отменить", "cassette:stop")],
            [_cb("🔙 К библиотеке", "cassette:back")],
        ]
    )


def _delete_text(entry: LibraryEntry) -> str:
    """Экран подтверждения удаления: что исчезнет и чем это необратимо."""
    cassette = entry.cassette
    assert cassette is not None
    return (
        f"🗑 <b>Удалить «{cassette.title}»?</b>\n"
        f"Файл: {entry.file_name} · {cassette.month or 'без месяца'} · "
        f"{len(cassette.days)} дней\n\n"
        "Кассета уйдёт из зеркала и из строки базы — иначе она вернулась бы "
        "при следующем старте. Восстановить можно только повторным коммитом "
        "в репозиторий."
    )


def _delete_keyboard(file_name: str) -> InlineKeyboardMarkup:
    """Кнопки подтверждения удаления: удалить или вернуться без изменений."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_cb("🗑 Удалить", f"cassette:delok:{file_name}")],
            [_cb("🔙 К библиотеке", "cassette:back")],
        ]
    )


def _report_keyboard(scene_file: str | None, has_backup: bool) -> InlineKeyboardMarkup:
    """Кнопки под отчётом правки: в плёнку, вернуть бэкап, к списку кассет."""
    rows: list[list[InlineKeyboardButton]] = []
    if scene_file:
        if has_backup:
            rows.append([_cb("🗄 Вернуть бэкап", f"cassette:restore:{scene_file}")])
        rows.append([_cb("🎞 Плёнка", f"cassette:scene:{scene_file}")])
    rows.append([_cb("📼 К кассетам", "cassette:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _report_text(head: str, lines: list[str]) -> str:
    """Отчёт для Telegram: вердикт и финальный статус не теряются при обрезке.

    Жёсткий потолок поста 4096 (тут 4000). Замечания могут быть длинными —
    свёрнутым режется ТОЛЬКО их край, а не хвост с «Проверено — файл не изменён».
    """
    text = head + "\n".join(lines)
    if len(text) <= 4000:
        return text
    status = lines[-1]
    prefix = head + "\n".join(lines[:-1])
    budget = 4000 - len(status) - 1
    if len(prefix) > budget:
        prefix = prefix[: budget - 1].rstrip() + "…"
    return prefix + "\n" + status


def _safe_cassette_name(file_name: str) -> str | None:
    """Имя файла кассеты без выхода за пределы библиотеки, иначе None.

    file_name приходит из callback_data, то есть от клиента. Раньше он
    подставлялся в путь как есть: `cassette:scene:../../../../etc/passwd` даёт
    чтение любого файла контейнера, а `cassette:restore:<путь>` — запись в
    любой путь, где нашлось одноимённое `.bak`. Telegram ограничивает
    callback_data 64 байтами, то есть такой путь в него помещается.

    Сама проверка живёт в story.editor: там же строятся пути при записи, и
    дубль правил в двух модулях разошёлся бы при первом же изменении.
    """
    from app.story.editor import is_safe_cassette_name

    return file_name if is_safe_cassette_name(file_name) else None


def _has_backup(file_name: str) -> bool:
    safe = _safe_cassette_name(file_name)
    if safe is None:
        return False
    return (default_cassettes_dir() / (safe + ".bak")).is_file()


def _scene_badge(awaiting: bool, hint: str = "") -> str:
    """Пометка о том, что бот ждёт документ правки."""
    if not awaiting:
        return ""
    return "\n⏳ Жду документ" + (f": {hint}" if hint else "") + "."


def _library_entry(file_name: str) -> LibraryEntry | None:
    """Живая запись библиотеки по имени файла (из списка /cassette)."""
    safe = _safe_cassette_name(file_name)
    if safe is None:
        return None
    path = default_cassettes_dir() / safe
    if not path.is_file():
        return None
    result = validate_file(path)
    return LibraryEntry(
        file_name=safe,
        cassette=result.cassette,
        errors=result.errors,
        warnings=result.warnings,
    )


def _day_grid_keyboard(
    cassette: Cassette, file_name: str, road: str, action: str
) -> InlineKeyboardMarkup:
    """Сетка дней дороги: скачать фрагмент (dl) или прочитать кадр (view)."""
    rows: list[list[InlineKeyboardButton]] = []
    if cassette.switch:
        road_buttons = []
        for candidate in ["main"] + [fork.to for fork in cassette.switch]:
            mark = "• " if candidate == road else ""
            road_buttons.append(
                _cb(mark + candidate, f"cassette:pick:{file_name}:{candidate}:{action}")
            )
        rows.append(road_buttons)
    if road == "main":
        day_numbers = [day.day_index for day in cassette.days]
    else:
        day_numbers = [
            day.day_index
            for fork in cassette.switch
            if fork.to == road
            for day in fork.days
        ]
    for i in range(0, len(day_numbers), 6):
        rows.append(
            [
                _cb(str(n), f"cassette:day:{file_name}:{road}:{action}:{n}")
                for n in day_numbers[i : i + 6]
            ]
        )
    rows.append(
        [
            _cb("⬅️ К плёнке", f"cassette:scene:{file_name}"),
            _cb("🔙 К библиотеке", "cassette:back"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _day_doc_name(file_name: str, road: str, day: int) -> str:
    stem = Path(file_name).stem
    if road == "main":
        return f"{stem}--day-{day}.yaml"
    return f"{stem}--day-{day}-{road}.yaml"


_MAX_TEXT_CHUNK = 3900


def _chunk_message(text: str) -> list[str]:
    """Делит длинный кадр дня на сообщения (лимит 4096 знаков Telegraph)."""
    if len(text) <= _MAX_TEXT_CHUNK:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        if current and size + len(line) + 1 > _MAX_TEXT_CHUNK:
            chunks.append("\n".join(current))
            current = []
            size = 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


@router.message(Command("cassette"), F.chat.type == ChatType.PRIVATE)
@require_admin("Пульт только для хранителя игры.")
async def cmd_cassette(message: Message) -> None:
    async with SessionLocal() as session:
        text = await _cassette_menu_text(session)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard())


async def _cassette_entry_or_alert(
    callback: CallbackQuery, file_name: str
) -> LibraryEntry | None:
    """Живая кассета по имени из callback или алерт «нет в библиотеке»."""
    entry = _library_entry(file_name)
    if entry is None or entry.cassette is None:
        await callback.answer("Такой кассеты нет в библиотеке.", show_alert=True)
        return None
    return entry


async def _show_cassette_scene(
    message: Message,
    file_name: str,
    entry: LibraryEntry,
    *,
    awaiting: bool,
    hint: str = "",
) -> None:
    """Перерисовать «Редактор плёнки» с актуальным статусом и бейджем."""
    status = await _scene_status(entry)
    await message.edit_text(
        f"{_scene_text(entry, status)}{_scene_badge(awaiting, hint)}",
        parse_mode=ParseMode.HTML,
        reply_markup=_scene_keyboard(
            file_name, awaiting=awaiting, has_backup=_has_backup(file_name)
        ),
    )


async def _cassette_set_next(callback: CallbackQuery, file_name: str) -> None:
    """Назначить кассету следующей; неизвестная — алерт, без записи."""
    if await _cassette_entry_or_alert(callback, file_name) is None:
        return
    async with SessionLocal() as session:
        await set_next_cassette(session, file_name)
    await callback.answer("Назначено следующей кассетой.")


async def _cassette_clear_next(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        await set_next_cassette(session, None)
    await callback.answer("Назначение снято.")


async def _cassette_schedule_next(
    callback: CallbackQuery, message: Message, file_name: str
) -> None:
    """План: кассета станет следующей в первый день нового игрового месяца."""
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return
    assert entry.cassette is not None
    async with SessionLocal() as session:
        today = await _cassette_today(session)
        from_date = _next_month_first(today)
        await set_pending_cassette(session, file_name, from_date)
        text = await _cassette_menu_text(session)
    await message.edit_text(
        text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard()
    )
    await callback.answer(
        f"В плане: «{entry.cassette.title}» с {from_date:%d.%m}, с первого дня."
    )


async def _cassette_clear_pending(
    callback: CallbackQuery, message: Message
) -> None:
    """Снять план; активное назначение не трогается."""
    async with SessionLocal() as session:
        await clear_pending_cassette(session)
        text = await _cassette_menu_text(session)
    await message.edit_text(
        text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard()
    )
    await callback.answer("План снят.")


async def _cassette_show_scene(
    callback: CallbackQuery, message: Message, file_name: str
) -> bool:
    """Экран «Редактор плёнки»: статус и бейдж ожидания правки.

    False — кассеты нет, игроку уже показан алерт; ответ «Готово» не нужен.
    """
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return False
    async with SessionLocal() as session:
        edit_file, _unused = await get_edit_intent(session)
    await _show_cassette_scene(
        message, file_name, entry, awaiting=edit_file == file_name
    )
    return True


async def _cassette_month(
    callback: CallbackQuery, message: Message, file_name: str
) -> bool:
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return False
    assert entry.cassette is not None
    payload = scenario_yaml(entry.cassette).encode("utf-8")
    await message.answer_document(
        BufferedInputFile(payload, filename=Path(file_name).with_suffix(".yaml").name)
    )
    return True


async def _cassette_pick_day(
    callback: CallbackQuery, message: Message, file_name: str, parts: list[str]
) -> bool:
    """Сетка дней дороги: выбор дня для скачивания или чтения."""
    road = parts[3] if len(parts) > 3 else "main"
    action = parts[4] if len(parts) > 4 else "dl"
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return False
    assert entry.cassette is not None
    await message.edit_text(
        (
            f"🎞 {entry.cassette.title}"
            f"{' · дорога ' + road if road != 'main' else ''} — день?"
        ),
        reply_markup=_day_grid_keyboard(entry.cassette, file_name, road, action),
    )
    return True


async def _cassette_open_day(
    callback: CallbackQuery, message: Message, file_name: str, parts: list[str]
) -> bool:
    """Скачать фрагмент дня или прочитать кадр."""
    road = parts[3] if len(parts) > 3 else "main"
    action = parts[4] if len(parts) > 4 else "dl"
    try:
        day_index = int(parts[5])
    except (IndexError, ValueError):
        await callback.answer("Нажми день в сетке.", show_alert=True)
        return False
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return False
    assert entry.cassette is not None
    item = entry.cassette.day_for(day_index, road)
    if item is None:
        await callback.answer("Такого дня на дороге нет.", show_alert=True)
        return False
    if action == "dl":
        payload = day_yaml(item, road=road).encode("utf-8")
        await message.answer_document(
            BufferedInputFile(
                payload, filename=_day_doc_name(file_name, road, day_index)
            )
        )
    else:
        for chunk in _chunk_message(day_view_text(entry.cassette, day_index, road)):
            await message.answer(chunk)
    return True


async def _cassette_edit_or_check(
    callback: CallbackQuery,
    message: Message,
    file_name: str,
    parts: list[str],
    *,
    check: bool,
) -> bool:
    """Включить ожидание документа правки или проверки без записи."""
    mode = parts[3] if len(parts) > 3 else "month"
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return False
    intent = f"{mode}-check" if check else mode
    async with SessionLocal() as session:
        await set_edit_intent(session, file_name, intent)
    if check:
        meaning = {
            "month": "проверю целый сценарий без записи",
            "day": "проверю фрагмент дня без записи",
        }.get(mode, "проверю без записи")
    else:
        meaning = {
            "month": "целый сценарий .yaml (скачай, измени, пришли файлом)",
            "day": "фрагмент одного дня .yaml (скачай, измени, пришли файлом)",
        }.get(mode, "")
    await _show_cassette_scene(
        message, file_name, entry, awaiting=True, hint=meaning
    )
    return True


async def _cassette_new(message: Message) -> None:
    """Экран «Новая кассета»: ждём YAML-документ нового месяца."""
    async with SessionLocal() as session:
        await set_edit_intent(session, "<new>", "new")
    await message.edit_text(
        "➕ <b>НОВАЯ КАССЕТА</b>\n\n"
        "Пришли документом YAML-сценарий нового месяца (контракт §1). "
        "Шаблон — «Скачать месяц» любой существующей плёнки. Имя файла "
        "выведется из cassette_id и месяца; перезаписать существующие "
        "нельзя.\n\n"
        "⏳ Жду документ.",
        parse_mode=ParseMode.HTML,
        reply_markup=_new_keyboard(),
    )


async def _cassette_snapshot(
    callback: CallbackQuery, message: Message, file_name: str
) -> None:
    """Снять слепок кассеты и, если клавиатура изменилась, перерисовать экран."""
    safe = _safe_cassette_name(file_name)
    if not safe:
        await callback.answer("Некорректное имя кассеты.", show_alert=True)
        return
    path = default_cassettes_dir() / safe
    if not path.is_file():
        await callback.answer("Такой кассеты нет в библиотеке.", show_alert=True)
        return
    had_backup = _has_backup(file_name)  # до снятия слепка
    ok, lines = snapshot_backup(safe, default_cassettes_dir())
    if not ok:
        await callback.answer("\n".join(lines)[:200], show_alert=True)
        return
    # Слепок — не правка контента: в базу уходит только колонка backup,
    # edited_at не двигается (иначе деплой навсегда закрыл бы строку).
    persisted = await story_store.persist_backup(safe, default_cassettes_dir())
    entry = _library_entry(file_name)
    if not had_backup and entry is not None and entry.cassette is not None:
        # Клавиатура изменилась (появилась «Вернуть бэкап») — перерисуем
        # экран; при уже имеющемся слепке сообщение не изменилось,
        # и повторный edit_text упал бы на «message is not modified».
        async with SessionLocal() as session:
            edit_file, _unused = await get_edit_intent(session)
        await _show_cassette_scene(
            message, file_name, entry, awaiting=edit_file == file_name
        )
    await callback.answer(
        "Слепок снят: состояние кассеты зафиксировано."
        if persisted
        else "Слепок снят только на диске — в базу не ушёл, "
        "пропадёт при рестарте."
    )


async def _cassette_restore(
    callback: CallbackQuery, message: Message, file_name: str
) -> None:
    """Вернуть кассету из бэкапа и показать библиотеку."""
    safe = _safe_cassette_name(file_name)
    if not safe:
        await callback.answer("Некорректное имя кассеты.", show_alert=True)
        return
    path = default_cassettes_dir() / safe
    if not path.is_file():
        await callback.answer("Такой кассеты нет в библиотеке.", show_alert=True)
        return
    ok, lines = restore_backup(safe, default_cassettes_dir())
    if not ok:
        await callback.answer("\n".join(lines)[:200], show_alert=True)
        return
    # Откат — тоже правка: файл на диске уже прежняя версия, переносим
    # её в базу, иначе деплой вернёт состояние до восстановления.
    persisted = await story_store.persist(safe, default_cassettes_dir())
    async with SessionLocal() as session:
        text = await _cassette_menu_text(session)
    await message.edit_text(
        text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard()
    )
    await callback.answer(
        "Кассета восстановлена из бэкапа."
        if persisted
        else "Кассета восстановлена в кэш, но не в базу — правка "
        "пропадёт при рестарте."
    )


async def _cassette_delete_confirm(
    callback: CallbackQuery, message: Message, file_name: str
) -> bool:
    """Экран подтверждения удаления кассеты."""
    entry = await _cassette_entry_or_alert(callback, file_name)
    if entry is None:
        return False
    await message.edit_text(
        _delete_text(entry),
        parse_mode=ParseMode.HTML,
        reply_markup=_delete_keyboard(file_name),
    )
    return True


async def _cassette_delete_ok(
    callback: CallbackQuery, message: Message, file_name: str
) -> None:
    """Удалить кассету, снять указатели и показать библиотеку."""
    result = await story_store.delete(file_name, default_cassettes_dir())
    if not result.file_gone:
        await callback.answer(
            "Файл не удалился (см. лог бота) — кассета на месте.",
            show_alert=True,
        )
        return
    # Указатели на удалённую плёнку: «следующая» и намерение правки.
    # Иначе меню назначало бы призрака, а документ уходил бы в никуда.
    async with SessionLocal() as session:
        if await get_next_cassette(session) == file_name:
            await set_next_cassette(session, None)
        edit_file, _unused = await get_edit_intent(session)
        if edit_file == file_name:
            await clear_edit_intent(session)
        text = await _cassette_menu_text(session)
    await message.edit_text(
        text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard()
    )
    if result.row_gone:
        await callback.answer("Кассета удалена из зеркала и базы.")
    else:
        await callback.answer(
            "Файл удалён, но строка в базе осталась — кассета вернётся "
            "зеркалом в течение минуты.",
            show_alert=True,
        )


async def _cassette_stop(message: Message) -> None:
    """Отменить ожидание документа правки."""
    async with SessionLocal() as session:
        await clear_edit_intent(session)
    await message.edit_text(
        "Загрузка отменена. Кассета не изменена: правки возвращались "
        "документом.",
        reply_markup=await _cassette_keyboard(),
    )


async def _cassette_back(message: Message) -> None:
    """Вернуться к списку кассет."""
    async with SessionLocal() as session:
        text = await _cassette_menu_text(session)
    await message.edit_text(
        text, parse_mode=ParseMode.HTML, reply_markup=await _cassette_keyboard()
    )


@router.callback_query(F.data.startswith("cassette:"))
@require_admin("Пульт только для хранителя.")
async def on_cassette_action(callback: CallbackQuery) -> None:
    """Назначение «следующей», вход в «Редактор плёнки», скачивание и правки."""
    data = callback.data or ""
    parts = data.split(":")
    op = parts[1] if len(parts) > 1 else ""
    file_name = parts[2] if len(parts) > 2 else ""
    # Всё, что дальше, работает с именем файла как с путём. Отсекаем выход за
    # пределы библиотеки ДО ветвления: иначе «неизвестное действие» и
    # «кассеты нет» выглядели бы одинаково, а проверка по op сползала бы на
    # действия, где имя не нужно (clear/stop/back), а имя всё равно в данных.
    if file_name and _safe_cassette_name(file_name) is None:
        await callback.answer("Некорректное имя кассеты.", show_alert=True)
        return
    message = callback_message(callback)
    try:
        if op == "set":
            await _cassette_set_next(callback, file_name)
            return
        if op == "clear":
            await _cassette_clear_next(callback)
            return
        # Остальные действия правят сообщение панели или отвечают в него.
        # Старое (недоступное) сообщение править нельзя — это обычное
        # состояние, а не ошибка.
        if message is None:
            await callback.answer("Кнопка устарела — открой панель заново.", show_alert=True)
            return
        # План на первое число: ставится и снимается отдельно от активного
        # назначения, поэтому у обеих кнопок свой ответ и перерисовка меню.
        if op == "later":
            await _cassette_schedule_next(callback, message, file_name)
            return
        if op == "lateroff":
            await _cassette_clear_pending(callback, message)
            return
        # Ветки ниже либо правят сообщение и получают ответ «Готово», либо
        # уже ответили алертом сами (False) — тогда второй answer не шлём.
        handled = True
        if op == "scene":
            handled = await _cassette_show_scene(callback, message, file_name)
        elif op in ("month",):
            handled = await _cassette_month(callback, message, file_name)
        elif op in ("pick",):
            handled = await _cassette_pick_day(callback, message, file_name, parts)
        elif op in ("day",):
            handled = await _cassette_open_day(callback, message, file_name, parts)
        elif op == "edit":
            handled = await _cassette_edit_or_check(
                callback, message, file_name, parts, check=False
            )
        elif op == "check":
            handled = await _cassette_edit_or_check(
                callback, message, file_name, parts, check=True
            )
        elif op == "new":
            await _cassette_new(message)
        elif op == "snapshot":
            await _cassette_snapshot(callback, message, file_name)
            return
        elif op == "restore":
            await _cassette_restore(callback, message, file_name)
            return
        elif op == "del":
            handled = await _cassette_delete_confirm(callback, message, file_name)
        elif op == "delok":
            await _cassette_delete_ok(callback, message, file_name)
            return
        elif op == "stop":
            await _cassette_stop(message)
        elif op == "back":
            await _cassette_back(message)
        else:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        if not handled:
            return
        await callback.answer("Готово.")
    except Exception as exc:
        logger.exception("Действие кассеты %s не удалось", callback.data)
        await callback.answer(f"Не получилось: {redact(str(exc))}", show_alert=True)


@router.message(F.document, F.chat.type == ChatType.PRIVATE)
async def on_cassette_document(message: Message) -> None:
    """Приём документа: правка месяца/дня, проверка без записи, новая кассета."""
    if message.from_user is None or message.from_user.id not in settings.admin_id_set:
        return
    if message.document is None:
        return
    # Потолок размера: Telegram и так ограничивает документ 20 МБ, но файл
    # целиком тянется в память и распаковывается. Кассета — текст в JSON на
    # единицы килобайт; мегабайтный «документ» может быть только ошибкой или
    # попыткой положить память контейнера под нож.
    max_bytes = 2 * 1024 * 1024
    if (getattr(message.document, "file_size", None) or 0) > max_bytes:
        await message.reply(
            f"❌ Документ больше {max_bytes // (1024 * 1024)} МБ — кассета столько "
            "не весит. Пришли файл поменьше или разбей его.",
        )
        return
    async with SessionLocal() as session:
        edit_file, edit_mode = await get_edit_intent(session)
    if edit_file is None:
        return
    # Правка всегда идёт по уже известному файлу из библиотеки, но проверяем
    # имя ещё раз: edit_file лежит в БД, а значит в принципе мог прийти из
    # callback_data в прежней версии кода. Ссылка на <new> — это создание
    # новой кассеты, там имя задаёт сам файл.
    if edit_file != "<new>" and _safe_cassette_name(edit_file) is None:
        await message.reply("❌ Имя кассеты некорректно — правка отклонена.")
        return
    # Режим правки лежит в БД: у легаси-строки он может быть пустым — тогда
    # считаем его обычной правкой месяца (как при создании намерения).
    mode = (edit_mode or "month").split("-", 1)[0]
    dry_run = bool(edit_mode and edit_mode.endswith("-check"))
    bot = message.bot
    if bot is None:
        await message.reply("❌ Не удалось определить бота для загрузки файла.")
        return
    try:
        buffer = io.BytesIO()
        await bot.download(file=message.document.file_id, destination=buffer)
        ok, lines, final_name = apply_cassette_file(
            buffer.getvalue(),
            edit_file,
            mode,
            default_cassettes_dir(),
            dry_run=dry_run,
        )
    except Exception as exc:
        logger.exception("Загрузка правки кассеты %s не удалась", edit_file)
        ok, lines, final_name = False, [f"Не получилось: {redact(str(exc))}"], None
    async with SessionLocal() as session:
        await clear_edit_intent(session)
    # Долговечность: файл уже на диске — переносим правку в базу (см.
    # app/story/store.py). Отказ не валит отчёт, но хранитель обязан знать,
    # что правка пока только в кэше и рестарт её снесёт.
    if ok and not dry_run and final_name:
        if not await story_store.persist(final_name, default_cassettes_dir()):
            lines = [
                *lines,
                "⚠️ База кассет не ответила: правка сохранилась ТОЛЬКО В КЭШЕ "
                "диска и пропадёт при рестарте — повтори сохранение позже.",
            ]
    scene_file = final_name or (edit_file if edit_file != "<new>" else None)
    has_backup = bool(ok and not dry_run and scene_file and _has_backup(scene_file))
    head = "✅ " if ok else "❌ "
    await message.reply(
        _report_text(head, lines),
        reply_markup=_report_keyboard(scene_file, has_backup),
    )

# Экономика игрока: кошелёк (просмотр, привязка, верификация владения),
# ставка дня, фонд, топ недели/месяца и общие тексты режима с деньгами.
from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime

from aiogram import F
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import SessionLocal
from app.models import LeaderboardPot, Player, Round, RoundStatus, Stake, WatcherState
from app.rounds import get_active_round
from app.style import (
    hint_mark,
    money_mark,
    ok_mark,
    strip_html,
    warn_mark,
)
from app.style import (
    pct_text as _pct_text,
)
from app.ton_utils import (
    address_network,
    friendly_address,
    from_nano,
    is_valid_ton_address,
    normalize_address,
)
from app.voting import get_vote, upsert_player

from .common import (
    _DYOR_TEXT,
    _active_round_money_mode,
    _dialog_close,
    _dialog_start,
    _personal_keyboard,
    callback_message,
    router,
)

logger = logging.getLogger(__name__)


def _days_word(count: int) -> str:
    """Русское склонение «день» при числе: 1 день, 2-4 дня, 5+ дней."""
    mod100 = count % 100
    mod10 = count % 10
    if mod10 == 1 and mod100 != 11:
        return "день"
    if 2 <= mod10 <= 4 and not 12 <= mod100 <= 14:
        return "дня"
    return "дней"


def _economy_text() -> str:
    """Распределение фонда дня — по живым настройкам, без дублей."""
    pcts = "/".join(part.strip() for part in settings.weekly_prize_pcts.split(",") if part.strip())
    m_pcts = "/".join(
        part.strip() for part in settings.monthly_prize_weights.split(",") if part.strip()
    )
    pool_pct = settings.prize_pool_pct
    pool_high_pct = pool_pct + settings.referral_pct

    return (
        "\n\nРаспределение фонда дня:\n"
        f"• {_pct_text(pool_pct)}–{_pct_text(pool_high_pct)}% — поставившим на верную сцену, "
        f"пропорционально ставкам (газ сети ~{settings.payout_fee_gram:g} Gram за перевод — "
        "из пула заранее)\n"
        f"• {_pct_text(settings.pack_fund_pct)}% — Фонд Стаи: копится, разыгрывает хранитель\n"
        f"• {_pct_text(settings.weekly_pot_pct)}% — копилка недели: топ-3 ({pcts}%) — кошелёк, "
        f"{settings.weekly_min_days}+ {_days_word(settings.weekly_min_days)} голосования и "
        "ставка за неделю; ничья — вклад Gram, затем кто раньше заявил\n"
        f"• {_pct_text(settings.leaderboard_rake_pct)}% — копилка месяца: топ-3 /top ({m_pcts}%) — "
        "кошелёк и ставка в месяце\n"
        f"• до {_pct_text(settings.referral_pct)}% — пригласившим: только со ставок приведённых; "
        "без них доля остаётся в пуле (см. /invite)\n"
        f"• {_pct_text(settings.owner_rake_pct)}% — налог «Децентрализованному Богу»\n"
        "\nЕсли на верную сцену не поставил никто — все ставки возвращаются (минус газ сети)."
    )


async def _today_stake_line(session, player_id: int) -> str | None:
    """Строка про ставку игрока в открытом дне или None, если показывать нечего.

    Используется везде, где игроку полезно видеть свой вклад в фонд дня:
    /wallet, /stake и приватная кнопка в группах. Любой сбой здесь не имеет
    права хоронить весь вид кошелька — возвращаем None и логируем."""
    if not settings.ton_enabled:
        return None
    try:
        round_row = await get_active_round(session)
        if round_row is None:
            return None
        stake = (
            await session.execute(
                select(Stake).where(Stake.round_id == round_row.id, Stake.player_id == player_id)
            )
        ).scalar_one_or_none()
    except Exception:
        logger.warning("Статус ставки для вида кошелька не прочитан", exc_info=True)
        return None
    if stake is None:
        return None
    state = {
        "confirmed": "подтверждена ✅",
        "pending": "ждёт подтверждения сети ⏳",
        "rejected": "не принята (лимит суммы) — вернём после итогов ↩️",
    }.get(stake.status, "ждёт подтверждения сети ⏳")
    return f"Ставка сегодня: {from_nano(stake.amount_nanotons):g} Gram ({state})."


_WALLET_FALLBACK_TEXT = (
    f"{warn_mark('wallet-view')} Раздел кошелька временно недоступен.\n"
    "Привязать или сменить адрес можно прямо сейчас: отправь одной строкой\n"
    "<code>/wallet UQ…</code> (или EQ…).\n"
    "Привязанный раньше кошелёк никуда не делся — переводы с него засчитываются."
)


async def _wallet_view_safe(user) -> str:
    """Вид /wallet, который отвечает ВСЕГДА: сбой сборки подменяется
    статичной инструкцией вместо общего «сеть дрогнула»."""
    try:
        return await _wallet_view_text(user)
    except Exception:
        logger.exception("Вид /wallet не собрался — отвечаем статикой")
        return _WALLET_FALLBACK_TEXT


async def _stake_view_safe(user) -> str:
    """Аналогично для /stake: инструкция доходит даже при сбое статусной части."""
    try:
        return await _stake_view_text(user)
    except Exception:
        logger.exception("Вид /stake не собрался — отвечаем статикой")
        return (
            f"{hint_mark('stake')} Ставка в три шага:\n"
            "1. Привяжи кошелёк: /wallet UQ…\n"
            "2. Переведи сумму казначею со своего кошелька (адрес появится здесь позже).\n"
            "3. Запиши свой выбор до закрытия голосования."
        )


def _win_calc_text() -> str:
    """Формула выигрыша по текущим процентам + короткие примеры с цифрами.

    Примеры считаются после вычета газа — как в реальной выплате.
    """
    pool_pct = settings.prize_pool_pct
    pool_high_pct = pool_pct + settings.referral_pct
    fee = settings.payout_fee_gram
    # Пример 1: банк 10 G, на верную сцену 6 G двумя игроками (4 G и 2 G).
    pool1 = 10 * pool_pct / 100 - fee * 2
    # Пример 2: банк 5 G, верная сцена собрала 0.5 G одного игрока.
    pool2 = 5 * pool_pct / 100 - fee
    coef2 = pool2 / 0.5
    return (
        "\n\n🧮 Как считается выигрыш\n"
        f"Пул призов = {pool_pct:g}–{pool_high_pct:g}% фонда дня минус газ сети "
        f"(~{fee:g} G за перевод); делится между поставившими на верную сцену "
        "пропорционально ставкам. В примерах ниже — минимальный пул: без приведённых "
        "ставок он выше.\n"
        f"Пример: банк 10 G, на верную сцену поставили 4 G и 2 G → пул {pool1:.2f} G "
        f"делится как {pool1 * 4 / 6:.2f} G и {pool1 * 2 / 6:.2f} G.\n"
        f"Одинокая ставка 0.5 G при банке 5 G забирает весь пул: {pool2:.2f} G (×{coef2:.1f}). "
        f"Доля меньше {settings.min_payout_gram:g} G не станет переводом — капнет в копилку недели."
    )


async def _wallet_view_text(user) -> str:
    async with SessionLocal() as session:
        player = await upsert_player(session, user)
        stake_line = await _today_stake_line(session, player.id)
        if player.wallet_address:
            shown = friendly_address(player.wallet_address, testnet=settings.is_testnet)
            body = (
                f"{money_mark(str(user.id))} Привязанный кошелёк:\n<code>{shown}</code>\n"
                "Переводы считаются твоими, если отправлены именно с этого кошелька.\n"
                "Чтобы перепривязать: пришли одной строкой <code>/wallet</code> и адрес.\n"
                "Как поставить Gram на свой выбор: /stake"
            )
            if player.wallet_verified:
                body += "\n\nКошелёк подтверждён — призы обрабатывает очередь выплат."
            elif player.wallet_verify_code:
                body += (
                    "\n\n⚠️ Кошелёк не подтверждён — ставки с него не считаются.\n"
                    f"Подтверди: микро-перевод казначею (/stake) <b>с комментарием</b> "
                    f"<code>bv:{player.wallet_verify_code}</code> — "
                    "сумма вернётся целиком."
                )
        else:
            body = (
                f"{money_mark('none')} Кошелёк не привязан.\n"
                "Напиши /wallet — бот сам попросит адрес следующим сообщением.\n"
                "Он нужен для ставок на выбор дня и призовых выплат (включая топ недели).\n"
                "Как поставить Gram на свой выбор: /stake"
            )
        if stake_line:
            body += f"\n\n💸 {stake_line}"
        tail = f"\n\n{_DYOR_TEXT}" if settings.ton_enabled else ""
        # Экономика — не на первом экране: фонды и формула живут за кнопкой
        # «Фонды и выигрыш». Здесь только адрес, статус и следующий шаг.
        return f"{body}{tail}"


def _wallet_verify_code() -> str:
    """Случайный код подтверждения владения кошельком (мемо bv:<код>)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


async def _bind_wallet_valid(message: Message, address: str) -> bool:
    """Адрес проходит валидацию: похоже на Gram-кошелёк и из той же сети, что игра.

    False — адрес не подошёл, игроку можно повторить попытку (диалог открыт).
    """
    if not is_valid_ton_address(address):
        await message.answer(
            f"{warn_mark('badaddr')} Это не похоже на адрес Gram-кошелька (бывший TON).\n"
            "Адрес начинается с UQ или EQ — длинная строка вроде "
            "<code>UQD5…</code>. Пришли её целиком одним сообщением.",
            parse_mode=ParseMode.HTML,
        )
        return False
    # Адрес чужой сети. У v5-кошельков сеть зашита в аккаунт, поэтому
    # тестнетовый адрес на mainnet — это просто несуществующий аккаунт: ставки
    # с него не засчитались бы (переводов в сети бота не видно), кошелёк не
    # подтвердился бы, а приз ждал бы в очереди выплат вечно.
    address_net = address_network(address)
    active_net = settings.active_network
    if address_net is not None and address_net != active_net:
        await message.answer(
            f"{warn_mark('badaddr')} Это адрес сети {address_net}, а игра идёт в сети "
            f"{active_net}. Скопируй адрес из кошелька в той же сети, где идёт игра: "
            "адрес другой сети здесь просто не существует.",
            parse_mode=ParseMode.HTML,
        )
        return False
    return True


async def _bind_wallet_locked(session, uid: int, player, message: Message) -> bool:
    """Ставка игрока в незакрытом дне: кошелёк нельзя менять.

    True — заблокировано (диалог закрыт ответом об ограничении).
    """
    locked = await session.execute(
        select(Stake.id)
        .join(Round, Round.id == Stake.round_id)
        .where(
            Stake.player_id == player.id,
            Stake.status.in_(["pending", "confirmed"]),
            Round.payouts_finalized.is_(False),
        )
        .limit(1)
    )
    if locked.scalar_one_or_none() is not None:
        await _dialog_close(uid)
        await message.answer(f"{warn_mark('locked')} У тебя ставка в игре — кошелёк закреплён до итогов дня.")
        return True
    return False


async def _bind_wallet_persist(
    session, uid: int, player, address: str, message: Message
) -> bool:
    """Привязка адреса: снимает чужую привязку, ставит verified-флаги.

    True — привязка сохранена; False — адрес уже был занят другим игроком
    (ответ уже отправлен, диалог закрыт).
    """
    already = (
        await session.execute(
            select(Player.id).where(
                Player.wallet_address == normalize_address(address),
                Player.id != player.id,
            )
        )
    ).scalar_one_or_none()
    if already is not None:
        await session.rollback()
        await _dialog_close(uid)
        await message.answer(
            f"{warn_mark('dupwallet')} Этот кошелёк уже привязан к другому игроку. "
            "С одного адреса ставки считает только один участник."
        )
        return False
    player.wallet_address = normalize_address(address)
    player.wallet_linked_at = datetime.now(UTC)
    if settings.ton_enabled:
        # Деньги включены: привязка не доверяется сразу — иначе любой мог бы
        # присвоить публичный адрес чужого кошелька (их видно в постах дня) и
        # ловить на него чужие ставки и призы. Владелец доказывает контроль
        # микро-переводом с адреса с мемо bv:<код>: код знает только владелец
        # телеграм-аккаунта, а перевести с адреса может только владелец кошелька.
        player.wallet_verified = False
        player.wallet_verify_code = _wallet_verify_code()
        player.wallet_verify_created = datetime.now(UTC)
    else:
        # Бесплатная версия без ставок и призов: доказывать нечего.
        player.wallet_verified = True
        player.wallet_verify_code = None
        player.wallet_verify_created = None
    try:
        await session.commit()
    except IntegrityError:
        # Гонка с другой привязкой того же адреса: перехватываем барьер
        # уникальности и даём вежливо-определённый ответ вместо падения.
        await session.rollback()
        await _dialog_close(uid)
        await message.answer(
            f"{warn_mark('dupwallet')} Этот кошелёк уже привязан к другому игроку."
        )
        return False
    return True


async def _bind_wallet(message: Message, address: str) -> bool:
    """Общая привязка адреса: для «/wallet и адрес одной строкой» и для
    диалогового режима («пришли адрес следующим сообщением»).

    False — адрес не распознан и можно попробовать снова (диалог открыт).
    """
    if not await _bind_wallet_valid(message, address):
        return False
    uid = message.from_user.id if message.from_user else 0
    async with SessionLocal() as session:
        player = await upsert_player(session, message.from_user)
        # Защита от угона выплат: пока ставка в незакрытом дне, кошелёк менять нельзя.
        if await _bind_wallet_locked(session, uid, player, message):
            return True
        if not await _bind_wallet_persist(session, uid, player, address, message):
            # Адрес уже занят другим игроком — ответ уже ушёл вместе с закрытием.
            return True
    await _dialog_close(uid)
    if settings.ton_enabled:
        confirmation = (
            f"{ok_mark(str(uid))} Кошелёк привязан. Осталось доказать, что он твой:\n\n"
            f"переведи с него казначею (/stake) <b>от {settings.refund_min_gram:g} Gram</b> "
            "и <b>обязательно укажи в комментарии этот код</b>:\n"
            f"<b><code>bv:{player.wallet_verify_code}</code></b>\n\n"
            "Без комментария перевод вернётся, а кошелёк останется неподтверждённым — "
            "ставки с него не принимаются."
        )
    else:
        confirmation = (
            f"{ok_mark(str(uid))} Кошелёк привязан. В бесплатной версии ставок нет — "
            "игра идёт голосами."
        )
    if message.chat.type == ChatType.PRIVATE:
        await message.answer(confirmation, parse_mode=ParseMode.HTML)
    else:
        # Без деталей: сам адрес уже засветился в сообщении группы.
        await message.answer(f"{ok_mark('group')} Кошелёк привязан (детали — в личке у бота).")
    return True



_WALLET_COOLDOWN = 30.0
# Голосование — основное действие игры, и здесь окно должно быть коротким:
# за полминуты игрок успевает передумать и вернуться, плюс это всё равно
# ловит скрипт-клиент, который шлёт сотни нажатий в секунду.
_VOTE_COOLDOWN = 3.0

# Кулдауны по действиям. Общий счётчик на пользователя не годится: он либо
# допускает спам в одно действие, либо блокирует другое тому, кто пользуется
# обоими.
_ACTION_COOLDOWNS = {
    "wallet_cd": _WALLET_COOLDOWN,
    "change_cd": _WALLET_COOLDOWN,
    "payton_cd": _WALLET_COOLDOWN,
    "vote_cd": _VOTE_COOLDOWN,
}


async def _wallet_throttled(session, user_id: int, action: str = "wallet_cd") -> bool:
    """Кулдаун команды в watcher_state: одна запись на игрока и действие, видимая
    обоим процессам. True — вызов ещё в окне своего действия; протухший ключ
    удаляем и заводим заново, чтобы запись оставалась единственным источником.

    Ключ `action` разделяет кулдауны: у /wallet своя частота, у /change своя.
    Метрики нет — это анти-спам, а не игровая механика, и лишний счётчик в
    watcher_state только раздувал бы таблицу.
    """
    window = _ACTION_COOLDOWNS.get(action, _WALLET_COOLDOWN)
    key = f"{action}:{user_id}"
    row = await session.get(WatcherState, key)
    now = datetime.now(UTC)
    throttled = False
    if row is not None:
        try:
            last = datetime.fromisoformat(row.value)
        except ValueError:
            last = None
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            throttled = (now - last).total_seconds() < window
        await session.delete(row)
    session.add(WatcherState(key=key, value=now.isoformat()))
    await session.commit()
    return throttled


@router.message(Command("wallet"))
async def cmd_wallet(message: Message) -> None:
    """Иммунитет команды: любой сбой внутри — статическая памятка игроку."""
    uid = message.from_user.id if message.from_user else 0
    try:
        await _cmd_wallet_impl(message)
    except Exception:
        logger.exception("/wallet упал целиком (uid=%s) — отправляю памятку", uid)
        try:
            await message.answer(_WALLET_FALLBACK_TEXT, parse_mode=ParseMode.HTML)
        except Exception:
            logger.exception("Даже статический ответ /wallet не ушёл (uid=%s)", uid)


async def _cmd_wallet_impl(message: Message) -> None:
    if message.from_user is not None and message.from_user.id not in settings.admin_id_set:
        async with SessionLocal() as session:
            if await _wallet_throttled(session, message.from_user.id):
                await message.answer(
                    f"{hint_mark('wallet-throttle')} Не так часто — попробуй ещё раз через полминуты."
                )
                return
    parts = (message.text or "").split()
    if len(parts) == 1:
        if message.chat.type == ChatType.PRIVATE:
            if message.from_user is None:
                return
            async with SessionLocal() as session:
                player = await upsert_player(session, message.from_user)
            if not player.wallet_address:
                logger.info("/wallet uid=%s: кошелёк не привязан — открываю диалог привязки", message.from_user.id)
                await _dialog_start(message.from_user.id)
                await message.answer(_wallet_bind_prompt(), parse_mode=ParseMode.HTML)
                return
            logger.info(
                "/wallet uid=%s: кошелёк привязан (%s…) — показываю вид",
                message.from_user.id,
                str(player.wallet_address)[-10:],
            )
            await message.answer(
                await _wallet_view_safe(message.from_user),
                parse_mode=ParseMode.HTML,
                reply_markup=(
                    _wallet_details_keyboard() if settings.ton_enabled else None
                ),
            )
            return
        await message.answer(
            "Информация о кошельке видна только тебе — нажми кнопку.",
            reply_markup=_personal_keyboard("wallet:view", "💰 Мой кошелёк"),
        )
        return
    if message.chat.type == ChatType.PRIVATE:
        await _bind_wallet(message, parts[1])
        return
    await message.answer(
        "Адрес кошелька — личные данные: привязывать его в группе не буду, "
        "чтобы не показать всем. Напиши мне в личные сообщения «/wallet» — "
        "дальше подскажу, а адрес пришлёшь там же.\n\n"
        "Подсказка: просто открой чат с ботом через профиль и нажми «Start»."
    )


def _wallet_bind_prompt() -> str:
    """Приглашение к диалогу привязки кошелька (команда и кнопка меню)."""
    return (
        f"{hint_mark('wallet-dialog')} Пришли следующим сообщением адрес своего "
        "Gram-кошелька (бывший TON) — привяжу автоматически.\n"
        "Он начинается с UQ или EQ и выглядит примерно так:\n"
        "<code>UQD5…длинный набор букв и цифр</code>\n\n"
        "Отменить: напиши <b>отмена</b>."
    )


@router.callback_query(F.data == "wallet:view")
async def on_wallet_view(callback: CallbackQuery) -> None:
    if callback.message is not None and callback.message.chat.type == ChatType.PRIVATE:
        await callback.message.answer(
            await _wallet_view_safe(callback.from_user),
            parse_mode=ParseMode.HTML,
            reply_markup=(
                _wallet_details_keyboard() if settings.ton_enabled else None
            ),
        )
        await callback.answer()
        return
    # Окно колбэка не рендерит HTML: убираем <code>/<b> из вида, иначе в группе
    # игрок увидел бы сырые теги вместо адреса и форматирования.
    text = await _wallet_view_safe(callback.from_user)
    await callback.answer(strip_html(text)[:200], show_alert=True)


_STAKE_HOWTO = (
    "{mark} Ставка на кадр дня — три шага:\n"
    "1. Привяжи кошелёк: /wallet (перепривязка — просто новый адрес, старый перестанет считаться).\n"
    "2. Переведи {limits} со своего кошелька — любой TON-кошелёк "
    "(Keeper, Tonhub, MyTonWallet…):\n"
    "<code>{treasury}</code>\n"
    "Кнопки ниже: открыть кошелёк с готовым получателем или скопировать адрес. "
    "<b>Memo не нужен</b> — перевод найдётся по отправителю.\n"
    "3. Нажми кнопку кадра — когда угодно до закрытия голосования.\n\n"
    "Победителя считает счёт Gram на кадрах (закон дня); при равных банках исход "
    "добирает голос стаи, если за день не поставлено ни одного Gram — решат голоса.\n"
    "Порядок не важен: голос и перевод — в любой последовательности, главное успеть "
    "до «Голосование до». Одна ставка на игрока в день.\n"
    "Перевод, не ставший ставкой (нет кошелька, ставка уже есть, день закрылся), "
    "вернётся автоматически, если он от {rmin:g} Gram (пыль дешевле газа возврата и "
    "остаётся в казне).{revote_note}"
)


def _stake_bounds_text() -> str:
    """Границы ставки для текстов: «от X Gram» или «от X до Y Gram»."""
    if settings.stake_max_ton > 0:
        return f"от {settings.stake_min_ton:g} до {settings.stake_max_ton:g} Gram"
    return f"от {settings.stake_min_ton:g} Gram"


def _stake_head(user) -> str:
    """Как объяснить ставку: шаги, лимиты, казначей, заметка про ревоту."""
    revote_note = (
        f" Сумма {settings.revote_ton:g}–{settings.stake_min_ton:g} Gram при уже "
        "выбранном сегодня кадре зачтётся как оплата перемотки — и без мемо."
        if settings.revote_enabled and settings.active_treasury_address
        else ""
    )
    return _STAKE_HOWTO.format(
        mark=money_mark(str(user.id)),
        limits=_stake_bounds_text(),
        rmin=settings.refund_min_gram,
        revote_note=revote_note,
        treasury=settings.active_treasury_address or "(адрес казначея ещё не настроен)",
    )


async def _stake_status(session, user) -> str:
    """Персональный блок статуса ставки: кошелёк/ставка/голос/день.

    Пусто — приём открыт, и личного блока не нужно. Любой сбой внутри
    не должен хоронить весь вид: исключения пробрасываем наверх (вид
    защищён _stake_view_safe статикой).
    """
    player = await upsert_player(session, user)
    if not player.wallet_address:
        return f"\n\n{hint_mark('stake-nowallet')} Кошелёк пока не привязан — начни с шага 1: /wallet"
    round_row = await get_active_round(session)
    if round_row is None:
        return ""
    stake = (
        await session.execute(
            select(Stake).where(Stake.player_id == player.id, Stake.round_id == round_row.id)
        )
    ).scalar_one_or_none()
    if stake is not None:
        line = await _today_stake_line(session, player.id)
        return (
            f"\n\n{money_mark(str(round_row.id))} 💸 {line}\n"
            "Выигрыш придёт, если ты поставил на победивший путь."
        )
    if await get_vote(session, round_row.id, player.id) is not None:
        return (
            f"\n\n{hint_mark('vote-first')} Ставки нет: голос ведёт только "
            "лидерборд. Перевод, успевший до закрытия, добавит твой Gram "
            "к выбору пути — и к выигрышу при победе."
        )
    return ""


async def _stake_acceptance(session, user) -> str:
    """Вид /stake целиком: принимать ли ставку сейчас и как это объяснить.

    Возвращает полный текст: инструкция (head) + персональный статус + блок
    экономики и формула выигрыша. При выключенном TON или в версии без ставок
    возвращается только короткий отказ: инструкция игроку не нужна.
    """
    if not settings.ton_enabled:
        return "Приём ставок сейчас выключен. Игра бесплатна: просто выбирай вариант кнопкой."
    if await _active_round_money_mode() is False:
        return "Игра идёт в версии без ставок: приём ставок выключен. Просто выбирай вариант кнопкой."
    if await _active_round_money_mode() is None:
        from app.ops import money_mode_enabled as _pending_mode

        async with SessionLocal() as pending_session:
            if not await _pending_mode(pending_session):
                return "Игра идёт в версии без ставок: приём ставок выключен. Просто выбирай вариант кнопкой."
    status = await _stake_status(session, user)
    # Первый экран — только действие и личный статус. Распределение фонда
    # и формула выигрыша — по кнопке «Фонды и выигрыш», не стеной текста.
    return f"{_stake_head(user)}{status}\n\n{_DYOR_TEXT}"


async def _stake_view_text(user) -> str:
    async with SessionLocal() as session:
        return await _stake_acceptance(session, user)


def _stake_pay_keyboard() -> InlineKeyboardMarkup | None:
    """Кнопки оплаты ставки: несколько кошельков + копирование адреса.

    Универсальная ссылка Keeper осталась, но добавлены Tonhub и кнопка
    «Скопировать адрес» — не у всех Keeper, а адрес нужен любому
    TON-кошельку. Memo не требуется: watcher ищет перевод по отправителю.
    """
    if not settings.ton_enabled or not settings.active_treasury_address:
        return None
    addr = friendly_address(settings.active_treasury_address, testnet=settings.is_testnet)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Keeper", url=f"https://app.tonkeeper.com/transfer/{addr}"
                ),
                InlineKeyboardButton(
                    text="💳 Tonhub", url=f"https://tonhub.com/transfer/{addr}"
                ),
            ],
            [InlineKeyboardButton(text="📋 Скопировать адрес", callback_data="stake:copy")],
        ]
    )


def _money_details_text() -> str:
    """Экономика по запросу: распределение фонда и формула выигрыша."""
    return f"<b>Экономика LOST HOWL</b>{_economy_text()}{_win_calc_text()}"


def _stake_view_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура /stake: оплата (если настроена) и детали экономики."""
    pay = _stake_pay_keyboard()
    rows = list(pay.inline_keyboard) if pay is not None else []
    rows.append(
        [InlineKeyboardButton(text="🧮 Фонды и выигрыш", callback_data="money:details")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _wallet_details_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура /wallet: только вход в детали экономики."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🧮 Фонды и выигрыш", callback_data="money:details"
                )
            ]
        ]
    )


async def _post_vote_stake_markup(
    session, player: Player, round_row: Round
) -> InlineKeyboardMarkup | None:
    """Клавиатура ставки под подтверждением голоса — короткий путь в игровой день.

    Показываем, только когда ставка ещё не внесена и её реально могут принять:
    день открыт, режим со ставками, TON включён, кошелёк привязан. Тогда путь
    «проголосовал → кнопка кошелька с подставленным адресом (или копирование)»
    вместо обходной через /stake. Если ставка уже есть — не спамим кнопками.
    """
    if (
        not settings.ton_enabled
        or not settings.active_treasury_address
        or round_row.status != RoundStatus.OPEN
        or getattr(round_row, "money_mode", True) is False
        or not player.wallet_address
    ):
        return None
    if await _today_stake_line(session, player.id) is not None:
        return None
    return _stake_pay_keyboard()


@router.callback_query(F.data == "stake:copy")
async def on_stake_copy(callback: CallbackQuery) -> None:
    """Адрес казначея отдельным сообщением: тап по <code> копирует его."""
    if not settings.ton_enabled or not settings.active_treasury_address:
        await callback.answer("Приём ставок сейчас выключен.", show_alert=True)
        return
    addr = friendly_address(
        settings.active_treasury_address, testnet=settings.is_testnet
    )
    target = callback_message(callback)
    if target is None:
        await callback.answer("Кнопка устарела — открой /stake заново.", show_alert=True)
        return
    try:
        await target.answer(
            f"🏛 Адрес Фонда игры для перевода:\n<code>{addr}</code>\n\n"
            "Нажми на адрес — он скопируется. Переводи со СВОЕГО привязанного "
            "кошелька (/wallet), memo не нужен: перевод найдётся по отправителю.",
            parse_mode=ParseMode.HTML,
        )
        await callback.answer("Адрес ниже 👇")
    except Exception as exc:
        logger.warning("Адрес казначея не отправлен: %s", exc)
        await callback.answer("Не получилось — адрес в /stake.", show_alert=True)


@router.message(Command("stake"))
async def cmd_stake(message: Message) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer(
            "Как поставить Gram на свой выбор — нажми кнопку.",
            reply_markup=_personal_keyboard("stake:view", "💸 Как поставить"),
        )
        return
    await message.answer(
        await _stake_view_safe(message.from_user),
        parse_mode=ParseMode.HTML,
        reply_markup=_stake_view_keyboard(),
    )


@router.callback_query(F.data == "stake:view")
async def on_stake_view(callback: CallbackQuery) -> None:
    if callback.message is not None and callback.message.chat.type == ChatType.PRIVATE:
        await callback.message.answer(
            await _stake_view_safe(callback.from_user),
            parse_mode=ParseMode.HTML,
            reply_markup=_stake_view_keyboard(),
        )
        await callback.answer()
        return
    # Попап кнопки виден только нажавшему — личные цифры можно показывать
    # прямо в группе, как у /score: сумма ставки и её статус.
    hint = f"Ставка: переведи {_stake_bounds_text()} казначею со своего привязанного кошелька (/wallet), потом жми свой вариант. Подробности: /stake в личке."
    try:
        async with SessionLocal() as session:
            player = await upsert_player(session, callback.from_user)
            if not settings.ton_enabled:
                hint = "Приём ставок сейчас выключен. Игра бесплатна: просто выбирай вариант кнопкой."
            elif await _active_round_money_mode() is False:
                hint = "Игра идёт в версии без ставок: приём ставок выключен. Просто выбирай вариант кнопкой."
            elif not player.wallet_address:
                hint = (
                    f"Кошелёк не привязан: /wallet в личке. Потом переведи "
                    f"{_stake_bounds_text()} казначею и жми свой вариант."
                )
            else:
                line = await _today_stake_line(session, player.id)
                if line is not None:
                    hint = f"💸 {line} Подробности: /stake в личке."
                elif await get_active_round(session) is None:
                    hint = "Сейчас открытого дня нет: ставки принимаются на открытый день."
                else:
                    hint = (
                        f"Ставки сегодня нет. Переведи {_stake_bounds_text()} "
                        "казначею со своего кошелька — адрес: /stake в личке."
                    )
    except Exception:
        logger.exception("Статус ставки для кнопки не собран — отвечаем общей подсказкой")
    await callback.answer(hint[:200], show_alert=True)


@router.callback_query(F.data == "money:details")
async def on_money_details(callback: CallbackQuery) -> None:
    """Фонды и формула выигрыша — по кнопке, не в первом экране /stake."""
    if not settings.ton_enabled:
        await callback.answer("Экономика сейчас выключена.", show_alert=True)
        return
    target = callback_message(callback)
    if target is None:
        await callback.answer("Кнопка устарела — открой /stake заново.", show_alert=True)
        return
    if target.chat.type != ChatType.PRIVATE:
        await callback.answer("Фонды и выигрыш — в личке: /stake.", show_alert=True)
        return
    await target.answer(_money_details_text(), parse_mode=ParseMode.HTML)
    await callback.answer()


def _format_top(
    week_rows: list[tuple[str, int, bool]],
    week_pot_nanotons: float,
    month_rows: list[tuple[str, int, bool]],
    month_pot_nanotons: float,
) -> str:
    from app.style import money_mark

    pcts = "/".join(part.strip() for part in settings.weekly_prize_pcts.split(",") if part.strip())
    m_pcts = "/".join(
        part.strip() for part in settings.monthly_prize_weights.split(",") if part.strip()
    )
    lines = [f"{money_mark('week')} Копилка недели: {week_pot_nanotons:g} Gram · места: {pcts}%"]
    if not week_rows:
        lines.append("Верных сцен на этой неделе ещё нет — всё впереди.")
    else:
        lines.append("Лидеры недели:")
        for place, (name, count, eligible) in enumerate(week_rows, 1):
            medal = ("🥇", "🥈", "🥉")[place - 1] if place <= 3 else f"{place}."
            ticket = "🎟" if eligible else "🔒"
            lines.append(f"{medal} {ticket} {name} — {count} верн.")
    lines.append(
        f"🎟 прошёл отбор · 🔒 нужен подтверждённый кошелёк, ≥1 верная сцена, "
        f"{max(1, settings.weekly_min_days)} "
        f"{_days_word(max(1, settings.weekly_min_days))} "
        "голосования и ставка за неделю. Топ-3 делят копилку (ничья — вклад Gram, "
        "затем кто раньше заявил). Выплата — понедельник."
    )
    lines.append("")
    lines.append(f"{money_mark('top')} Копилка месяца: {month_pot_nanotons:g} Gram · места: {m_pcts}%")
    if not month_rows:
        lines.append("Верных сцен в этом месяце ещё нет.")
    else:
        lines.append("Лидеры месяца по верным сценам:")
        for place, (name, count, eligible) in enumerate(month_rows, 1):
            ticket = "🎟" if eligible else "🔒"
            lines.append(f"{place}. {ticket} {name} — {count} верн.")
    lines.append(
        "🎟 прошёл отбор · 🔒 нужен подтверждённый кошелёк и ставка в месяце. "
        "Топ-3 делят копилку (ничья — вклад Gram, затем кто раньше заявил). Выплата — 1-го."
    )
    return "\n".join(lines)


async def _fund_text() -> str:
    """Прозрачность Фонда Стаи: баланс и последние движения журнала (текст)."""
    from app.models import PackFund as _Fund
    from app.models import PackFundLedger as _Ledger

    async with SessionLocal() as session:
        fund_nano = (
            await session.execute(select(func.coalesce(func.sum(_Fund.nanotons), 0)))
        ).scalar_one()
        rows = (
            (
                await session.execute(
                    select(_Ledger).order_by(_Ledger.id.desc()).limit(12)
                )
            )
            .scalars()
            .all()
        )
    # SUM(BigInteger) на Postgres приходит Decimal — приводим к int до деления.
    fund_nano = int(fund_nano or 0)
    lines = [f"🏦 Фонд Стаи на плёнке: <b>{fund_nano / 1e9:.2f} Gram</b>", ""]
    lines.append("Журнал фонда, последние записи:")
    if not rows:
        lines.append("  — пока пусто —")
    for row in reversed(rows):
        sign = "+" if row.entry_type == "in" else "−"
        day = row.round_id if row.round_id is not None else "—"
        when = (
            row.created_at.strftime("%d.%m")
            if row.created_at.tzinfo
            else row.created_at.replace(tzinfo=UTC).strftime("%d.%m")
        )
        lines.append(
            f"  {when} {sign}{row.amount_nanotons / 1e9:.4g} Gram · день {day} · {row.note}"
        )
    lines.append("")
    lines.append(
        f"{_pct_text(settings.pack_fund_pct)}% банка дня копится на эту плёнку и сам не раздаётся. "
        "Хранитель распоряжается вручную — каждая выдача видна в журнале."
    )
    return "\n".join(lines)


@router.message(Command("fund"))
async def cmd_fund(message: Message) -> None:
    """Прозрачность Фонда Стаи: баланс и последние движения журнала."""
    await message.answer(await _fund_text(), parse_mode=ParseMode.HTML)


async def _top_names(session, rows: list[tuple[int, ...]]) -> dict[int, str]:
    """Имена игроков для строк лидерборда; незнакомцы станут «игрок N»."""
    names: dict[int, str] = {}
    if rows:
        pids = [row[0] for row in rows]
        players = (
            await session.execute(select(Player).where(Player.id.in_(pids)))
        ).scalars().all()
        names = {
            player.id: player.username or player.first_name or f"игрок {player.id}"
            for player in players
        }
    return names


async def _top_week_rows(session, week_start, week_end) -> list[tuple[str, int, bool]]:
    """Строки недели: имя, верных выборов, право на приз (кошелёк + ставка)."""
    from app.leaderboard import _players_with_stake, _rank_window

    week_raw = await _rank_window(session, week_start, week_end, by="opens_at", limit=10)
    week_names = await _top_names(session, week_raw)
    wallets: set[int] = set()
    if week_raw:
        wallet_rows = (
            await session.execute(
                select(Player.id).where(
                    Player.id.in_([pid for pid, _c, _d, _g in week_raw]),
                    Player.wallet_address.is_not(None),
                    Player.wallet_verified.is_(True),
                )
            )
        ).scalars().all()
        wallets = set(wallet_rows)
    week_staked = await _players_with_stake(session, week_start, week_end, by="opens_at")
    return [
        (
            week_names.get(pid, f"игрок {pid}"),
            correct,
            pid in wallets
            and pid in week_staked
            and correct > 0
            and days >= max(1, settings.weekly_min_days),
        )
        for pid, correct, days, _gram in week_raw
    ]


async def _top_month_rows(session, month_start, next_month) -> list[tuple[str, int, bool]]:
    """Строки месяца: имя, верных выборов, право на приз (кошелёк + ставка)."""
    from app.leaderboard import _players_with_stake, _rank_window

    month_raw = await _rank_window(
        session, month_start, next_month, by="tally_ends_at", limit=10
    )
    month_names = await _top_names(session, month_raw)
    month_pids = [pid for pid, _c, _d, _g in month_raw]
    month_wallets: set[int] = set()
    if month_pids:
        month_wallet_rows = (
            await session.execute(
                select(Player.id).where(
                    Player.id.in_(month_pids),
                    Player.wallet_address.is_not(None),
                    Player.wallet_verified.is_(True),
                )
            )
        ).scalars().all()
        month_wallets = set(month_wallet_rows)
    month_staked = await _players_with_stake(
        session, month_start, next_month, by="tally_ends_at"
    )
    return [
        (
            month_names.get(pid, f"игрок {pid}"),
            count,
            pid in month_wallets and pid in month_staked,
        )
        for pid, count, _days, _gram in month_raw
    ]


async def _top_pots(session, now, month: str) -> tuple[float, float]:
    """Копилки месяца и текущей недели в Gram."""
    from app.models import WeeklyPot
    from app.weeks import iso_week_key

    pot_row = (
        await session.execute(select(LeaderboardPot).where(LeaderboardPot.month == month))
    ).scalar_one_or_none()
    week_pot_row = (
        await session.execute(select(WeeklyPot).where(WeeklyPot.week == iso_week_key(now)))
    ).scalar_one_or_none()
    month_pot_ton = from_nano(pot_row.nanotons) if pot_row is not None else 0.0
    week_pot_ton = from_nano(week_pot_row.nanotons) if week_pot_row is not None else 0.0
    return month_pot_ton, week_pot_ton


async def _top_text() -> str:
    """Копилки недели и месяца с лидерами (текст; публичный, можно в группе)."""
    from datetime import timedelta

    from app.weeks import iso_week_key, week_bounds

    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    week_start, week_end = week_bounds(iso_week_key(now))
    next_month = (month_start + timedelta(days=35)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    async with SessionLocal() as session:
        week_rows = await _top_week_rows(session, week_start, week_end)
        month_rows = await _top_month_rows(session, month_start, next_month)
        month_pot_ton, week_pot_ton = await _top_pots(
            session, now, now.strftime("%Y-%m")
        )
    return _format_top(week_rows, week_pot_ton, month_rows, month_pot_ton)


@router.message(Command("top"))
async def cmd_top(message: Message) -> None:
    await message.answer(await _top_text())

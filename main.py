#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
import logging
import os
import secrets
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    LinkPreviewOptions,
    InlineKeyboardMarkup,
    LabeledPrice,
    MenuButtonCommands,
    MenuButtonDefault,
    MenuButtonWebApp,
    Message,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    ExtBot,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

# -------------------- ENV --------------------
BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
PROVIDER_TOKEN = os.getenv("PROVIDER_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "Nikita_Kovalevsk").lstrip("@")
if not BOT_TOKEN:
    raise SystemExit("Не задан BOT_TOKEN в .env")

WELCOME_IMG = BASE_DIR / "assets" / "basketball_money.png"
LION_WELCOME_IMG = BASE_DIR / "assets" / "lion_welcome.png"
THANKS_IMG = BASE_DIR / "assets" / "thanks.png"

# На Render всегда берём адрес самого сервиса, иначе в env может остаться старый GitHub Pages URL.
MINIAPP_URL = (
    os.getenv("RENDER_EXTERNAL_URL") or os.getenv("MINIAPP_URL") or ""
).rstrip("/")


async def send_photo_best_effort(
    bot,
    chat_id,
    source,
    *,
    caption=None,
    parse_mode=None,
    reply_markup=None,
):
    """
    Универсальная отправка картинки:
    1) пробуем URL
    2) пробуем локальный файл
    3) если не вышло — отправляем только текст
    """
    # 1) URL
    try:
        s = str(source)
        if s.startswith(("http://", "https://")):
            await bot.send_photo(
                chat_id=chat_id,
                photo=s,
                caption=caption,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
            return
    except Exception:
        pass

    # 2) Локальный файл
    try:
        p = Path(source)
        if p.exists():
            with p.open("rb") as f:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=f,
                    caption=caption,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                )
            return
    except Exception:
        pass

    # 3) Только текст, если картинку отправить не удалось
    if caption:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )


# последнее сообщение-меню в каждом чате: chat_id -> message_id
# (в чате всегда остаётся одно меню, даже если быстро нажать две кнопки)
last_menu_msg: Dict[int, int] = {}


def _menu_store(conn=None):
    conn = conn or db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ui_last_menu (chat_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL)"
    )
    return conn


def set_last_menu(chat_id: int, message_id: int) -> None:
    """Запомнить текущее меню (в памяти и в базе — чтобы пережить перезапуск бота)."""
    last_menu_msg[chat_id] = message_id
    try:
        conn = _menu_store()
        conn.execute(
            "INSERT INTO ui_last_menu(chat_id, message_id) VALUES(?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET message_id=excluded.message_id",
            (chat_id, message_id),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def _pop_last_menu(chat_id: int) -> Optional[int]:
    mid = last_menu_msg.pop(chat_id, None)
    try:
        conn = _menu_store()
        if mid is None:
            row = conn.execute("SELECT message_id FROM ui_last_menu WHERE chat_id=?", (chat_id,)).fetchone()
            mid = row["message_id"] if row else None
        conn.execute("DELETE FROM ui_last_menu WHERE chat_id=?", (chat_id,))
        conn.commit()
        conn.close()
    except Exception:
        pass
    return mid


def _has_known_menu(chat_id: int) -> bool:
    if chat_id in last_menu_msg:
        return True
    try:
        conn = _menu_store()
        row = conn.execute("SELECT 1 FROM ui_last_menu WHERE chat_id=?", (chat_id,)).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


async def sweep_old_messages(bot, chat_id: int, before_id: int, depth: int = 60, unbutton: int = 30) -> None:
    """
    Запасной вариант уборки, когда бот не знает id старого меню:
    удаляем последние `depth` сообщений перед текущим /start (Telegram позволяет только
    для сообщений младше 48 часов), а у ближайших `unbutton` более старых — убираем кнопки.
    """
    ids = [i for i in range(max(1, before_id - depth), before_id)]
    if not ids:
        return
    try:
        await bot.delete_messages(chat_id, ids)
    except Exception:
        for mid in ids[-15:]:
            try:
                await bot.delete_message(chat_id, mid)
            except Exception:
                pass
    # старше 48 часов удалить нельзя — делаем такие сообщения бота пустыми и без кнопок
    # (сообщения игрока Telegram редактировать не даёт — их просто пропускаем)
    for mid in range(before_id - 1, max(0, before_id - 1 - unbutton), -1):
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=BLANK_TEXT)
        except Exception:
            try:
                await bot.edit_message_reply_markup(chat_id=chat_id, message_id=mid, reply_markup=None)
            except Exception:
                pass


BLANK_TEXT = "\u3164"  # Hangul Filler — выглядит как пустое сообщение


async def retire_message(bot, chat_id: int, mid: int) -> None:
    """
    Убрать старое меню. Telegram даёт боту удалять сообщения только 48 часов,
    поэтому если удалить нельзя — убираем кнопки и делаем сообщение пустым
    (невидимый символ «ㅤ»: пустой текст Telegram не принимает).
    """
    try:
        await bot.delete_message(chat_id, mid)
        return
    except Exception:
        pass
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=BLANK_TEXT)
        return
    except Exception:
        pass
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=mid, reply_markup=None)
    except Exception:
        pass


async def drop_last_menu(bot, chat_id: int, keep: Optional[int] = None) -> None:
    mid = _pop_last_menu(chat_id)
    if mid and mid != keep:
        await retire_message(bot, chat_id, mid)


# сообщения, которые игрок написал в ходе операции (сумма, адрес и т.п.):
# chat_id -> [message_id]. Удаляются, как только игрок уходит в другое меню,
# отменяет операцию или завершает её — в чате не остаётся «мусора».
user_input_msgs: Dict[int, List[int]] = {}


def remember_user_input(chat_id: int, message_id: int) -> None:
    user_input_msgs.setdefault(chat_id, []).append(message_id)


async def drop_user_inputs(bot, chat_id: int) -> None:
    for mid in user_input_msgs.pop(chat_id, []):
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass


# неоплаченные счета на пополнение: chat_id -> message_id
# (убираем их, как только игрок уходит в другое меню или жмёт «Отмена»)
pending_invoices: Dict[int, int] = {}


async def drop_pending_invoice(bot, chat_id: int) -> None:
    mid = pending_invoices.pop(chat_id, None)
    if mid:
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass


async def delete_and_send_new(
    query,
    text: str,
    reply_markup=None,
    parse_mode=None,
    no_preview: bool = False,
):
    """
    Удаляет старое сообщение и отправляет новое.
    Используется для красивой навигации по меню.
    Заодно убирает неоплаченный счёт, если он висит в чате.
    """
    bot = query.message.get_bot()
    chat_id = query.message.chat_id
    try:
        await drop_pending_invoice(bot, chat_id)
        await drop_user_inputs(bot, chat_id)
    except Exception:
        pass
    msg_in = query.message
    # предыдущее меню (если нажали кнопку в более старом сообщении)
    await drop_last_menu(bot, chat_id, keep=msg_in.message_id)

    # 1) Обычное текстовое меню — просто меняем его на месте (без ограничения 48 часов)
    if getattr(msg_in, "text", None) and not getattr(msg_in, "invoice", None):
        try:
            edited = await msg_in.edit_text(
                text=text, reply_markup=reply_markup, parse_mode=parse_mode,
                link_preview_options=LinkPreviewOptions(is_disabled=True) if no_preview else None,
            )
            set_last_menu(chat_id, msg_in.message_id)
            return edited
        except Exception as e:
            if "not modified" in str(e).lower():
                set_last_menu(chat_id, msg_in.message_id)
                return msg_in
            # не получилось (например, слишком длинный текст) — удалим и пришлём новое

    # 2) Фото, счёт и т.п. — убираем старое сообщение (или прячем, если оно старше 48 ч)
    await retire_message(bot, chat_id, msg_in.message_id)

    # Отправляем новое сообщение и запоминаем его как текущее меню
    msg = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
        link_preview_options=LinkPreviewOptions(is_disabled=True) if no_preview else None,
    )
    set_last_menu(chat_id, msg.message_id)
    return msg


# -------------------- DB --------------------
# Путь к базе: на Render — постоянный диск (DB_PATH=/var/data/lev_game.db),
# локально — файл рядом с кодом.
DB_PATH = Path(os.getenv("DB_PATH") or (BASE_DIR / "lev_game.db"))
try:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not os.access(DB_PATH.parent, os.W_OK):
        raise PermissionError(DB_PATH.parent)
except Exception:
    # диска нет (например, бесплатный тариф Render) — работаем с файлом рядом с кодом
    DB_PATH = BASE_DIR / "lev_game.db"
os.environ["DB_PATH"] = str(DB_PATH)  # чтобы API Mini App использовал тот же файл


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS players (
          user_id INTEGER PRIMARY KEY,
          username TEXT,
          first_name TEXT,
          game_nick TEXT,
          saved_requisites TEXT,
          lev INTEGER DEFAULT 0,
          rating INTEGER DEFAULT 1000,
          wins INTEGER DEFAULT 0,
          losses INTEGER DEFAULT 0,
          draws INTEGER DEFAULT 0,
          last_match_json TEXT,
          matches_played INTEGER DEFAULT 0,
          team_id INTEGER,
          has_seen_welcome INTEGER DEFAULT 0,
          created_at INTEGER DEFAULT (strftime('%s','now')),
          stars_pending INTEGER DEFAULT 0  -- баланс выигранных звёзд (долг бота)
        );

        CREATE TABLE IF NOT EXISTS purchases (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          pack TEXT NOT NULL,
          lev INTEGER NOT NULL,
          amount INTEGER NOT NULL,
          currency TEXT NOT NULL,
          payload TEXT,
          telegram_charge_id TEXT,
          status TEXT NOT NULL,
          created_at INTEGER DEFAULT (strftime('%s','now')),
          paid_at INTEGER
        );

        -- заявки на вывод Lev
        CREATE TABLE IF NOT EXISTS withdraw_requests (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          lev INTEGER NOT NULL,
          external_address TEXT,
          status TEXT NOT NULL,
          created_at INTEGER DEFAULT (strftime('%s','now')),
          processed_at INTEGER,
          tx_id TEXT
        );

        -- заявки на вывод Telegram Stars
        CREATE TABLE IF NOT EXISTS star_withdraw_requests (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          stars INTEGER NOT NULL,
          requisites TEXT,
          status TEXT NOT NULL,          -- pending / paid / rejected
          created_at INTEGER DEFAULT (strftime('%s','now')),
          processed_at INTEGER,
          comment TEXT
        );

        CREATE TABLE IF NOT EXISTS teams (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT UNIQUE NOT NULL,
          creator_id INTEGER NOT NULL,
          wins INTEGER DEFAULT 0,
          losses INTEGER DEFAULT 0,
          tournament_points INTEGER DEFAULT 0,
          created_at INTEGER DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS team_members (
          team_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL,
          tournament_points INTEGER DEFAULT 0,
          joined_at INTEGER DEFAULT (strftime('%s','now')),
          PRIMARY KEY (team_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS tournament_solo (
          user_id INTEGER PRIMARY KEY,
          wins INTEGER DEFAULT 0,
          losses INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS tournament_team (
          team_id INTEGER PRIMARY KEY,
          wins INTEGER DEFAULT 0,
          losses INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS config (
          key TEXT PRIMARY KEY,
          value TEXT
        );

        CREATE TABLE IF NOT EXISTS ledger (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          currency TEXT NOT NULL,
          amount INTEGER NOT NULL,
          balance_after INTEGER,
          tx_type TEXT NOT NULL,
          ref_type TEXT,
          ref_id TEXT,
          note TEXT,
          created_at INTEGER DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS active_matches (
          match_id TEXT PRIMARY KEY,
          data_json TEXT NOT NULL,
          updated_at INTEGER DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS match_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          opponent_id INTEGER,
          opponent_nick TEXT,
          mode TEXT,
          mode_human TEXT,
          target INTEGER,
          stake INTEGER,
          you_score INTEGER DEFAULT 0,
          opp_score INTEGER DEFAULT 0,
          result TEXT,
          delta_lev INTEGER DEFAULT 0,
          played_at INTEGER DEFAULT (strftime('%s','now'))
        );
        """
    )
    # миграции для старой схемы (если ранее таблица уже была создана)
    for sql in [
        "ALTER TABLE players ADD COLUMN wins INTEGER DEFAULT 0",
        "ALTER TABLE players ADD COLUMN losses INTEGER DEFAULT 0",
        "ALTER TABLE players ADD COLUMN draws INTEGER DEFAULT 0",
        "ALTER TABLE players ADD COLUMN last_match_json TEXT",
        "ALTER TABLE players ADD COLUMN matches_played INTEGER DEFAULT 0",
        "ALTER TABLE players ADD COLUMN team_id INTEGER",
        "ALTER TABLE players ADD COLUMN has_seen_welcome INTEGER DEFAULT 0",
        "ALTER TABLE teams ADD COLUMN creator_id INTEGER DEFAULT 0",
        "ALTER TABLE teams ADD COLUMN tournament_points INTEGER DEFAULT 0",
        "ALTER TABLE team_members ADD COLUMN tournament_points INTEGER DEFAULT 0",
        "ALTER TABLE players ADD COLUMN stars_pending INTEGER DEFAULT 0",
        "CREATE INDEX IF NOT EXISTS idx_match_history_user ON match_history(user_id, played_at DESC)",
        "ALTER TABLE players ADD COLUMN stars_credit INTEGER DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN method TEXT",
        "ALTER TABLE withdraw_requests ADD COLUMN asset TEXT",
        "ALTER TABLE withdraw_requests ADD COLUMN crypto_amount TEXT",
        "ALTER TABLE withdraw_requests ADD COLUMN reject_reason TEXT",
    ]:
        try:
            cur.execute(sql)
        except sqlite3.OperationalError:
            pass
    for sql in [
        "CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_charge_id "
        "ON purchases(telegram_charge_id) "
        "WHERE telegram_charge_id IS NOT NULL AND telegram_charge_id != ''",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_payment_ref "
        "ON ledger(ref_type, ref_id) "
        "WHERE ref_type = 'payment' AND ref_id IS NOT NULL AND ref_id != ''",
    ]:
        try:
            cur.execute(sql)
        except sqlite3.OperationalError:
            pass
    ensure_wallets_table(conn)  # реквизиты для пополнения/вывода (+ перенос старых)
    conn.commit()
    conn.close()


def get_config(key: str, default: Optional[str] = None) -> Optional[str]:
    conn = db()
    row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_config(key: str, value: str) -> None:
    conn = db()
    conn.execute(
        "INSERT INTO config(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def ensure_player(u) -> None:
    conn = db()
    conn.execute(
        "INSERT OR IGNORE INTO players(user_id, username, first_name) VALUES(?,?,?)",
        (u.id, u.username or "", u.first_name or ""),
    )
    conn.execute(
        "UPDATE players SET username=?, first_name=? WHERE user_id=?",
        (u.username or "", u.first_name or "", u.id),
    )
    conn.commit()
    conn.close()


def get_player(uid: int):
    return db().execute("SELECT * FROM players WHERE user_id=?", (uid,)).fetchone()


def display_name(uid: int) -> str:
    row = get_player(uid)
    if not row:
        return f"user_{uid}"
    nick = None
    try:
        nick = row["game_nick"]
    except (KeyError, IndexError, TypeError):
        nick = None
    if nick:
        return str(nick)
    if row["username"]:
        return f"@{row['username']}"
    return row["first_name"] or f"user_{uid}"


# --------- Lev helpers ----------
def get_lev(uid: int) -> int:
    row = get_player(uid)
    return (row["lev"] if row else 0) or 0


def add_lev(uid: int, amt: int) -> None:
    conn = db()
    conn.execute("UPDATE players SET lev=COALESCE(lev,0)+? WHERE user_id=?", (amt, uid))
    conn.commit()
    conn.close()


def sub_lev_safe(uid: int, amt: int) -> bool:
    conn = db()
    row = conn.execute("SELECT lev FROM players WHERE user_id=?", (uid,)).fetchone()
    bal = (row["lev"] if row else 0) or 0
    if bal < amt:
        conn.close()
        return False
    conn.execute("UPDATE players SET lev=lev-? WHERE user_id=?", (amt, uid))
    conn.commit()
    conn.close()
    return True


# --------- Stars helpers ----------
def get_stars_pending(uid: int) -> int:
    """Баланс выигранных звёзд (долг бота перед игроком)."""
    row = get_player(uid)
    if not row:
        return 0
    try:
        return (row["stars_pending"] or 0) if "stars_pending" in row.keys() else 0
    except Exception:
        return 0


def add_stars_pending(uid: int, amt: int) -> None:
    """Увеличить баланс выигранных звёзд (долг бота перед игроком)."""
    if amt <= 0:
        return
    conn = db()
    conn.execute(
        "UPDATE players SET stars_pending=COALESCE(stars_pending,0)+? WHERE user_id=?",
        (amt, uid),
    )
    conn.commit()
    conn.close()


def sub_stars_pending_safe(uid: int, amt: int) -> bool:
    """Безопасно уменьшить баланс выигранных звёзд (для заявок на вывод)."""
    conn = db()
    row = conn.execute(
        "SELECT stars_pending FROM players WHERE user_id=?",
        (uid,),
    ).fetchone()
    bal = (row["stars_pending"] if row else 0) or 0
    if bal < amt:
        conn.close()
        return False
    conn.execute(
        "UPDATE players SET stars_pending=COALESCE(stars_pending,0)-? WHERE user_id=?",
        (amt, uid),
    )
    conn.commit()
    conn.close()
    return True


def reset_stars_pending(uid: int) -> None:
    """Полностью обнулить баланс выигранных звёзд (жёсткое действие админа)."""
    conn = db()
    conn.execute("UPDATE players SET stars_pending=0 WHERE user_id=?", (uid,))
    conn.commit()
    conn.close()


# -------------------- GAME CONSTANTS --------------------
GOAL_POINTS = [6, 9, 18]          # обычные матчи на Lev
STARS_GOAL_POINTS = [6, 8, 12]    # матчи на звёзды

STAR_STAKES = [1, 25, 50]         # ставки в звёздах
MATCHMAKING_TIMEOUT = 120
DEFAULT_STAKE_LEV = 25
MM_STAKES = [25, 100, 500, 1000]   # ставки матчмейкинга (очередь своя для каждой ставки)
BOT_ID = 0
TURN_TIMEOUT = 90.0  # 1.5 минуты

LEV_SCORING = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4}  # старая система очков (больше не используется)

# Новая система: игра на попадание.
# Телеграм-кубик 🏀 даёт 1–5; значения 4 и 5 — мяч в корзине.
HIT_VALUES = {4, 5}
GAME_TARGET = 1  # формат «на попадание» (поле target оставлено для совместимости)

# турнир
TOURNAMENT_DEADLINE_TS = int(time.mktime(time.strptime("2027-06-01", "%Y-%m-%d")))
TOURNAMENT_PRIZE_SOLO = "майка Prada"
TOURNAMENT_PRIZE_TEAM = "10000 тг Sta"


@dataclass
class Match:
    match_id: str
    mode: str            # "mm" | "friend" | "train" | "stars"
    target: int
    stake: int           # для Lev-матчей = Lev, для звёздных матчей = ставке в звёздах
    p1: int
    p2: Optional[int] = None
    score: Dict[int, int] = field(default_factory=dict)
    throws: Dict[int, int] = field(default_factory=dict)
    turn: Optional[int] = None
    started: bool = False
    created_at: float = field(default_factory=time.time)
    first_throw_done: Dict[int, bool] = field(default_factory=dict)
    last_turn_change_ts: float = field(default_factory=time.time)
    # кто попал и ждёт ответа соперника (None — никто)
    pending_hit: Optional[int] = None


class _MatchStore(dict):
    """Словарь матчей: когда начатый матч убирают (матч окончен любым способом) —
    возвращаем игрокам кнопку Mini App, спрятанную на время матча."""

    def pop(self, key, *default):
        m = super().pop(key, *default)
        if isinstance(m, Match) and m.started and APP is not None:
            for pid in (m.p1, m.p2):
                if pid and pid != BOT_ID:
                    try:
                        asyncio.get_running_loop().create_task(set_match_menu(APP.bot, pid, hidden=False))
                    except RuntimeError:
                        pass
        return m


async def clear_match_chat(bot, m: "Match", uid: int, result_mid: int) -> None:
    """Удалить у игрока все сообщения матча (броски, ходы, счёт) — от «Матч начат» до итогов."""
    start = (getattr(m, "start_msg", None) or {}).get(uid)
    if start:
        ids = list(range(start, result_mid))
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            try:
                await bot.delete_messages(uid, chunk)
            except Exception:  # noqa: BLE001
                for mid in chunk:
                    try:
                        await bot.delete_message(uid, mid)
                    except Exception:  # noqa: BLE001
                        pass
    set_last_menu(uid, result_mid)


async def set_match_menu(bot, uid: int, *, hidden: bool) -> None:
    """На время матча прячем кнопку Mini App в чате игрока (остаётся обычное меню команд)."""
    try:
        await bot.set_chat_menu_button(
            chat_id=uid, menu_button=MenuButtonCommands() if hidden else MenuButtonDefault()
        )
    except Exception as e:  # noqa: BLE001
        logging.warning("set_chat_menu_button failed for %s: %s", uid, e)


matches: Dict[str, Match] = _MatchStore()

# обычный матчмейкинг на Lev
mm_queue: Dict[int, List[str]] = {GAME_TARGET: [], 6: [], 9: [], 18: []}

# матчмейкинг на звёзды: ключ (stake:target) -> список матчей
stars_queue: Dict[str, List[str]] = {}
# оплаты матчей на звёзды: mid -> set(user_id, которые уже оплатили)
stars_match_payments: Dict[str, set[int]] = {}
# кредит звёзд (когда матч не состоялся, но оплата прошла): user_id -> stars
stars_credit: Dict[int, int] = defaultdict(int)

# token -> {"creator_id": int, "target": int, "stake": int, "match_id": str}
invites: Dict[str, Dict[str, int]] = {}
# закрытые приглашения: token -> почему ссылка больше не работает (для того, кто перейдёт по ней)
invite_closed: Dict[str, str] = {}
rematch_offers: Dict[str, Dict] = {}               # token -> {from,to,target,stake,mode}
team_invites: Dict[str, int] = {}                  # token -> team_id

# -------------------- NAV: BACK STACK --------------------
MENU_STACK_KEY = "menu_stack"

def push_menu(context: ContextTypes.DEFAULT_TYPE, cb: str) -> None:
    """
    Запоминаем текущий экран (callback_data) в стек.
    Добавляй это ТОЛЬКО в меню-экранах (play_menu, money_menu, stars_money_menu и т.д.)
    """
    stack = context.user_data.setdefault(MENU_STACK_KEY, [])
    if not stack or stack[-1] != cb:
        stack.append(cb)


def pop_menu(context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    """
    Убираем текущий экран и возвращаем предыдущий.
    Если предыдущего нет — вернём None.
    """
    stack = context.user_data.get(MENU_STACK_KEY, [])
    if len(stack) <= 1:
        return None
    stack.pop()
    return stack[-1]


def back_kb() -> InlineKeyboardMarkup:
    """
    Универсальная кнопка "назад на шаг".
    """
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Вернуться назад", callback_data="back")]]
    )


def main_menu_kb() -> InlineKeyboardMarkup:
    """
    Кнопка возврата в главное меню.
    """
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]
    )


async def dispatch_menu_like_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Диспетчер меню-экранов.
    ВАЖНО: здесь должны быть только МЕНЮ (НЕ игра: throw/goal/invite и т.д.)
    """
    q = update.callback_query
    data = q.data

    if data == "play_menu":
        return await play_menu(update, context)
    if data == "tournaments_menu":
        return await tournaments_menu(update, context)
    if data == "money_menu":
        return await money_menu(update, context)
    if data == "stars_money_menu":
        return await stars_money_menu(update, context)
    if data == "profile":
        return await profile_btn(update, context)
    if data == "team_menu":
        return await team_menu(update, context)

    # fallback — если не нашли экран
    try:
        await q.edit_message_text("Главное меню:", reply_markup=main_menu(q.from_user.id))
    except Exception:
        await q.message.reply_text("Главное меню:", reply_markup=main_menu(q.from_user.id))


async def back_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Обработчик callback_data="back" — шаг назад по стеку меню.
    """
    q = update.callback_query
    await q.answer()

    prev = pop_menu(context)

    if not prev:
        # если возвращаться некуда — покажем главное меню
        try:
            await q.edit_message_text("Главное меню:", reply_markup=main_menu(q.from_user.id))
        except Exception:
            await q.message.reply_text("Главное меню:", reply_markup=main_menu(q.from_user.id))
        return

    # подменяем data на "предыдущий экран" и вызываем диспетчер
    q.data = prev
    await dispatch_menu_like_callback(update, context)
# -------------------- UI / HELPERS --------------------
def has_pending_withdraw(uid: int) -> Optional[int]:
    row = db().execute(
        "SELECT id FROM withdraw_requests WHERE user_id=? AND status='pending' "
        "ORDER BY id DESC LIMIT 1",
        (uid,),
    ).fetchone()
    return row["id"] if row else None


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Вернуться назад", callback_data="back")]]
    )
MENU_STACK_KEY = "menu_stack"          # стек экранов (callback_data)
MENU_MSGS_KEY = "menu_message_ids"     # какие сообщения можно удалять как "меню"

def push_menu(context: ContextTypes.DEFAULT_TYPE, cb: str) -> None:
    stack = context.user_data.setdefault(MENU_STACK_KEY, [])
    if not stack or stack[-1] != cb:
        stack.append(cb)

def pop_menu(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    stack = context.user_data.get(MENU_STACK_KEY, [])
    if len(stack) <= 1:
        return None
    stack.pop()              # убрать текущий
    return stack[-1]         # вернуться к предыдущему


# -------------------- КРИПТО-РЕКВИЗИТЫ --------------------
# Тип -> (подпись кнопки, префикс в сохранённой строке)
REQ_TYPES = {
    "trc20": ("💵 USDT · TRC20 (Tron)", "USDT-TRC20"),
    "ton": ("💎 GRAM (TON) · свой кошелёк", "TON"),
    "cryptobot": ("🤖 Аккаунт @CryptoBot", "CRYPTOBOT"),
}
CRYPTO_REQ_PREFIXES = tuple(f"{pref}:" for _lbl, pref in REQ_TYPES.values())
# По правилам Telegram крипта в ботах — только в сети GRAM (TON). TRC20 оставлен
# в REQ_TYPES лишь для чтения старых данных, в меню его больше нет.
ACTIVE_REQ_TYPES = ("ton", "cryptobot")

_TRC20_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")
_TON_FRIENDLY_RE = re.compile(r"^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$")
_TON_RAW_RE = re.compile(r"^-?\d+:[0-9a-fA-F]{64}$")


def valid_crypto_address(req_type: str, addr: str) -> bool:
    addr = addr.strip()
    if req_type == "trc20":
        return bool(_TRC20_RE.match(addr))
    if req_type == "ton":
        return bool(_TON_FRIENDLY_RE.match(addr) or _TON_RAW_RE.match(addr))
    return False


def is_crypto_requisites(text: Optional[str]) -> bool:
    return bool(text) and text.startswith(CRYPTO_REQ_PREFIXES)


# -------- Реквизиты игрока: для пополнения и для вывода --------
# Хранятся в таблице player_wallets (её же читает и меняет Mini App).
# purpose: "deposit" (кошельки, с которых игрок платит) | "withdraw" (куда выводить)
# method:  "ton" | "trc20" | "cryptobot" (cryptobot — только для вывода)
WALLET_METHODS = {
    "deposit": (),                     # пополнение — только звёздами, кошельки не нужны
    "withdraw": ("ton", "cryptobot"),  # вывод звёздами отключён (невыгодно: ⭐ дороже, чем приносят)
}
_TG_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


def norm_tg_username(value: Optional[str]) -> Optional[str]:
    """«@name», «name», «t.me/name» → «@name»; иначе None."""
    v = (value or "").strip()
    for pref in ("https://t.me/", "http://t.me/", "t.me/"):
        if v.lower().startswith(pref):
            v = v[len(pref):]
    v = v.lstrip("@").strip("/")
    return f"@{v}" if _TG_USERNAME_RE.match(v) else None


def stars_destination(uid: int, username: Optional[str]) -> Optional[str]:
    """Куда выводить звёзды: аккаунт из реквизитов, иначе свой @username."""
    return get_wallets(uid, "withdraw").get("stars") or (f"@{username}" if username else None)
METHOD_PREFIX = {m: REQ_TYPES[m][1] for m in REQ_TYPES}  # ton -> "TON", trc20 -> "USDT-TRC20", ...


def ensure_wallets_table(conn=None) -> None:
    own = conn is None
    conn = conn or db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS player_wallets (
          user_id INTEGER NOT NULL,
          purpose TEXT NOT NULL,
          method TEXT NOT NULL,
          value TEXT NOT NULL,
          updated_at INTEGER DEFAULT (strftime('%s','now')),
          PRIMARY KEY (user_id, purpose, method)
        )
        """
    )
    # перенос старых реквизитов (одно поле saved_requisites) в новую таблицу
    rows = conn.execute(
        "SELECT user_id, saved_requisites FROM players WHERE saved_requisites IS NOT NULL"
    ).fetchall()
    for r in rows:
        saved = r["saved_requisites"] or ""
        for m, pref in METHOD_PREFIX.items():
            if saved.startswith(pref + ":"):
                conn.execute(
                    "INSERT OR IGNORE INTO player_wallets(user_id,purpose,method,value) VALUES(?,?,?,?)",
                    (r["user_id"], "withdraw", m, saved[len(pref) + 1:].strip()),
                )
    if own:
        conn.commit()
        conn.close()


def get_wallets(uid: int, purpose: str = "withdraw") -> Dict[str, str]:
    """Реквизиты игрока: {"ton": "UQ…", "trc20": "T…", "cryptobot": "tg_id …"}."""
    conn = db()
    try:
        rows = conn.execute(
            "SELECT method, value FROM player_wallets WHERE user_id=? AND purpose=?",
            (uid, purpose),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    order = WALLET_METHODS.get(purpose, ())
    found = {r["method"]: r["value"] for r in rows}
    return {m: found[m] for m in order if m in found}


def _sync_saved_requisites(conn, uid: int) -> None:
    """Старое поле saved_requisites = первый реквизит для вывода (для совместимости)."""
    rows = conn.execute(
        "SELECT method, value FROM player_wallets WHERE user_id=? AND purpose='withdraw'", (uid,)
    ).fetchall()
    found = {r["method"]: r["value"] for r in rows}
    for m in ("cryptobot", "ton"):
        if m in found:
            conn.execute(
                "UPDATE players SET saved_requisites=? WHERE user_id=?",
                (f"{METHOD_PREFIX[m]}: {found[m]}", uid),
            )
            return
    conn.execute("UPDATE players SET saved_requisites=NULL WHERE user_id=?", (uid,))


def set_wallet(uid: int, purpose: str, method: str, value: Optional[str]) -> None:
    """Сохранить (или удалить, если value пустое) реквизит."""
    conn = db()
    ensure_wallets_table(conn)
    if value:
        conn.execute(
            "INSERT INTO player_wallets(user_id,purpose,method,value,updated_at) "
            "VALUES(?,?,?,?,strftime('%s','now')) "
            "ON CONFLICT(user_id,purpose,method) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (uid, purpose, method, value.strip()),
        )
    else:
        conn.execute(
            "DELETE FROM player_wallets WHERE user_id=? AND purpose=? AND method=?",
            (uid, purpose, method),
        )
    _sync_saved_requisites(conn, uid)
    conn.commit()
    conn.close()


def cryptobot_value(u) -> str:
    who = f"@{u.username}" if getattr(u, "username", None) else "без username"
    return f"tg_id {u.id} ({who})"


def get_requisites(uid: int) -> Optional[str]:
    """Сохранённые крипто-реквизиты игрока (старые СБП/КАРТА не считаются)."""
    conn = db()
    row = conn.execute(
        "SELECT saved_requisites FROM players WHERE user_id=?",
        (uid,),
    ).fetchone()
    conn.close()
    saved = row["saved_requisites"] if row else None
    return saved if is_crypto_requisites(saved) else None


def has_requisites(uid: int) -> bool:
    """Есть ли у игрока хотя бы один реквизит для вывода."""
    return bool(get_wallets(uid, "withdraw")) or get_requisites(uid) is not None


def requisites_webapp_btn(tab: str = "withdraw", label: str = "🔐 Реквизиты") -> Optional[InlineKeyboardButton]:
    if not MINIAPP_URL:
        return None
    return InlineKeyboardButton(label, web_app=WebAppInfo(url=f"{MINIAPP_URL}/requisites?tab={tab}"))


def requisites_type_kb(cancel_cb: str = "menu") -> InlineKeyboardMarkup:
    rows = []
    wa = requisites_webapp_btn("withdraw", "🔐 Указать реквизиты в Mini App")
    if wa:
        # адреса TON / USDT указываются в Mini App, в чате — только быстрый вариант CryptoBot
        rows.append([wa])
        rows.append([InlineKeyboardButton(REQ_TYPES["cryptobot"][0], callback_data="req_type:cryptobot")])
    else:
        # без Mini App (запуск на Mac без MINIAPP_URL) — все варианты прямо в чате
        rows += [
            [InlineKeyboardButton(REQ_TYPES[t][0], callback_data=f"req_type:{t}")]
            for t in ACTIVE_REQ_TYPES
        ]
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data=cancel_cb)])
    return InlineKeyboardMarkup(rows)


def need_requisites_text(reason: str) -> str:
    return (
        f"‼️ {reason}\n\n"
        "Укажи кошелёк GRAM (TON) в Mini App — или просто подключи "
        "свой аккаунт @CryptoBot (без адреса)."
    )


def is_admin(uid: int) -> bool:
    return bool(ADMIN_ID and uid == ADMIN_ID)


def wd_chat_id() -> int:
    """Куда присылать заявки на вывод: отдельный чат (/setwdchat в группе) или личка админа."""
    v = get_config("wd_chat_id") or os.getenv("WD_CHAT_ID", "")
    try:
        return int(v) if v else ADMIN_ID
    except ValueError:
        return ADMIN_ID


async def cmd_addlev(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/addlev 1000 — начислить себе; /addlev 1000 <user_id> — игроку; минус списывает (только админ)."""
    u = update.effective_user
    if not u or not is_admin(u.id):
        return
    args = context.args or []
    try:
        amount = int(args[0])
        target = int(args[1]) if len(args) > 1 else u.id
    except (IndexError, ValueError):
        return await update.message.reply_text(
            "Использование:\n/addlev 1000 — себе\n/addlev 1000 123456789 — игроку по id\n/addlev -500 — списать"
        )
    if target == u.id:
        ensure_player(u)  # после очистки базы (деплой на Render) записи игрока может не быть
    else:
        conn = db()
        exists = conn.execute("SELECT 1 FROM players WHERE user_id=?", (target,)).fetchone()
        conn.close()
        if not exists:
            return await update.message.reply_text(
                f"Игрок {target} не найден. Он должен хотя бы раз нажать /start в боте."
            )
    if amount >= 0:
        add_lev(target, amount)
    elif not sub_lev_safe(target, -amount):
        return await update.message.reply_text(f"Нельзя списать: на балансе {get_lev(target)} Lev.")
    await update.message.reply_text(f"✅ Готово. Баланс {target}: {get_lev(target)} Lev")


def support_link() -> str:
    """Ссылка на чат поддержки: /setsupport <ссылка> или SUPPORT_LINK на Render."""
    link = (get_config("support_link") or os.getenv("SUPPORT_LINK", "")).strip()
    return link or f"https://t.me/{SUPPORT_USERNAME}"


def support_url_btn(label: str = "💬 Написать в поддержку") -> InlineKeyboardButton:
    return InlineKeyboardButton(label, url=support_link())


async def cmd_setsupport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setsupport https://t.me/... — куда кнопка «Поддержка» переносит игрока (только админ)."""
    u = update.effective_user
    if not u or not is_admin(u.id):
        return
    link = (context.args[0] if context.args else "").strip()
    if link.startswith("@"):
        link = f"https://t.me/{link[1:]}"
    if link.startswith("http://t.me/"):
        link = "https://" + link[len("http://"):]
    if not link.startswith("https://t.me/"):
        return await update.message.reply_text(
            f"Сейчас поддержка: {support_link()}\n\n"
            "Использование: /setsupport https://t.me/ссылка_на_чат (или @username)"
        )
    set_config("support_link", link)
    await update.message.reply_text(f"✅ Кнопка «Поддержка» теперь ведёт сюда: {link}")


ADMIN_GROUP_COMMANDS = {
    "/addlev", "/setrate", "/rates", "/setfee", "/wlist", "/wapprove", "/wreject",
    "/starslist", "/backup", "/setsupport", "/setwdchat", "/setadminchat", "/kassa",
    "/wdone", "/wcancel", "/autorate", "/kurs",
}


def admin_chat_id() -> int:
    """Отдельный чат для админ-команд (/setadminchat в группе или ADMIN_CHAT_ID на Render)."""
    v = get_config("admin_chat_id") or os.getenv("ADMIN_CHAT_ID", "")
    try:
        return int(v) if v else 0
    except ValueError:
        return 0


WD_OPEN_STATUSES = ("pending", "processing", "disputed", "paid")


async def cmd_wdone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/wdone <id> — заявка выплачена: статус «выполнена», Lev остаются списанными."""
    if not is_admin(update.effective_user.id):
        return
    try:
        wid = int(context.args[0])
    except (IndexError, ValueError):
        return await update.message.reply_text("Пример: /wdone 12 — отметить заявку #12 выплаченной")
    conn = db()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    conn.close()
    if not row:
        return await update.message.reply_text(f"Заявка #{wid} не найдена.")
    if row["status"] == "rejected":
        return await update.message.reply_text(
            f"Заявка #{wid} уже отменена, Lev возвращены игроку. Если всё же выплатил — спиши Lev: "
            f"/addlev -{row['lev']} {row['user_id']}"
        )
    _wd_set_status(wid, "paid", tx=row["tx_id"] or "manual", from_statuses=WD_OPEN_STATUSES)
    try:
        await context.bot.send_message(
            row["user_id"],
            f"✅ Заявка #{wid} выполнена: {row['crypto_amount']} {row['asset']}. Спасибо, что играешь в LEWIN!",
        )
    except Exception:  # noqa: BLE001
        pass
    await update.message.reply_text(
        f"✅ Заявка #{wid} — выполнена. Lev ({row['lev']}) остаются списанными, игрок уведомлён."
    )


async def cmd_wcancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/wcancel <id> [причина] — отменить заявку и вернуть Lev игроку."""
    if not is_admin(update.effective_user.id):
        return
    try:
        wid = int(context.args[0])
    except (IndexError, ValueError):
        return await update.message.reply_text("Пример: /wcancel 12 — отменить заявку #12 и вернуть Lev")
    reason = " ".join(context.args[1:])[:200] or "Отменено поддержкой"
    conn = db()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    conn.close()
    if not row:
        return await update.message.reply_text(f"Заявка #{wid} не найдена.")
    if row["status"] == "rejected":
        return await update.message.reply_text(f"Заявка #{wid} уже отменена, Lev уже возвращены.")
    if not _wd_set_status(wid, "rejected", reason=reason, refund_to=(row["user_id"], row["lev"]),
                          from_statuses=WD_OPEN_STATUSES):
        return await update.message.reply_text("Не удалось изменить статус, попробуй ещё раз.")
    try:
        await context.bot.send_message(
            row["user_id"],
            f"↩️ Заявка #{wid} отменена. {row['lev']} Lev возвращены на баланс.",
        )
    except Exception:  # noqa: BLE001
        pass
    await update.message.reply_text(
        f"❌ Заявка #{wid} отменена. {row['lev']} Lev возвращены игроку. Баланс игрока: {get_lev(row['user_id'])} Lev"
    )


async def cmd_kassa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/kassa — баланс приложения Crypto Pay; /kassa 5 — счёт на пополнение кассы 5 GRAM (только админ)."""
    u = update.effective_user
    if not u or not is_admin(u.id):
        return
    if not CRYPTO_PAY_TOKEN:
        return await update.message.reply_text("CRYPTO_PAY_TOKEN не задан на Render.")
    net = "тестовая сеть (@CryptoTestnetBot)" if "testnet" in CRYPTO_PAY_API else "основная сеть (@CryptoBot)"
    if context.args:
        try:
            amount = float(context.args[0].replace(",", "."))
            assert amount > 0
        except (ValueError, AssertionError):
            return await update.message.reply_text("Пример: /kassa 5 — пополнить кассу на 5 GRAM")
        try:
            inv = await crypto_pay_call(
                "createInvoice",
                {"asset": "TON", "amount": f"{amount:g}", "description": "Пополнение кассы LEWIN (выплаты игрокам)",
                 "payload": "kassa", "expires_in": 3600},
            )
        except Exception as e:  # noqa: BLE001
            return await update.message.reply_text(f"Не удалось создать счёт: {e}"[:300])
        url = inv.get("bot_invoice_url") or inv.get("pay_url")
        return await update.message.reply_text(
            f"🧾 Счёт на пополнение кассы: {amount:g} GRAM ({net}).\n"
            "Оплати его со своего кошелька в CryptoBot — деньги лягут на баланс приложения, "
            "и бот сможет выплачивать игрокам.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"💎 Оплатить {amount:g} GRAM", url=url)]]),
        )
    try:
        bal = await crypto_pay_call("getBalance", {})
    except Exception as e:  # noqa: BLE001
        return await update.message.reply_text(f"Не удалось получить баланс: {e}"[:300])
    lines = [
        f"• {b.get('currency_code')}: {b.get('available')}"
        for b in bal if float(b.get("available") or 0) > 0 or b.get("currency_code") in ("TON", "GRAM")
    ]
    await update.message.reply_text(
        f"💼 Касса Crypto Pay — {net}\n" + ("\n".join(lines) or "пусто")
        + "\n\nПополнить: /kassa 5 (сумма в GRAM)"
    )


async def cmd_setadminchat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setadminchat — в группе: здесь можно писать админ-команды (/addlev, /setrate…)."""
    u, chat = update.effective_user, update.effective_chat
    if not u or not is_admin(u.id):
        return await update.message.reply_text(
            f"⛔ Команда только для админа бота.\nТвой id: {u.id if u else '—'}"
        )
    set_config("admin_chat_id", str(chat.id))
    await update.message.reply_text(
        "✅ Этот чат подключён для админ-команд.\n"
        "Здесь работают: " + ", ".join(sorted(ADMIN_GROUP_COMMANDS)) + "\n"
        f"ID чата (для ADMIN_CHAT_ID на Render): <code>{chat.id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def private_command_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """В личке с ботом работает только /start: любые другие команды молча удаляем
    (админ-команды пишутся в отдельном чате «LEWIN бот команды»)."""
    msg = update.effective_message
    cmd = ((((msg.text or "") if msg else "").split() or [""])[0]).split("@")[0].lower()
    if cmd == "/start" and active_match_for(update.effective_user.id):
        try:
            await msg.delete()  # во время матча /start ничего не открывает
        except Exception:  # noqa: BLE001
            pass
        raise ApplicationHandlerStop
    if cmd == "/start":
        await set_match_menu(context.bot, update.effective_user.id, hidden=False)
        try:
            await drop_wd_paid_msgs(context.bot, update.effective_user.id)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        await msg.delete()
    except Exception:
        pass
    raise ApplicationHandlerStop


async def delete_stray_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Стикеры, фото и прочее в личке вне операций — убираем."""
    try:
        await update.effective_message.delete()
    except Exception:
        pass


async def ignore_group_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """В группах бот молчит. Исключения: /setwdchat, /setadminchat и админ-команды
    в чате админ-команд (только от админа)."""
    msg = update.effective_message
    text = (msg.text or "") if msg else ""
    cmd = ((text.split() or [""])[0]).split("@")[0].lower()
    if cmd in ("/setwdchat", "/setadminchat"):
        return
    u = update.effective_user
    # если чат команд не задан (например, база очистилась при деплое) — админ может писать
    # команды в любой группе с ботом; если задан — только там
    if cmd in ADMIN_GROUP_COMMANDS and u and is_admin(u.id):
        if not admin_chat_id() or update.effective_chat.id == admin_chat_id():
            return
        # админ пишет команду не в том чате — подскажем, а не молчим
        try:
            await msg.reply_text(
                "⚠️ Этот чат не подключён для админ-команд.\n"
                f"ID этого чата: <code>{update.effective_chat.id}</code>\n"
                f"Сейчас подключён: <code>{admin_chat_id()}</code>\n"
                "Напиши здесь /setadminchat или поправь ADMIN_CHAT_ID на Render.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:  # noqa: BLE001
            pass
    raise ApplicationHandlerStop


async def send_wd_notice(bot, text: str, reply_markup=None) -> None:
    """Заявка на вывод → в чат заявок; если не вышло (бота нет в группе, группа
    стала супергруппой и сменила id) — в личку админу, чтобы заявка не потерялась."""
    chat = wd_chat_id()
    if not chat:
        return
    try:
        await bot.send_message(chat, text, reply_markup=reply_markup)
        return
    except Exception as e:  # noqa: BLE001
        new_id = getattr(e, "new_chat_id", None)  # ChatMigrated: группа → супергруппа
        if new_id:
            set_config("wd_chat_id", str(new_id))
            try:
                await bot.send_message(new_id, text, reply_markup=reply_markup)
                return
            except Exception as e2:  # noqa: BLE001
                e = e2
        print(f"[wd-notice] не удалось отправить в {chat}: {e!r}")
    if ADMIN_ID and chat != ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                "⚠️ Не удалось отправить заявку в чат заявок — проверь, что бот в группе, "
                "и повтори /setwdchat там.\n\n" + text,
                reply_markup=reply_markup,
            )
        except Exception:  # noqa: BLE001
            pass


async def cmd_setwdchat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setwdchat — отправить в группе: все заявки на вывод будут приходить сюда.
    /setwdchat off — снова в личку админу."""
    u, chat = update.effective_user, update.effective_chat
    if not u or not is_admin(u.id):
        # подсказка, почему не сработало (анонимный админ группы / не тот ADMIN_ID)
        return await update.message.reply_text(
            f"⛔ Команда только для админа бота.\nТвой id: {u.id if u else '—'}\n"
            "Если ты админ — проверь ADMIN_ID на Render и выключи «Анонимность» в правах группы."
        )
    if context.args and context.args[0].lower() in ("off", "me", "0"):
        set_config("wd_chat_id", "")
        return await update.message.reply_text("✅ Заявки на вывод снова приходят тебе в личку.")
    set_config("wd_chat_id", str(chat.id))
    where = "в этот чат" if chat.type != "private" else "тебе в личку"
    await update.message.reply_text(
        f"✅ Готово! Все новые заявки на вывод будут приходить {where}.\n"
        "Нажимать кнопки «Выплатить / Отклонить» можешь только ты.\n"
        "Вернуть в личку: /setwdchat off\n\n"
        f"ID чата (для WD_CHAT_ID на Render): <code>{chat.id}</code>",
        parse_mode=ParseMode.HTML,
    )


def valid_requisites(text: str) -> bool:
    """Совместимость: валидны только крипто-реквизиты."""
    return is_crypto_requisites(text.strip())


def withdraw_status_ru(code: str) -> str:
    return {
        "pending": "ожидает",
        "processing": "отправляется",
        "paid": "выполнена",
        "rejected": "отклонена",
        "disputed": "на проверке (игрок: не пришло)",
    }.get(code, code)


# -------------------- TEAMS HELPERS --------------------
def get_user_team(uid: int):
    row = db().execute(
        "SELECT t.* FROM teams t "
        "JOIN players p ON p.team_id=t.id WHERE p.user_id=?",
        (uid,),
    ).fetchone()
    return row


def get_team_members(team_id: int):
    return db().execute(
        "SELECT p.user_id, p.username, p.first_name, p.wins, p.losses "
        "FROM team_members tm "
        "JOIN players p ON p.user_id=tm.user_id "
        "WHERE tm.team_id=? ORDER BY tm.joined_at",
        (team_id,),
    ).fetchall()


# -------------------- TOURNAMENT HELPERS --------------------
async def check_tournaments_maybe_finish(context: ContextTypes.DEFAULT_TYPE):
    now = int(time.time())
    if now < TOURNAMENT_DEADLINE_TS:
        return
    if get_config("tournament_finished", "0") == "1":
        return

    conn = db()
    top = conn.execute(
        "SELECT ts.user_id, p.username, p.first_name, p.game_nick, ts.wins, ts.losses "
        "FROM tournament_solo ts JOIN players p ON p.user_id = ts.user_id "
        "WHERE ts.wins > 0 OR ts.losses > 0 "
        "ORDER BY ts.wins DESC, ts.losses ASC LIMIT 3"
    ).fetchall()
    conn.close()

    winners = [
        {
            "user_id": r["user_id"],
            "username": r["username"],
            "first_name": r["first_name"],
            "game_nick": r["game_nick"],
            "wins": r["wins"],
            "losses": r["losses"],
            "points": r["wins"] * 3,
        }
        for r in top
    ]
    # результаты сохраняем — их показывает Mini App после окончания турнира
    set_config("tournament_result", json.dumps(winners, ensure_ascii=False))

    if ADMIN_ID and winners:
        places = "\n".join(
            f"{i}. {display_name(w['user_id'])} (id={w['user_id']}) — {w['wins']} побед"
            for i, w in enumerate(winners, start=1)
        )
        try:
            await context.bot.send_message(
                ADMIN_ID,
                f"🏆 Турнир завершён!\n{places}\n\nПриз победителю: {TOURNAMENT_PRIZE_SOLO}",
            )
        except Exception:
            pass

    # очистить таблицы турнира
    conn = db()
    conn.execute("DELETE FROM tournament_solo")
    conn.execute("DELETE FROM tournament_team")
    conn.commit()
    conn.close()
    set_config("tournament_finished", "1")


def inc_player_matches(uid: int):
    conn = db()
    conn.execute(
        "UPDATE players SET matches_played=COALESCE(matches_played,0)+1 WHERE user_id=?",
        (uid,),
    )
    conn.commit()
    conn.close()


def maybe_send_timeout_reminder(uid: int, context: ContextTypes.DEFAULT_TYPE):
    row = get_player(uid)
    if not row:
        return
    mp = row["matches_played"] or 0
    if mp > 0 and mp % 2 == 0:
        asyncio.create_task(
            context.bot.send_message(
                uid,
                "⏱ Напоминание: на каждый ход даётся 1.5 минуты. "
                "Если не успеешь сделать бросок — техническое поражение по времени.",
                reply_markup=back_to_main_kb(),
            )
        )


# -------------------- MAIN MENU / UI --------------------
def main_menu(uid: int) -> InlineKeyboardMarkup:
    kb = [
        [InlineKeyboardButton("👤 Профиль", callback_data="profile")],
        [InlineKeyboardButton("▶️ Играть", callback_data="play_menu")],
        [
            InlineKeyboardButton("🏆 Таблица турнира", web_app=WebAppInfo(url=f"{MINIAPP_URL}/tournaments"))
            if MINIAPP_URL
            else InlineKeyboardButton("🏆 Таблица турнира", callback_data="tournaments_menu")
        ],
    ]
    
    kb.extend([
        [
            InlineKeyboardButton("💸 Пополнить", callback_data="shop"),
            InlineKeyboardButton("🏦 Вывести", callback_data="withdraw_menu"),
        ],
        [InlineKeyboardButton("💱 Курс", callback_data="rates_menu"),
         requisites_webapp_btn("withdraw") or InlineKeyboardButton("🔐 Реквизиты", callback_data="requisites_menu")],
    ])
    # старые выигранные звёзды (долг бота) — кнопка видна, только пока есть что выводить
    if get_stars_pending(uid) > 0:
        kb.append([InlineKeyboardButton("⭐ Вывод Stars", callback_data="stars_money_menu")])
    kb.extend([
        [InlineKeyboardButton("📜 Правила", callback_data="rules_btn")],
        [support_url_btn("🛟 Поддержка")],
    ])
    
    # «Статистика» — внутри профиля, рейтинг = турнир (отдельных кнопок нет)
    return InlineKeyboardMarkup(kb)

async def stars_money_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Меню для звёзд: вывод + история.
    """
    q = update.callback_query
    await q.answer()
    
    push_menu(context, "stars_money_menu")
    
    uid = q.from_user.id
    stars_pending = get_stars_pending(uid)

    text = (
        f"⭐ Выигранные звёзды (долг бота): {stars_pending}\n\n"
        "Чтобы вывести звёзды, можно использовать кнопку ниже.\n"
        "⚠️ Перед выводом укажи реквизиты для GRAM (TON) в «🔐 Реквизиты»."
    )

    kb = [
        [InlineKeyboardButton("⭐ Вывести Stars", callback_data="stars_withdraw_btn")],
        [InlineKeyboardButton("📜 История вывода Stars", callback_data="stars_withdraw_history")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ]

    markup = InlineKeyboardMarkup(kb)
    
    await delete_and_send_new(q, text, reply_markup=markup, parse_mode=ParseMode.HTML)

async def lev_purchases_history_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Кнопка '🧾 История покупок Lev'
    """
    q = update.callback_query
    await q.answer()

    rows = db().execute(
        "SELECT id, lev, amount, currency, status "
        "FROM purchases "
        "WHERE user_id=? ORDER BY id DESC LIMIT 20",
        (q.from_user.id,),
    ).fetchall()

    if not rows:
        return await delete_and_send_new(
            q,
            "История покупок Lev пуста.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )

    lines = ["🧾 История покупок Lev:"]
    for r in rows:
        if r["currency"] == "RUB":
            price = r["amount"] / 100.0
            price_str = f"{price:.2f} ₽"
        elif r["currency"] == "XTR":
            price_str = f"{r['amount']} ⭐"
        elif r["currency"] in ("USDT", "TON"):
            price_str = f"{r['amount'] / 100.0:g} {r['currency']}"
        else:
            price_str = f"{r['amount']} {r['currency']}"

        status_ru = {
            "paid": "оплачено",
            "pending": "в обработке",
            "failed": "ошибка",
        }.get(r["status"], r["status"])

        lines.append(
            f"#{r['id']}: {r['lev']} Lev — {price_str} — {status_ru}"
        )

    await delete_and_send_new(
        q,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
    )



def goals_menu(mode: str) -> InlineKeyboardMarkup:
    """Кнопка старта матча. Игра идёт на попадание, выбора очков больше нет."""
    rows = [[InlineKeyboardButton("🏀 Начать матч", callback_data=f"goal:{mode}:{GAME_TARGET}")]]
    rows.append([InlineKeyboardButton("🏠 В главное меню", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def play_controls(mid: str, *, first: bool) -> InlineKeyboardMarkup:
    label = "Сделать бросок" if first else "Ещё бросок"
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🏀 {label}", callback_data=f"throw:{mid}")]]
    )


def end_controls(mid: str, *, draw: bool) -> InlineKeyboardMarkup:
    if draw:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔁 Взять реванш", callback_data=f"rematch_offer:{mid}")],
                [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔁 Сыграть ещё раз", callback_data=f"rematch_offer:{mid}")],
            [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")]
        ]
    )


def pretty_mode(m: str) -> str:
    return {
        "mm": "Матчмейкинг",
        "friend": "Дуэль с другом",
        "train": "Тренировка",
        "stars": "Дуэль на звёзды",
    }.get(m, m)


# -------------------- SHOP --------------------
PACKS = {
    "small": ("Малый пак (100 Lev)", 100, 99),
    "medium": ("Средний пак (300 Lev)", 300, 249),
    "large": ("Большой пак (700 Lev)", 700, 499),
}


# -------------------- WITHDRAW CONSTANTS --------------------
WITHDRAW_MIN = 100          # Lev
STARS_WITHDRAW_MIN = 1      # минимальное количество Stars для заявки

WITHDRAW_NOTE = (
    "⭐ Пополнение — Telegram Stars. 💎 Вывод — GRAM (TON). Реквизиты для вывода:\n"
    "1) Кошелёк в сети TON — адрес начинается с UQ или EQ\n"
    "2) Аккаунт @CryptoBot — выплата прямо на твой Telegram\n\n"
    "⚠️ Проверь адрес и сеть: перевод на неверный адрес вернуть нельзя."
)


# -------------------- PROFILE & CHAMPIONS --------------------
async def profile_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    
    push_menu(context, "profile")

    row = get_player(q.from_user.id)
    if not row:
        ensure_player(q.from_user)
        row = get_player(q.from_user.id)

    uid = q.from_user.id
    wins = row["wins"] or 0
    losses = row["losses"] or 0

    # статистика Lev по истории матчей
    conn = db()
    try:
        st = conn.execute(
            "SELECT "
            "COALESCE(SUM(CASE WHEN delta_lev > 0 THEN delta_lev END), 0) AS won, "
            "COALESCE(SUM(CASE WHEN delta_lev < 0 THEN -delta_lev END), 0) AS lost, "
            "COALESCE(MAX(delta_lev), 0) AS best "
            "FROM match_history WHERE user_id=?",
            (uid,),
        ).fetchone()
        won, lost, best = int(st["won"]), int(st["lost"]), int(st["best"])
    except sqlite3.OperationalError:
        won = lost = best = 0
    finally:
        conn.close()
    net = won - lost
    net_str = f"+{net}" if net > 0 else str(net)

    text = (
        f"👤 Профиль: {display_name(uid)}\n\n"
        f"💰 Баланс: {get_lev(uid)} Lev\n\n"
        f"🏀 Матчей сыграно: {row['matches_played'] or 0}\n"
        f"✅ Победы: {wins}\n"
        f"❌ Поражения: {losses}\n\n"
        f"🦁 Выиграно Lev: {won}\n"
        f"💸 Проиграно Lev: {lost}\n"
        f"📈 Итог по Lev: {net_str}\n"
    )

    kb = []
    
    # Добавляем кнопку Mini App для детальной статистики
    if MINIAPP_URL:
        kb.append([
            InlineKeyboardButton(
                "📊 Подробная статистика",
                web_app=WebAppInfo(url=f"{MINIAPP_URL}/profile")
            )
        ])
    
    team = get_user_team(q.from_user.id)
    if team:
        kb.append([InlineKeyboardButton("👥 Профиль команды", callback_data="team_profile_self")])
    
    kb.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu")])

    markup = InlineKeyboardMarkup(kb)

    await delete_and_send_new(q, text, reply_markup=markup)



async def champions_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    rows = db().execute(
        "SELECT username, first_name, wins "
        "FROM players ORDER BY wins DESC, rating DESC LIMIT 50"
    ).fetchall()
    if not rows:
        text = "Список пуст."
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]])
        return await delete_and_send_new(q, text, reply_markup=kb)

    lines = ["🏆 Чемпионы (по победам):"]
    for i, r in enumerate(rows, start=1):
        if r["username"]:
            name = f"@{r['username']}"
        else:
            name = r["first_name"] or "—"
        lines.append(f"{i}. {name} — {r['wins']} побед")

    text = "\n".join(lines)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]])

    await delete_and_send_new(q, text, reply_markup=kb)


# -------------------- RULES / SUPPORT --------------------
async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📜 <b>Правила Basketball Lev</b>\n\n"
        "‼️ <b>Очень важно</b>\n"
        "Чтобы играть и выводить Lev, ОБЯЗАТЕЛЬНО укажи реквизиты для вывода "
        "(кошелёк GRAM (TON) или @CryptoBot) в разделе «🔐 Реквизиты».\n"
        "Без сохранённых реквизитов бот не допустит до игр с другими игроками.\n\n"
        "⭐ Пополнение — Telegram Stars. 💎 Вывод — GRAM (TON).\n\n"
        "🎯 <b>Как идёт игра</b>\n"
        "• Игра идёт <b>на попадание</b>, очков нет.\n"
        "• Игроки бросают мяч 🏀 по очереди.\n"
        "• Если ты попал — у соперника есть <b>один бросок</b>, чтобы ответить.\n"
        "• Соперник не попал — ты победил.\n"
        "• Соперник тоже попал — игра продолжается, пока кто-то не забьёт, "
        "а второй не сможет отыграться.\n\n"
        "⏱ <b>Ограничение по времени</b>\n"
        "• На каждый ход даётся <b>1.5 минуты</b>.\n"
        "• Если игрок не успевает сделать бросок — он получает <b>техническое поражение по времени</b>.\n"
        "• После каждых двух сыгранных матчей бот напоминает об этом правиле перед началом новой игры.\n\n"
        "🤝 <b>Режимы</b>\n"
        "• Матчмейкинг: случайный соперник за фиксированную ставку Lev.\n"
        "• Игра с другом: создаёшь ссылку и выбираешь ставку Lev.\n"
        "• Ставка списывается у обоих игроков только в момент старта матча. "
        "Победитель забирает весь банк.\n\n"
        "👥 <b>Команды</b>\n"
        "• Команда — до 3 игроков.\n"
        "• Название команды: только латиница, цифры и подчёркивание, 3–40 символов.\n\n"
        "🏆 <b>Турнир до 01.06.2027</b>\n"
        "• В зачёт идут победы в матчах на Lev.\n"
        "• Главный приз — майка Prada.\n"
        "• Таблица, время до конца и победители — в Mini App (кнопка «🏆 Турнир»).\n"
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=back_to_main_kb(),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "ℹ️ Кратко:\n"
        "• Выбирай режим: матчмейкинг или игра с другом. Игра идёт на Lev.\n"
        "• Бросай баскетбольный мяч в корзинку с помощью стикера 🏀.\n"
        "• Игра на попадание: попал — у соперника один шанс ответить. Не ответил — ты победил.\n"
        "• На ход 1.5 минуты, иначе — поражение по времени.\n\n"
        "Подробные правила: /rules\n"
        "Поддержка: /support"
    )
    await update.message.reply_text(text, reply_markup=back_to_main_kb())


SUPPORT_TEXT = (
    "🛟 <b>Поддержка</b>\n\n"
    "Нажми кнопку ниже — откроется чат поддержки.\n"
    "Отвечаем ежедневно с 10:00 до 22:00 (по Москве)."
)


def support_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[support_url_btn()], [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]
    )


async def cmd_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text(SUPPORT_TEXT, parse_mode=ParseMode.HTML, reply_markup=support_kb())
    set_last_menu(update.effective_chat.id, msg.message_id)


async def cmd_reset_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Команда для сброса флага приветствия (для тестирования).
    """
    u = update.effective_user
    conn = db()
    conn.execute(
        "UPDATE players SET has_seen_welcome=0 WHERE user_id=?",
        (u.id,),
    )
    conn.commit()
    conn.close()
    
    await update.message.reply_text(
        "✅ Флаг приветствия сброшен!\n"
        "Теперь отправь /start чтобы увидеть приветственное сообщение снова.",
    )


async def rules_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    text = (
        "📜 <b>Правила Basketball Lev</b>\n\n"
        "‼️ <b>Очень важно</b>\n"
        "Чтобы играть и выводить Lev, ОБЯЗАТЕЛЬНО укажи реквизиты для вывода "
        "(кошелёк GRAM (TON) или @CryptoBot) в разделе «🔐 Реквизиты».\n"
        "Без сохранённых реквизитов бот не допустит до игр с другими игроками.\n\n"
        "⭐ Пополнение — Telegram Stars. 💎 Вывод — GRAM (TON).\n\n"
        "🎯 <b>Как идёт игра</b>\n"
        "• Игра идёт <b>на попадание</b>, очков нет.\n"
        "• Игроки бросают мяч 🏀 по очереди.\n"
        "• Если ты попал — у соперника есть <b>один бросок</b>, чтобы ответить.\n"
        "• Соперник не попал — ты победил.\n"
        "• Соперник тоже попал — игра продолжается, пока кто-то не забьёт, "
        "а второй не сможет отыграться.\n\n"
        "⏱ <b>Ограничение по времени</b>\n"
        "• На каждый ход даётся <b>1.5 минуты</b>.\n"
        "• Если игрок не успевает сделать бросок — он получает <b>техническое поражение по времени</b>.\n\n"
        "🤝 <b>Режимы</b>\n"
        "• Матчмейкинг и игра с другом — на Lev. Ставка списывается, когда матч начинается."
    )

    await delete_and_send_new(
        q,
        text,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]
        ),
        parse_mode=ParseMode.HTML,
    )


async def support_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    await delete_and_send_new(q, SUPPORT_TEXT, parse_mode=ParseMode.HTML, reply_markup=support_kb())


# -------------------- /start + TEXT HANDLER --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /start — Приветствие для новых пользователей или главное меню для существующих.
    """
    u = update.effective_user
    ensure_player(u)

    context.user_data["menu_stack"] = ["menu"]

    # Проверяем, видел ли пользователь приветствие
    conn = db()
    row = conn.execute(
        "SELECT has_seen_welcome FROM players WHERE user_id=?",
        (u.id,),
    ).fetchone()
    
    has_seen_welcome = 0
    if row:
        try:
            has_seen_welcome = row["has_seen_welcome"] if row["has_seen_welcome"] is not None else 0
        except (KeyError, TypeError):
            has_seen_welcome = 0
    
    conn.close()
    
    # Если пользователь новый - показываем приветствие
    if not has_seen_welcome:
        # Короткое приветственное сообщение в стиле Virus Game Bot
        welcome_text = (
            "<b>🦁 Добро пожаловать в Basketball Lev!</b>\n\n"
            "🎯 <b>Реальная возможность заработать.</b> Это не казино: здесь нет наших алгоритмов, "
            "и мы не зарабатываем на ваших играх. Шансы в каждой дуэли — <b>50 на 50</b>.\n\n"
            "⚔️ Вызывай друзей или находи соперника за секунды\n"
            "💰 <b>Зарабатывай реальные деньги</b> в каждой дуэли\n"
            "🏆 Участвуй в турнирах и выигрывай <b>эксклюзивные призы</b>\n"
            "⭐ Пополнение — Telegram Stars\n"
            "💎 Вывод выигрыша — GRAM (TON)\n\n"
            "👇 <b>Жми «Старт» — первая дуэль уже ждёт!</b>"
        )

        # Приветствие — только текст с кнопкой (без фото), запоминаем как текущее меню
        chat_id = update.effective_chat.id
        await drop_last_menu(context.bot, chat_id)
        msg = await context.bot.send_message(
            chat_id=chat_id,
            text=welcome_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🚀 Старт", callback_data="start_game")]]
            ),
        )
        set_last_menu(chat_id, msg.message_id)
    else:
        # Пользователь уже видел приветствие - показываем главное меню
        chat_id = update.effective_chat.id
        await drop_last_menu(context.bot, chat_id)
        msg = await context.bot.send_message(
            chat_id=chat_id,
            text="Главное меню:",
            reply_markup=main_menu(u.id),
        )
        set_last_menu(chat_id, msg.message_id)


async def _reply_clean(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, **kwargs):
    """Ответ на ввод игрока без мусора в чате: убираем его сообщение и прошлое меню бота,
    присылаем одно новое и запоминаем его как текущее."""
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:  # noqa: BLE001
        pass
    await drop_last_menu(context.bot, chat_id)
    msg = await context.bot.send_message(chat_id, text, **kwargs)
    set_last_menu(chat_id, msg.message_id)
    return msg


async def text_any(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    text = update.message.text.strip()
    # всё, что игрок пишет в ходе операций, уберём из чата при отмене/завершении
    remember_user_input(update.effective_chat.id, update.message.message_id)
    # --- калькулятор курса ---
    if context.user_data.get("await_calc"):
        try:
            n = int(text.replace(" ", "").replace(",", ""))
            assert 0 < n <= 10_000_000
        except Exception:
            return await _reply_clean(update, context,
                "🧮 Напишите сумму Lev целым числом, например 750.", reply_markup=_calc_kb())
        return await _reply_clean(update, context, await calc_text(n), reply_markup=_calc_kb(),
                                  parse_mode=ParseMode.HTML,
                                  link_preview_options=LinkPreviewOptions(is_disabled=True))
    # --- оформление вывода Lev (адрес / сумма) ---
    if context.user_data.get("await_wd") in ("address", "amount", "stars_amount", "stars_deposit"):
        return await wd_text_input(update, context, text)
    # --- пользователь вводит количество Stars для вывода (кнопка "Вывести Stars") ---
    if context.user_data.get("await_stars_withdraw"):
        # сбросим флаг в любом случае, чтобы не зациклиться
        context.user_data["await_stars_withdraw"] = False

        # парсим число
        try:
            stars_amt = int(text)
        except ValueError:
            return await _reply_clean(update, context,
                "Количество звёзд должно быть целым числом.",
                reply_markup=back_to_main_kb(),
            )

        if stars_amt < STARS_WITHDRAW_MIN:
            return await _reply_clean(update, context,
                f"Минимальная сумма для вывода Stars: {STARS_WITHDRAW_MIN} ⭐.",
                reply_markup=back_to_main_kb(),
            )

        u = update.effective_user

        # проверяем реквизиты
        row = db().execute(
            "SELECT saved_requisites FROM players WHERE user_id=?",
            (u.id,),
        ).fetchone()
        saved_req = row["saved_requisites"] if row else None
        if not is_crypto_requisites(saved_req):
            return await _reply_clean(update, context,
                "‼️ Перед выводом звёзд нужно указать реквизиты в разделе «✏️ Реквизиты».\n\n"
                "Зайди в меню: «Покупка Lev / Вывод Lev» → «✏️ Реквизиты».",
                reply_markup=back_to_main_kb(),
            )

        # проверяем баланс звёзд
        current_stars = get_stars_pending(u.id)
        if current_stars < stars_amt:
            return await _reply_clean(update, context,
                f"Недостаточно звёзд для вывода.\n"
                f"Баланс выигранных звёзд: {current_stars} ⭐.",
                reply_markup=back_to_main_kb(),
            )

        # уменьшаем долг (stars_pending)
        if not sub_stars_pending_safe(u.id, stars_amt):
            return await _reply_clean(update, context,
                "Не удалось забронировать звёзды для вывода. Попробуй позже.",
                reply_markup=back_to_main_kb(),
            )

        # создаём заявку в правильной таблице star_withdraw_requests
        conn = db()
        cur = conn.execute(
            "INSERT INTO star_withdraw_requests(user_id,stars,requisites,status) "
            "VALUES(?,?,?, 'pending')",
            (u.id, stars_amt, saved_req),
        )
        swid = cur.lastrowid
        conn.commit()
        conn.close()

        await _reply_clean(update, context,
            f"⭐ Спасибо! Заявка на вывод звёзд #{swid} создана.\n"
            f"Сумма: {stars_amt} ⭐.\n"
            "После обработки админом звёзды будут отправлены на твой Telegram-аккаунт или по указанным реквизитам.",
            reply_markup=back_to_main_kb(),
        )

        # уведомление админу (как в cmd_swithdraw)
        if wd_chat_id():
            try:
                await send_wd_notice(
                    context.bot,
                    f"⭐ Новая заявка на вывод Stars #{swid}\n"
                    f"Игрок: {display_name(u.id)} (id={u.id})\n"
                    f"Сумма: {stars_amt} ⭐\n"
                    f"Реквизиты: {saved_req}",
                )
            except Exception:
                pass

        return
    # ввод суммы ставки для дуэли с другом (на Lev)
    if context.user_data.get("await_friend_stake"):
        context.user_data.pop("await_friend_stake", None)
        try:
            stake = int(text)
        except ValueError:
            return await _reply_clean(update, context,
                "Сумма Lev должна быть целым числом.",
                reply_markup=back_to_main_kb(),
            )
        if stake <= 0:
            return await _reply_clean(update, context,
                "Сумма Lev должна быть больше нуля.",
                reply_markup=back_to_main_kb(),
            )
        if get_lev(u.id) < stake:
            return await _reply_clean(update, context,
                f"Недостаточно Lev. Текущий баланс: {get_lev(u.id)} Lev.",
                reply_markup=back_to_main_kb(),
            )

        context.user_data["friend_stake"] = stake
        return await _reply_clean(update, context,
            f"Сумма для дуэли: {stake} Lev.\nИгра на попадание. Жми, чтобы создать дуэль:",
            reply_markup=goals_menu("friend"),
        )

    # ввод реквизитов (адрес кошелька)
    if context.user_data.get("await_requisites"):
        req_type = context.user_data.get("await_requisites")
        if req_type != "ton":
            context.user_data.pop("await_requisites", None)
            return await _reply_clean(update, context,
                "Выбери, куда выводить:",
                reply_markup=requisites_type_kb(),
            )
        addr = text.strip()
        if not valid_crypto_address(req_type, addr):
            hint = (
                "Адрес USDT TRC20 начинается с T и состоит из 34 символов."
                if req_type == "trc20"
                else "Адрес в сети TON начинается с UQ или EQ и состоит из 48 символов."
            )
            return await _reply_clean(update, context,
                f"❌ Похоже, адрес неверный. {hint}\nОтправь адрес ещё раз:",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("↩️ Назад", callback_data="requisites_menu")]]
                ),
            )
        value = f"{REQ_TYPES[req_type][1]}: {addr}"
        set_wallet(u.id, "withdraw", req_type, addr)
        context.user_data.pop("await_requisites", None)
        return await _reply_clean(update, context,
            f"✅ Реквизиты сохранены:\n{value}",
            reply_markup=main_menu(u.id),
        )

    # ввод названия команды
    if context.user_data.get("await_team_name"):
        context.user_data.pop("await_team_name", None)
        name = text[:40].strip()
        if len(name) < 3:
            return await _reply_clean(update, context,
                "Название команды должно быть от 3 символов.",
                reply_markup=back_to_main_kb(),
            )

        # только латиница, цифры и подчёркивание
        if not all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in name):
            return await _reply_clean(update, context,
                "Название команды может содержать только латинские буквы, цифры и подчёркивание.",
                reply_markup=back_to_main_kb(),
            )

        if get_user_team(u.id):
            return await _reply_clean(update, context,
                "У тебя уже есть команда.",
                reply_markup=back_to_main_kb(),
            )
        conn = db()
        cur = conn.execute("SELECT id FROM teams WHERE name=?", (name,))
        if cur.fetchone():
            conn.close()
            return await _reply_clean(update, context,
                "Команда с таким названием уже существует. Выбери другое.",
                reply_markup=back_to_main_kb(),
            )
        cur = conn.execute(
            "INSERT INTO teams(name, creator_id, tournament_points) VALUES(?, ?, 0)",
            (name, u.id),
        )
        team_id = cur.lastrowid
        conn.execute(
            "INSERT INTO team_members(team_id, user_id, tournament_points) VALUES(?, ?, 0)",
            (team_id, u.id),
        )
        conn.execute("UPDATE players SET team_id=? WHERE user_id=?", (team_id, u.id))
        conn.commit()
        conn.close()
        
        # Предлагаем пригласить друзей
        return await _reply_clean(update, context,
            f"✅ <b>Команда «{name}» создана!</b>\n\n"
            f"👤 Ты — создатель и первый участник команды.\n"
            f"👥 Можно пригласить ещё 2 игроков.\n\n"
            f"<b>Как пригласить друзей?</b>\n"
            f"Зайди в меню команды и нажми «Пригласить игрока».\n"
            f"Ты сможешь пригласить друзей позже в любое время.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👥 Моя команда", callback_data="my_team_menu")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
            ]),
        )

    # лишний текст вне операций — молча убираем, чат остаётся чистым
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:
        pass
    user_input_msgs.pop(chat_id, None)
    # бот перезапускался и забыл, какое меню текущее (например, игрок вводил сумму,
    # а бот в это время обновился) — убираем старые сообщения и показываем одно меню
    if not _has_known_menu(chat_id):
        await sweep_old_messages(context.bot, chat_id, update.message.message_id)
        msg = await context.bot.send_message(chat_id, "Главное меню:", reply_markup=main_menu(u.id))
        set_last_menu(chat_id, msg.message_id)


# -------------------- MENU: BACK --------------------
async def back_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    prev = pop_menu(context)

    if not prev:
        # если стека нет — просто в главное меню
        try:
            await q.edit_message_text("Главное меню:", reply_markup=main_menu(q.from_user.id))
        except Exception:
            await q.message.reply_text("Главное меню:", reply_markup=main_menu(q.from_user.id))
        return

    # имитируем "нажатие" предыдущей кнопки:
    q.data = prev
    await dispatch_menu_like_callback(update, context)

async def dispatch_menu_like_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data

    # сопоставь только меню/экраны (НЕ игру)
    if data == "play_menu":
        return await play_menu(update, context)
    if data == "tournaments_menu":
        return await tournaments_menu(update, context)
    if data == "money_menu":
        return await money_menu(update, context)
    if data == "stars_money_menu":
        return await stars_money_menu(update, context)
    if data == "profile":
        return await profile_btn(update, context)

    # fallback
    try:
        await q.edit_message_text("Главное меню:", reply_markup=main_menu(q.from_user.id))
    except Exception:
        await q.message.reply_text("Главное меню:", reply_markup=main_menu(q.from_user.id))

# -------------------- MENUS: PLAY / TOURNAMENTS / MONEY --------------------
async def play_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    push_menu(context, "play_menu")

    kb = [
        [InlineKeyboardButton("🎯 Матчмейкинг", callback_data="mode:mm")],
        [InlineKeyboardButton("🤝 Игра с другом", callback_data="mode:friend")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ]

    text = "Выберите режим игры:"

    await delete_and_send_new(q, text, reply_markup=InlineKeyboardMarkup(kb))

async def tournaments_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Турнир один: таблица, время до конца и победители — в Mini App."""
    q = update.callback_query
    await q.answer()

    push_menu(context, "tournaments_menu")

    left = TOURNAMENT_DEADLINE_TS - int(time.time())
    if left > 0:
        days, hours = left // 86400, (left % 86400) // 3600
        when = f"⏳ До конца: {days} дн. {hours} ч."
    else:
        when = "🏁 Турнир завершён"
    text = (
        "🏆 <b>Турнир</b>\n\n"
        f"{when}\n"
        f"🎁 Приз: {TOURNAMENT_PRIZE_SOLO}\n\n"
        "В зачёт идут победы в матчах на Lev."
    )

    kb = []
    if MINIAPP_URL:
        kb.append([
            InlineKeyboardButton(
                "📊 Открыть турнир", web_app=WebAppInfo(url=f"{MINIAPP_URL}/tournaments")
            )
        ])
    kb.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu")])

    await delete_and_send_new(q, text, reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.HTML)



async def money_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    uid = q.from_user.id
    lev = get_lev(uid)

    text = (
        f"💰 Баланс: {lev} Lev\n\n"
        "Здесь можно пополнить Lev, создать заявку на вывод и посмотреть историю своих операций."
    )

    kb_rows = [
        [InlineKeyboardButton("💸 Пополнить", callback_data="shop"),
         InlineKeyboardButton("🏦 Вывести", callback_data="withdraw_menu")],
        [history_btn("deposits")],
        [history_btn("withdrawals")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ]
    markup = InlineKeyboardMarkup(kb_rows)

    await delete_and_send_new(q, text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def friend_stars_soon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Временная заглушка для "Игры с другом на звёзды".
    Потом можно заменить на реальную логику.
    """
    q = update.callback_query
    await q.answer()
    return await mode_unavailable(q)  # игры на звёзды отключены
    await delete_and_send_new(
        q,
        "Игра с другом на звёзды пока в разработке 🛠\n"
        "Скоро добавим возможность отправлять приглашение со ставкой в звёздах.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
    )


# -------------------- ПОПОЛНЕНИЕ LEV: ЗВЁЗДЫ + КРИПТА --------------------
# Курсы хранятся в таблице config и меняются админом: /setrate star 10
# ⚠️ Значения по умолчанию — ТЕСТОВЫЕ.
# Курсы (сколько Lev за 1 единицу валюты). ⚠️ Значения по умолчанию — ТЕСТОВЫЕ.
#   покупка (пополнение): star, usdt, ton       — игрок платит 1 ед. и получает N Lev
#   вывод:                star_out, usdt_out, ton_out — игрок отдаёт N Lev за 1 ед.
# Меняются админом: /setrate usdt 100, /setrate usdt_out 110 и т.д.
# За 1⭐ игрока Fragment платит ≈0.0171 GRAM → 1⭐ = 1 Lev, 1 GRAM = 1/0.0171 = 58.5 Lev.
# Вывод: 60 Lev за 1 GRAM (+2.6% запас на комиссию сети и курс). Вывод звёздами отключён.
# Если Fragment платит за звезду иначе: ton_out ≈ 1 / (GRAM за звезду) + 3% → /setrate ton_out N.
# Пополнение — только звёздами (правила Telegram); usdt/ton/usdt_out оставлены для старых данных.
DEFAULT_RATES = {
    "star": 1.0, "usdt": 100.0, "ton": 100.0,
    "star_out": 1.2, "usdt_out": 104.0, "ton_out": 60.0,
    # вывод через @CryptoBot дороже: Crypto Pay берёт ~3% с пополнения кассы
    "ton_out_cb": 62.0,
    # только для показа в «💱 Курс» (рубли); GRAM берём живым курсом из CryptoBot, это запасной
    "gram_rub": 66.0, "star_rub": 1.32,
    # «💱 Курс»: цена ⭐ на Fragment в $, и курс продажи GRAM на BestChange (0 = брать из CryptoBot)
    "star_buy_usd": 0.015, "gram_rub_sell": 0.0,
    # ежедневный курс (/kurs в 9:00 МСК): 0 = ещё не задан, берём живой курс CryptoBot
    "frag_gram100": 0.0, "frag_usdt100": 0.0, "gram_usdt": 0.0, "usdt_rub_sell": 0.0,
    # автокурс вывода: Telegram платит за 1⭐ ≈ $0.013 (в GRAM по текущей цене) + запас в %
    "star_usd": 0.013, "margin_own": 2.6, "margin_cb": 6.0,
}
RATE_LABELS = {
    "star": "1 ⭐", "usdt": "1 USDT", "ton": "1 TON",
    "star_out": "1 ⭐ (вывод)", "usdt_out": "1 USDT (вывод)", "ton_out": "1 GRAM (вывод на кошелёк)",
    "ton_out_cb": "1 GRAM (вывод в @CryptoBot)",
    "gram_rub": "цена 1 GRAM в ₽ (если CryptoBot не ответил)",
    "star_buy_usd": "цена 1 ⭐ на Fragment в $ (для «Курс»)",
    "gram_rub_sell": "средний курс продажи 1 GRAM в ₽ на BestChange (0 — по CryptoBot)",
    "frag_gram100": "100 ⭐ на Fragment в GRAM (/kurs)",
    "frag_usdt100": "100 ⭐ на Fragment в USDT (/kurs)",
    "gram_usdt": "1 GRAM в USDT (/kurs)",
    "usdt_rub_sell": "1 USDT в ₽ на BestChange (/kurs)",
    "star_usd": "сколько $ платит Telegram за 1 ⭐ (для автокурса)",
    "margin_own": "запас автокурса, % (вывод на кошелёк)",
    "margin_cb": "запас автокурса, % (вывод в @CryptoBot)",
    "star_rub": "цена 1 ⭐ в ₽ (для справки)",
}
AUTO_PAYOUT_MAX_LEV = int(os.getenv("AUTO_PAYOUT_MAX_LEV", "6000"))  # до этой суммы @CryptoBot платит сам
CURRENCY_NAMES = {"star": "⭐ Stars", "usdt": "💵 USDT", "ton": "💎 TON"}
STARS_WITHDRAW_FRAGMENT_MIN = 50          # Fragment продаёт звёзды от 50 штук
STARS_WITHDRAW_PRESETS = [50, 100, 250, 500]
STAR_TOPUP_OPTIONS = [25, 50, 100, 500]
STARS_DEPOSIT_MAX = 10000
CRYPTO_TOPUP_OPTIONS = {
    "USDT": ["0.1", "1", "5", "10"],
    "TON": ["0.1", "0.5", "1", "5"],
}

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", "").strip()
# testnet (по умолчанию, через @CryptoTestnetBot) или mainnet (@CryptoBot)
CRYPTO_PAY_NETWORK = os.getenv("CRYPTO_PAY_NETWORK", "testnet").strip().lower()
CRYPTO_PAY_API = (
    "https://pay.crypt.bot/api"
    if CRYPTO_PAY_NETWORK == "mainnet"
    else "https://testnet-pay.crypt.bot/api"
)
CRYPTO_INVOICE_TTL = 3600  # счёт живёт 1 час


def get_rate(kind: str) -> float:
    try:
        return float(get_config(f"rate_{kind}", str(DEFAULT_RATES[kind])))
    except (TypeError, ValueError):
        return DEFAULT_RATES[kind]


def lev_for(kind: str, amount: float) -> int:
    return int(amount * get_rate(kind) + 1e-9)


def rates_text(kind: str = "in") -> str:
    """kind: "in" — курс покупки Lev, "out" — курс вывода, "both" — обе таблицы."""
    def unit(k):
        return "1 ⭐" if k == "star" else f"1 {k.upper()}"

    buy = f"• 1 ⭐ → {get_rate('star'):g} Lev"
    sell = (
        f"• {get_rate('ton_out_cb'):g} Lev → 1 GRAM — в @CryptoBot (моментально)\n"
        f"• {get_rate('ton_out'):g} Lev → 1 GRAM — на свой кошелёк (в течение 3 часов)"
    )
    if kind == "in":
        return buy
    if kind == "out":
        return sell
    return f"🟢 <b>Покупка Lev</b> (пополнение):\n{buy}\n\n🔴 <b>Вывод Lev</b>:\n{sell}"


_GRAM_RUB_CACHE: Dict[str, float] = {}
_GRAM_USD_CACHE: Dict[str, float] = {}


def auto_rate_on() -> bool:
    return (get_config("auto_rate", "1") or "1") == "1"


async def gram_usd_price() -> Optional[float]:
    """Цена 1 GRAM в долларах из CryptoBot (кэш 5 мин)."""
    now = time.time()
    if _GRAM_USD_CACHE.get("ts", 0) > now - 300 and _GRAM_USD_CACHE.get("rate"):
        return _GRAM_USD_CACHE["rate"]
    if not CRYPTO_PAY_TOKEN:
        return None
    try:
        rates = await crypto_pay_call("getExchangeRates", {})
    except Exception as e:  # noqa: BLE001
        logging.warning("getExchangeRates failed: %s", e)
        return None
    for r in rates:
        if r.get("source") in ("TON", "GRAM") and r.get("target") == "USD" and r.get("is_valid", True):
            rate = float(r["rate"])
            if rate > 0:
                _GRAM_USD_CACHE.update(rate=rate, ts=now)
                return rate
    return None


def auto_rates_for(usd: float) -> Tuple[float, float, float]:
    """(безубыток, курс на кошелёк, курс в @CryptoBot) — Lev за 1 GRAM при цене usd."""
    breakeven = usd * get_rate("star") / get_rate("star_usd")
    own = round(breakeven * (1 + get_rate("margin_own") / 100), 1)
    cb = round(breakeven * (1 + get_rate("margin_cb") / 100), 1)
    return breakeven, own, cb


async def refresh_auto_rates() -> Optional[str]:
    """Пересчитать курс вывода по бирже. Возвращает текст изменения или None."""
    if not auto_rate_on():
        return None
    usd = await gram_usd_price()
    if not usd:
        return None
    _be, own, cb = auto_rates_for(usd)
    old_own = get_rate("ton_out")
    # защита от сбоя котировки: скачок больше чем на 40% не применяем, пишем админу
    if old_own > 0 and abs(own / old_own - 1) > 0.40:
        if get_config("auto_rate_warned", "") != f"{own}":
            set_config("auto_rate_warned", f"{own}")
            if APP is not None:
                try:
                    await APP.bot.send_message(
                        admin_chat_id() or ADMIN_ID,
                        f"‼️ Автокурс: GRAM = ${usd:.3f}, новый курс {own:g} Lev вместо {old_own:g} "
                        "(скачок > 40%). Не применил. Проверь и поставь вручную: /setrate ton_out N "
                        "или /autorate on, если всё верно.",
                    )
                except Exception:  # noqa: BLE001
                    pass
        return None
    if own == old_own and cb == get_rate("ton_out_cb"):
        return None
    set_config("rate_ton_out", str(own))
    set_config("rate_ton_out_cb", str(cb))
    set_config("auto_rate_ts", str(int(time.time())))
    return f"GRAM ${usd:.3f}: кошелёк {old_own:g} → {own:g}, @CryptoBot → {cb:g} Lev"


async def auto_rate_loop() -> None:
    """Каждые 15 минут подстраиваем курс вывода под биржевую цену GRAM."""
    await asyncio.sleep(30)
    while True:
        try:
            changed = await refresh_auto_rates()
            if changed:
                logging.info("auto rate: %s", changed)
        except Exception as e:  # noqa: BLE001
            logging.warning("auto rate error: %s", e)
        await asyncio.sleep(900)


async def cmd_autorate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/autorate — статус; /autorate on|off — включить/выключить автокурс вывода."""
    if not is_admin(update.effective_user.id):
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "off"):
        set_config("auto_rate", "1" if arg == "on" else "0")
        set_config("auto_rate_warned", "")
        if arg == "on":
            # ручной «on» подтверждает и большой скачок
            usd = await gram_usd_price()
            if usd:
                _be, own, cb = auto_rates_for(usd)
                set_config("rate_ton_out", str(own))
                set_config("rate_ton_out_cb", str(cb))
    usd = await gram_usd_price()
    lines = [f"🔄 Автокурс: {'ВКЛ' if auto_rate_on() else 'ВЫКЛ'} (обновление каждые 15 мин)"]
    if usd:
        be, own, cb = auto_rates_for(usd)
        lines += [
            f"GRAM сейчас: ${usd:.3f} (CryptoBot)",
            f"За 1 ⭐ Telegram платит ≈ {get_rate('star_usd') / usd:.4f} GRAM",
            f"Безубыток: {be:.1f} Lev за 1 GRAM",
            f"По бирже: кошелёк {own:g} (+{get_rate('margin_own'):g}%), @CryptoBot {cb:g} (+{get_rate('margin_cb'):g}%)",
        ]
    else:
        lines.append("Цена GRAM недоступна (нет CRYPTO_PAY_TOKEN или CryptoBot не ответил).")
    lines += [
        f"Сейчас в боте: кошелёк {get_rate('ton_out'):g}, @CryptoBot {get_rate('ton_out_cb'):g} Lev за 1 GRAM",
        "",
        "Настройки: /setrate star_usd 0.013 · /setrate margin_own 2.6 · /setrate margin_cb 6",
        "Вкл/выкл: /autorate on · /autorate off",
    ]
    await update.message.reply_text("\n".join(lines))


async def gram_rub_price() -> Tuple[float, bool]:
    """Цена 1 GRAM в рублях: живой курс из CryptoBot (кэш 10 мин), иначе /setrate gram_rub."""
    now = time.time()
    if _GRAM_RUB_CACHE.get("ts", 0) > now - 600 and _GRAM_RUB_CACHE.get("rate"):
        return _GRAM_RUB_CACHE["rate"], True
    if CRYPTO_PAY_TOKEN:
        try:
            rates = await crypto_pay_call("getExchangeRates", {})
            for r in rates:
                if r.get("source") in ("TON", "GRAM") and r.get("target") == "RUB" and r.get("is_valid", True):
                    rate = float(r["rate"])
                    if rate > 0:
                        _GRAM_RUB_CACHE.update(rate=rate, ts=now)
                        return rate, True
        except Exception as e:  # noqa: BLE001
            logging.warning("getExchangeRates failed: %s", e)
    return get_rate("gram_rub"), False


def _rub(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


RATE_NOTE = (
    "⭐ → Lev — курс фиксированный. Lev → GRAM обновляется каждый день в 9:00 МСК "
    "(обычно меняется на 1–3 ₽)."
)

# порядок строк в /kurs: (ключ, подпись в шаблоне)
KURS_FIELDS = [
    ("frag_gram100", "100⭐ на Fragment, GRAM"),
    ("frag_usdt100", "100⭐ на Fragment, USDT"),
    ("gram_usdt", "1 GRAM в USDT"),
    ("gram_rub_sell", "1 GRAM в ₽ (BestChange)"),
    ("usdt_rub_sell", "1 USDT в ₽ (BestChange)"),
    ("ton_out_cb", "Вывод @CryptoBot, Lev за 1 GRAM"),
    ("ton_out", "Вывод на кошелёк, Lev за 1 GRAM"),
]


async def daily_rates() -> Dict[str, float]:
    """Курсы для «Курс» и калькулятора: ежедневные из /kurs, а пока их нет — живые из CryptoBot."""
    manual = bool(get_config("kurs_ts", ""))
    r: Dict[str, float] = {"manual": 1.0 if manual else 0.0}
    if manual:
        for k, _ in KURS_FIELDS[:5]:
            r[k] = get_rate(k)
    else:
        usd = await gram_usd_price() or 0.0
        rub = get_rate("gram_rub_sell") or (await gram_rub_price())[0]
        r["gram_usdt"] = usd
        r["gram_rub_sell"] = rub
        r["frag_usdt100"] = 100 * get_rate("star_buy_usd")
        r["frag_gram100"] = r["frag_usdt100"] / usd if usd else 0.0
        r["usdt_rub_sell"] = rub / usd if usd else 0.0
    r["ton_out_cb"], r["ton_out"] = get_rate("ton_out_cb"), get_rate("ton_out")
    return r


def kurs_updated_line() -> str:
    ts = get_config("kurs_ts", "")
    if not ts:
        return ""
    t = time.gmtime(int(ts) + 3 * 3600)
    return f"Курс на {t.tm_mday:02d}.{t.tm_mon:02d} (обновлён в {t.tm_hour:02d}:{t.tm_min:02d} МСК)"


async def rates_full_text() -> str:
    """«💱 Курс»: курсы бота + средний курс покупки ⭐ и продажи GRAM, где выгоднее."""
    r = await daily_rates()
    star_in = get_rate("star")
    fg, fu = r["frag_gram100"], r["frag_usdt100"]
    gu, grub, urub = r["gram_usdt"], r["gram_rub_sell"], r["usdt_rub_sell"]
    lines = [
        "💱 <b>Курс Lev</b>",
        "",
        "🟢 <b>Пополнение</b> — Telegram Stars (курс фиксированный)",
        f"1 ⭐ = {star_in:g} Lev · 100 ⭐ = {100 * star_in:g} Lev",
        "",
        "🔴 <b>Вывод</b> — GRAM (TON), за 1 GRAM:",
        f"🤖 @CryptoBot (моментально) — {r['ton_out_cb']:g} Lev",
        f"💎 свой кошелёк (до 3 часов) — {r['ton_out']:g} Lev",
        "",
        "📊 <b>Средний курс</b>",
    ]
    rows = []
    if fg:
        rows.append(("100 ⭐", f"{fg:.2f} GRAM", f"≈{fg * grub:.0f} ₽"))
    if fu:
        rows.append(("100 ⭐", f"{fu:.2f} USDT", f"≈{fu * urub:.0f} ₽" if urub else ""))
    rows.append(("1 GRAM", f"{gu:.2f} USDT" if gu else "—", f"≈{grub:.0f} ₽"))
    if urub:
        rows.append(("1 USDT", "", f"≈{urub:.0f} ₽"))
    w0 = max(len(x[0]) for x in rows)
    w1 = max(len(x[1]) for x in rows)
    table = "\n".join(f"{a.ljust(w0)}  {b.ljust(w1)}  {c}".rstrip() for a, b, c in rows)
    lines.append(f"<pre>{table}</pre>")
    buy = "⭐ Звёзды покупайте на <a href=\"https://fragment.com/stars\">fragment.com</a> за GRAM или USDT — там самый дешёвый курс"
    if fg:
        buy += f": 100 ⭐ ≈ {fg:.2f} GRAM (≈{fg * grub:.0f} ₽)"
        if fu:
            buy += f" или {fu:.2f} USDT" + (f" (≈{fu * urub:.0f} ₽)" if urub else "")
    sell = (
        "💎 GRAM на рубли меняйте в проверенных обменниках с "
        "<a href=\"https://www.bestchange.ru\">BestChange</a>: "
        f"1 GRAM ≈ {grub:.0f} ₽" + (f", 1 USDT ≈ {urub:.0f} ₽" if urub else "")
    )
    upd = kurs_updated_line()
    win = win_example_lines(r, 300)
    if win:
        lines += win + [""]
    lines += [
        "💡 <b>Где выгоднее</b>",
        buy + ".",
        sell + ".",
        "",
        f"<i>{RATE_NOTE}</i>" + (f"\n<i>{upd}</i>" if upd else ""),
        "",
        "🧮 Посчитать свою сумму — кнопка «Калькулятор».",
    ]
    return "\n".join(lines)


def _fmt(x: float, d: int = 2) -> str:
    return f"{x:,.{d}f}".replace(",", " ")


def win_example_lines(r: Dict[str, float], stake: int, title: bool = True) -> List[str]:
    """Сколько реально выигрывает игрок: ставка stake Lev → победа → 2×stake Lev → вывод в GRAM."""
    star_in = get_rate("star") or 1
    stars = stake / star_in
    pay_g = r["frag_gram100"] / 100 * stars
    pay_u = r["frag_usdt100"] / 100 * stars
    grub, gu = r["gram_rub_sell"], r["gram_usdt"]
    fee = withdraw_fee_pct()
    win = stake * 2
    net = win * (1 - fee / 100)
    if not pay_g or not r["ton_out_cb"]:
        return []
    get_cb = net / r["ton_out_cb"]
    get_own = net / r["ton_out"] if r["ton_out"] else 0
    k_cb, k_own = get_cb / pay_g, get_own / pay_g

    def pct(k: float) -> str:
        return f"×{k:.2f}, {'+' if k >= 1 else ''}{(k - 1) * 100:.0f}%"

    def amt(g: float) -> str:
        return f"{_fmt(g)} GRAM" + (f" ≈ {_fmt(g * gu)} USDT" if gu else "") + f" ≈ {_fmt(g * grub, 0)} ₽"

    out = []
    if title:
        out += [
            "🏆 <b>Сколько вы реально выигрываете</b>",
            "Из-за комиссии Telegram за звёзды и комиссии на вывод в GRAM победа даёт не ×2 (+100%), "
            f"а примерно {pct(k_cb)}.",
        ]
    out += [
        f"<b>Пример:</b> вы играете матч на {stake:,} Lev (= {stars:,.0f} ⭐)".replace(",", " "),
        f"• вы платите: {_fmt(pay_g)} GRAM"
        + (f" или {_fmt(pay_u)} USDT" if pay_u else "") + f" ≈ {_fmt(pay_g * grub, 0)} ₽",
        f"• побеждаете и получаете {win:,} Lev".replace(",", " "),
        f"• вывод в @CryptoBot: {amt(get_cb)} ({pct(k_cb)})",
    ]
    if get_own:
        out.append(f"• вывод на свой кошелёк: {amt(get_own)} ({pct(k_own)})")
    out.append(f"Чистая прибыль: ≈ +{_fmt((get_cb - pay_g) * grub, 0)} ₽ (через @CryptoBot)"
               if get_cb > pay_g else "")
    return [x for x in out if x]


async def calc_text(lev: int) -> str:
    """Калькулятор: сколько стоит купить N Lev и сколько дадут при выводе."""
    r = await daily_rates()
    star_in = get_rate("star") or 1
    stars = lev / star_in
    fg, fu = r["frag_gram100"] / 100 * stars, r["frag_usdt100"] / 100 * stars
    grub, urub, gu = r["gram_rub_sell"], r["usdt_rub_sell"], r["gram_usdt"]
    fee = withdraw_fee_pct()
    net = lev * (1 - fee / 100)
    g_cb = net / r["ton_out_cb"] if r["ton_out_cb"] else 0
    g_own = net / r["ton_out"] if r["ton_out"] else 0
    lines = [f"🧮 <b>Расчёт для {lev:,} Lev</b>".replace(",", " "), ""]
    lines += [
        "🟢 <b>Купить</b>",
        f"{lev:,} Lev = {stars:,.0f} ⭐".replace(",", " "),
        "На <a href=\"https://fragment.com/stars\">Fragment</a> (самый дешёвый курс) "
        f"{stars:,.0f} ⭐ вы купите за:".replace(",", " "),
    ]
    if fg:
        lines.append(f"• {_fmt(fg)} GRAM (≈{_fmt(fg * grub, 0)} ₽)")
    if fu:
        lines.append(f"• или {_fmt(fu)} USDT" + (f" (≈{_fmt(fu * urub, 0)} ₽)" if urub else ""))
    lines += [
        "",
        "🔴 <b>Продать</b> (Mini App или главное меню → «🏦 Вывести»)",
        f"{lev:,} Lev вы сможете вывести:".replace(",", " "),
        f"• 🤖 @CryptoBot, моментально: {_fmt(g_cb)} GRAM" + (f" (≈{_fmt(g_cb * gu)} USDT)" if gu else ""),
        f"• 💎 свой кошелёк, до 3 часов: {_fmt(g_own)} GRAM" + (f" (≈{_fmt(g_own * gu)} USDT)" if gu else ""),
    ]
    if fee:
        lines.append(f"<i>с учётом комиссии {fee:g}%</i>")
    lines += [
        "",
        "🇷🇺 <b>Обменять на рубли</b>",
        "Проверенные обменники ищите на <a href=\"https://www.bestchange.ru\">BestChange</a> "
        "(там самый выгодный курс):",
        f"• {_fmt(g_cb)} GRAM → ≈{_fmt(g_cb * grub, 0)} ₽",
    ]
    if gu and urub:
        lines.append(f"• или {_fmt(g_cb * gu)} USDT → ≈{_fmt(g_cb * gu * urub, 0)} ₽")
    win = win_example_lines(r, lev)
    if win:
        lines += [""] + win
    upd = kurs_updated_line()
    lines += ["", f"<i>{RATE_NOTE}</i>" + (f"\n<i>{upd}</i>" if upd else ""),
              "", "Напишите другую сумму, чтобы пересчитать."]
    return "\n".join(lines)


def _calc_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{n} Lev", callback_data=f"calc:{n}") for n in (100, 500, 1000, 5000)],
        [InlineKeyboardButton("💸 Пополнить", callback_data="shop"),
         InlineKeyboardButton("🏦 Вывести", callback_data="withdraw_menu")],
        [InlineKeyboardButton("↩️ Курс", callback_data="rates_menu"),
         InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ])


async def calc_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«🧮 Калькулятор»: спрашиваем сумму Lev (или быстрые кнопки calc:N)."""
    q = update.callback_query
    await q.answer()
    context.user_data["await_calc"] = True
    data = q.data or ""
    if data.startswith("calc:"):
        text = await calc_text(int(data.split(":", 1)[1]))
    else:
        text = ("🧮 <b>Калькулятор</b>\n\nСколько Lev вы хотите купить?\n"
                "Напишите число в чат (например, 750) или выберите сумму ниже.\n\n"
                f"<i>{RATE_NOTE}</i>")
    await delete_and_send_new(q, text, reply_markup=_calc_kb(), parse_mode=ParseMode.HTML, no_preview=True)


def kurs_template() -> str:
    """Шаблон /kurs с текущими значениями — админ копирует, меняет цифры и отправляет."""
    out = ["/kurs"]
    for k, label in KURS_FIELDS:
        v = get_rate(k)
        out.append(f"{label}: {v:g}")
    return "\n".join(out)


async def cmd_kurs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/kurs — ежедневный курс (7 строк «подпись: число»; в выводе можно «авто»)."""
    if not is_admin(update.effective_user.id):
        return
    text = update.message.text or ""
    body = text.split("\n")[1:]
    if body:
        raw = [ln.rsplit(":", 1)[-1].strip() for ln in body if ln.strip()]
    else:
        raw = list(context.args)
    help_txt = (
        "Отправь курс одним сообщением — скопируй шаблон, поменяй цифры:\n\n"
        f"<pre>{kurs_template()}</pre>\n"
        "В двух последних строках можно написать «авто» — бот посчитает курс вывода "
        "по цене GRAM (с запасом как в /autorate)."
    )
    if len(raw) == 5:
        raw += ["авто", "авто"]
    if len(raw) != len(KURS_FIELDS):
        return await update.message.reply_text(help_txt, parse_mode=ParseMode.HTML)
    vals: Dict[str, float] = {}
    for (k, label), v in zip(KURS_FIELDS, raw):
        if v.lower() in ("авто", "auto", "-") and k in ("ton_out", "ton_out_cb"):
            continue
        try:
            x = float(v.replace(",", ".").replace(" ", ""))
            assert x > 0
        except Exception:
            return await update.message.reply_text(
                f"❌ Не понял число в строке «{label}»: {v}\n\n" + help_txt, parse_mode=ParseMode.HTML)
        vals[k] = x
    if "ton_out" not in vals or "ton_out_cb" not in vals:
        _be, own, cb = auto_rates_for(vals["gram_usdt"])
        vals.setdefault("ton_out", own)
        vals.setdefault("ton_out_cb", cb)
    for k, x in vals.items():
        set_config(f"rate_{k}", str(x))
    set_config("kurs_ts", str(int(time.time())))
    set_config("auto_rate", "0")  # курс вывода теперь меняется раз в день, через /kurs
    await update.message.reply_text(
        "✅ Курс на сегодня установлен. Так его видят игроки:\n\n" + await rates_full_text()
        + "\n\n— — —\nПример калькулятора:\n\n" + await calc_text(1000),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def kurs_reminder_loop() -> None:
    """Каждый день в 9:00 МСК напоминаем админу обновить курс (с готовым шаблоном)."""
    while True:
        now = time.time()
        nxt = (now // 86400) * 86400 + 6 * 3600  # 06:00 UTC = 09:00 МСК
        if nxt <= now:
            nxt += 86400
        await asyncio.sleep(nxt - now)
        try:
            if APP is not None:
                await APP.bot.send_message(
                    admin_chat_id() or ADMIN_ID,
                    "⏰ 9:00 МСК — пора обновить курс.\n"
                    "Скопируй шаблон, поменяй цифры и отправь сюда:\n\n"
                    f"<pre>{kurs_template()}</pre>",
                    parse_mode=ParseMode.HTML,
                )
        except Exception as e:  # noqa: BLE001
            logging.warning("kurs reminder failed: %s", e)
        await asyncio.sleep(60)


async def rates_menu_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «💱 Курс» в главном меню."""
    q = update.callback_query
    await q.answer()
    fee = withdraw_fee_pct()
    await delete_and_send_new(
        q,
        await rates_full_text()
        + (f"\n\nКомиссия за вывод: {fee:g}%" if fee else ""),
        parse_mode=ParseMode.HTML,
        no_preview=True,
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("💸 Пополнить", callback_data="shop"),
                 InlineKeyboardButton("🏦 Вывести", callback_data="withdraw_menu")],
                [InlineKeyboardButton("🧮 Калькулятор", callback_data="calc")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
            ]
        ),
    )


def ensure_crypto_tables() -> None:
    conn = db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crypto_invoices (
          invoice_id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL,
          asset TEXT NOT NULL,
          amount TEXT NOT NULL,
          lev INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'active',
          pay_url TEXT,
          created_at INTEGER DEFAULT (strftime('%s','now')),
          paid_at INTEGER
        )
        """
    )
    conn.commit()
    conn.close()


async def crypto_pay_call(method: str, params: dict) -> dict:
    """Вызов Crypto Pay API. Возвращает result или бросает RuntimeError."""
    import httpx

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            f"{CRYPTO_PAY_API}/{method}",
            headers={"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN},
            json=params,
        )
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Crypto Pay {method} error: {data.get('error')}")
    return data["result"]


def history_btn(kind: str) -> InlineKeyboardButton:
    """
    Кнопка истории: открывает вкладку Mini App (пополнения / выводы со статусами).
    Если Mini App не настроен — показывает историю прямо в боте.
    kind: "deposits" | "withdrawals"
    """
    label = "🧾 История пополнений" if kind == "deposits" else "📜 История выводов"
    if MINIAPP_URL:
        return InlineKeyboardButton(label, web_app=WebAppInfo(url=f"{MINIAPP_URL}/wallet?tab={kind}"))
    cb = "lev_purchases_history" if kind == "deposits" else "lev_withdraw_history"
    return InlineKeyboardButton(label, callback_data=cb)


def crypto_webapp_btn(tab: str, label: str) -> Optional[InlineKeyboardButton]:
    """Кнопка, открывающая вкладку «Крипта» в Mini App (пополнение/вывод)."""
    if not MINIAPP_URL:
        return None
    return InlineKeyboardButton(label, web_app=WebAppInfo(url=f"{MINIAPP_URL}/crypto?tab={tab}"))


def topup_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⭐ Пополнить звёздами", callback_data="topup_stars")],
            [history_btn("deposits")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
        ]
    )


async def shop_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Пополнение Lev — только звёздами (правила Telegram для цифровых товаров)."""
    return await topup_stars_btn(update, context)


async def topup_stars_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    pkg = [
        InlineKeyboardButton(f"{n} ⭐ → {lev_for('star', n)} Lev", callback_data=f"topup_star:{n}")
        for n in STAR_TOPUP_OPTIONS
    ]
    kb = [pkg[i:i + 2] for i in range(0, len(pkg), 2)]  # пакеты по два в ряд
    kb.append([InlineKeyboardButton("✏️ Своя сумма", callback_data="topup_star_custom")])
    kb.append([history_btn("deposits")])
    kb.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu")])
    context.user_data.pop("await_wd", None)
    context.user_data.pop("wd", None)
    await delete_and_send_new(
        q,
        f"💸 <b>Пополнение Lev звёздами</b>\n💰 Баланс: {get_lev(q.from_user.id)} Lev\n"
        f"Курс: 1 ⭐ → {get_rate('star'):g} Lev (фиксированный)\n\n"
        "Выбери пакет или нажми «✏️ Своя сумма».\n"
        "Lev начислятся сразу после оплаты.\n\n"
        "Нет звёзд? Их можно купить в Telegram или за GRAM (TON) на fragment.com.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def topup_star_custom_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Своя сумма звёзд: ждём число сообщением."""
    q = update.callback_query
    await q.answer()
    context.user_data["await_wd"] = "stars_deposit"
    context.user_data["wd"] = {"method": "stars_deposit"}
    await delete_and_send_new(
        q,
        f"✏️ <b>Своя сумма</b>\nКурс: 1 ⭐ → {get_rate('star'):g} Lev\n\n"
        f"Напиши, сколько звёзд хочешь потратить (от 1 до {STARS_DEPOSIT_MAX}), например <code>70</code>:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Назад", callback_data="shop")]]),
    )


async def topup_star_amount_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    stars = int(q.data.split(":")[1])
    if stars <= 0 or stars > STARS_DEPOSIT_MAX:
        return
    context.user_data.pop("await_wd", None)
    context.user_data.pop("wd", None)
    lev = lev_for("star", stars)
    payload = f"lev_stars:{q.from_user.id}:{stars}:{lev}:{secrets.token_hex(3)}"
    chat_id = q.message.chat.id

    # убираем меню выбора суммы и прошлый неоплаченный счёт
    await drop_pending_invoice(context.bot, chat_id)
    try:
        await q.message.delete()
    except Exception:
        pass

    msg = await context.bot.send_invoice(
        chat_id=chat_id,
        title=f"Пополнение {lev} Lev",
        description=f"{stars} ⭐ → {lev} Lev",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{lev} Lev", amount=stars)],
        # первая кнопка обязательно «Оплатить», вторая — отмена
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"Заплатить ⭐{stars}", pay=True)],
                [InlineKeyboardButton("❌ Отмена", callback_data="invoice_cancel")],
            ]
        ),
    )
    pending_invoices[chat_id] = msg.message_id


async def pay_ok_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«OK» под «Спасибо за покупку» — то же сообщение превращается в главное меню с балансом."""
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    text = "Главное меню:"
    try:
        await q.edit_message_text(text, reply_markup=main_menu(uid))
        set_last_menu(q.message.chat_id, q.message.message_id)
    except Exception:  # noqa: BLE001
        await delete_and_send_new(q, text, reply_markup=main_menu(uid))


async def invoice_cancel_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Отмена» под счётом: счёт удаляется, возвращаемся в меню пополнения."""
    q = update.callback_query
    pending_invoices.pop(q.message.chat_id, None)
    return await shop_btn(update, context)  # delete_and_send_new удалит сам счёт


async def topup_crypto_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not CRYPTO_PAY_TOKEN:
        return await delete_and_send_new(
            q,
            "🪙 Пополнение криптой пока не подключено. Попробуй звёздами.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Назад", callback_data="shop")]]
            ),
        )
    kb = [
        [InlineKeyboardButton("💵 USDT", callback_data="topup_asset:USDT"),
         InlineKeyboardButton("💎 TON", callback_data="topup_asset:TON")],
        [InlineKeyboardButton("↩️ Назад", callback_data="shop")],
    ]
    await delete_and_send_new(q, "🪙 Выбери монету:", reply_markup=InlineKeyboardMarkup(kb))


async def topup_asset_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    asset = q.data.split(":")[1]
    if asset not in CRYPTO_TOPUP_OPTIONS:
        return
    kind = asset.lower()
    kb = [
        [InlineKeyboardButton(
            f"{amt} {asset} → {lev_for(kind, float(amt))} Lev",
            callback_data=f"topup_c:{asset}:{amt}",
        )]
        for amt in CRYPTO_TOPUP_OPTIONS[asset]
    ]
    kb.append([InlineKeyboardButton("↩️ Назад", callback_data="topup_crypto")])
    await delete_and_send_new(
        q, f"Сколько {asset} внести?", reply_markup=InlineKeyboardMarkup(kb)
    )


async def topup_crypto_amount_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, asset, amt = q.data.split(":")
    if asset not in CRYPTO_TOPUP_OPTIONS or amt not in CRYPTO_TOPUP_OPTIONS[asset]:
        return
    uid = q.from_user.id
    lev = lev_for(asset.lower(), float(amt))
    ensure_crypto_tables()
    try:
        inv = await crypto_pay_call(
            "createInvoice",
            {
                "asset": asset,
                "amount": amt,
                "description": f"Пополнение {lev} Lev в Basketball Lev",
                "payload": f"lev:{uid}:{lev}",
                "expires_in": CRYPTO_INVOICE_TTL,
                "allow_comments": False,
            },
        )
    except Exception as e:
        logging.error("createInvoice failed: %s", e)
        return await delete_and_send_new(
            q,
            "Не удалось создать счёт. Попробуй ещё раз чуть позже.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Назад", callback_data="topup_crypto")]]
            ),
        )

    inv_id = int(inv["invoice_id"])
    pay_url = inv.get("bot_invoice_url") or inv.get("pay_url")
    conn = db()
    conn.execute(
        "INSERT INTO crypto_invoices(invoice_id,user_id,asset,amount,lev,status,pay_url) "
        "VALUES(?,?,?,?,?,'active',?)",
        (inv_id, uid, asset, amt, lev, pay_url),
    )
    conn.commit()
    conn.close()
    ensure_crypto_watcher(context.application)

    await delete_and_send_new(
        q,
        f"🧾 Счёт #{inv_id}: {amt} {asset} → {lev} Lev\n\n"
        "Нажми «Оплатить» — откроется CryptoBot. После оплаты Lev начислятся "
        "автоматически в течение ~15 секунд.\n"
        "Счёт действует 1 час.",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("💳 Оплатить", url=pay_url)],
                [InlineKeyboardButton("🔄 Проверить оплату", callback_data=f"cinv_check:{inv_id}")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
            ]
        ),
    )


async def credit_crypto_invoice(bot, inv_id: int) -> bool:
    """Начислить Lev по оплаченному счёту. Защищено от двойного начисления."""
    conn = db()
    cur = conn.execute(
        "UPDATE crypto_invoices SET status='paid', paid_at=strftime('%s','now') "
        "WHERE invoice_id=? AND status='active'",
        (inv_id,),
    )
    if cur.rowcount != 1:
        conn.close()
        return False
    row = conn.execute(
        "SELECT user_id, asset, amount, lev FROM crypto_invoices WHERE invoice_id=?",
        (inv_id,),
    ).fetchone()
    conn.execute(
        "UPDATE players SET lev=COALESCE(lev,0)+? WHERE user_id=?",
        (row["lev"], row["user_id"]),
    )
    conn.execute(
        "INSERT INTO purchases(user_id,pack,lev,amount,currency,payload,status,paid_at) "
        "VALUES(?,?,?,?,?,?,'paid',strftime('%s','now'))",
        (
            row["user_id"], "crypto", row["lev"],
            int(round(float(row["amount"]) * 100)), row["asset"], f"cryptopay:{inv_id}",
        ),
    )
    conn.commit()
    conn.close()
    try:
        await bot.send_message(
            row["user_id"],
            f"✅ Пополнение зачислено: +{row['lev']} Lev ({row['amount']} {row['asset']}).\n"
            f"Баланс: {get_lev(row['user_id'])} Lev.",
            reply_markup=back_to_main_kb(),
        )
    except Exception:
        pass
    return True


async def check_crypto_invoices(bot, invoice_ids: List[int]) -> None:
    """Спросить у Crypto Pay статусы счетов и начислить оплаченные."""
    if not invoice_ids or not CRYPTO_PAY_TOKEN:
        return
    res = await crypto_pay_call(
        "getInvoices", {"invoice_ids": ",".join(str(i) for i in invoice_ids)}
    )
    items = res.get("items", []) if isinstance(res, dict) else res
    for inv in items:
        st = inv.get("status")
        iid = int(inv["invoice_id"])
        if st == "paid":
            await credit_crypto_invoice(bot, iid)
        elif st == "expired":
            conn = db()
            conn.execute(
                "UPDATE crypto_invoices SET status='expired' WHERE invoice_id=? AND status='active'",
                (iid,),
            )
            conn.commit()
            conn.close()


_crypto_watcher_task: Optional[asyncio.Task] = None
APP = None  # запущенное приложение бота (ставит server.py), нужно API Mini App

# Telegram запрещает принимать крипту за цифровые товары (Lev) — только Stars.
CRYPTO_DEPOSITS_ENABLED = os.getenv("CRYPTO_DEPOSITS_ENABLED", "0").strip() == "1"
CRYPTO_DEPOSIT_MIN = {"USDT": 0.1, "TON": 0.05}


async def create_stars_invoice_link(uid: int, stars: int) -> dict:
    """Ссылка на оплату звёздами для Mini App (WebApp.openInvoice). Lev начисляет тот же
    обработчик successful_payment, что и для счёта в чате."""
    if APP is None:
        raise ValueError("Бот не запущен")
    if stars < 1 or stars > STARS_DEPOSIT_MAX:
        raise ValueError(f"Можно от 1 до {STARS_DEPOSIT_MAX} ⭐ за раз")
    lev = lev_for("star", stars)
    if lev < 1:
        raise ValueError("Слишком мало звёзд")
    payload = f"lev_stars:{uid}:{stars}:{lev}:{secrets.token_hex(3)}"
    url = await APP.bot.create_invoice_link(
        title=f"Пополнение {lev} Lev",
        description=f"{stars} ⭐ → {lev} Lev",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{lev} Lev", amount=stars)],
    )
    return {"url": url, "stars": stars, "lev": lev}
CRYPTO_DEPOSIT_MAX = 10000.0


async def create_crypto_deposit(uid: int, asset: str, amount: float) -> dict:
    """Создать счёт CryptoBot на пополнение (сейчас ВЫКЛЮЧЕНО правилами Telegram)."""
    if not CRYPTO_DEPOSITS_ENABLED:
        raise ValueError("Пополнение — только звёздами ⭐")
    if not CRYPTO_PAY_TOKEN:
        raise ValueError("Пополнение криптой пока не подключено")
    if asset not in CRYPTO_TOPUP_OPTIONS:
        raise ValueError("Неизвестная монета")
    if amount < CRYPTO_DEPOSIT_MIN[asset] or amount > CRYPTO_DEPOSIT_MAX:
        raise ValueError(f"Сумма: от {CRYPTO_DEPOSIT_MIN[asset]:g} до {CRYPTO_DEPOSIT_MAX:g} {asset}")
    amt = f"{amount:.6f}".rstrip("0").rstrip(".")
    lev = lev_for(asset.lower(), float(amt))
    if lev <= 0:
        raise ValueError("Слишком маленькая сумма")
    ensure_crypto_tables()
    inv = await crypto_pay_call(
        "createInvoice",
        {
            "asset": asset,
            "amount": amt,
            "description": f"Пополнение {lev} Lev в Basketball Lev",
            "payload": f"lev:{uid}:{lev}",
            "expires_in": CRYPTO_INVOICE_TTL,
            "allow_comments": False,
        },
    )
    inv_id = int(inv["invoice_id"])
    pay_url = inv.get("bot_invoice_url") or inv.get("pay_url")
    conn = db()
    conn.execute(
        "INSERT INTO crypto_invoices(invoice_id,user_id,asset,amount,lev,status,pay_url) "
        "VALUES(?,?,?,?,?,'active',?)",
        (inv_id, uid, asset, amt, lev, pay_url),
    )
    conn.commit()
    conn.close()
    if APP is not None:
        ensure_crypto_watcher(APP)
    return {
        "invoice_id": inv_id,
        "asset": asset,
        "amount": amt,
        "lev": lev,
        "status": "active",
        "pay_url": pay_url,
        "mini_app_url": inv.get("mini_app_invoice_url"),
        "expires_in": CRYPTO_INVOICE_TTL,
    }


async def crypto_deposit_status(uid: int, inv_id: int) -> dict:
    """Статус счёта игрока; если ещё не оплачен — спросить CryptoBot (и зачислить)."""
    conn = db()
    row = conn.execute(
        "SELECT * FROM crypto_invoices WHERE invoice_id=? AND user_id=?", (inv_id, uid)
    ).fetchone()
    conn.close()
    if not row:
        raise ValueError("Счёт не найден")
    if row["status"] == "active" and APP is not None:
        try:
            await check_crypto_invoices(APP.bot, [inv_id])
        except Exception as e:
            logging.warning("check invoice %s failed: %s", inv_id, e)
        conn = db()
        row = conn.execute("SELECT * FROM crypto_invoices WHERE invoice_id=?", (inv_id,)).fetchone()
        conn.close()
    return {
        "invoice_id": inv_id,
        "asset": row["asset"],
        "amount": row["amount"],
        "lev": row["lev"],
        "status": row["status"],
        "pay_url": row["pay_url"],
        "balance": get_lev(uid),
    }


async def create_withdrawal(u, method: str, lev_amt: int, asset: Optional[str] = None,
                            address: Optional[str] = None, stars: Optional[int] = None) -> dict:
    """
    Создать заявку на вывод (используют и бот, и Mini App).
    u — объект с полями id и username. Для звёзд: stars — сколько ⭐, address — @username.
    """
    if method == "stars":
        raise ValueError("Вывод звёздами отключён. Выведи Lev в GRAM (TON).")
    if method not in WD_METHODS:
        raise ValueError("Неизвестный способ вывода")
    if method == "cryptobot":
        if not CRYPTO_PAY_TOKEN:
            raise ValueError("Вывод в CryptoBot временно недоступен")
        asset = "TON"  # крипта в ботах — только в сети GRAM (TON)
        dest = f"CRYPTOBOT tg_id {u.id}"
        if "cryptobot" not in get_wallets(u.id, "withdraw"):
            set_wallet(u.id, "withdraw", "cryptobot", cryptobot_value(u))
    else:
        asset = "TON"
        address = (address or get_wallets(u.id, "withdraw").get(method) or "").strip()
        if not valid_crypto_address(method, address):
            raise ValueError(
                "Укажи правильный адрес USDT TRC20 (начинается с T, 34 символа)"
                if method == "trc20"
                else "Укажи правильный адрес TON (начинается с UQ или EQ, 48 символов)"
            )
        set_wallet(u.id, "withdraw", method, address)
        dest = address
    if lev_amt < WITHDRAW_MIN:
        raise ValueError(f"Минимальная сумма вывода: {WITHDRAW_MIN} Lev")
    amount = lev_to_crypto(lev_amt, asset, method)
    if float(amount) <= 0:
        raise ValueError("Слишком маленькая сумма для вывода")
    if not sub_lev_safe(u.id, lev_amt):
        raise ValueError(f"Недостаточно Lev. Баланс: {get_lev(u.id)} Lev")
    conn = db()
    cur = conn.execute(
        "INSERT INTO withdraw_requests(user_id,lev,external_address,status,method,asset,crypto_amount) "
        "VALUES(?,?,?,'pending',?,?,?)",
        (u.id, lev_amt, dest, method, asset, amount),
    )
    wid = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    pos = conn.execute(
        "SELECT COUNT(*) AS c FROM withdraw_requests WHERE status IN ('pending','processing') AND id<=?",
        (wid,),
    ).fetchone()["c"]
    conn.close()
    status = "pending"
    if method == "cryptobot" and lev_amt <= AUTO_PAYOUT_MAX_LEV and APP is not None:
        # @CryptoBot — моментально: бот сам переводит GRAM, админу приходит отчёт
        err = await cryptobot_payout(APP.bot, wid, row)
        conn = db()
        row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
        conn.close()
        if err is None:
            status = "paid"
            try:
                await send_wd_notice(APP.bot, "✅ Выплачено автоматически\n\n" + _wd_admin_text(row))
            except Exception:
                pass
        else:
            status = "delayed"
            try:
                await send_wd_notice(
                    APP.bot,
                    f"⚠️ Автовыплата не прошла: {err}\nПополни кассу (/kassa) и нажми «Отправить».\n\n"
                    + _wd_admin_text(row),
                    reply_markup=_wd_admin_kb(wid, method),
                )
            except Exception:
                pass
            await alert_admin_low_kassa(APP.bot, wid, row, err)
    elif wd_chat_id() and APP is not None:
        try:
            await send_wd_notice(APP.bot, _wd_admin_text(row), reply_markup=_wd_admin_kb(wid, method))
        except Exception:
            pass
    return {
        "status": status,
        "id": wid,
        "lev": lev_amt,
        "asset": asset,
        "amount": amount,
        "method": method,
        "destination": "@CryptoBot" if method == "cryptobot" else dest,
        "queue_position": pos,
        "balance": get_lev(u.id),
    }


async def _create_stars_withdrawal(u, stars, address: Optional[str]) -> dict:
    """Заявка на вывод звёздами (админ покупает их на Fragment на указанный @username)."""
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        raise ValueError("Укажи количество звёзд числом")
    if stars < STARS_WITHDRAW_FRAGMENT_MIN:
        raise ValueError(f"Минимум {STARS_WITHDRAW_FRAGMENT_MIN} ⭐")
    if address:
        dest = norm_tg_username(address)
        if not dest:
            raise ValueError("Укажи username аккаунта Telegram, например @username")
        set_wallet(u.id, "withdraw", "stars", dest)
    else:
        dest = stars_destination(u.id, getattr(u, "username", None))
        if not dest:
            raise ValueError("Укажи аккаунт для звёзд в «🔐 Реквизиты»")
    lev_amt = int(stars * get_rate("star_out") + 0.999999)
    if not sub_lev_safe(u.id, lev_amt):
        raise ValueError(f"Недостаточно Lev: нужно {lev_amt}, на балансе {get_lev(u.id)}")
    conn = db()
    cur = conn.execute(
        "INSERT INTO withdraw_requests(user_id,lev,external_address,status,method,asset,crypto_amount) "
        "VALUES(?,?,?,'pending','stars','⭐',?)",
        (u.id, lev_amt, dest, str(stars)),
    )
    wid = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    pos = conn.execute(
        "SELECT COUNT(*) AS c FROM withdraw_requests WHERE status IN ('pending','processing') AND id<=?",
        (wid,),
    ).fetchone()["c"]
    conn.close()
    if APP is not None:
        try:
            await send_wd_notice(APP.bot, _wd_admin_text(row), reply_markup=_wd_admin_kb(wid, "stars"))
        except Exception:  # noqa: BLE001
            pass
    return {
        "id": wid, "lev": lev_amt, "asset": "⭐", "amount": str(stars), "method": "stars",
        "destination": dest, "queue_position": pos, "balance": get_lev(u.id),
    }


async def crypto_watcher_loop(application) -> None:
    """Фоновая проверка неоплаченных счетов (каждые 10 сек, пока есть активные)."""
    while True:
        try:
            ensure_crypto_tables()
            conn = db()
            rows = conn.execute(
                "SELECT invoice_id FROM crypto_invoices WHERE status='active' "
                "AND created_at > strftime('%s','now') - ?",
                (CRYPTO_INVOICE_TTL + 600,),
            ).fetchall()
            conn.close()
            if not rows:
                return  # нечего проверять — выходим, запустимся при новом счёте
            await check_crypto_invoices(application.bot, [r["invoice_id"] for r in rows])
        except Exception as e:
            logging.warning("crypto watcher error: %s", e)
        await asyncio.sleep(10)


def ensure_crypto_watcher(application) -> None:
    global _crypto_watcher_task
    if not CRYPTO_PAY_TOKEN:
        return
    if _crypto_watcher_task is None or _crypto_watcher_task.done():
        _crypto_watcher_task = asyncio.create_task(crypto_watcher_loop(application))


async def cinv_check_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    inv_id = int(q.data.split(":")[1])
    conn = db()
    row = conn.execute(
        "SELECT status FROM crypto_invoices WHERE invoice_id=? AND user_id=?",
        (inv_id, q.from_user.id),
    ).fetchone()
    conn.close()
    if not row:
        return await q.answer("Счёт не найден.", show_alert=True)
    if row["status"] == "active":
        try:
            await check_crypto_invoices(context.bot, [inv_id])
        except Exception as e:
            logging.warning("check invoice failed: %s", e)
        ensure_crypto_watcher(context.application)
        conn = db()
        row = conn.execute(
            "SELECT status FROM crypto_invoices WHERE invoice_id=?", (inv_id,)
        ).fetchone()
        conn.close()
    msg = {
        "paid": "✅ Оплата получена, Lev начислены!",
        "active": "⏳ Оплата пока не поступила. Если уже оплатил — подожди немного.",
        "expired": "⌛ Срок счёта истёк. Создай новый.",
    }.get(row["status"], row["status"])
    await q.answer(msg, show_alert=True)


async def buy_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Старые кнопки покупки за рубли — больше не работают."""
    q = update.callback_query
    await q.answer("Покупка за рубли отключена. Пополняй звёздами.", show_alert=True)


async def cmd_setrate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setrate <star|usdt|ton> <Lev за 1 единицу> — только админ."""
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) != 2 or context.args[0] not in DEFAULT_RATES:
        return await update.message.reply_text(
            "Использование: /setrate <ключ> <Lev за 1>\nПример: /setrate usdt 100 или /setrate usdt_out 110\n\n"
            "Ключи: star, usdt, ton (покупка) и star_out, usdt_out, ton_out (вывод)\n\n"
            f"Текущий курс:\n{rates_text('both')}",
            parse_mode=ParseMode.HTML,
        )
    try:
        val = float(context.args[1].replace(",", "."))
        assert val > 0
    except Exception:
        return await update.message.reply_text("Курс должен быть положительным числом.")
    set_config(f"rate_{context.args[0]}", str(val))
    note = ""
    if context.args[0] in ("ton_out", "ton_out_cb") and auto_rate_on():
        set_config("auto_rate", "0")
        note = "\n\n⚠️ Автокурс выключен, чтобы не перезаписать твой курс. Включить снова: /autorate on"
    elif context.args[0] in ("star", "star_usd", "margin_own", "margin_cb") and auto_rate_on():
        await refresh_auto_rates()
        note = "\n\n🔄 Автокурс пересчитан."
    await update.message.reply_text(
        f"✅ Курс обновлён.\n\n{rates_text('both')}{note}", parse_mode=ParseMode.HTML
    )


async def cmd_rates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"💱 Курс Lev\n\n{rates_text('both')}", parse_mode=ParseMode.HTML)


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.pre_checkout_query.answer(ok=True)


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Обработка успешной оплаты:
    - XTR (Telegram Stars) для дуэлей на звёзды (payload stars_match_start:...)
    - RUB для покупки Lev
    """
    u = update.message.from_user
    ensure_player(u)
    sp = update.message.successful_payment
    payload = sp.invoice_payload
    paid_invoice_mid = pending_invoices.pop(update.message.chat_id, None)  # счёт оплачен

    # ---------- 1) Оплата участия в матче на реальные Telegram Stars ----------
    if sp.currency == "XTR" and payload.startswith("stars_match_start:"):
        # payload: stars_match_start:mid:uid:stake:target:token
        try:
            _, mid, uid_s, stake_s, target_s, token = payload.split(":")
            paid_uid = int(uid_s)
        except Exception:
            logging.error("Bad stars_match_start payload: %s", payload)
            await update.message.reply_text(
                "Оплата принята, но не удалось привязать её к матчу. Напишите /support.",
                reply_markup=back_to_main_kb(),
            )
            return

        if paid_uid != u.id:
            logging.warning(
                "Stars payment user mismatch: payload uid=%s, actual=%s",
                paid_uid,
                u.id,
            )

        m = matches.get(mid)
        if not m or m.mode != "stars":
            # матч уже неактуален -> начисляем кредит
            stars_credit[u.id] = stars_credit.get(u.id, 0) + sp.total_amount
            await update.message.reply_text(
                "Матч уже неактуален, но оплата принята.\n"
                f"Вам начислен кредит {sp.total_amount} ⭐ для следующих игр.",
                reply_markup=back_to_main_kb(),
            )
            return

        paid_set = stars_match_payments.setdefault(mid, set())
        paid_set.add(u.id)

        await update.message.reply_text(
            "Оплата участия в дуэли на звёзды получена.\n"
            "Ожидаем оплату соперника.",
            reply_markup=back_to_main_kb(),
        )

        # если оба игрока оплатили — стартуем матч
        if m.p1 in paid_set and m.p2 in paid_set:
            stars_match_payments.pop(mid, None)
            await announce_start(context, m)

        return

    # ---------- 2) Пополнение Lev звёздами ----------
    if sp.currency == "XTR" and payload.startswith("lev_stars:"):
        try:
            _, _uid, stars_s, lev_s, _tok = payload.split(":")
            stars, lev_amt = int(stars_s), int(lev_s)
        except Exception:
            logging.error("Bad lev_stars payload: %s", payload)
            return await update.message.reply_text(
                "Оплата получена, но не удалось её распознать. Напишите /support.",
                reply_markup=back_to_main_kb(),
            )
        conn = db()
        try:
            conn.execute(
                "INSERT INTO purchases(user_id,pack,lev,amount,currency,payload,telegram_charge_id,status,paid_at) "
                "VALUES(?,?,?,?,?,?,?,'paid',strftime('%s','now'))",
                (u.id, "stars", lev_amt, sp.total_amount, "XTR", payload,
                 sp.telegram_payment_charge_id),
            )
        except sqlite3.IntegrityError:
            conn.close()
            return  # этот платёж уже обработан
        conn.execute(
            "UPDATE players SET lev=COALESCE(lev,0)+? WHERE user_id=?", (lev_amt, u.id)
        )
        conn.commit()
        conn.close()
        # в чате остаётся ровно одно сообщение: убираем счёт, служебное «оплачено» и старое меню
        chat_id = update.message.chat_id
        for mid in (paid_invoice_mid, update.message.message_id):
            if mid:
                try:
                    await context.bot.delete_message(chat_id, mid)
                except Exception:  # noqa: BLE001
                    pass
        await drop_last_menu(context.bot, chat_id)
        msg = await context.bot.send_message(
            chat_id,
            "Спасибо за покупку\nПерезагрузите Mini App, чтобы обновить баланс",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("OK", callback_data="pay_ok")]]),
        )
        set_last_menu(chat_id, msg.message_id)
        return

    # ---------- 3) Покупка Lev за RUB (отключено, оставлено для старых счетов) ----------
    try:
        _, pid, *_ = payload.split("_")
    except Exception:
        pid = None

    if pid not in PACKS:
        return await update.message.reply_text(
            "Оплата получена, но пакет не распознан.",
            reply_markup=back_to_main_kb(),
        )

    label, lev_amt, price_rub = PACKS[pid]

    conn = db()
    conn.execute(
        "INSERT INTO purchases(user_id,pack,lev,amount,currency,payload,telegram_charge_id,status,paid_at) "
        "VALUES(?,?,?,?,?,?,?,?,strftime('%s','now'))",
        (
            u.id,
            pid,
            lev_amt,
            price_rub * 100,
            "RUB",
            payload,
            sp.telegram_payment_charge_id,
            "paid",
        ),
    )
    conn.execute(
        "UPDATE players SET lev=COALESCE(lev,0)+? WHERE user_id=?", (lev_amt, u.id)
    )
    conn.commit()
    conn.close()

    instruction = (
        "Спасибо за покупку! 🎉\n\n"
        "Вывод Lev — в 💎 GRAM (TON): «🏦 Вывести» в главном меню."
    )

    await send_photo_best_effort(
        context.bot,
        update.effective_chat.id,
        THANKS_IMG,
        caption=instruction,
        parse_mode=ParseMode.HTML,
        reply_markup=back_to_main_kb(),
    )


async def balance_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text(
        f"💰 Баланс: {get_lev(q.from_user.id)} Lev\n"
        f"⭐ Выигранные звёзды (долг бота): {get_stars_pending(q.from_user.id)}",
        reply_markup=back_to_main_kb(),
    )


# -------------------- WITHDRAW / REQUISITES (LEV) --------------------
# -------------------- ВЫВОД LEV В КРИПТУ --------------------
WD_METHODS = {
    "cryptobot": "🤖 GRAM в @CryptoBot — моментально",
    "ton": "💎 GRAM на свой кошелёк — в течение 3 часов",
}
WD_METHOD_SHORT = {"cryptobot": "CryptoBot · GRAM", "trc20": "USDT TRC20", "ton": "GRAM-кошелёк",
                   "stars": "Звёзды (Fragment)"}
WD_DECIMALS = {"USDT": 2, "TON": 3}


def withdraw_fee_pct() -> float:
    """Комиссия за вывод в % (меняется админом: /setfee 5). По умолчанию 0."""
    try:
        return max(0.0, float(get_config("withdraw_fee_pct", "0")))
    except (TypeError, ValueError):
        return 0.0


def lev_to_crypto(lev: int, asset: str, method: Optional[str] = None) -> str:
    """Сколько монет получит игрок за lev (по курсу, минус комиссия), строкой для API."""
    key = asset.lower() + "_out"
    if method == "cryptobot" and asset == "TON":
        key = "ton_out_cb"
    rate = get_rate(key)  # курс ВЫВОДА
    net = lev * (1 - withdraw_fee_pct() / 100.0) / rate
    d = WD_DECIMALS.get(asset, 2)
    factor = 10 ** d
    val = int(net * factor + 1e-9) / factor  # округляем вниз
    return f"{val:.{d}f}"


def withdraw_menu_kb() -> InlineKeyboardMarkup:
    wa = crypto_webapp_btn("withdraw&m=ton", "💎 GRAM (TON)")
    if wa:
        # крипта оформляется во вкладке «Пополнение / вывод» Mini App
        rows = [[wa]]
    else:
        # без Mini App (например, запуск на Mac без MINIAPP_URL) — крипта прямо в чате
        rows = [[InlineKeyboardButton(lbl, callback_data=f"wd:{m}")] for m, lbl in WD_METHODS.items()]
    rows.append([history_btn("withdrawals")])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


async def withdraw_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    push_menu(context, "withdraw_menu")
    context.user_data.pop("wd", None)
    context.user_data.pop("await_wd", None)

    fee = withdraw_fee_pct()
    text = (
        f"🏦 <b>Вывод Lev</b>\n💰 Баланс: {get_lev(q.from_user.id)} Lev\n\n"
        f"Курс вывода:\n{rates_text('out')}\n"
        f"Минимум: {WITHDRAW_MIN} Lev"
        + (f" · комиссия {fee:g}%" if fee else "")
        + "\n\n🤖 В @CryptoBot — моментально\n💎 На свой кошелёк — в течение 3 часов"
        + f"\n\n<i>{RATE_NOTE}</i>"
    )
    await delete_and_send_new(q, text, reply_markup=withdraw_menu_kb(), parse_mode=ParseMode.HTML)


def _back_to_shop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Назад", callback_data="shop")]])


async def clear_pending_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Срабатывает перед любой кнопкой: если игрок ушёл из пополнения/вывода в другое меню,
    сбрасываем ожидание ввода суммы/адреса, чтобы следующее сообщение не попало не туда.
    """
    q = update.callback_query
    data = (q.data or "") if q else ""
    # идёт матч — работает только кнопка броска, остальное (меню, старые кнопки) блокируем
    if q and not data.startswith(("throw:", "wadm_", "pay_ok")) and active_match_for(q.from_user.id):
        await q.answer("🏀 Идёт матч — сначала доиграй!", show_alert=True)
        raise ApplicationHandlerStop
    if q and not data.startswith("wdack_"):
        try:
            await drop_wd_paid_msgs(context.bot, q.from_user.id)
        except Exception:  # noqa: BLE001
            pass
    if q and not data.startswith("calc"):
        context.user_data.pop("await_calc", None)
    if not data.startswith(("wd", "topup_star", "invoice_cancel")):
        context.user_data.pop("await_wd", None)
        context.user_data.pop("wd", None)


def _cancel_wd_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Назад", callback_data="withdraw_menu")]])


def _wd_amount_prompt(wd: dict, balance: int) -> str:
    asset = wd["asset"]
    where = (
        "на твой аккаунт в @CryptoBot"
        if wd["method"] == "cryptobot"
        else f"на адрес <code>{wd['address']}</code>"
    )
    return (
        f"{WD_METHODS[wd['method']]}\n"
        f"Монета: <b>{asset}</b>, {where}\n\n"
        f"Курс вывода: {get_rate(asset.lower() + '_out'):g} Lev → 1 {asset}\n"
        f"Доступно: {balance} Lev · минимум {WITHDRAW_MIN} Lev\n\n"
        "✍️ Напиши сумму Lev для вывода, например <code>500</code>"
    )


async def _ask_wd_amount(q, context):
    wd = context.user_data["wd"]
    context.user_data["await_wd"] = "amount"
    await delete_and_send_new(
        q,
        _wd_amount_prompt(wd, get_lev(q.from_user.id)),
        parse_mode=ParseMode.HTML,
        reply_markup=_cancel_wd_kb(),
    )


async def wd_method_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Выбран способ вывода: cryptobot / trc20 / ton."""
    q = update.callback_query
    await q.answer()
    method = q.data.split(":")[1]
    if method not in WD_METHODS:
        return
    context.user_data.pop("await_wd", None)

    if method == "cryptobot":
        if not CRYPTO_PAY_TOKEN:
            return await delete_and_send_new(
                q, "Вывод в CryptoBot временно недоступен.", reply_markup=_cancel_wd_kb()
            )
        context.user_data["wd"] = {"method": "cryptobot"}
        if "cryptobot" not in get_wallets(q.from_user.id, "withdraw"):
            set_wallet(q.from_user.id, "withdraw", "cryptobot", cryptobot_value(q.from_user))
        context.user_data["wd"]["asset"] = "TON"
        return await _ask_wd_amount(q, context)

    asset = "TON"
    context.user_data["wd"] = {"method": method, "asset": asset}
    context.user_data["await_wd"] = "address"

    addr = get_wallets(q.from_user.id, "withdraw").get(method)
    rows = []
    if addr:
        context.user_data["wd"]["saved_address"] = addr
        rows.append([InlineKeyboardButton(f"✅ На сохранённый: {addr[:6]}…{addr[-4:]}", callback_data="wd_saved")])
    rows.append([InlineKeyboardButton("↩️ Назад", callback_data="withdraw_menu")])
    hint = "Адрес кошелька в сети TON — начинается с UQ или EQ, 48 символов."
    await delete_and_send_new(
        q,
        f"{WD_METHODS[method]}\n\n✍️ Отправь адрес кошелька одним сообщением.\n{hint}\n\n"
        "⚠️ Проверь сеть: перевод на неверный адрес вернуть нельзя.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def wd_asset_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    asset = q.data.split(":")[1]
    wd = context.user_data.get("wd")
    if not wd or wd.get("method") != "cryptobot" or asset != "TON":
        return await withdraw_menu(update, context)
    wd["asset"] = asset
    await _ask_wd_amount(q, context)


async def wd_saved_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    wd = context.user_data.get("wd")
    if not wd or not wd.get("saved_address"):
        return await withdraw_menu(update, context)
    wd["address"] = wd["saved_address"]
    await _ask_wd_amount(q, context)


async def wd_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    """Ввод адреса или суммы во время оформления вывода."""
    u = update.effective_user
    chat_id = update.effective_chat.id
    wd = context.user_data.get("wd") or {}
    stage = context.user_data.get("await_wd")

    async def reply(t, kb=None, html=False):
        await drop_last_menu(context.bot, chat_id)
        msg = await update.message.reply_text(
            t, reply_markup=kb or _cancel_wd_kb(), parse_mode=ParseMode.HTML if html else None
        )
        set_last_menu(chat_id, msg.message_id)

    if not wd:
        context.user_data.pop("await_wd", None)
        return await reply("Выбери способ вывода:", kb=withdraw_menu_kb())

    if stage == "stars_deposit":
        try:
            stars = int(text.replace(" ", "").replace("⭐", ""))
        except ValueError:
            return await reply("Напиши количество звёзд числом, например 70.", kb=_back_to_shop_kb())
        if stars < 1 or stars > STARS_DEPOSIT_MAX:
            return await reply(f"Можно от 1 до {STARS_DEPOSIT_MAX} ⭐ за раз. Напиши другое число:", kb=_back_to_shop_kb())
        lev = lev_for("star", stars)
        context.user_data["await_wd"] = "stars_deposit"
        return await reply(
            f"⭐ {stars} ⭐ → <b>{lev} Lev</b>\n\nОплатить?",
            kb=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(f"✅ Оплатить {stars} ⭐", callback_data=f"topup_star:{stars}")],
                    [InlineKeyboardButton("↩️ Назад", callback_data="shop")],
                ]
            ),
            html=True,
        )

    if stage == "stars_amount":
        try:
            stars = int(text.replace(" ", "").replace("⭐", ""))
        except ValueError:
            return await reply("Напиши количество звёзд числом, например 100.")

        async def send(t, kb):
            await reply(t, kb=kb, html=True)

        return await _wd_stars_confirm(send, context, u.id, stars)

    if stage == "address":
        addr = text.strip()
        if not valid_crypto_address(wd.get("method", ""), addr):
            return await reply("❌ Похоже, адрес неверный. Проверь сеть и отправь адрес ещё раз:")
        wd["address"] = addr
        set_wallet(u.id, "withdraw", wd["method"], addr)  # запоминаем как реквизиты (видно и в Mini App)
        context.user_data["await_wd"] = "amount"
        return await reply(_wd_amount_prompt(wd, get_lev(u.id)), html=True)

    if stage == "amount":
        try:
            lev_amt = int(text.replace(" ", ""))
        except ValueError:
            return await reply("Сумма должна быть целым числом Lev, например 500.")
        bal = get_lev(u.id)
        if lev_amt < WITHDRAW_MIN:
            return await reply(f"Минимальная сумма вывода: {WITHDRAW_MIN} Lev.")
        if lev_amt > bal:
            return await reply(f"Недостаточно Lev. Баланс: {bal} Lev.")
        asset = wd["asset"]
        amount = lev_to_crypto(lev_amt, asset, method)
        if float(amount) <= 0:
            return await reply("Слишком маленькая сумма для вывода. Укажи больше Lev.")
        wd["lev"] = lev_amt
        wd["amount"] = amount
        context.user_data["await_wd"] = None
        where = (
            "в @CryptoBot (на твой Telegram)"
            if wd["method"] == "cryptobot"
            else f"на адрес <code>{wd['address']}</code>"
        )
        fee = withdraw_fee_pct()
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Подтвердить вывод", callback_data="wd_confirm")],
                [InlineKeyboardButton("❌ Отмена", callback_data="withdraw_menu")],
            ]
        )
        return await reply(
            "Проверь заявку:\n\n"
            f"Списать: <b>{lev_amt} Lev</b>\n"
            f"Получишь: <b>{amount} {asset}</b> {where}"
            + (f"\nКомиссия: {fee:g}%" if fee else "")
            + "\n\nLev спишутся сразу, выплата — после обработки админом. "
            "Если заявку отклонят, Lev вернутся.",
            kb=kb,
            html=True,
        )


def _wd_admin_kb(wid: int, method: str) -> InlineKeyboardMarkup:
    first = (
        InlineKeyboardButton("🤖 Отправить через CryptoBot", callback_data=f"wadm_pay:{wid}")
        if method == "cryptobot"
        else InlineKeyboardButton(
            "✅ Выплачено (купил ⭐ на Fragment)" if method == "stars" else "✅ Выплачено (отправил вручную)",
            callback_data=f"wadm_paid:{wid}",
        )
    )
    return InlineKeyboardMarkup(
        [[first], [InlineKeyboardButton("❌ Отклонить и вернуть Lev", callback_data=f"wadm_rej:{wid}")]]
    )


def wd_payment_comment(wid: int) -> str:
    """Комментарий к переводу — игрок увидит его в уведомлении @CryptoBot / кошелька."""
    return f"LEWIN: вывод #{wid} 🏀 Спасибо за игру!"


def _wd_admin_text(r) -> str:
    method = r["method"] or "old"
    if method == "cryptobot":
        dest = f"@CryptoBot → tg_id {r['user_id']}"
    elif method == "stars":
        dest = f"{r['external_address']} — купить на fragment.com → Buy Stars"
    else:
        dest = r["external_address"] or "—"
    return (
        f"💸 Заявка на вывод #{r['id']}\n"
        f"Игрок: {display_name(r['user_id'])} (id={r['user_id']})\n"
        f"Списано: {r['lev']} Lev\n"
        f"К выплате: {r['crypto_amount'] or '—'} {r['asset'] or ''}\n"
        f"Способ: {WD_METHOD_SHORT.get(method, method)}\n"
        f"Куда: {dest}\n"
        + (f"Комментарий к переводу: {wd_payment_comment(r['id'])}\n" if method == "ton" else "")
        + f"Статус: {withdraw_status_ru(r['status'])}"
    )


async def wd_confirm_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = q.from_user
    wd = context.user_data.pop("wd", None)
    context.user_data.pop("await_wd", None)
    if not wd or "lev" not in wd:
        return await withdraw_menu(update, context)

    if not sub_lev_safe(u.id, wd["lev"]):
        return await delete_and_send_new(
            q, f"Недостаточно Lev. Баланс: {get_lev(u.id)} Lev.", reply_markup=withdraw_menu_kb()
        )
    if wd["method"] == "stars":
        address = wd.get("address") or stars_destination(u.id, u.username) or f"tg_id {u.id}"
    else:
        address = wd.get("address") or f"CRYPTOBOT tg_id {u.id}"
    conn = db()
    cur = conn.execute(
        "INSERT INTO withdraw_requests(user_id,lev,external_address,status,method,asset,crypto_amount) "
        "VALUES(?,?,?,'pending',?,?,?)",
        (u.id, wd["lev"], address, wd["method"], wd["asset"], wd["amount"]),
    )
    wid = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    pos = conn.execute(
        "SELECT COUNT(*) AS c FROM withdraw_requests WHERE status IN ('pending','processing') AND id<=?",
        (wid,),
    ).fetchone()["c"]
    conn.close()

    await delete_and_send_new(
        q,
        f"✅ Заявка #{wid} создана.\n"
        f"{wd['lev']} Lev → {wd['amount']} {wd['asset']}\n"
        f"Место в очереди: {pos}\n\n"
        "Пришлём уведомление, когда выплата будет отправлена.",
        reply_markup=InlineKeyboardMarkup(
            [[history_btn("withdrawals")], [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]
        ),
    )
    if wd_chat_id():
        try:
            await send_wd_notice(context.bot, _wd_admin_text(row), reply_markup=_wd_admin_kb(wid, wd["method"]))
        except Exception:
            pass


async def _wd_notify(bot, uid: int, text: str):
    try:
        await bot.send_message(uid, text, reply_markup=back_to_main_kb())
    except Exception:
        pass


async def _wd_paid_notify(bot, uid: int, wid: int, details: str):
    """Вывод выполнен: просим игрока подтвердить, что деньги пришли."""
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Всё пришло", callback_data=f"wdack_ok:{wid}")],
            [_wd_support_btn(wid)],
        ]
    )
    try:
        msg = await bot.send_message(
            uid,
            f"✅ <b>Заявка #{wid} выведена!</b>\n{details}\n\nПроверь свой кошелёк.",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )
        set_config(f"wdmsg:{wid}", f"{uid}:{msg.message_id}:{int(time.time())}")
    except Exception:
        pass


def _wd_support_btn(wid: int) -> InlineKeyboardButton:
    """«Не пришло»: через мини-страницу — она убирает сообщение и сразу открывает чат поддержки.
    Без Mini App — обычная кнопка (сообщение уберём, ссылку пришлём)."""
    label = "❌ Не пришло — связаться с поддержкой"
    if MINIAPP_URL:
        return InlineKeyboardButton(label, web_app=WebAppInfo(url=f"{MINIAPP_URL}/go/support?wid={wid}"))
    return InlineKeyboardButton(label, callback_data=f"wdack_no:{wid}")


async def drop_wd_paid_msgs(bot, uid: int) -> None:
    """Игрок что-то нажал в боте — убираем висящие сообщения «Заявка выведена» (push он уже получил)."""
    conn = db()
    rows = conn.execute(
        "SELECT key, value FROM config WHERE key LIKE 'wdmsg:%' AND value LIKE ?", (f"{uid}:%",)
    ).fetchall()
    conn.close()
    for r in rows:
        parts = (r["value"] or "").split(":")
        set_config(r["key"], "")
        try:
            await bot.delete_message(int(parts[0]), int(parts[1]))
        except Exception:  # noqa: BLE001
            pass


async def keep_awake_loop() -> None:
    """Бесплатный Render усыпляет сервис без входящих запросов (~15 мин), и бот перестаёт
    отвечать. Раз в 10 минут стучимся к себе по внешнему адресу, чтобы не засыпал."""
    base = (os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if not base:
        return
    while True:
        await asyncio.sleep(600)
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                await client.get(f"{base}/api/health")
        except Exception as e:  # noqa: BLE001
            logging.warning("keep-awake ping failed: %s", e)


WD_MSG_TTL = 24 * 3600  # сообщение «Заявка выведена» само исчезает через сутки


async def wd_msg_cleanup_loop(application) -> None:
    """Раз в 10 минут убираем сообщения «Заявка выведена», на которые не ответили за сутки."""
    while True:
        try:
            conn = db()
            rows = conn.execute("SELECT key, value FROM config WHERE key LIKE 'wdmsg:%' AND value != ''").fetchall()
            conn.close()
            now = int(time.time())
            for r in rows:
                parts = (r["value"] or "").split(":")
                if len(parts) < 3 or now - int(parts[2]) < WD_MSG_TTL:
                    continue
                try:
                    await application.bot.delete_message(int(parts[0]), int(parts[1]))
                except Exception:  # noqa: BLE001
                    pass
                set_config(r["key"], "")
        except Exception as e:  # noqa: BLE001
            logging.warning("wd msg cleanup error: %s", e)
        await asyncio.sleep(600)


def _wd_dispute_text(uid: int, wid: int, row) -> str:
    return (
        f"⚠️ Игрок {display_name(uid)} (id={uid}) сообщил: вывод #{wid} НЕ пришёл.\n"
        f"Сумма: {row['crypto_amount'] or ''} {row['asset'] or ''} ({row['lev']} Lev)\n"
        f"Куда: {row['external_address'] or '@CryptoBot'}\n"
        "Статус: на проверке. Игрок перешёл в поддержку.\n\n"
        "Когда разберётесь — в «Lewin bot команды»:\n"
        f"✅ /wdone {wid} — выплачено (Lev остаются списанными)\n"
        f"❌ /wcancel {wid} — отмена, Lev вернутся игроку"
    )


async def wd_support_redirect(uid: int, wid: int) -> str:
    """Игрок нажал «Не пришло»: убираем сообщение о выплате, сообщаем админу, отдаём ссылку поддержки."""
    conn = db()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    conn.close()
    if not row or row["user_id"] != uid:
        return support_link()
    stored = get_config(f"wdmsg:{wid}") or ""
    if stored and APP is not None:
        try:
            chat_s, mid_s = stored.split(":")[:2]
            await APP.bot.delete_message(int(chat_s), int(mid_s))
        except Exception:  # noqa: BLE001
            pass
        set_config(f"wdmsg:{wid}", "")
        _wd_set_status(wid, "disputed", from_statuses=("paid",))
        await send_wd_notice(APP.bot, _wd_dispute_text(uid, wid, row))
    return support_link()


async def wd_ack_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ответ игрока на «вывод выполнен»: сообщение убираем, при проблеме — в поддержку."""
    q = update.callback_query
    action, wid_s = q.data.split(":")
    wid = int(wid_s)
    conn = db()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    conn.close()
    if not row or row["user_id"] != q.from_user.id:
        return await q.answer()
    set_config(f"wdmsg:{wid}", "")
    try:
        await q.message.delete()
    except Exception:
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    if action == "wdack_ok":
        return await q.answer("Отлично! Удачной игры 🏀")

    await q.answer()
    # админу — пометка в чат заявок, чтобы проверить перевод
    _wd_set_status(wid, "disputed", from_statuses=("paid",))
    await send_wd_notice(context.bot, _wd_dispute_text(row["user_id"], wid, row))
    msg = await context.bot.send_message(
        q.from_user.id,
        f"🛟 <b>Поддержка</b>\n\nНажми кнопку ниже и напиши в чат поддержки номер заявки <b>#{wid}</b> — "
        "проверим перевод.\nОтвечаем ежедневно с 10:00 до 22:00 (по Москве).",
        parse_mode=ParseMode.HTML,
        reply_markup=support_kb(),
    )
    set_last_menu(q.from_user.id, msg.message_id)


def _wd_set_status(wid: int, status: str, *, tx: Optional[str] = None,
                   reason: Optional[str] = None, refund_to: Optional[Tuple[int, int]] = None,
                   from_statuses: Tuple[str, ...] = ("pending", "processing")) -> bool:
    conn = db()
    marks = ",".join("?" * len(from_statuses))
    cur = conn.execute(
        "UPDATE withdraw_requests SET status=?, processed_at=strftime('%s','now'), "
        "tx_id=COALESCE(?, tx_id), reject_reason=COALESCE(?, reject_reason) "
        f"WHERE id=? AND status IN ({marks})",
        (status, tx, reason, wid, *from_statuses),
    )
    ok = cur.rowcount == 1
    if ok and refund_to:
        uid, lev = refund_to
        conn.execute("UPDATE players SET lev=COALESCE(lev,0)+? WHERE user_id=?", (lev, uid))
    conn.commit()
    conn.close()
    return ok


async def wd_admin_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопки админа под заявкой: отправить через CryptoBot / выплачено / отклонить."""
    q = update.callback_query
    if not is_admin(q.from_user.id):
        return await q.answer("Только для админа.", show_alert=True)
    action, wid_s = q.data.split(":")
    wid = int(wid_s)

    conn = db()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    conn.close()
    if not row:
        return await q.answer("Заявка не найдена.", show_alert=True)
    if row["status"] != "pending":
        await q.answer(f"Заявка уже: {withdraw_status_ru(row['status'])}", show_alert=True)
        try:
            await q.edit_message_text(_wd_admin_text(row))
        except Exception:
            pass
        return

    if action == "wadm_pay":
        # блокируем заявку от двойной отправки
        err = await cryptobot_payout(context.bot, wid, row)
        if err:
            return await q.answer(err[:190], show_alert=True)
    elif action == "wadm_paid":
        if not _wd_set_status(wid, "paid", tx="manual"):
            return await q.answer("Заявка уже обработана.", show_alert=True)
        # звёзды игрок видит сам (они приходят от Telegram) — без сообщения
        if row["method"] != "stars":
            await _wd_paid_notify(
                context.bot, row["user_id"], wid,
                f"{row['crypto_amount']} {row['asset']} отправлены на {row['external_address']}.",
            )
    elif action == "wadm_rej":
        if not _wd_set_status(wid, "rejected", reason="Отклонено админом",
                              refund_to=(row["user_id"], row["lev"])):
            return await q.answer("Заявка уже обработана.", show_alert=True)
        await _wd_notify(
            context.bot, row["user_id"],
            f"❌ Заявка на вывод #{wid} отклонена. {row['lev']} Lev возвращены на баланс.",
        )
    await q.answer("Готово")
    conn = db()
    row = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (wid,)).fetchone()
    conn.close()
    try:
        await q.edit_message_text(_wd_admin_text(row))
    except Exception:
        pass


async def alert_admin_low_kassa(bot, wid: int, row, err: str) -> None:
    """Автовыплата не прошла — срочное сообщение админу в чат команд."""
    try:
        need = float(row["crypto_amount"] or 0)
    except (TypeError, ValueError):
        need = 0
    top = max(5, int(need) + 2)
    text = (
        "‼️‼️‼️ СРОЧНО: ПОПОЛНИ КАССУ ‼️‼️‼️\n\n"
        f"Не прошла выплата #{wid}: {row['crypto_amount']} {row['asset']} "
        f"игроку {display_name(row['user_id'])}.\n"
        f"Причина: {err}\n\n"
        f"1️⃣ Пополни кассу: /kassa {top}\n"
        "2️⃣ В «LEWIN выводы» нажми «Отправить через CryptoBot» в этой заявке.\n\n"
        "Игроку показано: «Извините, у нас технические работы»."
    )
    chat = admin_chat_id() or ADMIN_ID
    if not chat:
        return
    try:
        await bot.send_message(chat, text)
    except Exception:  # noqa: BLE001
        if ADMIN_ID and chat != ADMIN_ID:
            try:
                await bot.send_message(ADMIN_ID, text)
            except Exception:  # noqa: BLE001
                pass


async def cryptobot_payout(bot, wid: int, row) -> Optional[str]:
    """Перевести GRAM игроку через @CryptoBot. None — успех, иначе текст ошибки."""
    if not _wd_set_status(wid, "processing", from_statuses=("pending",)):
        return "Заявка уже обрабатывается."
    params = {
        "user_id": row["user_id"],
        "asset": row["asset"],
        "amount": row["crypto_amount"],
        "spend_id": f"lev-wd-{wid}",
        "comment": wd_payment_comment(wid),
    }
    try:
        try:
            res = await crypto_pay_call("transfer", params)
        except RuntimeError as e:
            # новым приложениям Crypto Pay первые дни нельзя добавлять комментарий — шлём без него
            if "CANNOT_ATTACH_COMMENT" not in str(e):
                raise
            params.pop("comment", None)
            res = await crypto_pay_call("transfer", params)
    except Exception as e:  # noqa: BLE001
        _wd_set_status(wid, "pending", from_statuses=("processing",))
        msg = str(e)
        if "INSUFFICIENT_FUNDS" in msg:
            return "В кассе Crypto Pay не хватает GRAM"
        return f"Не удалось отправить: {msg}"
    _wd_set_status(wid, "paid", tx=f"cryptobot:{res.get('transfer_id')}")
    await _wd_paid_notify(
        bot, row["user_id"], wid,
        f"{row['crypto_amount']} {row['asset']} отправлены в @CryptoBot.",
    )
    return None


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/backup — прислать админу копию базы (только админ)."""
    if not is_admin(update.effective_user.id):
        return
    import shutil
    import tempfile

    tmp = Path(tempfile.gettempdir()) / f"lev_game_backup_{int(time.time())}.db"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(tmp)
    with dst:
        src.backup(dst)  # корректная копия даже во время работы бота
    src.close()
    dst.close()
    with open(tmp, "rb") as f:
        await update.message.reply_document(
            f, filename=tmp.name, caption=f"💾 Бэкап базы ({time.strftime('%Y-%m-%d %H:%M')})"
        )
    try:
        tmp.unlink()
    except Exception:
        pass


# ---------- ВЫВОД ЗВЁЗДАМИ (в чате, выплата админом через Fragment) ----------
async def wd_stars_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # вывод звёздами отключён — старые кнопки ведут в меню вывода (TON)
    return await withdraw_menu(update, context)


async def _wd_stars_btn_disabled(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = q.from_user
    context.user_data.pop("await_wd", None)
    dest = stars_destination(u.id, u.username)
    if not dest:
        rows = []
        wa = requisites_webapp_btn("withdraw", "🔐 Указать аккаунт для звёзд")
        if wa:
            rows.append([wa])
        rows.append([InlineKeyboardButton("↩️ Назад", callback_data="withdraw_menu")])
        return await delete_and_send_new(
            q,
            "⭐ Звёзды покупаются на аккаунт Telegram по его @username.\n\n"
            "Укажи в «🔐 Реквизиты», на какой аккаунт присылать звёзды, "
            "или задай себе username: Telegram → Настройки → Имя пользователя.",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    rate = get_rate("star_out")
    bal = get_lev(u.id)
    max_stars = int(bal // rate) if rate > 0 else 0
    context.user_data["wd"] = {"method": "stars", "address": dest}
    context.user_data["await_wd"] = "stars_amount"
    kb = [
        [InlineKeyboardButton(f"{n} ⭐ = {int(n * rate)} Lev", callback_data=f"wd_stars_n:{n}")]
        for n in STARS_WITHDRAW_PRESETS
        if n <= max_stars
    ]
    kb.append([InlineKeyboardButton("↩️ Назад", callback_data="withdraw_menu")])
    await delete_and_send_new(
        q,
        "⭐ <b>Вывод звёздами</b>\n"
        f"Звёзды придут на <b>{dest}</b>.\n"
        "Другой аккаунт можно указать в «🔐 Реквизиты».\n\n"
        f"Курс: {rate:g} Lev = 1 ⭐ · минимум {STARS_WITHDRAW_FRAGMENT_MIN} ⭐\n"
        f"Баланс: {bal} Lev (≈ {max_stars} ⭐)\n\n"
        "Выбери количество или напиши число ⭐:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def _wd_stars_confirm(send, context, uid: int, stars: int):
    """Показать подтверждение вывода звёзд (send — функция отправки меню)."""
    rate = get_rate("star_out")
    lev = int(stars * rate + 0.999999)
    if stars < STARS_WITHDRAW_FRAGMENT_MIN:
        return await send(f"Минимум {STARS_WITHDRAW_FRAGMENT_MIN} ⭐. Напиши число побольше:", _cancel_wd_kb())
    if lev > get_lev(uid):
        return await send(f"Недостаточно Lev: нужно {lev}, на балансе {get_lev(uid)}. Напиши число поменьше:", _cancel_wd_kb())
    dest = (context.user_data.get("wd") or {}).get("address")
    context.user_data["wd"] = {"method": "stars", "asset": "⭐", "amount": str(stars), "lev": lev, "address": dest}
    context.user_data["await_wd"] = None
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Подтвердить вывод", callback_data="wd_confirm")],
            [InlineKeyboardButton("❌ Отмена", callback_data="withdraw_menu")],
        ]
    )
    await send(
        "Проверь заявку:\n\n"
        f"Списать: <b>{lev} Lev</b>\n"
        f"Получишь: <b>{stars} ⭐</b>\n"
        + (f"На аккаунт: <b>{dest}</b>\n" if dest else "")
        + "\n"
        "Lev спишутся сразу, звёзды придут после обработки админом. "
        "Если заявку отклонят, Lev вернутся.",
        kb,
    )


async def wd_stars_n_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await withdraw_menu(update, context)


async def _wd_stars_n_btn_disabled(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    stars = int(q.data.split(":")[1])

    async def send(text, kb):
        await delete_and_send_new(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)

    await _wd_stars_confirm(send, context, q.from_user.id, stars)


async def cmd_setfee(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setfee <процент> — комиссия за вывод (только админ)."""
    if not is_admin(update.effective_user.id):
        return
    try:
        val = float(context.args[0].replace(",", "."))
        assert 0 <= val < 100
    except Exception:
        return await update.message.reply_text(
            f"Использование: /setfee <процент>, например /setfee 5\nСейчас: {withdraw_fee_pct():g}%"
        )
    set_config("withdraw_fee_pct", str(val))
    await update.message.reply_text(f"✅ Комиссия за вывод: {val:g}%")


async def stars_withdraw_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Кнопка '⭐ Вывести Stars' в меню Stars.
    Просит ввести сумму, затем text_any создаёт заявку (аналог /swithdraw).
    """
    q = update.callback_query
    await q.answer()

    uid = q.from_user.id

    # проверяем реквизиты (как в cmd_swithdraw)
    row = db().execute(
        "SELECT saved_requisites FROM players WHERE user_id=?",
        (uid,),
    ).fetchone()
    saved_req = row["saved_requisites"] if row else None

    if not is_crypto_requisites(saved_req):
        text = (
            "‼️ Перед выводом звёзд нужно указать реквизиты в разделе «✏️ Реквизиты».\n\n"
            "Зайди в меню: «💰 Покупка Lev / Вывод Lev» → «✏️ Реквизиты»."
        )
        try:
            await q.edit_message_text(
                text,
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            await q.message.reply_text(
                text,
                reply_markup=back_to_main_kb(),
            )
        return

    stars_pending = get_stars_pending(uid)

    if stars_pending < STARS_WITHDRAW_MIN:
        text = (
            f"Недостаточно звёзд для вывода.\n"
            f"Минимальная сумма: {STARS_WITHDRAW_MIN} ⭐.\n"
            f"Текущий баланс выигранных звёзд: {stars_pending} ⭐."
        )
        try:
            await q.edit_message_text(
                text,
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            await q.message.reply_text(
                text,
                reply_markup=back_to_main_kb(),
            )
        return

    # помечаем, что ждём от пользователя число звёзд в следующем текстовом сообщении
    context.user_data["await_stars_withdraw"] = True

    text = (
        f"Введите количество ⭐ для вывода (доступно: {stars_pending}).\n"
        f"Минимум: {STARS_WITHDRAW_MIN}.\n\n"
        "Пример: <code>50</code>"
    )

    try:
        await q.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Отмена", callback_data="stars_money_menu")]]
            ),
        )
    except Exception:
        await q.message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Отмена", callback_data="stars_money_menu")]]
            ),
        )


async def withdraw_how(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await delete_and_send_new(
        q,
        "Создайте заявку командой:\n"
        "<code>/withdraw &lt;Lev&gt;</code>\n"
        "Пример: <code>/withdraw 500</code>\n\n"
        "Выплата придёт на сохранённые крипто-реквизиты.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("↩️ Назад", callback_data="withdraw_menu")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
            ]
        ),
    )


async def withdraw_track(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    wid = int(q.data.split(":")[1])

    row = db().execute(
        "SELECT status, external_address, lev "
        "FROM withdraw_requests WHERE id=? AND user_id=?",
        (wid, q.from_user.id),
    ).fetchone()

    if not row:
        return await q.edit_message_text(
            "Заявка не найдена.",
            reply_markup=back_to_main_kb(),
        )

    status_text = withdraw_status_ru(row["status"])
    text = (
        f"📦 Заявка #{wid}: {row['lev']} Lev → {row['external_address']}\n"
        f"Статус: {status_text}"
    )

    await q.edit_message_text(
        text,
        reply_markup=back_to_main_kb(),
    )


async def requisites_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    push_menu(context, "requisites_menu")

    uid = q.from_user.id
    names = {"stars": "⭐ Звёзды (аккаунт)", "ton": "GRAM (TON)", "cryptobot": "@CryptoBot"}

    def block(purpose: str) -> str:
        w = get_wallets(uid, purpose)
        lines = [
            f"• {names[m]}: " + (f"<code>{w[m]}</code>" if m in w else "—")
            for m in WALLET_METHODS[purpose]
        ]
        return "\n".join(lines)

    text = (
        "🔐 <b>Реквизиты</b>\n\n"
        f"<b>Для вывода</b> (куда отправим выигрыш):\n{block('withdraw')}\n\n"
        "Изменить реквизиты — в Mini App. Или подключи аккаунт @CryptoBot кнопкой ниже:"
    )
    await delete_and_send_new(q, text, reply_markup=requisites_type_kb(), parse_mode=ParseMode.HTML)


async def requisites_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Старая кнопка «Изменить» — ведёт в выбор сети."""
    return await requisites_menu(update, context)


async def req_type_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Игрок выбрал тип реквизитов: TRC20 / TON / @CryptoBot."""
    q = update.callback_query
    await q.answer()
    req_type = q.data.split(":")[1]
    if req_type not in ACTIVE_REQ_TYPES:
        return
    u = q.from_user
    ensure_player(u)
    cancel_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Назад", callback_data="requisites_menu")]]
    )

    if req_type == "cryptobot":
        set_wallet(u.id, "withdraw", "cryptobot", cryptobot_value(u))
        context.user_data.pop("await_requisites", None)
        return await delete_and_send_new(
            q,
            "✅ Реквизиты сохранены: выплаты придут на твой аккаунт в @CryptoBot.\n\n"
            "⚠️ Обязательно открой @CryptoBot и нажми «Старт», иначе перевод не дойдёт.",
            reply_markup=main_menu(u.id),
        )

    context.user_data["await_requisites"] = req_type
    example = (
        "Пример: <code>TXyz…</code> (34 символа, начинается с T)"
        if req_type == "trc20"
        else "Пример: <code>UQ…</code> или <code>EQ…</code> (48 символов)"
    )
    await delete_and_send_new(
        q,
        f"{REQ_TYPES[req_type][0]}\n\n"
        "Отправь адрес кошелька одним сообщением.\n"
        f"{example}\n\n"
        "⚠️ Проверь сеть: перевод на неверный адрес вернуть нельзя.",
        parse_mode=ParseMode.HTML,
        reply_markup=cancel_kb,
    )


async def cmd_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /withdraw <Lev> <реквизиты>
    Создание заявки на вывод Lev.
    """
    u = update.effective_user
    ensure_player(u)
    return await update.message.reply_text(
        "🏦 Вывод теперь через меню — выбери способ:", reply_markup=withdraw_menu_kb()
    )
    if len(context.args) < 1:
        return await update.message.reply_text(
            "Использование: /withdraw &lt;Lev&gt;\nПример: <code>/withdraw 500</code>\n\n" + WITHDRAW_NOTE,
            parse_mode=ParseMode.HTML,
            reply_markup=back_to_main_kb(),
        )
    try:
        lev_amt = int(context.args[0])
    except ValueError:
        return await update.message.reply_text(
            "Сумма Lev должна быть числом.",
            reply_markup=back_to_main_kb(),
        )
    if lev_amt < WITHDRAW_MIN:
        return await update.message.reply_text(
            f"Минимальная сумма для вывода: {WITHDRAW_MIN} Lev.",
            reply_markup=back_to_main_kb(),
        )
    details = get_requisites(u.id)
    if not details:
        return await update.message.reply_text(
            need_requisites_text("Сначала укажи реквизиты для вывода."),
            reply_markup=requisites_type_kb(),
        )
    if not sub_lev_safe(u.id, lev_amt):
        return await update.message.reply_text(
            f"Недостаточно средств. Баланс: {get_lev(u.id)} Lev.",
            reply_markup=back_to_main_kb(),
        )
    conn = db()
    cur = conn.execute(
        "INSERT INTO withdraw_requests(user_id,lev,external_address,status) "
        "VALUES(?,?,?, 'pending')",
        (u.id, lev_amt, details),
    )
    wid = cur.lastrowid
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"Спасибо! Заявка #{wid} создана.\n"
        f"Выплата придёт на: {details}\n"
        "Админ обрабатывает заявки в порядке очереди.",
        reply_markup=back_to_main_kb(),
    )

    # уведомление админу
    if wd_chat_id():
        try:
            await send_wd_notice(
                context.bot,
                f"💸 Новая заявка на вывод Lev #{wid}\n"
                f"Игрок: {display_name(u.id)} (id={u.id})\n"
                f"Сумма: {lev_amt} Lev\n"
                f"Реквизиты: {details}",
            )
        except Exception:
            pass


# -------------------- ЗАЯВКИ НА ВЫВОД STARs --------------------
async def cmd_swithdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /swithdraw <stars>
    Создание заявки на вывод Telegram Stars (на основе stars_pending и сохранённых реквизитов).
    """
    u = update.effective_user
    ensure_player(u)

    # проверяем аргументы
    if len(context.args) < 1:
        return await update.message.reply_text(
            "Использование: /swithdraw &lt;количество_звёзд&gt;\n\n"
            "Заявка создаётся из твоего баланса выигранных звёзд (долг бота).\n"
            "Реквизиты берутся из раздела «✏️ Реквизиты».",
            parse_mode=ParseMode.HTML,
            reply_markup=back_to_main_kb(),
        )
    try:
        stars_amt = int(context.args[0])
    except ValueError:
        return await update.message.reply_text(
            "Количество звёзд должно быть целым числом.",
            reply_markup=back_to_main_kb(),
        )

    if stars_amt < STARS_WITHDRAW_MIN:
        return await update.message.reply_text(
            f"Минимальная сумма для вывода Stars: {STARS_WITHDRAW_MIN} ⭐.",
            reply_markup=back_to_main_kb(),
        )

    # проверяем реквизиты
    row = db().execute(
        "SELECT saved_requisites FROM players WHERE user_id=?",
        (u.id,),
    ).fetchone()
    saved_req = row["saved_requisites"] if row else None
    if not saved_req:
        return await update.message.reply_text(
            "‼️ Перед выводом звёзд нужно указать реквизиты в разделе «✏️ Реквизиты».\n\n"
            "Зайди в меню: «Покупка Lev / Вывод Lev» → «✏️ Реквизиты».",
            reply_markup=back_to_main_kb(),
        )

    # проверяем баланс звёзд
    current_stars = get_stars_pending(u.id)
    if current_stars < stars_amt:
        return await update.message.reply_text(
            f"Недостаточно звёзд для вывода.\n"
            f"Баланс выигранных звёзд: {current_stars} ⭐.",
            reply_markup=back_to_main_kb(),
        )

    # уменьшаем долг (stars_pending)
    if not sub_stars_pending_safe(u.id, stars_amt):
        return await update.message.reply_text(
            "Не удалось забронировать звёзды для вывода. Попробуй позже.",
            reply_markup=back_to_main_kb(),
        )

    conn = db()
    cur = conn.execute(
        "INSERT INTO star_withdraw_requests(user_id,stars,requisites,status) "
        "VALUES(?,?,?, 'pending')",
        (u.id, stars_amt, saved_req),
    )
    swid = cur.lastrowid
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"⭐ Спасибо! Заявка на вывод звёзд #{swid} создана.\n"
        f"Сумма: {stars_amt} ⭐.\n"
        "После обработки админом звёзды будут отправлены на твой Telegram-аккаунт или по указанным реквизитам.",
        reply_markup=back_to_main_kb(),
    )

    # уведомление админу
    if wd_chat_id():
        try:
            await send_wd_notice(
                context.bot,
                f"⭐ Новая заявка на вывод Stars #{swid}\n"
                f"Игрок: {display_name(u.id)} (id={u.id})\n"
                f"Сумма: {stars_amt} ⭐\n"
                f"Реквизиты: {saved_req}",
            )
        except Exception:
            pass


# -------------------- ИСТОРИЯ ВЫВОДОВ ДЛЯ ИГРОКА --------------------
async def stars_withdraw_history_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Кнопка '📜 История вывода Stars'
    """
    q = update.callback_query
    await q.answer()

    rows = db().execute(
        "SELECT id, stars, status, created_at, processed_at "
        "FROM star_withdraw_requests "
        "WHERE user_id=? ORDER BY id DESC LIMIT 20",
        (q.from_user.id,),
    ).fetchall()

    if not rows:
        return await delete_and_send_new(
            q,
            "История вывода Stars пуста.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )

    lines = ["📜 История вывода Stars:"]
    for r in rows:
        st = r["status"]
        st_ru = {
            "pending": "в процессе",
            "paid": "выплачена",
            "rejected": "отклонена",
        }.get(st, st)
        lines.append(f"#{r['id']}: {r['stars']} ⭐ — {st_ru}")

    await delete_and_send_new(
        q,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
    )


async def lev_withdraw_history_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Кнопка '📜 История вывода Lev'
    """
    q = update.callback_query
    await q.answer()

    rows = db().execute(
        "SELECT id, lev, status, external_address, crypto_amount, asset "
        "FROM withdraw_requests "
        "WHERE user_id=? ORDER BY id DESC LIMIT 20",
        (q.from_user.id,),
    ).fetchall()

    if not rows:
        return await delete_and_send_new(
            q,
            "История вывода Lev пуста.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )

    lines = ["📜 История вывода Lev:"]
    for r in rows:
        st_ru = withdraw_status_ru(r["status"])
        lines.append(
            f"#{r['id']}: {r['lev']} Lev → "
            + (f"{r['crypto_amount']} {r['asset']}" if r["crypto_amount"] else str(r["external_address"]))
            + f" — {st_ru}"
        )

    await delete_and_send_new(
        q,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
    )


# -------------------- ADMIN: ВЫВОД LEV --------------------
async def wlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Очередь заявок на вывод (по порядку), у каждой — кнопки обработки."""
    if not is_admin(update.effective_user.id):
        return
    conn = db()
    rows = conn.execute(
        "SELECT * FROM withdraw_requests WHERE status IN ('pending','processing') ORDER BY id ASC LIMIT 15"
    ).fetchall()
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM withdraw_requests WHERE status IN ('pending','processing')"
    ).fetchone()["c"]
    conn.close()
    if not rows:
        return await update.message.reply_text("✅ Очередь на вывод пуста.")
    await update.message.reply_text(f"📋 Заявок в очереди: {total}" + (" (показаны первые 15)" if total > 15 else ""))
    for r in rows:
        await update.message.reply_text(
            _wd_admin_text(r), reply_markup=_wd_admin_kb(r["id"], r["method"] or "manual")
        )


async def wapprove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        return await update.message.reply_text(
            "Использование: /wapprove <id>",
            reply_markup=back_to_main_kb(),
        )
    wid = int(context.args[0])
    tx_id = f"tx_{wid}_{int(time.time())}"
    conn = db()
    cur = conn.execute(
        "UPDATE withdraw_requests "
        "SET status='paid', processed_at=strftime('%s','now'), tx_id=? "
        "WHERE id=? AND status='pending'",
        (tx_id, wid),
    )
    updated = cur.rowcount
    conn.commit()
    conn.close()
    if not updated:
        return await update.message.reply_text(
            "Заявка не найдена или уже обработана.",
            reply_markup=back_to_main_kb(),
        )
    await update.message.reply_text(
        f"✅ Заявка #{wid} по Lev отмечена как выплаченная. TX: {tx_id}",
        reply_markup=back_to_main_kb(),
    )


async def wreject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) < 2:
        return await update.message.reply_text(
            "Использование: /wreject <id> <причина>",
            reply_markup=back_to_main_kb(),
        )
    wid = int(context.args[0])
    reason = " ".join(context.args[1:])[:200]
    conn = db()
    row = conn.execute(
        "SELECT user_id,lev,status FROM withdraw_requests WHERE id=?", (wid,)
    ).fetchone()
    if not row:
        conn.close()
        return await update.message.reply_text(
            "Заявка не найдена.",
            reply_markup=back_to_main_kb(),
        )
    if row["status"] != "pending":
        conn.close()
        return await update.message.reply_text(
            "Заявка уже обработана.",
            reply_markup=back_to_main_kb(),
        )
    conn.execute(
        "UPDATE withdraw_requests "
        "SET status='rejected', processed_at=strftime('%s','now') "
        "WHERE id=?",
        (wid,),
    )
    # возвращаем Lev
    conn.execute(
        "UPDATE players SET lev=lev+? WHERE user_id=?",
        (row["lev"], row["user_id"]),
    )
    conn.commit()
    conn.close()
    await update.message.reply_text(
        f"❌ Заявка #{wid} по Lev отклонена: {reason}",
        reply_markup=back_to_main_kb(),
    )

# -------------------- АДМИН ПО ЗВЁЗДАМ --------------------
async def stars_admin_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /starslist — показать игроков с ненулевым балансом выигранных звёзд
    вместе с их реквизитами и кнопками для обнуления.
    """
    if not is_admin(update.effective_user.id):
        return

    rows = db().execute(
        """
        SELECT user_id, stars_pending, saved_requisites
        FROM players
        WHERE COALESCE(stars_pending,0) > 0
        ORDER BY stars_pending DESC
        LIMIT 50
        """
    ).fetchall()

    if not rows:
        return await update.message.reply_text(
            "Сейчас нет игроков с выигранными звёздами.",
            reply_markup=back_to_main_kb(),
        )

    total = 0
    lines: list[str] = ["⭐ Выигранные звёзды (долг бота):\n"]
    kb_rows: list[list[InlineKeyboardButton]] = []

    for r in rows:
        uid = r["user_id"]
        stars = r["stars_pending"]
        total += stars
        name = display_name(uid)
        req = r["saved_requisites"] or "—"

        lines.append(f"• {name} — {stars} ⭐")
        lines.append(f"  Реквизиты: {req}\n")

        kb_rows.append(
            [InlineKeyboardButton(
                f"Обнулить {name} ({stars}⭐)",
                callback_data=f"stars_clear:{uid}",
            )]
        )

    lines.append(f"Итого к выплате: {total} ⭐")

    kb_rows.append(
        [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")]
    )

    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(kb_rows),
    )


async def stars_clear_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Кнопка 'stars_clear:<uid>' — админ обнуляет баланс выигранных звёзд.
    После обнуления игрок сразу пропадает из списка.
    """
    q = update.callback_query
    await q.answer()

    if not is_admin(q.from_user.id):
        return await q.answer("Нет доступа.", show_alert=True)

    _, uid_str = q.data.split(":")
    uid = int(uid_str)

    # Обнуляем баланс звёзд
    conn = db()
    conn.execute(
        "UPDATE players SET stars_pending = 0 WHERE user_id=?",
        (uid,),
    )
    conn.commit()
    conn.close()

    # Пересобираем список после обнуления
    rows = db().execute(
        """
        SELECT user_id, stars_pending, saved_requisites
        FROM players
        WHERE COALESCE(stars_pending,0) > 0
        ORDER BY stars_pending DESC
        LIMIT 50
        """
    ).fetchall()

    if not rows:
        # Если больше никого нет — показываем, что списки пусты
        return await q.edit_message_text(
            "Все долги по звёздам обнулены.\n"
            "Сейчас нет игроков с выигранными звёздами.",
            reply_markup=back_to_main_kb(),
        )

    total = 0
    lines: list[str] = ["⭐ Выигранные звёзды (долг бота):\n"]
    kb_rows: list[list[InlineKeyboardButton]] = []

    for r in rows:
        r_uid = r["user_id"]
        stars = r["stars_pending"]
        total += stars
        name = display_name(r_uid)
        req = r["saved_requisites"] or "—"

        lines.append(f"• {name} — {stars} ⭐")
        lines.append(f"  Реквизиты: {req}\n")

        kb_rows.append(
            [InlineKeyboardButton(
                f"Обнулить {name} ({stars}⭐)",
                callback_data=f"stars_clear:{r_uid}",
            )]
        )

    lines.append(f"Итого к выплате: {total} ⭐")

    kb_rows.append(
        [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")]
    )

    # Обновляем то же сообщение, чтобы игрок сразу исчез из списка
    await q.edit_message_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(kb_rows),
    )

    # (опционально) уведомим игрока
    try:
        await context.bot.send_message(
            uid,
            "⭐ Ваш баланс выигранных звёзд был обнулён администратором "
            "(предполагается, что звёзды уже начислены на Telegram-аккаунт).",
            reply_markup=back_to_main_kb(),
        )
    except Exception:
        pass
# -------------------- ADMIN: ВЫВОД STARS --------------------
async def swlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /swlist — список заявок на вывод Stars (по умолчанию только pending).
    """
    if not is_admin(update.effective_user.id):
        return
    status_filter = "pending"
    if context.args:
        # /swlist all  -> показать все
        if context.args[0] == "all":
            status_filter = None

    if status_filter:
        rows = db().execute(
            "SELECT * FROM star_withdraw_requests "
            "WHERE status=? ORDER BY id DESC LIMIT 50",
            (status_filter,),
        ).fetchall()
    else:
        rows = db().execute(
            "SELECT * FROM star_withdraw_requests "
            "ORDER BY id DESC LIMIT 50",
        ).fetchall()

    if not rows:
        return await update.message.reply_text(
            "Заявок на вывод Stars нет.",
            reply_markup=back_to_main_kb(),
        )

    lines = ["Заявки на вывод Stars:"]
    for r in rows:
        st = r["status"]
        st_ru = {
            "pending": "в процессе",
            "paid": "выплачена",
            "rejected": "отклонена",
        }.get(st, st)
        lines.append(
            f"#{r['id']} | u{r['user_id']} | {r['stars']} ⭐ | {st_ru} | {r['requisites']}"
        )

    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=back_to_main_kb(),
    )


async def swapprove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /swapprove <id> [комментарий]
    Админ помечает заявку Stars как выплаченную.
    """
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        return await update.message.reply_text(
            "Использование: /swapprove <id> [комментарий]",
            reply_markup=back_to_main_kb(),
        )
    swid = int(context.args[0])
    comment = " ".join(context.args[1:])[:200] if len(context.args) > 1 else ""

    conn = db()
    row = conn.execute(
        "SELECT user_id,stars,status FROM star_withdraw_requests WHERE id=?",
        (swid,),
    ).fetchone()
    if not row:
        conn.close()
        return await update.message.reply_text(
            "Заявка не найдена.",
            reply_markup=back_to_main_kb(),
        )
    if row["status"] != "pending":
        conn.close()
        return await update.message.reply_text(
            "Заявка уже обработана.",
            reply_markup=back_to_main_kb(),
        )

    conn.execute(
        "UPDATE star_withdraw_requests "
        "SET status='paid', processed_at=strftime('%s','now'), comment=? "
        "WHERE id=?",
        (comment, swid),
    )
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"✅ Заявка Stars #{swid} отмечена как выплаченная.",
        reply_markup=back_to_main_kb(),
    )

    # уведомляем игрока
    try:
        await context.bot.send_message(
            row["user_id"],
            f"⭐ Ваша заявка на вывод звёзд #{swid} выплачена. Спасибо, что играете!",
            reply_markup=back_to_main_kb(),
        )
    except Exception:
        pass


async def swreject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /swreject <id> <причина>
    Отклонить заявку Stars, вернуть звёзды в долг бота.
    """
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) < 2:
        return await update.message.reply_text(
            "Использование: /swreject <id> <причина>",
            reply_markup=back_to_main_kb(),
        )
    swid = int(context.args[0])
    reason = " ".join(context.args[1:])[:200]

    conn = db()
    row = conn.execute(
        "SELECT user_id,stars,status FROM star_withdraw_requests WHERE id=?",
        (swid,),
    ).fetchone()
    if not row:
        conn.close()
        return await update.message.reply_text(
            "Заявка не найдена.",
            reply_markup=back_to_main_kb(),
        )
    if row["status"] != "pending":
        conn.close()
        return await update.message.reply_text(
            "Заявка уже обработана.",
            reply_markup=back_to_main_kb(),
        )

    # помечаем как отклонённую
    conn.execute(
        "UPDATE star_withdraw_requests "
        "SET status='rejected', processed_at=strftime('%s','now'), comment=? "
        "WHERE id=?",
        (reason, swid),
    )
    # возвращаем звёзды в долг (stars_pending)
    conn.commit()
    conn.close()

    add_stars_pending(row["user_id"], row["stars"])

    await update.message.reply_text(
        f"❌ Заявка Stars #{swid} отклонена: {reason}",
        reply_markup=back_to_main_kb(),
    )

    # уведомляем игрока
    try:
        await context.bot.send_message(
            row["user_id"],
            f"❌ Ваша заявка на вывод звёзд #{swid} отклонена.\nПричина: {reason}\n"
            "Звёзды возвращены на ваш баланс выигранных звёзд.",
            reply_markup=back_to_main_kb(),
        )
    except Exception:
        pass
# -------------------- GAME FLOW --------------------
# Отдельная очередь для матчмейкинга в звёздном режиме:
# ключ — "stake:target", значение — список match_id
stars_queue: Dict[str, List[str]] = {}
# Оплаты матчей на звёзды: mid -> set(user_id, которые уже оплатили)
stars_match_payments: Dict[str, set[int]] = {}
# Кредит звёзд: user_id -> сколько Stars пользователь уже заплатил,
# но матч не начался (можно использовать в следующих играх)
stars_credit: Dict[int, int] = defaultdict(int)


PLAYABLE_MODES = ("mm", "friend")  # тренировка и игры на звёзды отключены


async def mode_unavailable(q) -> None:
    await delete_and_send_new(
        q,
        "Этот режим больше недоступен. Игра идёт только на Lev: матчмейкинг или игра с другом.",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("▶️ Играть", callback_data="play_menu")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
            ]
        ),
    )


def active_match_for(uid: int) -> Optional[Match]:
    """Матч, который сейчас идёт у игрока (начат и ещё не завершён)."""
    for m in matches.values():
        if m.started and uid in (m.p1, m.p2) and m.mode != "train":
            return m
    return None


def charge_stakes(m: Match) -> Optional[int]:
    """
    Списать ставку с обоих игроков в момент старта матча.
    Возвращает None, если всё списано, иначе id игрока, у которого не хватило Lev
    (у второго ничего не списывается / списанное возвращается).
    """
    if m.stake <= 0 or m.p2 is None:
        return None
    if not sub_lev_safe(m.p1, m.stake):
        return m.p1
    if not sub_lev_safe(m.p2, m.stake):
        add_lev(m.p1, m.stake)
        return m.p2
    return None


def opponent_of(m: Match, uid: int) -> Optional[int]:
    if uid == m.p1:
        return m.p2
    if uid == m.p2:
        return m.p1
    return None


def equal_throws(m: Match) -> bool:
    return m.p2 is not None and m.throws.get(m.p1, 0) == m.throws.get(m.p2, 0)


async def choose_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    mode = q.data.split(":")[1]
    if mode not in PLAYABLE_MODES:
        return await mode_unavailable(q)

    # 🔥 Проверка реквизитов — без них нельзя в матчмейкинг и дуэль на Lev
    if mode in ("mm", "friend") and not has_requisites(q.from_user.id):
        return await delete_and_send_new(
            q,
            need_requisites_text("Перед игрой с другими игроками нужно указать реквизиты для вывода."),
            reply_markup=requisites_type_kb(),
        )

    # Новый поток для дуэли с другом (Lev):
    if mode == "friend":
        context.user_data["await_friend_stake"] = True
        return await delete_and_send_new(
            q,
            "Введи сумму Lev, на которую хочешь сыграть с другом.\n"
            "Пример: <code>50</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]
            ),
        )

    if mode == "mm":
        bal = get_lev(q.from_user.id)
        btns = [
            InlineKeyboardButton(f"{s_} Lev", callback_data=f"mm_stake:{s_}") for s_ in MM_STAKES
        ]
        return await delete_and_send_new(
            q,
            f"🎯 Матчмейкинг — на сколько играем?\n💰 Баланс: {bal} Lev\n\n"
            "Соперник подбирается с такой же ставкой. Ставка спишется, когда матч начнётся.",
            reply_markup=InlineKeyboardMarkup(
                [btns[:2], btns[2:], [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]
            ),
        )

    # Остальные режимы стартуют сразу — игра на попадание, цель выбирать не нужно
    return await choose_goal(update, context, mode=mode)


async def mm_stake_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Выбрана ставка матчмейкинга (25/100/500/1000)."""
    q = update.callback_query
    stake = int(q.data.split(":")[1])
    if stake not in MM_STAKES:
        return await q.answer()
    bal = get_lev(q.from_user.id)
    if bal < stake:
        await q.answer()
        return await delete_and_send_new(
            q,
            f"❗ Не хватает Lev для ставки {stake}. Твой баланс: {bal} Lev.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("💸 Пополнить Lev", callback_data="shop")],
                    [InlineKeyboardButton("↩️ Другая ставка", callback_data="mode:mm")],
                    [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
                ]
            ),
        )
    await q.answer()
    context.user_data["mm_stake"] = stake
    return await choose_goal(update, context, mode="mm")


async def stars_menu_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Подменю '⭐ Матчмейкинг на звёзды' из раздела ИГРАТЬ.
    """
    q = update.callback_query
    await q.answer()
    return await mode_unavailable(q)  # игры на звёзды отключены

    push_menu(context, "stars_menu")  # важно для кнопки "назад"

    # --- нет реквизитов ---
    if not has_requisites(q.from_user.id):
        return await delete_and_send_new(
            q,
            need_requisites_text("Перед игрой на звёзды нужно указать реквизиты для вывода."),
            reply_markup=requisites_type_kb(),
        )

    # --- реквизиты есть ---
    text = (
        "⭐ Выберите формат дуэли на звёзды:\n"
        "• Ставка — количество Telegram Stars с каждого игрока.\n"
        "• Победитель забирает весь банк (2× ставка).\n"
        "• Звёзды отображаются как «долг бота» в профиле и выводятся по заявке."
    )

    kb = [
        [InlineKeyboardButton("1 ⭐ · на попадание", callback_data=f"stars_join:1:{GAME_TARGET}")],
        [InlineKeyboardButton("25 ⭐ · на попадание", callback_data=f"stars_join:25:{GAME_TARGET}")],
        [InlineKeyboardButton("50 ⭐ · на попадание", callback_data=f"stars_join:50:{GAME_TARGET}")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ]
    markup = InlineKeyboardMarkup(kb)

    await delete_and_send_new(q, text, reply_markup=markup)



async def schedule_turn_timeout(
    mid: str,
    player_id: int,
    turn_started_ts: float,
    context: ContextTypes.DEFAULT_TYPE,
):
    """
    Таймер на ход: если игрок не успел за TURN_TIMEOUT секунд — тех.поражение.
    """
    await asyncio.sleep(TURN_TIMEOUT)
    m = matches.get(mid)
    if not m or not m.started:
        return
    # ход уже перешёл к другому или был сделан новый бросок
    if m.turn != player_id:
        return
    if m.last_turn_change_ts > turn_started_ts:
        return

    # игрок не сделал ход вовремя → тех.поражение
    loser_id = player_id
    # в тренировке, если вдруг бот — игнорируем
    if m.mode == "train" and loser_id == BOT_ID:
        return

    await finish_timeout_loss(m, loser_id, context)


async def choose_goal(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: Optional[str] = None):
    q = update.callback_query
    if mode is None:
        await q.answer()
        _, mode, _t = q.data.split(":")
    if mode not in PLAYABLE_MODES:
        return await mode_unavailable(q)
    # игра всегда на попадание (старые кнопки «до N» тоже ведут сюда)
    target = GAME_TARGET

    # ---------- ТРЕНИРОВКА ----------
    if mode == "train":
        mid = secrets.token_hex(6)
        m = Match(
            match_id=mid,
            mode=mode,
            target=target,
            stake=0,
            p1=q.from_user.id,
            p2=BOT_ID,
            score={q.from_user.id: 0, BOT_ID: 0},
            throws={q.from_user.id: 0, BOT_ID: 0},
            started=True,
            turn=q.from_user.id,
            first_throw_done={q.from_user.id: False},
            last_turn_change_ts=time.time(),
        )
        matches[mid] = m
        await q.edit_message_text(
            f"🎓 Тренировка на попадание. Ваш ход — бросайте!",
            reply_markup=None,
        )
        await context.bot.send_message(
            q.from_user.id,
            "Ваш ход! Это ваш 1-й бросок.\n\n"
            "⏱ На ход даётся 1.5 минуты. Не успеешь — поражение по времени.",
            reply_markup=play_controls(mid, first=True),
        )
        # таймер на ход
        asyncio.create_task(
            schedule_turn_timeout(mid, q.from_user.id, m.last_turn_change_ts, context)
        )
        return

    # ---------- PvP-режимы на Lev (mm / friend) ----------
    if mode == "mm":
        stake = context.user_data.pop("mm_stake", DEFAULT_STAKE_LEV)
        if stake not in MM_STAKES:
            stake = DEFAULT_STAKE_LEV
    else:
        # friend — берём пользовательскую ставку
        stake = context.user_data.pop("friend_stake", None)
        if stake is None or stake <= 0:
            stake = DEFAULT_STAKE_LEV

    bal = get_lev(q.from_user.id)
    if bal < stake:
        return await q.edit_message_text(
            f"❗ Не хватает Lev для ставки ({stake}). Ваш баланс: {bal} Lev.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("💸 Купить Lev", callback_data="shop")],
                    [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")],
                ]
            ),
        )
    # Ставка НЕ списывается сейчас — только когда матч начнётся.

    mid = secrets.token_hex(6)
    m = Match(
        match_id=mid,
        mode=mode,
        target=target,
        stake=stake,
        p1=q.from_user.id,
        score={q.from_user.id: 0},
        throws={q.from_user.id: 0},
        started=False,
        first_throw_done={q.from_user.id: False},
        last_turn_change_ts=time.time(),
    )
    matches[mid] = m

    # матчмейкинг Lev
    if mode == "mm":
        mm_queue.setdefault(stake, []).append(mid)  # очередь по ставке
        await q.edit_message_text(
            f"🎯 Вы в очереди (игра на попадание). Ставка: {stake} Lev — спишется, когда найдётся соперник и матч начнётся.\nЖдём соперника…",
            reply_markup=back_to_main_kb(),
        )
        asyncio.create_task(
            mm_timeout(mid, stake, q.from_user.id, stake)
        )
        await try_matchmaking(stake, context)
        return

    # дуэль по ссылке с произвольной ставкой (Lev, friend)
    token = secrets.token_urlsafe(6)
    invites[token] = {
        "creator_id": q.from_user.id,
        "target": target,
        "stake": stake,
        "match_id": mid,
    }
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=invite_{token}"
    share_text = (
        f"🏀 ПРИГЛАШЕНИЕ НА ИГРУ ({stake} LEV)\n"
        "Перейдя по этой ссылке, вы сможете принять или отказаться от приглашения 👆"
    )
    share_url = (
        "https://t.me/share/url?url=" + urllib.parse.quote(link, safe="")
        + "&text=" + urllib.parse.quote(share_text, safe="")
    )
    await q.edit_message_text(
        f"🤝 <b>Дуэль на попадание — {stake} Lev</b>\n"
        "Ставка спишется у обоих, когда друг примет приглашение и матч начнётся.\n\n"
        "Нажми «📨 Отправить приглашение» и выбери друга — или перешли ему это:\n\n"
        f"<b>🏀 ПРИГЛАШЕНИЕ НА ИГРУ ({stake} LEV)</b>\n"
        "Перейдя по этой ссылке, вы сможете принять или отказаться от приглашения:\n"
        f"{link}",
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📨 Отправить приглашение", url=share_url)],
                [InlineKeyboardButton("❌ Отменить приглашение", callback_data=f"invite_cancel:{token}")],
            ]
        ),
    )
    # запомним сообщение со ссылкой — при отмене заменим его, а не пришлём новое
    invites[token]["chat_id"] = q.message.chat_id
    invites[token]["message_id"] = q.message.message_id


async def stars_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Пользователь выбрал формат звёздной дуэли (callback stars_join:stake:target).

    На этом шаге: только ставим игрока в очередь БЕЗ оплаты.
    Оплата произойдёт ПОСЛЕ нахождения соперника.
    """
    q = update.callback_query
    await q.answer()
    return await mode_unavailable(q)  # игры на звёзды отключены
    _, stake_s, target_s = q.data.split(":")
    stake = int(stake_s)
    target = GAME_TARGET  # игра на попадание

    mid = secrets.token_hex(6)
    m = Match(
        match_id=mid,
        mode="stars",
        target=target,
        stake=stake,  # ставка в Telegram Stars с игрока
        p1=q.from_user.id,
        score={q.from_user.id: 0},
        throws={q.from_user.id: 0},
        started=False,
        first_throw_done={q.from_user.id: False},
        last_turn_change_ts=time.time(),
    )
    matches[mid] = m

    key = f"{stake}:{target}"
    stars_queue.setdefault(key, []).append(mid)

    await q.edit_message_text(
        f"⭐ Вы в очереди на дуэль на звёзды.\n"
        f"Ставка: {stake} ⭐ с игрока (банк: {stake * 2} ⭐).\n"
        "Игра на попадание.\n\n"
        "Ждём соперника…",
        reply_markup=back_to_main_kb(),
    )

    # тайм-аут ожидания соперника
    asyncio.create_task(stars_mm_timeout(mid, key, q.from_user.id))
    await try_stars_matchmaking(key, context)


async def mm_timeout(mid: str, target: int, uid: int, stake: int):
    await asyncio.sleep(MATCHMAKING_TIMEOUT)
    m = matches.get(mid)
    if not m or m.p2:
        return
    try:
        mm_queue.get(target, []).remove(mid)
    except ValueError:
        pass
    matches.pop(mid, None)
    # ставка не списывалась — возвращать нечего


async def stars_mm_timeout(mid: str, key: str, uid: int):
    await asyncio.sleep(MATCHMAKING_TIMEOUT)
    m = matches.get(mid)
    if not m or m.p2:
        return
    lst = stars_queue.get(key, [])
    try:
        lst.remove(mid)
    except ValueError:
        pass
    if not lst:
        stars_queue.pop(key, None)
    matches.pop(mid, None)
    # тут специально без сообщений — тихое снятие с очереди


async def announce_start(context: ContextTypes.DEFAULT_TYPE, m: Match):
    # кто бросает первым — случайно (честные 50 на 50 до начала матча)
    if m.p2 is not None and secrets.randbelow(2):
        m.p1, m.p2 = m.p2, m.p1
    m.started = True
    m.turn = m.p1
    m.last_turn_change_ts = time.time()
    first_name = display_name(m.p1)
    # во время матча никаких меню: убираем старые сообщения с кнопками у обоих игроков
    # и прячем кнопку Mini App (вернётся, когда матч закончится)
    for pid in (m.p1, m.p2):
        if pid and pid != BOT_ID:
            try:
                await drop_last_menu(context.bot, pid)
            except Exception:  # noqa: BLE001
                pass
            await set_match_menu(context.bot, pid, hidden=True)

    if m.mode == "stars":
        stake_text = f"{m.stake} ⭐"
    else:
        stake_text = f"{m.stake} Lev"

    m.start_msg = {}
    first_msg = await context.bot.send_message(
        m.p1,
        f"🔥 Матч начат! Игра на попадание. Ставка: {stake_text}.\nПервый ход: {first_name}\n"
        f"Это ваш 1-й бросок.\n\n"
        "⏱ На каждый ход даётся 1.5 минуты. Не успеешь — тех.поражение по времени.",
        reply_markup=play_controls(m.match_id, first=True),
    )
    m.start_msg[m.p1] = first_msg.message_id
    if m.p2:
        m.score.setdefault(m.p2, 0)
        m.throws.setdefault(m.p2, 0)
        m.first_throw_done.setdefault(m.p2, False)
        second_msg = await context.bot.send_message(
            m.p2,
            f"🔥 Матч начат! Игра на попадание. Ставка: {stake_text}.\nПервый ход: {first_name}\n"
            "⏱ На каждый ход даётся 1.5 минуты.\nЖди свой ход — кнопка броска появится здесь.",
        )
        if m.p2 != BOT_ID:
            m.start_msg[m.p2] = second_msg.message_id

    # таймер хода для первого игрока
    asyncio.create_task(
        schedule_turn_timeout(m.match_id, m.p1, m.last_turn_change_ts, context)
    )


async def try_matchmaking(target: int, context: ContextTypes.DEFAULT_TYPE):
    q = mm_queue.setdefault(target, [])  # target здесь — ставка (своя очередь на каждую)
    while len(q) >= 2:
        mid1, mid2 = q.pop(0), q.pop(0)
        m1, m2 = matches.get(mid1), matches.get(mid2)
        if not m1 or not m2:
            for mid, mm in ((mid1, m1), (mid2, m2)):
                if mm:
                    q.insert(0, mid)
            continue
        if m1.p1 == m2.p1:
            # один и тот же игрок встал в очередь дважды — оставляем одну заявку
            matches.pop(mid2, None)
            q.insert(0, mid1)
            break

        m1.p2 = m2.p1
        # списываем ставки только сейчас, когда матч начинается
        short = charge_stakes(m1)
        if short is not None:
            keep_mid = mid2 if short == m1.p1 else mid1
            drop_mid = mid1 if short == m1.p1 else mid2
            m1.p2 = None
            matches.pop(drop_mid, None)
            q.insert(0, keep_mid)
            try:
                await context.bot.send_message(
                    short,
                    f"❗ Соперник найден, но на балансе не хватает Lev для ставки ({m1.stake}). "
                    "Ты убран из очереди.",
                    reply_markup=back_to_main_kb(),
                )
            except Exception:
                pass
            continue

        m1.score[m1.p2] = 0
        m1.throws[m1.p2] = 0
        m1.first_throw_done[m1.p2] = False
        matches.pop(mid2, None)
        await announce_start(context, m1)


async def try_stars_matchmaking(key: str, context: ContextTypes.DEFAULT_TYPE):
    lst = stars_queue.get(key, [])
    while len(lst) >= 2:
        mid1, mid2 = lst.pop(0), lst.pop(0)
        m1, m2 = matches.get(mid1), matches.get(mid2)
        if not m1 or not m2:
            continue

        # формируем пару
        m1.p2 = m2.p1
        m1.score[m1.p2] = 0
        m1.throws[m1.p2] = 0
        m1.first_throw_done[m1.p2] = False
        matches.pop(mid2, None)

        # для этого матча будем отслеживать, кто оплатил
        stars_match_payments[m1.match_id] = set()

        # отправляем обоим запрос на оплату Stars
        await send_stars_payment_request(context, m1)

        # запускаем таймер на оплату (например, 5 минут)
        asyncio.create_task(stars_payment_timeout(m1.match_id, context, timeout=300))

    if not lst:
        stars_queue.pop(key, None)


async def send_stars_payment_request(context: ContextTypes.DEFAULT_TYPE, m: Match):
    """
    Отправляет обоим игрокам:
    - либо счёт на оплату Stars,
    - либо, если есть кредит, использует его вместо счёта.
    """
    stake = m.stake
    target = m.target
    mid = m.match_id

    paid = stars_match_payments.setdefault(mid, set())

    for uid in (m.p1, m.p2):
        if uid is None or uid == BOT_ID:
            continue

        # если у игрока есть кредит и его хватает — используем кредит
        if stars_credit.get(uid, 0) >= stake:
            stars_credit[uid] -= stake
            paid.add(uid)
            try:
                await context.bot.send_message(
                    uid,
                    f"Матч найден! Использован ваш кредит на {stake} ⭐.\n"
                    f"Ожидаем оплату/подтверждение от соперника.",
                    reply_markup=back_to_main_kb(),
                )
            except Exception:
                pass
            continue

        # иначе отправляем invoice на реальные Stars
        token = secrets.token_hex(4)
        payload = f"stars_match_start:{mid}:{uid}:{stake}:{target}:{token}"

        prices = [LabeledPrice(label="Дуэль на звёзды", amount=stake)]

        await context.bot.send_invoice(
            chat_id=uid,
            title=f"Дуэль на звёзды (ставка {stake} ⭐)",
            description=(
                f"Матч найден! Оплата участия: {stake} Telegram Stars.\n"
                "Игра на попадание. Матч начнётся, когда оба игрока оплатят."
            ),
            payload=payload,
            provider_token="",   # для Stars можно оставить пустым
            currency="XTR",
            prices=prices,
            start_parameter="stars_game",
        )

        try:
            await context.bot.send_message(
                uid,
                "Матч найден! Оплатите участие звёздами, чтобы начать игру.\n"
                "Если второй игрок не оплатит вовремя, ваш платёж превратится в кредит.",
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            pass

    # если оба игрока покрылись кредитом и уже считаются оплаченными
    if m.p1 in paid and m.p2 in paid:
        stars_match_payments.pop(mid, None)
        await announce_start(context, m)


async def stars_payment_timeout(mid: str, context: ContextTypes.DEFAULT_TYPE, timeout: int = 300):
    """
    Если оба игрока не оплатили участие в матче на звёзды за timeout секунд,
    матч отменяется. Тем, кто успел оплатить, начисляется кредит.
    """
    await asyncio.sleep(timeout)

    m = matches.get(mid)
    paid = stars_match_payments.get(mid)

    # матч уже удалён или не звёздный — ничего не делаем
    if not m or m.mode != "stars":
        return

    # если матч уже начался — выходим
    if m.started:
        return

    if not paid:
        # никто не оплатил -> просто убираем матч
        matches.pop(mid, None)
        stars_match_payments.pop(mid, None)
        return

    # кто-то оплатил, но не оба -> начисляем кредит оплатившим
    for uid in paid:
        stars_credit[uid] = stars_credit.get(uid, 0) + m.stake
        try:
            await context.bot.send_message(
                uid,
                "Оппонент не оплатил участие в дуэли на звёзды вовремя.\n"
                f"Вам начислен кредит {m.stake} ⭐, его можно использовать в следующей игре.",
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            pass

    # уведомим неоплатившего, если найдём
    for uid in (m.p1, m.p2):
        if uid not in paid:
            try:
                await context.bot.send_message(
                    uid,
                    "Матч на звёзды отменён, так как вы не оплатили участие вовремя.",
                    reply_markup=back_to_main_kb(),
                )
            except Exception:
                pass

    # чистим
    stars_match_payments.pop(mid, None)
    matches.pop(mid, None)


def menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В главное меню", callback_data="menu")]])


async def start_deeplink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /start: показать меню и убрать старое меню и ПРЕДЫДУЩЕЕ «/start».
    Последнее «/start» оставляем: если в чате не останется ни одного сообщения игрока,
    Telegram вместо клавиатуры показывает большую кнопку «Старт».
    """
    chat_id = update.effective_chat.id
    await drop_user_inputs(context.bot, chat_id)
    if not _has_known_menu(chat_id):
        # бот не помнит прошлое меню (например, база стёрлась при обновлении) —
        # убираем недавние старые сообщения сами
        await sweep_old_messages(context.bot, chat_id, update.message.message_id)
    prev = get_config(f"last_start_msg:{chat_id}")
    if prev and prev.isdigit() and int(prev) != update.message.message_id:
        try:
            await context.bot.delete_message(chat_id, int(prev))
        except Exception:
            pass
    set_config(f"last_start_msg:{chat_id}", str(update.message.message_id))
    return await _start_deeplink_impl(update, context)


async def _start_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, **kwargs):
    """Ответ на /start-ссылку: прошлое меню убираем, присылаем одно новое (сам /start
    оставляем — иначе Telegram покажет большую кнопку «Старт»)."""
    chat_id = update.effective_chat.id
    await drop_last_menu(context.bot, chat_id)
    msg = await context.bot.send_message(chat_id, text, **kwargs)
    set_last_menu(chat_id, msg.message_id)
    return msg


async def _start_deeplink_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /start с параметрами (инвайт в дуэль, инвайт в команду) или обычный старт.
    """
    u = update.effective_user
    ensure_player(u)

    # ✅ инициализируем стек навигации
    context.user_data["menu_stack"] = ["menu"]

    if context.args:
        arg = context.args[0]

        # Дуэльное приглашение
        if arg.startswith("invite_"):
            token = arg.split("invite_", 1)[1]
            offer = invites.get(token)
            if not offer:
                return await _start_reply(update, context,
                    invite_closed.get(token, "❌ Приглашение не найдено или больше не действует."),
                    reply_markup=menu_kb(),
                )

            creator_id = offer["creator_id"]
            target = offer["target"]
            stake = offer["stake"]

            if u.id == creator_id:
                # своя же ссылка — ничего не присылаем, сообщение со ссылкой остаётся
                return

            ensure_player(u)
            if get_lev(u.id) < stake:
                # сразу отказ: не хватает Lev — без кнопок «согласиться/отказаться»
                await cancel_invite_no_lev(context.bot, token, offer, u.id)
                chat_id = update.effective_chat.id
                await drop_last_menu(context.bot, chat_id)
                msg = await _start_reply(update, context,
                    f"❌ Недостаточно Lev для дуэли с {display_name(creator_id)}.\n"
                    f"Ставка: {stake} Lev, у тебя на балансе: {get_lev(u.id)} Lev.\n"
                    "Приглашение отменено. Пополни баланс и попроси новую ссылку.",
                    reply_markup=_no_lev_kb(),
                )
                set_last_menu(chat_id, msg.message_id)
                return

            creator_name = display_name(creator_id)
            text = (
                "🤝 Приглашение в дуэль на попадание.\n"
                f"Ставка: {stake} Lev.\n"
                f"Соперник: {creator_name}\n\n"
                "Вы действительно хотите сыграть?"
            )
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("✅ Согласиться", callback_data=f"invite_accept:{token}")],
                    [InlineKeyboardButton("❌ Отказаться", callback_data=f"invite_decline:{token}")],
                    [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")],
                ]
            )
            return await _start_reply(update, context, text, reply_markup=kb)

        # приглашение в команду
        if arg.startswith("team_"):
            token = arg.split("team_", 1)[1]
            team_id = team_invites.get(token)
            if not team_id:
                return await _start_reply(update, context,
                    "Инвайт в команду не найден или устарел.",
                    reply_markup=menu_kb(),
                )

            if get_user_team(u.id):
                return await _start_reply(update, context,
                    "Ты уже состоишь в какой-то команде.",
                    reply_markup=menu_kb(),
                )

            conn = db()
            size_row = conn.execute(
                "SELECT COUNT(*) AS c FROM team_members WHERE team_id=?",
                (team_id,),
            ).fetchone()

            if not size_row or size_row["c"] >= 3:
                conn.close()
                return await _start_reply(update, context,
                    "В команде уже 3 игрока. Места нет.",
                    reply_markup=menu_kb(),
                )

            conn.execute(
                "INSERT OR IGNORE INTO team_members(team_id,user_id) VALUES(?,?)",
                (team_id, u.id),
            )
            conn.execute(
                "UPDATE players SET team_id=? WHERE user_id=?",
                (team_id, u.id),
            )
            conn.commit()
            conn.close()

            team = db().execute("SELECT name FROM teams WHERE id=?", (team_id,)).fetchone()
            return await _start_reply(update, context,
                f"🎉 Ты вступил в команду «{team['name']}»!",
                reply_markup=main_menu(u.id),
            )

    # обычный старт
    return await start(update, context)


# ---------- THROW LOGIC: ИГРА НА ПОПАДАНИЕ ----------
# Правила:
#  • игроки бросают по очереди;
#  • если игрок попал, у соперника есть ОДИН бросок, чтобы ответить;
#  • соперник не попал → побеждает тот, кто попал;
#  • соперник тоже попал → игра продолжается как обычно, пока кто-то
#    не забьёт, а второй не сможет отыграться.

def resolve_throw(m: Match, uid: int, hit: bool) -> tuple[Optional[int], str]:
    """
    Применяет бросок к состоянию матча.
    Возвращает (победитель или None, исход):
      "answered"       — ответил на попадание соперника, игра продолжается
      "failed_answer"  — не смог ответить, соперник победил
      "hit"            — попал, у соперника один шанс ответить
      "miss"           — промах, ход переходит
    """
    opp = opponent_of(m, uid)
    if m.pending_hit is not None and m.pending_hit == opp:
        m.pending_hit = None
        if hit:
            return None, "answered"
        return opp, "failed_answer"
    if hit:
        m.pending_hit = uid
        return None, "hit"
    return None, "miss"


def throw_result_text(outcome: str, *, me: bool, name: str = "") -> str:
    """Текст об итоге броска: для бросившего (me=True) или для соперника."""
    if me:
        return {
            "answered": "✅ Попал! Ты отыгрался — игра продолжается.",
            "failed_answer": "❌ Мимо… Отыграться не получилось.",
            "hit": "🎯 Попадание! Теперь у соперника один шанс ответить.",
            "miss": "❌ Мимо. Ход переходит к сопернику.",
        }[outcome]
    return {
        "answered": f"✅ {name} отыгрался! Игра продолжается.",
        "failed_answer": f"❌ {name} не смог отыграться.",
        "hit": f"🎯 {name} попал! У тебя один бросок, чтобы ответить.",
        "miss": f"❌ {name} промахнулся.",
    }[outcome]


async def throw_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, mid = q.data.split(":")
    m = matches.get(mid)
    if not m:
        return await q.answer("Матч уже завершён.", show_alert=True)
    if not m.started:
        return await q.answer("Матч ещё не начался или уже завершён.", show_alert=True)

    uid = q.from_user.id
    if uid not in m.score:
        return await q.answer("Вы не участник этого матча.", show_alert=True)
    if m.turn != uid:
        return await q.answer("Сейчас не ваш ход.", show_alert=True)

    # убираем кнопку броска, чтобы не нажали дважды
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    # Бросок текущим игроком
    sent: Message = await context.bot.send_dice(
        chat_id=q.message.chat_id, emoji="🏀"
    )
    hit = sent.dice.value in HIT_VALUES
    if hit:
        m.score[uid] = m.score.get(uid, 0) + 1
    m.throws[uid] = m.throws.get(uid, 0) + 1
    m.first_throw_done[uid] = True
    m.last_turn_change_ts = time.time()
    await asyncio.sleep(2.0)  # ждём окончания анимации

    winner, outcome = resolve_throw(m, uid, hit)
    await context.bot.send_message(q.message.chat_id, throw_result_text(outcome, me=True))

    opp_id = opponent_of(m, uid)
    if m.mode != "train" and opp_id:
        await context.bot.send_message(
            opp_id, throw_result_text(outcome, me=False, name=display_name(uid))
        )

    if winner is not None:
        await finish_match(m, winner, context)
        return

    # ---------- ТРЕНИРОВКА: ход бота ----------
    if m.mode == "train":
        await asyncio.sleep(1.2)
        bot_msg: Message = await context.bot.send_dice(
            chat_id=q.message.chat_id, emoji="🏀"
        )
        bhit = bot_msg.dice.value in HIT_VALUES
        if bhit:
            m.score[BOT_ID] = m.score.get(BOT_ID, 0) + 1
        m.throws[BOT_ID] = m.throws.get(BOT_ID, 0) + 1
        await asyncio.sleep(2.0)

        winner, boutcome = resolve_throw(m, BOT_ID, bhit)
        await context.bot.send_message(
            q.message.chat_id, throw_result_text(boutcome, me=False, name="Бот")
        )
        if winner is not None:
            await finish_match(m, winner, context)
            return

        # снова ход игрока
        m.turn = m.p1
        m.last_turn_change_ts = time.time()
        prompt = (
            "Бросай — это твой шанс отыграться!"
            if m.pending_hit == BOT_ID
            else "Твой ход — бросай!"
        )
        await context.bot.send_message(
            q.message.chat_id,
            f"{prompt}\n⏱ На ход 1.5 минуты.",
            reply_markup=play_controls(m.match_id, first=False),
        )
        asyncio.create_task(
            schedule_turn_timeout(m.match_id, m.p1, m.last_turn_change_ts, context)
        )
        return

    # ---------- PvP: смена хода ----------
    next_player = opp_id
    m.turn = next_player
    m.last_turn_change_ts = time.time()

    if m.pending_hit == uid:
        prompt = f"{display_name(next_player)}, бросай — это твой шанс отыграться!"
    else:
        prompt = f"Сейчас твой ход, {display_name(next_player)}!"
    await context.bot.send_message(
        next_player,
        f"{prompt}\n⏱ На ход 1.5 минуты.",
        reply_markup=play_controls(
            m.match_id, first=not m.first_throw_done.get(next_player, False)
        ),
    )
    await context.bot.send_message(uid, "Ход соперника. Ждём его бросок…")
    asyncio.create_task(
        schedule_turn_timeout(m.match_id, next_player, m.last_turn_change_ts, context)
    )


# ---------- FINISH MATCH ----------
# ---------- SAVE LAST MATCH + TOURNAMENT STATS ----------

def _save_last_match(
    uid: int,
    m: Match,
    *,
    you_score: int,
    opp_score: int,
    result: str,
    delta_lev: int,
    opp_id: int,
):
    """
    Сохранить информацию о последнем матче игрока (для профиля и реванша).
    """
    data = {
        "ts": int(time.time()),
        "mode": m.mode,
        "mode_human": pretty_mode(m.mode),
        "target": m.target,
        "stake": m.stake,
        "you_score": you_score,
        "opp_score": opp_score,
        "result": result,        # "win" / "loss" / "draw" / "timeout_win" / "timeout_loss"
        "delta_lev": delta_lev,  # +Lev / -Lev / 0
        "opponent_id": opp_id,
        "opponent_nick": display_name(opp_id),
    }
    conn = db()
    conn.execute(
        "UPDATE players SET last_match_json=? WHERE user_id=?",
        (json.dumps(data, ensure_ascii=False), uid),
    )
    try:
        conn.execute(
            """
            INSERT INTO match_history(
                user_id, opponent_id, opponent_nick, mode, mode_human, target, stake,
                you_score, opp_score, result, delta_lev, played_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                uid,
                opp_id,
                data["opponent_nick"],
                data["mode"],
                data["mode_human"],
                data["target"],
                data["stake"],
                you_score,
                opp_score,
                result,
                delta_lev,
                data["ts"],
            ),
        )
    except sqlite3.OperationalError:
        logging.warning("match_history table is not ready yet")
    conn.commit()
    conn.close()


def _update_tournament_stats(m: Match, winner_id: int, loser_id: int):
    """
    Обновление таблиц турнира (только для матчей на Lev: mm / friend).
    Звёздные матчи в турнир не засчитываются.
    """
    now = int(time.time())
    if now > TOURNAMENT_DEADLINE_TS:
        return

    if m.mode not in ("mm", "friend"):
        return

    conn = db()

    # Одиночный турнир
    for uid, is_win in ((winner_id, True), (loser_id, False)):
        row = conn.execute(
            "SELECT wins, losses FROM tournament_solo WHERE user_id=?",
            (uid,),
        ).fetchone()
        if not row:
            wins = 1 if is_win else 0
            losses = 0 if is_win else 1
            conn.execute(
                "INSERT INTO tournament_solo(user_id, wins, losses) VALUES(?,?,?)",
                (uid, wins, losses),
            )
        else:
            wins = row["wins"]
            losses = row["losses"]
            if is_win:
                wins += 1
            else:
                losses += 1
            conn.execute(
                "UPDATE tournament_solo SET wins=?, losses=? WHERE user_id=?",
                (wins, losses, uid),
            )

    conn.commit()
    conn.close()
async def finish_match(m: Match, winner_id: int, context: ContextTypes.DEFAULT_TYPE):
    """
    Обычная победа (не по времени).
    Обрабатывает 3 режима: train / stars / lev (mm & friend)
    """

    # ---- helpers ----
    def s(uid: int) -> int:
        return int(m.score.get(uid, 0) or 0)

    def loser_of(wid: int) -> Optional[int]:
        if m.p1 is None or m.p2 is None:
            return None
        return m.p2 if wid == m.p1 else m.p1

    async def safe_send(uid: int, text: str, reply_markup=None):
        try:
            msg = await context.bot.send_message(uid, text, reply_markup=reply_markup)
        except Exception:
            return
        if reply_markup is not None:
            # итоговое сообщение: все сообщения матча убираем, остаётся только оно
            await clear_match_chat(context.bot, m, uid, msg.message_id)

    # --- ТРЕНИРОВКА ---
    if m.mode == "train":
        human_id = m.p1
        bot_id = m.p2 if m.p2 is not None else BOT_ID

        human_score = s(human_id)
        bot_score = s(bot_id)

        _save_last_match(
            human_id,
            m,
            you_score=human_score,
            opp_score=bot_score,
            result="win" if winner_id == human_id else "loss",
            delta_lev=0,
            opp_id=bot_id,
        )

        text = (
            ("🎉 Победа в тренировке!\n" if winner_id == human_id
             else "🤖 В этот раз победил бот.\n")
            + f"Попадания: {human_score}–{bot_score}.\n"
            "Отличная игра!"
        )

        await safe_send(human_id, text, reply_markup=end_controls(m.match_id, draw=False))
        matches.pop(m.match_id, None)
        return

    # если это PvP, но по какой-то причине второго игрока нет — просто завершаем
    if m.p2 is None:
        matches.pop(m.match_id, None)
        return

    loser_id = loser_of(winner_id)
    if loser_id is None:
        matches.pop(m.match_id, None)
        return

    # --- STARS MODE ---
    if m.mode == "stars":
        pot_stars = int(m.stake) * 2

        # начисляем "долг" победителю
        add_stars_pending(winner_id, pot_stars)

        # сохраняем last_match
        _save_last_match(
            winner_id,
            m,
            you_score=s(winner_id),
            opp_score=s(loser_id),
            result="win",
            delta_lev=0,
            opp_id=loser_id,
        )
        _save_last_match(
            loser_id,
            m,
            you_score=s(loser_id),
            opp_score=s(winner_id),
            result="loss",
            delta_lev=0,
            opp_id=winner_id,
        )

        # +1 матч сыгранный для обоих
        conn = db()
        conn.execute(
            "UPDATE players SET matches_played=COALESCE(matches_played,0)+1 "
            "WHERE user_id IN (?,?)",
            (winner_id, loser_id),
        )
        conn.commit()
        conn.close()

        maybe_send_timeout_reminder(winner_id, context)
        maybe_send_timeout_reminder(loser_id, context)

        winner_msg = (
            "🎉 Победа в дуэли на звёзды!\n"
            f"Попадания: {s(winner_id)}–{s(loser_id)}.\n"
            f"Вы выиграли {pot_stars} ⭐.\n\n"
            "Звёзды начислены в баланс «долг бота» (см. профиль)."
        )
        loser_msg = (
            "💪 Хорошая игра!\n"
            f"Попадания: {s(loser_id)}–{s(winner_id)}.\n"
            "В этот раз победа за соперником."
        )

        kb = end_controls(m.match_id, draw=False)
        await safe_send(winner_id, winner_msg, reply_markup=kb)
        await safe_send(loser_id, loser_msg, reply_markup=kb)

        matches.pop(m.match_id, None)
        return

    # --- режим Lev PvP (mm / friend) ---
    pot = int(m.stake) * 2
    add_lev(winner_id, pot)

    delta_win = int(m.stake)
    delta_lose = -int(m.stake)

    # обновляем статистику
    conn = db()
    conn.execute(
        "UPDATE players SET rating=rating+10, wins=wins+1, "
        "matches_played=COALESCE(matches_played,0)+1 "
        "WHERE user_id=?",
        (winner_id,),
    )
    conn.execute(
        "UPDATE players SET rating=MAX(800, rating-8), losses=losses+1, "
        "matches_played=COALESCE(matches_played,0)+1 "
        "WHERE user_id=?",
        (loser_id,),
    )
    conn.commit()
    conn.close()

    _save_last_match(
        winner_id,
        m,
        you_score=s(winner_id),
        opp_score=s(loser_id),
        result="win",
        delta_lev=delta_win,
        opp_id=loser_id,
    )
    _save_last_match(
        loser_id,
        m,
        you_score=s(loser_id),
        opp_score=s(winner_id),
        result="loss",
        delta_lev=delta_lose,
        opp_id=winner_id,
    )

    _update_tournament_stats(m, winner_id, loser_id)

    maybe_send_timeout_reminder(winner_id, context)
    maybe_send_timeout_reminder(loser_id, context)

    winner_balance = get_lev(winner_id)

    winner_msg = (
        "🎉 Великолепно! Вы победили!\n"
        f"Попадания: {s(winner_id)}–{s(loser_id)}.\n"
        f"+{delta_win} Lev! Баланс: {winner_balance} Lev."
    )
    loser_msg = (
        "💪 Хорошая игра!\n"
        f"Попадания: {s(loser_id)}–{s(winner_id)}.\n"
        "Соперник попал, а ответить не получилось."
    )

    kb = end_controls(m.match_id, draw=False)
    await safe_send(winner_id, winner_msg, reply_markup=kb)
    await safe_send(loser_id, loser_msg, reply_markup=kb)

    matches.pop(m.match_id, None)
    await check_tournaments_maybe_finish(context)


# ---------- DRAW ----------
async def finish_draw(m: Match, context: ContextTypes.DEFAULT_TYPE):
    """
    Ничья — одинаковая логика для всех режимов.
    """

    def s(uid: int) -> int:
        return int(m.score.get(uid, 0) or 0)

    async def safe_send(uid: int, text: str, reply_markup=None):
        try:
            msg = await context.bot.send_message(uid, text, reply_markup=reply_markup)
        except Exception:
            return
        if reply_markup is not None:
            # итоговое сообщение: все сообщения матча убираем, остаётся только оно
            await clear_match_chat(context.bot, m, uid, msg.message_id)

    # ---- тренировка ----
    if m.mode == "train":
        human_id = m.p1
        bot_id = m.p2 if m.p2 is not None else BOT_ID

        _save_last_match(
            human_id,
            m,
            you_score=s(human_id),
            opp_score=s(bot_id),
            result="draw",
            delta_lev=0,
            opp_id=bot_id,
        )

        text = (
            f"🤝 Ничья в тренировке! Счёт {s(human_id)}–{s(bot_id)}.\n"
            "Отличная борьба!"
        )
        await safe_send(human_id, text, reply_markup=end_controls(m.match_id, draw=True))
        matches.pop(m.match_id, None)
        return

    # ---- PvP: если второго игрока нет — просто чистим матч ----
    if m.p2 is None:
        matches.pop(m.match_id, None)
        return

    p1, p2 = m.p1, m.p2

    # last_match для обоих
    _save_last_match(
        p1, m,
        you_score=s(p1),
        opp_score=s(p2),
        result="draw",
        delta_lev=0,
        opp_id=p2,
    )
    _save_last_match(
        p2, m,
        you_score=s(p2),
        opp_score=s(p1),
        result="draw",
        delta_lev=0,
        opp_id=p1,
    )

    # матчи сыграны +1
    conn = db()
    conn.execute(
        "UPDATE players SET matches_played=COALESCE(matches_played,0)+1 "
        "WHERE user_id IN (?,?)",
        (p1, p2),
    )
    conn.commit()
    conn.close()

    maybe_send_timeout_reminder(p1, context)
    maybe_send_timeout_reminder(p2, context)

    if m.mode == "stars":
        text = (
            f"🤝 Ничья! Счёт {s(p1)}–{s(p2)}.\n"
            "Ни у кого нет выигрышных ⭐ — можно взять реванш!"
        )
    else:
        text = f"🤝 Ничья! Счёт {s(p1)}–{s(p2)}."

    kb = end_controls(m.match_id, draw=True)
    await safe_send(p1, text, reply_markup=kb)
    await safe_send(p2, text, reply_markup=kb)

    matches.pop(m.match_id, None)
    await check_tournaments_maybe_finish(context)



# ---------- TIMEOUT LOSS ----------
async def finish_timeout_loss(m: Match, loser_id: int, context: ContextTypes.DEFAULT_TYPE):
    """
    Техническое поражение по времени.
    """

    def s(uid: int) -> int:
        return int(m.score.get(uid, 0) or 0)

    async def safe_send(uid: int, text: str, reply_markup=None):
        try:
            msg = await context.bot.send_message(uid, text, reply_markup=reply_markup)
        except Exception:
            return
        if reply_markup is not None:
            # итоговое сообщение: все сообщения матча убираем, остаётся только оно
            await clear_match_chat(context.bot, m, uid, msg.message_id)

    # ---- тренировка ----
    if m.mode == "train":
        human_id = m.p1
        if loser_id != human_id:
            return  # бот не проигрывает по времени

        bot_id = m.p2 if m.p2 is not None else BOT_ID

        _save_last_match(
            human_id, m,
            you_score=s(human_id),
            opp_score=s(bot_id),
            result="timeout_loss",
            delta_lev=0,
            opp_id=bot_id,
        )

        await safe_send(
            human_id,
            "⏱ Время истекло — техническое поражение в тренировке.",
            reply_markup=end_controls(m.match_id, draw=False),
        )
        matches.pop(m.match_id, None)
        return

    # ---- PvP: если второго игрока нет — чистим матч ----
    if m.p2 is None:
        matches.pop(m.match_id, None)
        return

    # определяем победителя
    winner_id = m.p2 if loser_id == m.p1 else m.p1

    # ---- stars ----
    if m.mode == "stars":
        pot_stars = int(m.stake) * 2
        add_stars_pending(winner_id, pot_stars)

        _save_last_match(
            winner_id, m,
            you_score=s(winner_id),
            opp_score=s(loser_id),
            result="timeout_win",
            delta_lev=0,
            opp_id=loser_id,
        )
        _save_last_match(
            loser_id, m,
            you_score=s(loser_id),
            opp_score=s(winner_id),
            result="timeout_loss",
            delta_lev=0,
            opp_id=winner_id,
        )

        conn = db()
        conn.execute(
            "UPDATE players SET matches_played=COALESCE(matches_played,0)+1 "
            "WHERE user_id IN (?,?)",
            (winner_id, loser_id),
        )
        conn.commit()
        conn.close()

        maybe_send_timeout_reminder(winner_id, context)
        maybe_send_timeout_reminder(loser_id, context)

        kb = end_controls(m.match_id, draw=False)

        await safe_send(
            winner_id,
            "🎉 Победа по времени в дуэли на звёзды!\n"
            f"Вы выиграли {pot_stars} ⭐.",
            reply_markup=kb,
        )
        await safe_send(
            loser_id,
            "⏱ Вы не успели сделать ход. Техническое поражение.",
            reply_markup=kb,
        )

        matches.pop(m.match_id, None)
        return

    # ---- Lev матч (mm/friend) ----
    pot = int(m.stake) * 2
    add_lev(winner_id, pot)

    delta_win = int(m.stake)
    delta_lose = -int(m.stake)

    conn = db()
    conn.execute(
        "UPDATE players SET rating=rating+10, wins=wins+1, "
        "matches_played=COALESCE(matches_played,0)+1 "
        "WHERE user_id=?",
        (winner_id,),
    )
    conn.execute(
        "UPDATE players SET rating=MAX(800, rating-8), losses=losses+1, "
        "matches_played=COALESCE(matches_played,0)+1 "
        "WHERE user_id=?",
        (loser_id,),
    )
    conn.commit()
    conn.close()

    _save_last_match(
        winner_id, m,
        you_score=s(winner_id),
        opp_score=s(loser_id),
        result="timeout_win",
        delta_lev=delta_win,
        opp_id=loser_id,
    )
    _save_last_match(
        loser_id, m,
        you_score=s(loser_id),
        opp_score=s(winner_id),
        result="timeout_loss",
        delta_lev=delta_lose,
        opp_id=winner_id,
    )

    _update_tournament_stats(m, winner_id, loser_id)

    maybe_send_timeout_reminder(winner_id, context)
    maybe_send_timeout_reminder(loser_id, context)

    kb = end_controls(m.match_id, draw=False)

    await safe_send(
        winner_id,
        f"🎉 Победа по времени!\n+{delta_win} Lev!",
        reply_markup=kb,
    )
    await safe_send(
        loser_id,
        "⏱ Время на ход истекло — техническое поражение.",
        reply_markup=kb,
    )

    matches.pop(m.match_id, None)
    await check_tournaments_maybe_finish(context)



# ---------- REMATCH OFFER ----------
async def rematch_offer_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Нажатие кнопки «Взять реванш»
    """
    q = update.callback_query
    await q.answer()
    # mid нам не нужен, оставляем для совместимости с callback_data
    try:
        _, _mid = q.data.split(":")
    except Exception:
        _mid = ""

    row = get_player(q.from_user.id)
    if not row or not row["last_match_json"]:
        return await q.answer("Нет данных последнего матча.", show_alert=True)

    try:
        lm = json.loads(row["last_match_json"])
        mode = str(lm.get("mode", ""))
        target = int(lm.get("target", 0) or 0)
        stake = int(lm.get("stake", 0) or 0)
        opponent_id = int(lm.get("opponent_id", 0) or 0)
    except Exception:
        return await q.answer("Ошибка данных последнего матча.", show_alert=True)

    # игра теперь всегда на попадание
    target = GAME_TARGET

    # если соперник некорректный — не пытаемся отправлять
    if opponent_id in (0, None) or opponent_id == q.from_user.id:
        # тренировка/бот тоже сюда попадёт — ниже обработаем
        pass

    # тренировка и звёздные дуэли отключены
    if mode not in PLAYABLE_MODES or opponent_id == BOT_ID:
        return await q.answer(
            "Этот режим больше недоступен. Сыграй через «▶️ Играть».", show_alert=True
        )

    # --- ТРЕНИРОВКА / БОТ (отключено) ---
    if mode == "train" or opponent_id == BOT_ID:
        mid = secrets.token_hex(6)
        m = Match(
            match_id=mid,
            mode="train",
            target=target,
            stake=0,
            p1=q.from_user.id,
            p2=BOT_ID,
            score={q.from_user.id: 0, BOT_ID: 0},
            throws={q.from_user.id: 0, BOT_ID: 0},
            started=True,
            turn=q.from_user.id,
            first_throw_done={q.from_user.id: False},
            last_turn_change_ts=time.time(),
        )
        matches[mid] = m

        # edit может упасть если исходное сообщение было фото/подпись
        try:
            await q.edit_message_text("🎓 Тренировка на попадание. Ваш ход!", reply_markup=None)
        except Exception:
            try:
                await q.message.reply_text("🎓 Тренировка на попадание. Ваш ход!")
            except Exception:
                pass

        await context.bot.send_message(
            q.from_user.id,
            "Это ваш 1-й бросок.\n⏱ 1.5 мин на ход.",
            reply_markup=play_controls(mid, first=True),
        )
        asyncio.create_task(
            schedule_turn_timeout(mid, q.from_user.id, m.last_turn_change_ts, context)
        )
        return

    # если соперник отсутствует/битый — сообщаем
    if opponent_id in (0, None):
        return await q.answer("Не удалось найти соперника для реванша.", show_alert=True)

    # --- STARS REMATCH ---
    if mode == "stars":
        token = secrets.token_urlsafe(6)
        rematch_offers[token] = {
            "from": q.from_user.id,
            "to": opponent_id,
            "target": target,
            "stake": stake,   # ставка в ⭐ из last_match
            "mode": "stars",
        }

        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Принять", callback_data=f"rematch_accept:{token}")],
                [InlineKeyboardButton("❌ Отказаться", callback_data=f"rematch_decline:{token}")],
            ]
        )

        # важный момент: send_message сопернику может упасть
        try:
            await context.bot.send_message(
                opponent_id,
                f"🔁 Реванш в звёздной дуэли!\nНа попадание, ставка {stake} ⭐.\n"
                f"Инициатор: {display_name(q.from_user.id)}",
                reply_markup=kb,
            )
        except Exception:
            rematch_offers.pop(token, None)
            return await q.answer(
                "Не удалось отправить сопернику запрос (возможно он заблокировал бота).",
                show_alert=True,
            )

        # подтверждение инициатору (edit или reply)
        try:
            await q.edit_message_text(
                "✅ Запрос на реванш отправлен сопернику.",
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            try:
                await q.message.reply_text(
                    "✅ Запрос на реванш отправлен сопернику.",
                    reply_markup=back_to_main_kb(),
                )
            except Exception:
                pass
        return

    # --- LEV REMATCH (friend) ---
    token = secrets.token_urlsafe(6)
    rematch_offers[token] = {
        "from": q.from_user.id,
        "to": opponent_id,
        "target": target,
        "stake": stake,
        "mode": "friend",
    }

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Принять", callback_data=f"rematch_accept:{token}")],
            [InlineKeyboardButton("❌ Отказаться", callback_data=f"rematch_decline:{token}")],
        ]
    )

    try:
        # у соперника вместо его итогов матча — одно сообщение с предложением реванша
        await drop_last_menu(context.bot, opponent_id)
        offer_msg = await context.bot.send_message(
            opponent_id,
            f"🔁 Реванш!\nНа попадание, ставка {stake} Lev.\n"
            f"Инициатор: {display_name(q.from_user.id)}",
            reply_markup=kb,
        )
        set_last_menu(opponent_id, offer_msg.message_id)
    except Exception:
        rematch_offers.pop(token, None)
        return await q.answer(
            "Не удалось отправить сопернику запрос (возможно он заблокировал бота).",
            show_alert=True,
        )

    try:
        await q.edit_message_text(
            "✅ Запрос на реванш отправлен сопернику.",
            reply_markup=back_to_main_kb(),
        )
    except Exception:
        try:
            await q.message.reply_text(
                "✅ Запрос на реванш отправлен сопернику.",
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            pass

# ---------- ACCEPT REMATCH ----------
async def rematch_accept(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, token = q.data.split(":")
    offer = rematch_offers.pop(token, None)

    if not offer or offer["to"] != q.from_user.id:
        return await q.answer("Запрос неактуален.", show_alert=True)

    p_from = offer["from"]
    p_to = offer["to"]
    target = offer["target"]
    stake = offer["stake"]
    mode = offer["mode"]
    if mode not in PLAYABLE_MODES:
        return await q.edit_message_text("Этот режим больше недоступен.", reply_markup=back_to_main_kb())

    # STARS REMATCH — без списания Lev
    if mode == "stars":
        mid = secrets.token_hex(6)
        m = Match(
            match_id=mid,
            mode="stars",
            target=target,
            stake=stake,
            p1=p_from,
            p2=p_to,
            score={p_from: 0, p_to: 0},
            throws={p_from: 0, p_to: 0},
            started=True,
            turn=p_from,
            first_throw_done={p_from: False, p_to: False},
            last_turn_change_ts=time.time(),
        )
        matches[mid] = m

        first_name = display_name(p_from)

        await context.bot.send_message(
            p_from,
            f"🔥 Реванш (⭐) начат! На попадание. Ставка {stake} ⭐.\n"
            f"Первый ход: {first_name}",
            reply_markup=play_controls(mid, first=True),
        )
        await context.bot.send_message(
            p_to,
            f"🔥 Реванш (⭐) начат! На попадание. Ставка {stake} ⭐.\n"
            f"Первый ход: {first_name}",
            reply_markup=back_to_main_kb(),
        )

        asyncio.create_task(
            schedule_turn_timeout(mid, p_from, m.last_turn_change_ts, context)
        )

        return await q.edit_message_text("Реванш принят.", reply_markup=back_to_main_kb())

    # ――― Lev реванш ―――
    # списываем ставки с обоих
    if stake > 0:
        if not sub_lev_safe(p_from, stake):
            await context.bot.send_message(
                p_from, "Недостаточно Lev для реванша.", reply_markup=back_to_main_kb()
            )
            return await q.edit_message_text(
                "У соперника недостаточно Lev.", reply_markup=back_to_main_kb()
            )
        if not sub_lev_safe(p_to, stake):
            add_lev(p_from, stake)
            await context.bot.send_message(
                p_to, "Недостаточно Lev для реванша.", reply_markup=back_to_main_kb()
            )
            return await q.edit_message_text("Недостаточно Lev.", reply_markup=back_to_main_kb())

    mid = secrets.token_hex(6)
    m = Match(
        match_id=mid,
        mode="friend",
        target=target,
        stake=stake,
        p1=p_from,
        p2=p_to,
        score={p_from: 0, p_to: 0},
        throws={p_from: 0, p_to: 0},
        started=False,
        first_throw_done={p_from: False, p_to: False},
        last_turn_change_ts=time.time(),
    )
    matches[mid] = m
    # старт как у обычного матча: случайный первый ход, старые сообщения (итоги прошлого
    # матча, предложение реванша) убираются, кнопка Mini App прячется до конца игры
    try:
        await q.message.delete()
    except Exception:  # noqa: BLE001
        pass
    await announce_start(context, m)


# ---------- DECLINE REMATCH ----------
async def rematch_decline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, token = q.data.split(":")
    offer = rematch_offers.pop(token, None)

    if not offer:
        return await q.answer("Запрос устарел.", show_alert=True)

    from_id = offer["from"]

    try:
        await drop_last_menu(context.bot, from_id)
        note = await context.bot.send_message(
            from_id,
            "Оппонент отказался от реванша.",
            reply_markup=back_to_main_kb(),
        )
        set_last_menu(from_id, note.message_id)
    except Exception:
        pass

    await q.edit_message_text("Вы отказались от реванша.", reply_markup=back_to_main_kb())


# ---------- INVITE ACCEPT ----------
async def invite_cancel_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Создатель отменил приглашение: ссылка сразу перестаёт работать."""
    q = update.callback_query
    token = q.data.split(":", 1)[1]
    offer = invites.get(token)
    if offer and offer["creator_id"] != q.from_user.id:
        return await q.answer()
    await q.answer("Приглашение отменено")
    if offer:
        invites.pop(token, None)
        matches.pop(offer.get("match_id"), None)
        invite_closed[token] = f"❌ {display_name(offer['creator_id'])} отменил приглашение."
    await delete_and_send_new(
        q,
        "❌ Приглашение отменено. Ссылка больше не действует.\nТвои Lev остались на балансе.",
        reply_markup=back_to_main_kb(),
    )


async def cancel_invite_no_lev(bot, token: str, offer: dict, opponent_id: int) -> None:
    """У друга не хватает Lev: ссылка перестаёт работать, сообщение со ссылкой у создателя
    заменяется на «ссылка больше не активна» (новое сообщение не присылаем)."""
    invites.pop(token, None)
    matches.pop(offer.get("match_id"), None)
    invite_closed[token] = "❌ Это приглашение больше не действует."
    creator_id = offer["creator_id"]
    text = (
        f"❗ Ссылка больше не активна: у соперника {display_name(opponent_id)} "
        f"недостаточно Lev на балансе (нужно {offer['stake']} Lev).\n"
        "Дуэль отменена, твои Lev не списывались."
    )
    chat_id, mid = offer.get("chat_id"), offer.get("message_id")
    if chat_id and mid:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=mid, text=text, reply_markup=back_to_main_kb()
            )
            set_last_menu(chat_id, mid)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        await drop_last_menu(bot, creator_id)
        note = await bot.send_message(creator_id, text, reply_markup=back_to_main_kb())
        set_last_menu(creator_id, note.message_id)
    except Exception:  # noqa: BLE001
        pass


def _no_lev_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("💸 Пополнить Lev", callback_data="shop")],
            [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")],
        ]
    )


async def invite_accept(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, token = q.data.split(":")
    offer = invites.get(token)

    if not offer:
        return await q.edit_message_text(
            invite_closed.get(token, "❌ Приглашение больше не действует."), reply_markup=back_to_main_kb()
        )

    creator_id = offer["creator_id"]
    target = offer["target"]
    stake = offer["stake"]
    mid = offer["match_id"]
    opponent_id = q.from_user.id

    if opponent_id == creator_id:
        return await q.answer("Нельзя принять свой инвайт.", show_alert=True)

    m = matches.get(mid)
    if not m or m.p2 is not None:
        invites.pop(token, None)
        return await q.edit_message_text("Матч неактуален.", reply_markup=back_to_main_kb())

    # списываем ставку у обоих только сейчас — матч начинается
    m.p2 = opponent_id
    short = charge_stakes(m)
    if short == opponent_id:
        # у друга не хватает Lev: ссылка больше не действует, создателю — сообщение.
        # Ставки ни у кого не списаны (charge_stakes вернул всё обратно).
        m.p2 = None
        await cancel_invite_no_lev(context.bot, token, offer, opponent_id)
        return await q.edit_message_text(
            f"❌ Недостаточно Lev для дуэли. Нужно {stake} Lev, у тебя {get_lev(opponent_id)}.\n"
            "Приглашение отменено.",
            reply_markup=_no_lev_kb(),
        )
    if short == creator_id:
        m.p2 = None
        invites.pop(token, None)
        matches.pop(mid, None)
        try:
            await context.bot.send_message(
                creator_id,
                f"❗ {display_name(opponent_id)} принял дуэль, но у тебя не хватает Lev "
                f"для ставки ({stake}). Дуэль отменена.",
                reply_markup=back_to_main_kb(),
            )
        except Exception:
            pass
        return await q.edit_message_text(
            "У соперника не хватает Lev для ставки — дуэль отменена.",
            reply_markup=back_to_main_kb(),
        )

    m.score[opponent_id] = 0
    m.throws[opponent_id] = 0
    m.first_throw_done[opponent_id] = False

    invites.pop(token, None)
    invite_closed[token] = "❌ Это приглашение уже принято — матч идёт."
    # у создателя сообщение со ссылкой больше не нужно — заменяем его
    if offer.get("chat_id") and offer.get("message_id"):
        try:
            await context.bot.edit_message_text(
                chat_id=offer["chat_id"], message_id=offer["message_id"],
                text=f"✅ {display_name(opponent_id)} принял приглашение — матч начинается! Ставка {stake} Lev списана.",
            )
        except Exception:  # noqa: BLE001
            pass

    await q.edit_message_text("Вы приняли приглашение. Матч начинается!")
    await announce_start(context, m)


# ---------- INVITE DECLINE ----------
async def invite_decline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, token = q.data.split(":")
    offer = invites.pop(token, None)

    if offer:
        mid = offer["match_id"]
        matches.pop(mid, None)
        invite_closed[token] = "❌ Это приглашение больше не действует."
        text = (
            f"❌ {display_name(q.from_user.id)} отказался от дуэли. Ссылка больше не действует.\n"
            "Твои Lev остались на балансе."
        )
        done = False
        if offer.get("chat_id") and offer.get("message_id"):
            try:
                await context.bot.edit_message_text(
                    chat_id=offer["chat_id"], message_id=offer["message_id"],
                    text=text, reply_markup=back_to_main_kb(),
                )
                done = True
            except Exception:  # noqa: BLE001
                pass
        if not done:
            try:
                await drop_last_menu(context.bot, offer["creator_id"])
                note = await context.bot.send_message(offer["creator_id"], text, reply_markup=back_to_main_kb())
                set_last_menu(offer["creator_id"], note.message_id)
            except Exception:  # noqa: BLE001
                pass

    await q.edit_message_text("Вы отказались от дуэли.", reply_markup=back_to_main_kb())
# -------------------- TEAMS & TOURNAMENTS --------------------

async def cmd_teams_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👥 Команды:\n\n"
        "• Создай свою команду.\n"
        "• Приглашай друзей по ссылки.\n"
        "• До 3 игроков в команде.\n"
        "• Смотри профиль своей команды и выходи из неё при желании.",
        reply_markup=back_to_main_kb(),
    )


async def cmd_tournaments_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏆 Турниры:\n\n"
        "• Одиночный турнир — учитываются победы.\n"
        "• Командный турнир — учитываются победы игроков команды.\n"
        "• Призы и сроки смотри в /rules.",
        reply_markup=back_to_main_kb(),
    )


async def team_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    team = get_user_team(q.from_user.id)

    if team:
        kb = [
            [InlineKeyboardButton("📘 Профиль команды", callback_data="team_profile_self")],
            [InlineKeyboardButton("➕ Пригласить в команду", callback_data="team_invite")],
            [InlineKeyboardButton("🚪 Выйти из команды", callback_data="team_leave_confirm")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
        ]
        text = f"👥 Ваша команда: «{team['name']}»"
    else:
        kb = [
            [InlineKeyboardButton("🎉 Создать команду", callback_data="team_create_start")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
        ]
        text = "У тебя пока нет команды."

    markup = InlineKeyboardMarkup(kb)

    await delete_and_send_new(q, text, reply_markup=markup)


async def create_team_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Начало создания команды из главного меню.
    """
    q = update.callback_query
    await q.answer()
    
    # Проверяем, есть ли уже команда
    team = get_user_team(q.from_user.id)
    if team:
        return await delete_and_send_new(
            q,
            f"Ты уже состоишь в команде «{team['name']}».\n"
            "Сначала выйди из неё, чтобы создать новую.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )
    
    context.user_data["await_team_name"] = True
    await delete_and_send_new(
        q,
        "<b>🏆 Создание команды для Командного турнира</b>\n\n"
        "Команда может состоять из <b>3 игроков максимум</b>.\n"
        "В командном турнире учитываются очки всех участников команды.\n\n"
        "Введи название команды:\n"
        "• От 3 до 40 символов\n"
        "• Только латинские буквы, цифры и подчёркивание\n\n"
        "<i>Пример: MyDreamTeam</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("↩️ Отмена", callback_data="menu")]]
        ),
    )


async def team_create_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Старая функция для совместимости"""
    return await create_team_start(update, context)


async def my_team_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Меню моей команды с информацией о турнире.
    """
    q = update.callback_query
    await q.answer()
    
    team = get_user_team(q.from_user.id)
    if not team:
        return await delete_and_send_new(
            q,
            "Ты не состоишь ни в одной команде.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )
    
    # Получаем участников команды с их турнирными очками
    members_rows = db().execute(
        "SELECT p.user_id, p.username, p.first_name, tm.tournament_points "
        "FROM team_members tm "
        "JOIN players p ON p.user_id=tm.user_id "
        "WHERE tm.team_id=? ORDER BY tm.tournament_points DESC",
        (team["id"],),
    ).fetchall()
    
    # Получаем место команды в турнире
    all_teams = db().execute(
        "SELECT id, name, tournament_points FROM teams "
        "ORDER BY tournament_points DESC"
    ).fetchall()
    
    team_position = 0
    for i, t in enumerate(all_teams, start=1):
        if t["id"] == team["id"]:
            team_position = i
            break
    
    # Формируем текст
    try:
        total_points = team["tournament_points"] if team["tournament_points"] is not None else 0
    except (KeyError, TypeError):
        total_points = 0
    member_count = len(members_rows)
    
    text = (
        f"<b>👥 Команда «{team['name']}»</b>\n\n"
        f"🏆 <b>Командный турнир</b>\n"
        f"📍 Место в таблице: #{team_position}\n"
        f"⭐️ Очки команды: {total_points}\n"
        f"👤 Участников: {member_count}/3\n"
        f"📅 Дата окончания: <i>31 декабря 2026</i>\n\n"
        f"<b>Участники команды:</b>\n"
    )
    
    for mem in members_rows:
        name = f"@{mem['username']}" if mem['username'] else mem['first_name'] or f"user_{mem['user_id']}"
        try:
            points = mem['tournament_points'] if mem['tournament_points'] is not None else 0
        except (KeyError, TypeError):
            points = 0
        text += f"• {name}: {points} очков\n"
    
    if member_count < 3:
        text += f"\n<i>Можно пригласить ещё {3 - member_count} игрок(а)</i>"
    
    kb = [
        [InlineKeyboardButton("📊 Таблица турнира", callback_data="team_tournament_table")],
    ]
    
    # Добавляем кнопку Mini App для детального просмотра команды
    if MINIAPP_URL:
        kb.append([
            InlineKeyboardButton(
                "📱 Подробнее в приложении",
                web_app=WebAppInfo(url=f"{MINIAPP_URL}/team")
            )
        ])
    
    if member_count < 3:
        kb.append([InlineKeyboardButton("➕ Пригласить игрока", callback_data="team_invite")])
    
    kb.extend([
        [InlineKeyboardButton("🚪 Выйти из команды", callback_data="team_leave_confirm")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ])
    
    await delete_and_send_new(q, text, reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.HTML)


async def team_profile_self(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Старая функция для совместимости"""
    return await my_team_menu(update, context)


async def team_profile_self_old(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    team = get_user_team(q.from_user.id)
    if not team:
        # ВАЖНО: edit может упасть -> делаем try/except
        text = "Ты не состоишь ни в одной команде."
        try:
            return await q.edit_message_text(text, reply_markup=back_to_main_kb())
        except Exception:
            await q.message.reply_text(text, reply_markup=back_to_main_kb())
            return

    members = get_team_members(team["id"])
    lines = [f"👥 Команда «{team['name']}»\n"]

    for mem in members:
        name = display_name(mem["user_id"])
        wins = mem["wins"] or 0
        losses = mem["losses"] or 0
        lines.append(f"• {name}: {wins}W / {losses}L")

    kb = [
        [InlineKeyboardButton("➕ Пригласить", callback_data="team_invite")],
        [InlineKeyboardButton("🚪 Выйти из команды", callback_data="team_leave_confirm")],
        [InlineKeyboardButton("🏠 В главное меню", callback_data="menu")],  # или back:menu
    ]
    markup = InlineKeyboardMarkup(kb)
    text = "\n".join(lines)

    try:
        await q.edit_message_text(text, reply_markup=markup)
    except Exception:
        await q.message.reply_text(text, reply_markup=markup)

async def team_invite_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    team = get_user_team(q.from_user.id)
    if not team:
        return await q.edit_message_text("У тебя нет команды.", reply_markup=back_to_main_kb())

    token = secrets.token_urlsafe(6)
    team_invites[token] = team["id"]
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=team_{token}"

    await q.edit_message_text(
        f"Отправь другу эту ссылку для вступления в команду:\n{link}",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("↩️ Назад", callback_data="team_menu")]]
        ),
    )


async def team_profile_from_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text(
        "Просмотр других команд пока не реализован.",
        reply_markup=back_to_main_kb(),
    )


async def team_leave_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    team = get_user_team(q.from_user.id)
    if not team:
        return await delete_and_send_new(
            q,
            "Ты уже не в команде.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )
    
    # Получаем турнирные очки игрока
    member_row = db().execute(
        "SELECT tournament_points FROM team_members WHERE user_id=? AND team_id=?",
        (q.from_user.id, team["id"]),
    ).fetchone()
    
    member_points = 0
    if member_row:
        try:
            member_points = member_row["tournament_points"] if member_row["tournament_points"] is not None else 0
        except (KeyError, TypeError):
            member_points = 0

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Да, выйти", callback_data="team_leave_do")],
            [InlineKeyboardButton("↩️ Отмена", callback_data="my_team_menu")],
        ]
    )

    text = (
        f"<b>⚠️ Выход из команды «{team['name']}»</b>\n\n"
        f"Ты точно хочешь выйти из команды?\n\n"
        f"<b>Важно:</b>\n"
        f"• Твои турнирные очки ({member_points}) останутся в команде\n"
        f"• При вступлении в новую команду счет начнется с нуля\n"
        f"• Ты сможешь создать или вступить в другую команду"
    )

    await delete_and_send_new(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)



async def team_leave_do(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    team = get_user_team(q.from_user.id)
    if not team:
        return await delete_and_send_new(
            q,
            "Ты уже не в команде.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
        )

    team_name = team["name"]
    
    # Получаем турнирные очки игрока
    member_row = db().execute(
        "SELECT tournament_points FROM team_members WHERE user_id=? AND team_id=?",
        (q.from_user.id, team["id"]),
    ).fetchone()
    
    member_points = 0
    if member_row:
        try:
            member_points = member_row["tournament_points"] if member_row["tournament_points"] is not None else 0
        except (KeyError, TypeError):
            member_points = 0

    conn = db()
    # Очки остаются в team_members, но игрок удаляется из активных участников
    # Для этого просто обнуляем связь в players
    conn.execute("UPDATE players SET team_id=NULL WHERE user_id=?", (q.from_user.id,))
    # НЕ удаляем из team_members, чтобы очки остались
    # Но можем пометить игрока как неактивного
    conn.commit()
    conn.close()

    await delete_and_send_new(
        q,
        f"✅ <b>Ты вышел из команды «{team_name}»</b>\n\n"
        f"Твои турнирные очки ({member_points}) остались в команде.\n"
        f"Теперь ты можешь создать новую команду или вступить в другую.",
        reply_markup=main_menu(q.from_user.id),
        parse_mode=ParseMode.HTML,
    )


async def tournament_solo_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await tournaments_menu(update, context)  # турнир теперь один
    q = update.callback_query
    await q.answer()
    await delete_and_send_new(
        q,
        "🏀 Одиночный турнир:\n\n"
        "• Учитываются победы и поражения.\n"
        "• Лучшие игроки получают призы.\n"
        "• Детали и сроки — в /rules.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
    )


async def tournament_team_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await tournaments_menu(update, context)  # командный турнир убран
    q = update.callback_query
    await q.answer()
    await delete_and_send_new(
        q,
        "👥 Командный турнир:\n\n"
        "• В зачёт идут победы игроков команды.\n"
        "• Команда до 3 игроков.\n"
        "• Детали — в /rules.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
    )


async def team_tournament_table(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Показывает таблицу командного турнира.
    """
    q = update.callback_query
    await q.answer()
    
    # Получаем все команды отсортированные по очкам
    teams = db().execute(
        "SELECT t.id, t.name, t.tournament_points, "
        "(SELECT COUNT(*) FROM team_members WHERE team_id=t.id) as member_count "
        "FROM teams t "
        "ORDER BY t.tournament_points DESC "
        "LIMIT 50"
    ).fetchall()
    
    if not teams:
        return await delete_and_send_new(
            q,
            "📊 <b>Таблица командного турнира</b>\n\n"
            "Пока нет зарегистрированных команд.\n"
            "Создай свою команду и стань первым!",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu")]]),
            parse_mode=ParseMode.HTML,
        )
    
    text = "<b>📊 Таблица командного турнира</b>\n\n"
    text += "🏆 <b>Топ команд:</b>\n\n"
    
    for i, team in enumerate(teams, start=1):
        medal = ""
        if i == 1:
            medal = "🥇 "
        elif i == 2:
            medal = "🥈 "
        elif i == 3:
            medal = "🥉 "
        
        try:
            points = team["tournament_points"] if team["tournament_points"] is not None else 0
        except (KeyError, TypeError):
            points = 0
        member_count = team["member_count"]
        
        text += f"{medal}<b>#{i}</b> {team['name']}\n"
        text += f"   ⭐️ {points} очков | 👤 {member_count}/3 игроков\n\n"
    
    text += "\n<i>📅 Турнир завершится 31 декабря 2026</i>"
    
    kb = [
        [InlineKeyboardButton("↩️ Назад", callback_data="my_team_menu")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu")],
    ]
    
    await delete_and_send_new(q, text, reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.HTML)

async def clear_menu_messages(context: ContextTypes.DEFAULT_TYPE, chat_id: int, keep_last: int = 1):
    ids = context.user_data.get(MENU_MSGS_KEY, [])
    if not ids:
        return
    # оставим последние keep_last, остальные удалим
    to_delete = ids[:-keep_last] if keep_last > 0 else ids[:]
    new_ids = ids[-keep_last:] if keep_last > 0 else []
    for mid in to_delete:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass
    context.user_data[MENU_MSGS_KEY] = new_ids

def back_to_main_kb() -> InlineKeyboardMarkup:
    # совместимость со старым кодом: раньше возвращало "в меню",
    # теперь будет возвращать "назад"
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Вернуться назад", callback_data="back")]]
    )


# -------------------- MENU MESSAGE CLEANER --------------------
MENU_MSGS_KEY = "menu_message_ids"

async def clear_menu_messages(context, chat_id: int, keep_last: int = 1):
    ids = context.user_data.get(MENU_MSGS_KEY, [])
    if len(ids) <= keep_last:
        return

    to_delete = ids[:-keep_last]
    context.user_data[MENU_MSGS_KEY] = ids[-keep_last:]

    for mid in to_delete:
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass

async def show_screen(
    q,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    *,
    parse_mode: Optional[str] = None,
):
    """
    Безопасно "показывает экран":
    - пытается отредактировать сообщение
    - если нельзя (часто фото/подпись) — отправляет новое
    """
    try:
        await q.edit_message_text(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    except Exception:
        await q.message.reply_text(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )

async def start_game_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Обработчик кнопки "Старт" из приветственного сообщения.
    """
    q = update.callback_query
    await q.answer()
    
    u = q.from_user
    
    # Помечаем, что пользователь увидел приветствие
    conn = db()
    conn.execute(
        "UPDATE players SET has_seen_welcome=1 WHERE user_id=?",
        (u.id,),
    )
    
    # Проверяем реквизиты
    row = conn.execute(
        "SELECT saved_requisites FROM players WHERE user_id=?",
        (u.id,),
    ).fetchone()
    saved_req = row["saved_requisites"] if row else None
    conn.commit()
    conn.close()
    
    # Сбрасываем историю и фиксируем, что мы в главном меню
    context.user_data["menu_stack"] = ["menu"]
    
    # Если реквизитов нет — запрашиваем их
    if not is_crypto_requisites(saved_req):
        await delete_and_send_new(
            q,
            "‼️ <b>Перед началом игры укажи реквизиты для вывода</b>\n\n"
            "Выигрыш выводится в криптовалюте. Выбери, куда выводить:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                requisites_type_kb().inline_keyboard[:-1]
                + ((InlineKeyboardButton("⏭ Пропустить (укажу позже)", callback_data="menu"),),)
            ),
        )
    else:
        # Реквизиты есть — показываем главное меню
        await delete_and_send_new(q, "Главное меню:", reply_markup=main_menu(u.id))


async def menu_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    # Сбрасываем историю и фиксируем, что мы в главном меню
    context.user_data["menu_stack"] = ["menu"]

    await delete_and_send_new(q, "Главное меню:", reply_markup=main_menu(q.from_user.id))
def nav_kb(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """
    Если пользователь сделал 1 шаг от главного меню -> показываем "В главное меню".
    Если 2+ шагов -> показываем "Вернуться назад".
    """
    stack = context.user_data.get("menu_stack", ["menu"])
    depth = len(stack) - 1  # сколько шагов от главного

    if depth <= 1:
        # после одного действия
        return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В главное меню", callback_data="menu")]])
    else:
        # после нескольких действий
        return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Вернуться назад", callback_data="back")]])

# -------------------- BUILD APP --------------------
async def post_init(application) -> None:
    """
    Вызывается после инициализации бота.
    Устанавливает Menu Button для Mini App.
    """
    ensure_crypto_tables()
    ensure_crypto_watcher(application)
    # в меню команд у игроков — только /start
    try:
        cmds = [BotCommand("start", "Главное меню")]
        await application.bot.set_my_commands(cmds, scope=BotCommandScopeDefault())
        await application.bot.set_my_commands(cmds, scope=BotCommandScopeAllPrivateChats())
    except Exception as e:  # noqa: BLE001
        logging.warning("set_my_commands failed: %s", e)
    asyncio.create_task(wd_msg_cleanup_loop(application))
    asyncio.create_task(keep_awake_loop())
    asyncio.create_task(auto_rate_loop())
    asyncio.create_task(kurs_reminder_loop())
    # Описание бота («Что умеет этот бот?») — из BOT_DESCRIPTION.txt.
    # Заголовок «Что умеет этот бот?» Telegram добавляет сам, в тексте его быть не должно.
    try:
        desc_file = BASE_DIR / "BOT_DESCRIPTION.txt"
        if desc_file.is_file():
            desc = desc_file.read_text(encoding="utf-8").strip()[:512]
            current = await application.bot.get_my_description()
            if desc and (current.description or "").strip() != desc:
                await application.bot.set_my_description(description=desc)
                logging.info("Bot description updated")
    except Exception as e:
        logging.warning("Failed to set bot description: %s", e)
    try:
        sd_file = BASE_DIR / "BOT_SHORT_DESCRIPTION.txt"
        if sd_file.is_file():
            sd = sd_file.read_text(encoding="utf-8").strip()[:120]
            cur = await application.bot.get_my_short_description()
            if sd and (cur.short_description or "").strip() != sd:
                await application.bot.set_my_short_description(short_description=sd)
    except Exception as e:
        logging.warning("Failed to set short description: %s", e)
    if MINIAPP_URL:
        try:
            await application.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="📱 Mini App",
                    web_app=WebAppInfo(url=MINIAPP_URL)
                )
            )
            logging.info(f"Menu button set to Mini App: {MINIAPP_URL}")
        except Exception as e:
            logging.warning(f"Failed to set menu button: {e}")


class OneMessageBot(ExtBot):
    """Правило «одно сообщение в чате»: вне матча каждое новое сообщение бота игроку
    заменяет предыдущее (старое удаляется). Во время матча сообщения копятся и
    удаляются при подведении итогов."""

    async def send_message(self, chat_id, text, *args, **kwargs):
        cid = chat_id if isinstance(chat_id, int) else None
        manage = cid is not None and cid > 0 and active_match_for(cid) is None
        if manage:
            try:
                await drop_last_menu(self, cid)
            except Exception:  # noqa: BLE001
                pass
        msg = await super().send_message(chat_id, text, *args, **kwargs)
        if manage:
            set_last_menu(cid, msg.message_id)
        return msg


def build_app():
    app = (
        ApplicationBuilder()
        .bot(OneMessageBot(token=BOT_TOKEN))
        .post_init(post_init)
        .build()
    )

    # --- Команды ---
    app.add_handler(CommandHandler("start", start_deeplink))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("rules", cmd_rules))
    app.add_handler(CommandHandler("support", cmd_support))
    app.add_handler(CommandHandler("reset_welcome", cmd_reset_welcome))
    app.add_handler(CallbackQueryHandler(start_game_btn, pattern=r"^start_game$"))
    app.add_handler(MessageHandler(~filters.ChatType.PRIVATE, ignore_group_messages), group=-2)
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & filters.COMMAND, private_command_gate), group=-2
    )
    app.add_handler(CallbackQueryHandler(clear_pending_input), group=-1)
    app.add_handler(CallbackQueryHandler(menu_btn, pattern=r"^menu$"))
    app.add_handler(CallbackQueryHandler(pay_ok_btn, pattern=r"^pay_ok$"))

    # История операций Lev и Stars
    app.add_handler(CallbackQueryHandler(lev_withdraw_history_btn, pattern=r"^lev_withdraw_history$"))
    app.add_handler(CallbackQueryHandler(stars_withdraw_history_btn, pattern=r"^stars_withdraw_history$"))
    app.add_handler(CallbackQueryHandler(lev_purchases_history_btn, pattern=r"^lev_purchases_history$"))

    app.add_handler(CallbackQueryHandler(money_menu, pattern=r"^money_menu$"))
    app.add_handler(CallbackQueryHandler(stars_money_menu, pattern=r"^stars_money_menu$"))

    # Вывод Lev / реквизиты
    app.add_handler(CallbackQueryHandler(withdraw_menu, pattern=r"^withdraw_menu$"))
    app.add_handler(CallbackQueryHandler(withdraw_how, pattern=r"^withdraw_how$"))
    app.add_handler(CallbackQueryHandler(withdraw_track, pattern=r"^withdraw_track:\d+$"))
    app.add_handler(CallbackQueryHandler(requisites_menu, pattern=r"^requisites_menu$"))
    app.add_handler(CallbackQueryHandler(requisites_edit, pattern=r"^requisites_edit$"))
    app.add_handler(CallbackQueryHandler(req_type_btn, pattern=r"^req_type:"))

    # Админские команды по выводу Lev
    app.add_handler(CommandHandler("wlist", wlist))
    app.add_handler(CommandHandler("wapprove", wapprove))
    app.add_handler(CommandHandler("wreject", wreject))

    # Админ по звёздам (просмотр долгов по звёздам, обнуление)
    app.add_handler(CommandHandler("starslist", stars_admin_list))

    app.add_handler(CallbackQueryHandler(stars_withdraw_btn, pattern=r"^stars_withdraw_btn$"))

    # Подсказки по командам и турнирам
    app.add_handler(CommandHandler("teams", cmd_teams_help))
    app.add_handler(CommandHandler("tournaments", cmd_tournaments_help))

    # --- Профиль / чемпионы ---
    app.add_handler(CallbackQueryHandler(profile_btn, pattern=r"^profile$"))
    app.add_handler(CallbackQueryHandler(champions_btn, pattern=r"^champions$"))

    # --- Главное меню и подменю ---тэ
    app.add_handler(CallbackQueryHandler(back_btn, pattern=r"^back$"))
    app.add_handler(CallbackQueryHandler(play_menu, pattern=r"^play_menu$"))
    app.add_handler(CallbackQueryHandler(tournaments_menu, pattern=r"^tournaments_menu$"))
    app.add_handler(CallbackQueryHandler(money_menu, pattern=r"^money_menu$"))

    # Играть
    app.add_handler(CallbackQueryHandler(friend_stars_soon, pattern=r"^friend_stars_soon$"))

    # Магазин Lev
    app.add_handler(CallbackQueryHandler(shop_btn, pattern=r"^shop$"))
    app.add_handler(CallbackQueryHandler(buy_btn, pattern=r"^buy:.+"))
    app.add_handler(CallbackQueryHandler(topup_stars_btn, pattern=r"^topup_stars$"))
    app.add_handler(CallbackQueryHandler(rates_menu_btn, pattern=r"^rates_menu$"))
    app.add_handler(CallbackQueryHandler(calc_btn, pattern=r"^calc(:\d+)?$"))
    app.add_handler(CallbackQueryHandler(wd_method_btn, pattern=r"^wd:(cryptobot|ton)$"))
    app.add_handler(CallbackQueryHandler(wd_asset_btn, pattern=r"^wd_asset:"))
    app.add_handler(CallbackQueryHandler(wd_saved_btn, pattern=r"^wd_saved$"))
    app.add_handler(CallbackQueryHandler(wd_confirm_btn, pattern=r"^wd_confirm$"))
    app.add_handler(CallbackQueryHandler(wd_stars_btn, pattern=r"^wd_stars$"))
    app.add_handler(CallbackQueryHandler(wd_stars_n_btn, pattern=r"^wd_stars_n:\d+$"))
    app.add_handler(CallbackQueryHandler(wd_admin_btn, pattern=r"^wadm_(pay|paid|rej):\d+$"))
    app.add_handler(CallbackQueryHandler(wd_ack_btn, pattern=r"^wdack_(ok|no):\d+$"))
    app.add_handler(CommandHandler("setfee", cmd_setfee))
    app.add_handler(CommandHandler("setwdchat", cmd_setwdchat))
    app.add_handler(CommandHandler("setsupport", cmd_setsupport))
    app.add_handler(CommandHandler("addlev", cmd_addlev))
    app.add_handler(CommandHandler("setadminchat", cmd_setadminchat))
    app.add_handler(CommandHandler("kassa", cmd_kassa))
    app.add_handler(CommandHandler("autorate", cmd_autorate))
    app.add_handler(CommandHandler("wdone", cmd_wdone))
    app.add_handler(CommandHandler("wcancel", cmd_wcancel))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CallbackQueryHandler(invoice_cancel_btn, pattern=r"^invoice_cancel$"))
    app.add_handler(CallbackQueryHandler(topup_star_amount_btn, pattern=r"^topup_star:\d+$"))
    app.add_handler(CallbackQueryHandler(topup_star_custom_btn, pattern=r"^topup_star_custom$"))
    # пополнение криптой выключено (Telegram: цифровые товары — только за звёзды);
    # старые кнопки ведут в пополнение звёздами
    app.add_handler(CallbackQueryHandler(shop_btn, pattern=r"^(topup_crypto|topup_asset:.*|topup_c:.*)$"))
    app.add_handler(CallbackQueryHandler(cinv_check_btn, pattern=r"^cinv_check:\d+$"))
    app.add_handler(CommandHandler("setrate", cmd_setrate))
    app.add_handler(CommandHandler("kurs", cmd_kurs))
    app.add_handler(CommandHandler("rates", cmd_rates))
    app.add_handler(CallbackQueryHandler(balance_btn, pattern=r"^balance$"))

    # Звёздный матчмейкинг
    app.add_handler(CallbackQueryHandler(stars_menu_btn, pattern=r"^stars_menu$"))
    app.add_handler(CallbackQueryHandler(stars_join, pattern=r"^stars_join:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(stars_clear_btn, pattern=r"^stars_clear:\d+$"))

    # Вывод Lev / реквизиты
    app.add_handler(CallbackQueryHandler(withdraw_menu, pattern=r"^withdraw_menu$"))
    app.add_handler(CallbackQueryHandler(withdraw_how, pattern=r"^withdraw_how$"))
    app.add_handler(CallbackQueryHandler(withdraw_track, pattern=r"^withdraw_track:\d+$"))
    app.add_handler(CallbackQueryHandler(requisites_menu, pattern=r"^requisites_menu$"))
    app.add_handler(CallbackQueryHandler(requisites_edit, pattern=r"^requisites_edit$"))
    app.add_handler(CallbackQueryHandler(req_type_btn, pattern=r"^req_type:"))

    # Режимы и цель матча
    app.add_handler(CallbackQueryHandler(choose_mode, pattern=r"^mode:(mm|friend|train)$"))
    app.add_handler(CallbackQueryHandler(mm_stake_btn, pattern=r"^mm_stake:\d+$"))
    app.add_handler(CallbackQueryHandler(invite_cancel_btn, pattern=r"^invite_cancel:"))
    app.add_handler(CallbackQueryHandler(choose_goal, pattern=r"^goal:(mm|friend|train):\d+$"))

    # Броски
    app.add_handler(CallbackQueryHandler(throw_btn, pattern=r"^throw:[0-9a-f]+$"))

    # Реванш
    app.add_handler(CallbackQueryHandler(rematch_offer_btn, pattern=r"^rematch_offer:[0-9a-f]+$"))
    app.add_handler(CallbackQueryHandler(rematch_accept, pattern=r"^rematch_accept:.+$"))
    app.add_handler(CallbackQueryHandler(rematch_decline, pattern=r"^rematch_decline:.+$"))

    # Приглашения в дуэль
    app.add_handler(CallbackQueryHandler(invite_accept, pattern=r"^invite_accept:.+$"))
    app.add_handler(CallbackQueryHandler(invite_decline, pattern=r"^invite_decline:.+$"))

    # Команды (UI)
    app.add_handler(CallbackQueryHandler(team_menu, pattern=r"^team_menu$"))
    app.add_handler(CallbackQueryHandler(create_team_start, pattern=r"^create_team_start$"))
    app.add_handler(CallbackQueryHandler(team_create_start, pattern=r"^team_create_start$"))
    app.add_handler(CallbackQueryHandler(my_team_menu, pattern=r"^my_team_menu$"))
    app.add_handler(CallbackQueryHandler(team_profile_self, pattern=r"^team_profile_self$"))
    app.add_handler(CallbackQueryHandler(team_tournament_table, pattern=r"^team_tournament_table$"))
    app.add_handler(CallbackQueryHandler(team_invite_btn, pattern=r"^team_invite$"))
    app.add_handler(CallbackQueryHandler(team_profile_from_list, pattern=r"^team_profile:\d+$"))
    app.add_handler(CallbackQueryHandler(team_leave_confirm, pattern=r"^team_leave_confirm$"))
    app.add_handler(CallbackQueryHandler(team_leave_do, pattern=r"^team_leave_do$"))

    # Турниры
    app.add_handler(CallbackQueryHandler(tournament_solo_btn, pattern=r"^tournament_solo$"))
    app.add_handler(CallbackQueryHandler(tournament_team_btn, pattern=r"^tournament_team$"))

    # Правила / поддержка по кнопкам
    app.add_handler(CallbackQueryHandler(rules_btn, pattern=r"^rules_btn$"))
    app.add_handler(CallbackQueryHandler(support_btn, pattern=r"^support_btn$"))

    # Платежи
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))

    # Любой текст (ставка друга / реквизиты / название команды / прочее)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_any))
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.TEXT & ~filters.COMMAND & ~filters.SUCCESSFUL_PAYMENT,
            delete_stray_message,
        )
    )


    # ❌ Раньше тут был job_queue для авто-отчёта по звёздам каждые 2 часа.
    # Ты просил убрать автоматические действия — поэтому НИЧЕГО не планируем в job_queue.
    # Админ сам вызывает /starslist, когда ему нужно.

    return app


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # не светим токен бота в логах
    logging.info("Starting Basketball Lev bot...")
    init_db()
    app = build_app()
    app.run_polling()
    logging.info("Bot stopped.")


if __name__ == "__main__":
    main()

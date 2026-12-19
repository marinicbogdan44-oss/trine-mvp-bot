import asyncio
import hashlib
import hmac
import json
import os
import random
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl
from typing import Dict, Literal

from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo
from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.com")
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", Path(__file__).with_name("users.sqlite3")))
WELCOME_BALANCE = 50
WITHDRAWAL_COMMISSION_PERCENT = 5

app = FastAPI()
dp = Dispatcher()
bot: Bot | None = None

game_rooms: Dict[str, "GameRoom"] = {}
ROOM_DEFINITIONS = (
    ("piterik-heart", "Пітьорік ♥", 5, 50, 5, 10, 50),
    ("mazhorka-diamond", "Мажорка ♦", 50, 500, 50, 100, 200),
    ("dvatcunia-diamond", "Двацуня ♦", 20, 200, 20, 40, 100),
    ("piterik-spade", "Пітьорік 2 ♠", 5, 50, 5, 10, 50),
    ("chirik-spade", "Чірік ♠", 10, 100, 10, 20, 50),
    ("leska-spade", "Леська ♠", 200, 2000, 200, 400, 2000),
)
ROOM_MODES = (("trinka", "Trinka"), ("trinka-blind", "Trinka (Сліпий)"))
MAX_ROOM_PLAYERS = 11
PUBLIC_ROOMS = tuple(
    {
        "id": f"{mode_id}-{room_id}",
        "mode": mode_id,
        "mode_name": mode_name,
        "name": name,
        "min": minimum,
        "max": maximum,
        "call": call,
        "raise": raise_amount,
        "all_in": all_in,
        "max_players": MAX_ROOM_PLAYERS,
    }
    for mode_id, mode_name in ROOM_MODES
    for room_id, name, minimum, maximum, call, raise_amount, all_in in ROOM_DEFINITIONS
)
PUBLIC_ROOM_IDS = {room["id"] for room in PUBLIC_ROOMS}
ROOM_CONFIG_BY_ID = {room["id"]: room for room in PUBLIC_ROOMS}
TURN_SECONDS = 10
READY_SECONDS = 4
SUITS = ("♠", "♥", "♦", "♣")
SUIT_ORDER = {suit: index for index, suit in enumerate(SUITS)}
RANKS = tuple(range(2, 15))


@dataclass
class GameRoom:
    room_id: str
    clients: Dict[int, WebSocket] = field(default_factory=dict)
    players: Dict[int, Dict[str, object]] = field(default_factory=dict)
    hands: Dict[int, list[Dict[str, object]]] = field(default_factory=dict)
    contributions: Dict[int, int] = field(default_factory=dict)
    phase: str = "waiting"
    bank: int = 0
    current_bet: int = 0
    actor: int | None = None
    deadline: float | None = None
    round_number: int = 0
    winner: int | None = None
    payout: int = 0
    admin_cut: int = 0
    result_message: str = ""
    countdown_task: asyncio.Task | None = None
    turn_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def card_value(rank: int) -> int:
    if rank == 14:
        return 11
    return min(rank, 10)


def hand_score(hand: list[Dict[str, object]]) -> int:
    ranks = [int(card["rank"]) for card in hand]
    values = [card_value(rank) for rank in ranks]
    if len(set(ranks)) == 1:
        return 41 if ranks[0] == 6 else values[0] * 3

    rank_counts = {rank: ranks.count(rank) for rank in set(ranks)}
    pair_rank = next((rank for rank, count in rank_counts.items() if count == 2), None)
    pair_score = 0
    if pair_rank is not None:
        pair_score = (
            24
            if pair_rank == 6
            else sum(value for rank, value in zip(ranks, values) if rank == pair_rank)
        )

    joker_index = next(
        (
            index
            for index, card in enumerate(hand)
            if int(card["rank"]) == 6 and card["suit"] == "♠"
        ),
        None,
    )
    suit_totals: Dict[str, int] = {}
    for index, card in enumerate(hand):
        if index == joker_index:
            continue
        suit = str(card["suit"])
        suit_totals[suit] = suit_totals.get(suit, 0) + values[index]
    suit_score = max(suit_totals.values(), default=0) + (11 if joker_index is not None else 0)
    return max(pair_score, suit_score)


def new_deck() -> list[Dict[str, object]]:
    return [
        {"rank": rank, "suit": suit, "value": card_value(rank)}
        for suit in SUITS
        for rank in RANKS
    ]


class BalanceAdjustment(BaseModel):
    tg_id: int = Field(gt=0)
    operation: Literal["add", "subtract"]
    amount: int = Field(gt=0)


class AdminRequestCreate(BaseModel):
    tg_id: int = Field(gt=0)
    kind: Literal["deposit", "withdrawal"]
    amount: int = Field(gt=0)


class TopUpRequestCreate(BaseModel):
    amount: int = Field(ge=100, le=2000, multiple_of=100)


class AdminRequestDecision(BaseModel):
    status: Literal["approved", "rejected"]


def initialize_database() -> None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                display_name TEXT NOT NULL,
                balance INTEGER NOT NULL DEFAULT 0,
                referral_balance INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS balance_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL REFERENCES users(tg_id),
                kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
                amount INTEGER NOT NULL CHECK (amount > 0),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
                commission_kopecks INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_balance_requests_status_created
            ON balance_requests (status, created_at)
            """
        )


def connect_database() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def register_user(tg_id: int, username: str | None, display_name: str) -> Dict[str, object]:
    with sqlite3.connect(DATABASE_PATH, timeout=10) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO users (tg_id, username, display_name, balance, referral_balance, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(tg_id) DO UPDATE SET
                username = excluded.username,
                display_name = excluded.display_name
            """,
            (
                tg_id,
                username,
                display_name,
                WELCOME_BALANCE,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        user = connection.execute(
            """
            SELECT id, tg_id, username, display_name, balance, referral_balance, created_at
            FROM users WHERE tg_id = ?
            """,
            (tg_id,),
        ).fetchone()
        return dict(user)


def verify_telegram_init_data(init_data: str) -> Dict[str, object]:
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        params = dict(pairs)
        if len(params) != len(pairs):
            raise ValueError("duplicate initData fields")
        supplied_hash = params.pop("hash")
        auth_date = int(params["auth_date"])
        user = json.loads(params["user"])
        if not isinstance(user, dict):
            raise ValueError("invalid user")
        tg_id = int(user["id"])
        if tg_id <= 0:
            raise ValueError("invalid user id")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData") from None

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(params.items())
    )
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied_hash, expected_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData")
    current_time = int(time.time())
    if auth_date > current_time + 60 or current_time - auth_date > 86400:
        raise HTTPException(status_code=401, detail="Expired Telegram initData")
    return user


def require_admin(
    x_telegram_init_data: str | None = Header(default=None),
) -> Dict[str, object]:
    if not x_telegram_init_data:
        raise HTTPException(status_code=401, detail="Telegram initData is required")
    telegram_user = verify_telegram_init_data(x_telegram_init_data)
    admin_id = os.getenv("ADMIN_ID")
    if not admin_id:
        raise HTTPException(status_code=503, detail="ADMIN_ID is not configured")
    try:
        configured_admin_id = int(admin_id)
        telegram_id = int(telegram_user["id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=503, detail="ADMIN_ID is invalid") from None
    username = telegram_user.get("username")
    if configured_admin_id != telegram_id or not isinstance(username, str) or username.lower() != "bos7372":
        raise HTTPException(status_code=403, detail="Admin access required")
    return telegram_user


def admin_telegram_id() -> int:
    value = os.getenv("ADMIN_ID", "")
    try:
        telegram_id = int(value)
    except ValueError:
        raise RuntimeError("ADMIN_ID must be configured as a Telegram numeric ID") from None
    if telegram_id <= 0:
        raise RuntimeError("ADMIN_ID must be a positive Telegram numeric ID")
    return telegram_id


def authenticated_profile(init_data: str) -> Dict[str, object]:
    telegram_user = verify_telegram_init_data(init_data)
    display_name = " ".join(
        part
        for part in (telegram_user.get("first_name"), telegram_user.get("last_name"))
        if isinstance(part, str) and part
    ) or telegram_user.get("username") or "Гравець"
    username = telegram_user.get("username")
    return register_user(
        int(telegram_user["id"]),
        username if isinstance(username, str) else None,
        str(display_name),
    )


def profile_history(tg_id: int, limit: int = 50) -> list[Dict[str, object]]:
    with connect_database() as connection:
        rows = connection.execute(
            """
            SELECT id, kind, amount, status, created_at, updated_at
            FROM balance_requests
            WHERE tg_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (tg_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def debit_balance(tg_id: int, amount: int) -> bool:
    with connect_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        result = connection.execute(
            "UPDATE users SET balance = balance - ? WHERE tg_id = ? AND balance >= ?",
            (amount, tg_id, amount),
        )
        return result.rowcount == 1


def get_balance(tg_id: int) -> int:
    with connect_database() as connection:
        row = connection.execute("SELECT balance FROM users WHERE tg_id = ?", (tg_id,)).fetchone()
        if row is None:
            raise RuntimeError(f"Game user {tg_id} is missing from the users table")
        return int(row["balance"])


def settle_game_bank(
    room: GameRoom,
    winner_id: int,
    refund_id: int | None = None,
    refund_amount: int = 0,
) -> tuple[int, int]:
    admin_id = admin_telegram_id()
    payout = int(room.bank * 0.95)
    admin_cut = room.bank - payout
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO users (tg_id, username, display_name, balance, referral_balance, created_at)
            VALUES (?, 'bos7372', 'Адміністратор', 0, 0, ?)
            ON CONFLICT(tg_id) DO NOTHING
            """,
            (admin_id, now),
        )
        if refund_id is not None and refund_amount:
            connection.execute(
                "UPDATE users SET balance = balance + ? WHERE tg_id = ?",
                (refund_amount, refund_id),
            )
        connection.execute(
            "UPDATE users SET balance = balance + ? WHERE tg_id = ?",
            (payout, winner_id),
        )
        connection.execute(
            "UPDATE users SET balance = balance + ? WHERE tg_id = ?",
            (admin_cut, admin_id),
        )
    return payout, admin_cut


def room_state(room: GameRoom, viewer_id: int) -> Dict[str, object]:
    rules = ROOM_CONFIG_BY_ID[room.room_id]
    players = []
    for tg_id, player in room.players.items():
        is_viewer = tg_id == viewer_id
        reveal = room.phase == "showdown"
        players.append(
            {
                "tg_id": tg_id,
                "name": player["name"],
                "username": player["username"],
                "balance": player["balance"],
                "ready": player["ready"],
                "connected": tg_id in room.clients,
                "contribution": room.contributions.get(tg_id, 0),
                "hand": room.hands.get(tg_id, []) if is_viewer or reveal else [],
                "card_count": len(room.hands.get(tg_id, [])),
                "score": hand_score(room.hands[tg_id]) if reveal and tg_id in room.hands else None,
                "winner": room.winner == tg_id,
            }
        )
    to_call = (
        max(0, room.current_bet - room.contributions.get(viewer_id, 0))
        if room.phase == "playing"
        else 0
    )
    viewer_contribution = room.contributions.get(viewer_id, 0)
    viewer_balance = int(room.players.get(viewer_id, {}).get("balance", 0))
    raise_amount = int(rules["raise"])
    all_in_amount = int(rules["all_in"])
    raise_target = room.current_bet + raise_amount
    raise_cost = max(0, raise_target - viewer_contribution)
    all_in_target = min(viewer_contribution + viewer_balance, all_in_amount)
    all_in_cost = max(0, all_in_target - viewer_contribution)
    return {
        "type": "game_state",
        "room_id": room.room_id,
        "round": room.round_number,
        "phase": room.phase,
        "players": players,
        "bank": room.bank,
        "current_bet": room.current_bet,
        "actor": room.actor,
        "seconds_left": max(0, int((room.deadline or time.monotonic()) - time.monotonic() + 0.999)),
        "to_call": to_call,
        "call_amount": int(rules["call"]),
        "raise_amount": raise_amount,
        "raise_cost": raise_cost,
        "can_raise": raise_target <= all_in_amount and raise_cost <= viewer_balance,
        "all_in_amount": all_in_amount,
        "all_in_cost": all_in_cost,
        "can_all_in": all_in_target > viewer_contribution and all_in_target >= room.current_bet,
        "winner": room.winner,
        "payout": room.payout,
        "admin_cut": room.admin_cut,
        "result_message": room.result_message,
        "can_act": room.phase == "playing" and room.actor == viewer_id,
    }


async def send_game_state(room: GameRoom) -> None:
    for tg_id, websocket in tuple(room.clients.items()):
        try:
            await websocket.send_text(json.dumps(room_state(room, tg_id), ensure_ascii=False))
        except RuntimeError:
            if room.clients.get(tg_id) is websocket:
                room.clients.pop(tg_id, None)


async def start_ready_countdown(room: GameRoom) -> None:
    await asyncio.sleep(READY_SECONDS)
    async with room.lock:
        await start_ready_countdown_locked(room)


async def start_ready_countdown_locked(room: GameRoom) -> None:
    room.countdown_task = None
    room.deadline = None
    if room.phase != "countdown" or len(room.players) != 2 or not all(
        player["ready"] for player in room.players.values()
    ):
        return

    call_amount = int(ROOM_CONFIG_BY_ID[room.room_id]["call"])
    try:
        admin_telegram_id()
    except RuntimeError as error:
        room.phase = "waiting"
        room.result_message = str(error)
        room.deadline = None
        for player in room.players.values():
            player["ready"] = False
        await send_game_state(room)
        return

    player_ids = list(room.players)
    balances = {tg_id: get_balance(tg_id) for tg_id in player_ids}
    underfunded = [tg_id for tg_id, balance in balances.items() if balance < call_amount]
    if underfunded:
        room.phase = "showdown"
        room.winner = next((tg_id for tg_id in player_ids if tg_id not in underfunded), None)
        room.payout = 0
        room.admin_cut = 0
        room.deadline = None
        room.result_message = "Недостатньо балансу для ставки. Гравець програв автоматично."
        for tg_id, balance in balances.items():
            room.players[tg_id]["balance"] = balance
            room.players[tg_id]["ready"] = False
        await send_game_state(room)
        return

    with connect_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current_balances = {
            tg_id: connection.execute(
                "SELECT balance FROM users WHERE tg_id = ?",
                (tg_id,),
            ).fetchone()
            for tg_id in player_ids
        }
        if any(row is None or row["balance"] < call_amount for row in current_balances.values()):
            room.phase = "waiting"
            room.deadline = None
            room.result_message = "Баланс змінився під час запуску. Натисніть «Готовий» ще раз."
            for player in room.players.values():
                player["ready"] = False
            await send_game_state(room)
            return
        for tg_id in player_ids:
            connection.execute(
                "UPDATE users SET balance = balance - ? WHERE tg_id = ?",
                (call_amount, tg_id),
            )

    for tg_id in player_ids:
        room.players[tg_id]["balance"] = get_balance(tg_id)
    deck = new_deck()
    random.SystemRandom().shuffle(deck)
    room.round_number += 1
    room.hands = {tg_id: [deck.pop(), deck.pop(), deck.pop()] for tg_id in player_ids}
    room.contributions = {tg_id: call_amount for tg_id in player_ids}
    room.bank = call_amount * len(player_ids)
    room.current_bet = call_amount * 2
    room.winner = None
    room.payout = 0
    room.admin_cut = 0
    room.result_message = ""
    room.actor = random.SystemRandom().choice(player_ids)
    room.phase = "playing"
    room.deadline = None
    room.deadline = time.monotonic() + TURN_SECONDS
    room.turn_task = asyncio.create_task(expire_turn(room, room.round_number, room.actor))
    await send_game_state(room)


async def expire_turn(room: GameRoom, round_number: int, actor: int) -> None:
    await asyncio.sleep(TURN_SECONDS)
    async with room.lock:
        if room.phase == "playing" and room.round_number == round_number and room.actor == actor:
            await finish_round(room, next(tg_id for tg_id in room.players if tg_id != actor), "Час ходу вичерпано — автоматичний пас.")


async def finish_round(room: GameRoom, winner_id: int | None, message: str) -> None:
    if room.turn_task is not None and room.turn_task is not asyncio.current_task():
        room.turn_task.cancel()
    room.turn_task = None
    room.deadline = None
    room.actor = None
    room.phase = "showdown"
    room.winner = winner_id
    room.result_message = message
    if winner_id is None:
        room.payout = 0
        room.admin_cut = 0
    else:
        refund_id = None
        uncalled = 0
        if room.contributions:
            high_contributor = max(room.contributions, key=room.contributions.get)
            low_amount = min(room.contributions.values())
            uncalled = room.contributions[high_contributor] - low_amount
            if uncalled:
                refund_id = high_contributor
                room.bank -= uncalled
        room.payout, room.admin_cut = settle_game_bank(room, winner_id, refund_id, uncalled)
        if refund_id is not None:
            room.contributions[refund_id] -= uncalled
            room.players[refund_id]["balance"] = get_balance(refund_id)
        room.players[winner_id]["balance"] = get_balance(winner_id)
        admin_id = admin_telegram_id()
        if admin_id in room.players:
            room.players[admin_id]["balance"] = get_balance(admin_id)
    for tg_id in room.players:
        room.players[tg_id]["ready"] = False
    await send_game_state(room)


async def handle_game_message(room: GameRoom, tg_id: int, raw_data: str) -> None:
    async with room.lock:
        await process_game_message(room, tg_id, raw_data)


async def process_game_message(room: GameRoom, tg_id: int, raw_data: str) -> None:
    if raw_data == "__ping__":
        websocket = room.clients.get(tg_id)
        if websocket is not None:
            await websocket.send_text("__pong__")
        return
    if raw_data == "__pong__":
        return
    try:
        data = json.loads(raw_data)
    except json.JSONDecodeError:
        return
    if not isinstance(data, dict):
        return

    message_type = data.get("type")
    if message_type == "ready":
        if room.phase == "showdown":
            room.phase = "waiting"
            room.bank = 0
            room.current_bet = 0
            room.hands.clear()
            room.contributions.clear()
            room.winner = None
            room.payout = 0
            room.admin_cut = 0
            room.result_message = ""
        if room.phase != "waiting":
            return
        room.players[tg_id]["ready"] = not bool(room.players[tg_id]["ready"])
        if len(room.players) == 2 and all(player["ready"] for player in room.players.values()):
            room.phase = "countdown"
            room.deadline = time.monotonic() + READY_SECONDS
            room.countdown_task = asyncio.create_task(start_ready_countdown(room))
        await send_game_state(room)
        return

    if message_type == "leave":
        if room.phase == "playing":
            await finish_round(
                room,
                next(player_id for player_id in room.players if player_id != tg_id),
                f"{room.players[tg_id]['name']} залишив стіл.",
            )
        return

    if message_type != "action" or room.phase != "playing" or room.actor != tg_id:
        return

    action = data.get("action")
    opponent_id = next(player_id for player_id in room.players if player_id != tg_id)
    to_call = max(0, room.current_bet - room.contributions[tg_id])
    balance = get_balance(tg_id)
    if action == "fold":
        await finish_round(room, opponent_id, f"{room.players[tg_id]['name']} скинув карти.")
        return
    if action in ("call", "support"):
        if to_call > balance:
            await finish_round(room, opponent_id, "Недостатньо балансу, щоб підтримати ставку — автоматичний програш.")
            return
        if to_call and not debit_balance(tg_id, to_call):
            await finish_round(room, opponent_id, "Недостатньо балансу, щоб підтримати ставку — автоматичний програш.")
            return
        room.players[tg_id]["balance"] = get_balance(tg_id)
        room.contributions[tg_id] += to_call
        room.bank += to_call
        if all(
            room.contributions[player_id] >= room.current_bet
            for player_id in room.players
        ):
            await finish_round(room, determine_winner(room), "Карти відкрито. Переможець визначений за комбінацією.")
            return
        room.actor = opponent_id
    elif action in ("raise", "all_in"):
        rules = ROOM_CONFIG_BY_ID[room.room_id]
        all_in_limit = int(rules["all_in"])
        if action == "raise":
            target_bet = room.current_bet + int(rules["raise"])
            if target_bet > all_in_limit:
                room.result_message = "Досягнуто ліміту ставки для цієї кімнати."
                await send_game_state(room)
                return
        else:
            target_bet = min(
                room.contributions[tg_id] + balance,
                all_in_limit,
            )
        if action == "all_in" and target_bet < room.current_bet:
            await finish_round(room, opponent_id, "Недостатньо балансу, щоб підтримати ставку — автоматичний програш.")
            return
        amount = target_bet - room.contributions[tg_id]
        if amount <= 0 or amount > balance:
            await finish_round(room, opponent_id, "Недостатньо балансу для ставки — автоматичний програш.")
            return
        if not debit_balance(tg_id, amount):
            await finish_round(room, opponent_id, "Недостатньо балансу для ставки — автоматичний програш.")
            return
        room.players[tg_id]["balance"] = get_balance(tg_id)
        room.contributions[tg_id] += amount
        room.bank += amount
        room.current_bet = room.contributions[tg_id]
        room.actor = opponent_id
    else:
        return

    room.deadline = time.monotonic() + TURN_SECONDS
    if room.turn_task is not None:
        room.turn_task.cancel()
    room.turn_task = asyncio.create_task(expire_turn(room, room.round_number, room.actor))
    await send_game_state(room)


def determine_winner(room: GameRoom) -> int:
    return max(
        room.players,
        key=lambda tg_id: (
            hand_score(room.hands[tg_id]),
            sorted(
                (
                    card_value(int(card["rank"])),
                    SUIT_ORDER[str(card["suit"])],
                )
                for card in room.hands[tg_id]
            ),
        ),
    )


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    telegram_user = message.from_user
    if telegram_user is not None:
        display_name = " ".join(
            part for part in (telegram_user.first_name, telegram_user.last_name) if part
        ) or telegram_user.username or "Гравець"
        register_user(telegram_user.id, telegram_user.username, display_name)

    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Грати", web_app=WebAppInfo(url=WEBAPP_URL))]
        ],
        resize_keyboard=True,
    )
    await message.answer(
        "Вітаю у Trine MVP. Натисни «Грати», щоб відкрити стіл.",
        reply_markup=keyboard,
    )


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    html_path = Path(__file__).with_name("index.html")
    if not html_path.exists():
        return HTMLResponse("<h1>index.html не знайдено</h1>", status_code=404)
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.post("/api/profile")
async def user_profile(payload: Dict[str, str]) -> Dict[str, object]:
    init_data = payload.get("init_data")
    if not init_data:
        raise HTTPException(status_code=401, detail="Telegram initData is required")
    profile = authenticated_profile(init_data)
    return {**profile, "history": profile_history(int(profile["tg_id"]))}


@app.get("/api/profile")
async def get_user_profile(
    x_telegram_init_data: str | None = Header(default=None),
) -> Dict[str, object]:
    if not x_telegram_init_data:
        raise HTTPException(status_code=401, detail="Telegram initData is required")
    profile = authenticated_profile(x_telegram_init_data)
    return {**profile, "history": profile_history(int(profile["tg_id"]))}


@app.get("/api/profile/history")
async def get_user_profile_history(
    x_telegram_init_data: str | None = Header(default=None),
) -> list[Dict[str, object]]:
    if not x_telegram_init_data:
        raise HTTPException(status_code=401, detail="Telegram initData is required")
    profile = authenticated_profile(x_telegram_init_data)
    return profile_history(int(profile["tg_id"]))


@app.post("/api/topups")
async def create_topup_request(
    request_data: TopUpRequestCreate,
    x_telegram_init_data: str | None = Header(default=None),
) -> Dict[str, object]:
    if not x_telegram_init_data:
        raise HTTPException(status_code=401, detail="Telegram initData is required")
    profile = authenticated_profile(x_telegram_init_data)
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        cursor = connection.execute(
            """
            INSERT INTO balance_requests (tg_id, kind, amount, status, created_at, updated_at)
            VALUES (?, 'deposit', ?, 'pending', ?, ?)
            """,
            (profile["tg_id"], request_data.amount, now, now),
        )
        request = connection.execute(
            """
            SELECT id, tg_id, kind, amount, status, created_at, updated_at
            FROM balance_requests WHERE id = ?
            """,
            (cursor.lastrowid,),
        ).fetchone()
    return dict(request)


@app.post("/api/admin/balance")
def adjust_user_balance(
    adjustment: BalanceAdjustment,
    _admin: Dict[str, object] = Depends(require_admin),
) -> Dict[str, object]:
    with connect_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        user = connection.execute(
            "SELECT balance FROM users WHERE tg_id = ?",
            (adjustment.tg_id,),
        ).fetchone()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        if adjustment.operation == "subtract" and user["balance"] < adjustment.amount:
            raise HTTPException(status_code=409, detail="Insufficient balance")
        operator = "+" if adjustment.operation == "add" else "-"
        connection.execute(
            f"UPDATE users SET balance = balance {operator} ? WHERE tg_id = ?",
            (adjustment.amount, adjustment.tg_id),
        )
        updated_user = connection.execute(
            "SELECT tg_id, balance FROM users WHERE tg_id = ?",
            (adjustment.tg_id,),
        ).fetchone()
        return dict(updated_user)


@app.post("/api/admin/requests")
def create_balance_request(
    request_data: AdminRequestCreate,
    _admin: Dict[str, object] = Depends(require_admin),
) -> Dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        cursor = connection.execute(
            """
            INSERT INTO balance_requests (tg_id, kind, amount, created_at, updated_at)
            SELECT tg_id, ?, ?, ?, ? FROM users WHERE tg_id = ?
            """,
            (
                request_data.kind,
                request_data.amount,
                now,
                now,
                request_data.tg_id,
            ),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="User not found")
        request = connection.execute(
            "SELECT * FROM balance_requests WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        return dict(request)


@app.get("/api/admin/requests")
def list_balance_requests(
    status: Literal["pending", "approved", "rejected"] | None = Query(default=None),
    _admin: Dict[str, object] = Depends(require_admin),
) -> list[Dict[str, object]]:
    with connect_database() as connection:
        if status is None:
            rows = connection.execute(
                "SELECT * FROM balance_requests ORDER BY id DESC"
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM balance_requests WHERE status = ? ORDER BY id DESC",
                (status,),
            ).fetchall()
        return [dict(row) for row in rows]


@app.post("/api/admin/requests/{request_id}/decision")
def decide_balance_request(
    request_id: int,
    decision: AdminRequestDecision,
    _admin: Dict[str, object] = Depends(require_admin),
) -> Dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        request = connection.execute(
            "SELECT * FROM balance_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
        if request is None:
            raise HTTPException(status_code=404, detail="Request not found")
        if request["status"] != "pending":
            raise HTTPException(status_code=409, detail="Request has already been processed")

        commission_kopecks = 0
        if decision.status == "approved":
            if request["kind"] == "deposit":
                connection.execute(
                    "UPDATE users SET balance = balance + ? WHERE tg_id = ?",
                    (request["amount"], request["tg_id"]),
                )
            else:
                updated_user = connection.execute(
                    """
                    UPDATE users SET balance = balance - ?
                    WHERE tg_id = ? AND balance >= ?
                    """,
                    (request["amount"], request["tg_id"], request["amount"]),
                )
                if updated_user.rowcount == 0:
                    raise HTTPException(status_code=409, detail="Insufficient balance")
                commission_kopecks = request["amount"] * WITHDRAWAL_COMMISSION_PERCENT

        connection.execute(
            """
            UPDATE balance_requests
            SET status = ?, commission_kopecks = ?, updated_at = ?
            WHERE id = ?
            """,
            (decision.status, commission_kopecks, now, request_id),
        )
        updated_request = connection.execute(
            "SELECT * FROM balance_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
        result = dict(updated_request)
        result["commission_uah"] = f"{commission_kopecks // 100}.{commission_kopecks % 100:02d}"
        if request["kind"] == "withdrawal" and decision.status == "approved":
            payout_kopecks = request["amount"] * 100 - commission_kopecks
            result["payout_uah"] = f"{payout_kopecks // 100}.{payout_kopecks % 100:02d}"
        return result


@app.get("/api/admin/commission")
def commission_counter(
    _admin: Dict[str, object] = Depends(require_admin),
) -> Dict[str, object]:
    with connect_database() as connection:
        total_kopecks = connection.execute(
            """
            SELECT COALESCE(SUM(commission_kopecks), 0)
            FROM balance_requests
            WHERE kind = 'withdrawal' AND status = 'approved'
            """
        ).fetchone()[0]
    return {
        "rate_percent": WITHDRAWAL_COMMISSION_PERCENT,
        "total_kopecks": total_kopecks,
        "total_uah": f"{total_kopecks // 100}.{total_kopecks % 100:02d}",
    }


@app.get("/api/rooms")
async def room_counts() -> list[Dict[str, object]]:
    return [
        {
            **room,
            "players": len(game_rooms[room["id"]].clients)
            if room["id"] in game_rooms
            else 0,
        }
        for room in PUBLIC_ROOMS
    ]


@app.websocket("/ws/{room_id}")
async def websocket_endpoint(websocket: WebSocket, room_id: str) -> None:
    await websocket.accept()
    if room_id not in PUBLIC_ROOM_IDS:
        await websocket.close(code=4404, reason="Кімната не знайдена")
        return
    try:
        auth_message = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        auth_payload = json.loads(auth_message)
        if not isinstance(auth_payload, dict) or auth_payload.get("type") != "auth":
            raise HTTPException(status_code=401, detail="Telegram initData is required")
        init_data = auth_payload.get("init_data")
        if not isinstance(init_data, str) or not init_data:
            raise HTTPException(status_code=401, detail="Telegram initData is required")
        telegram_user = verify_telegram_init_data(init_data)
    except HTTPException as error:
        await websocket.close(code=4401 if error.status_code == 401 else 1013)
        return
    except WebSocketDisconnect:
        return
    except (asyncio.TimeoutError, json.JSONDecodeError):
        await websocket.close(code=4401)
        return
    username = telegram_user.get("username")
    username = username if isinstance(username, str) else None
    display_name = " ".join(
        part
        for part in (telegram_user.get("first_name"), telegram_user.get("last_name"))
        if isinstance(part, str) and part
    ) or username or "Гравець"
    tg_id = int(telegram_user["id"])
    player = register_user(tg_id, username, display_name)
    room = game_rooms.setdefault(room_id, GameRoom(room_id))
    if tg_id not in room.players and len(room.players) >= 2:
        await websocket.close(code=4404, reason="Кімната заповнена")
        return

    async with room.lock:
        previous_socket = room.clients.get(tg_id)
        room.clients[tg_id] = websocket
        if previous_socket is not None and previous_socket is not websocket:
            await previous_socket.close(code=4001, reason="Підключено з іншого пристрою")
        room.players.setdefault(
            tg_id,
            {
                "name": player["display_name"],
                "username": player["username"],
                "balance": player["balance"],
                "ready": False,
            },
        )
        room.players[tg_id]["name"] = player["display_name"]
        room.players[tg_id]["username"] = player["username"]
        room.players[tg_id]["balance"] = get_balance(tg_id)
        await send_game_state(room)
    try:
        while True:
            data = await websocket.receive_text()
            if room.clients.get(tg_id) is websocket:
                await handle_game_message(room, tg_id, data)
    except WebSocketDisconnect:
        pass
    finally:
        async with room.lock:
            if room.clients.get(tg_id) is websocket:
                room.clients.pop(tg_id, None)
                if room.phase in ("waiting", "countdown"):
                    room.players.pop(tg_id, None)
                    if room.phase == "countdown" and len(room.players) < 2:
                        if room.countdown_task is not None:
                            room.countdown_task.cancel()
                        room.countdown_task = None
                        room.deadline = None
                        room.phase = "waiting"
                    await send_game_state(room)


@app.on_event("startup")
async def on_startup() -> None:
    global bot
    initialize_database()
    if BOT_TOKEN:
        bot = Bot(token=BOT_TOKEN)
        asyncio.create_task(dp.start_polling(bot))


@app.on_event("shutdown")
async def on_shutdown() -> None:
    if bot is not None:
        await bot.session.close()

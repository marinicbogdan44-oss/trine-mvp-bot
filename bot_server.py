import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl
from typing import Dict, Set

from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.com")
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", Path(__file__).with_name("users.sqlite3")))
WELCOME_BALANCE = 50

app = FastAPI()
dp = Dispatcher()
bot: Bot | None = None

rooms: Dict[str, Set[WebSocket]] = {}
PUBLIC_ROOM_IDS = {"room1", "room2", "room3", "room4", "room5", "room6"}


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


@app.get("/api/rooms")
async def room_counts() -> Dict[str, int]:
    return {
        room_id: len(clients)
        for room_id in PUBLIC_ROOM_IDS
        for clients in [rooms.get(room_id, set())]
    }


@app.websocket("/ws/{room_id}")
async def websocket_endpoint(websocket: WebSocket, room_id: str) -> None:
    await websocket.accept()
    clients = rooms.setdefault(room_id, set())
    clients.add(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            if data == "__ping__":
                await websocket.send_text("__pong__")
                continue
            if data == "__pong__":
                continue
            for client in tuple(clients):
                if client is not websocket:
                    try:
                        await client.send_text(data)
                    except RuntimeError:
                        clients.discard(client)
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(websocket)
        if not clients:
            rooms.pop(room_id, None)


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

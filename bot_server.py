import asyncio
import os
from pathlib import Path
from typing import Dict, Set

from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.com")

app = FastAPI()
dp = Dispatcher()
bot: Bot | None = None

rooms: Dict[str, Set[WebSocket]] = {}
PUBLIC_ROOM_IDS = {"room1", "room2", "room3", "room4", "room5", "room6"}


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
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
    if BOT_TOKEN:
        bot = Bot(token=BOT_TOKEN)
        asyncio.create_task(dp.start_polling(bot))


@app.on_event("shutdown")
async def on_shutdown() -> None:
    if bot is not None:
        await bot.session.close()

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qsl

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from starlette.concurrency import run_in_threadpool

# -----------------------------------------------------------------------------
# TEZDA — Telegram delivery bot + Mini App
# All secrets and deployment URLs are read from Render environment variables.
# -----------------------------------------------------------------------------

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("tezda")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
try:
    ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW else 0
except ValueError:
    ADMIN_ID = 0

PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/") or PUBLIC_URL
# Telegram accepts only letters, digits, underscores and hyphens in secret_token.
# Render's generated secrets may contain Base64 characters such as '=' or '/'.
WEBHOOK_SECRET = re.sub(r"[^A-Za-z0-9_-]", "", os.getenv("WEBHOOK_SECRET", "").strip()) or secrets.token_urlsafe(32)
WEBHOOK_PATH_SECRET = re.sub(r"[^A-Za-z0-9_-]", "", os.getenv("WEBHOOK_PATH_SECRET", "").strip()) or secrets.token_urlsafe(24)
WEBHOOK_PATH = f"/telegram/webhook/{WEBHOOK_PATH_SECRET}"

DB_URL = os.getenv("DATABASE_URL", "sqlite:///./tezda.db").strip()
if DB_URL.startswith("postgres://"):
    DB_URL = DB_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DB_URL.startswith("postgresql://") and "+psycopg" not in DB_URL:
    DB_URL = DB_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine_kwargs: dict = {"pool_pre_ping": True}
if DB_URL.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
    if DB_URL.startswith("sqlite:////"):
        Path(DB_URL.replace("sqlite:////", "/").rsplit("/", 1)[0]).mkdir(parents=True, exist_ok=True)
engine = create_engine(DB_URL, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

http_client: httpx.AsyncClient | None = None


class Base(DeclarativeBase):
    pass


TelegramID = BigInteger().with_variant(Integer, "sqlite")


class Customer(Base):
    __tablename__ = "customers"
    tg_id: Mapped[int] = mapped_column(TelegramID, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(160), default="")
    username: Mapped[str] = mapped_column(String(80), default="")
    phone: Mapped[str] = mapped_column(String(40), default="")
    address: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    emoji: Mapped[str] = mapped_column(String(12), default="🛍")
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    price: Mapped[int] = mapped_column(Integer)
    emoji: Mapped[str] = mapped_column(String(12), default="🍽")
    image_url: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Favorite(Base):
    __tablename__ = "favorites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(TelegramID, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)


class DeliveryOrder(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_key: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    tg_id: Mapped[int] = mapped_column(TelegramID, index=True)
    customer_name: Mapped[str] = mapped_column(String(160))
    phone: Mapped[str] = mapped_column(String(40))
    address: Mapped[str] = mapped_column(Text)
    comment: Mapped[str] = mapped_column(Text, default="")
    payment_method: Mapped[str] = mapped_column(String(40), default="cash")
    promo_code: Mapped[str] = mapped_column(String(40), default="")
    subtotal: Mapped[int] = mapped_column(Integer)
    delivery_fee: Mapped[int] = mapped_column(Integer)
    discount: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="new", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class OrderItem(Base):
    __tablename__ = "order_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    product_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    product_name: Mapped[str] = mapped_column(String(120))
    price: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class PromoCode(Base):
    __tablename__ = "promo_codes"
    code: Mapped[str] = mapped_column(String(40), primary_key=True)
    discount_percent: Mapped[int] = mapped_column(Integer, default=0)
    discount_amount: Mapped[int] = mapped_column(Integer, default=0)
    min_order: Mapped[int] = mapped_column(Integer, default=0)
    usage_limit: Mapped[int] = mapped_column(Integer, default=0)  # 0 = unlimited
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


STATUS_LABELS = {
    "new": "Yangi", "accepted": "Qabul qilindi", "preparing": "Tayyorlanmoqda",
    "delivering": "Kuryer yo‘lda", "completed": "Yetkazildi",
    "cancelled": "Bekor qilindi", "rejected": "Rad etildi",
}
ALLOWED_STATUSES = set(STATUS_LABELS)
DEFAULT_SETTINGS = {
    "store_name": "Tezda Onlayn Yetkazish",
    "delivery_fee": "15000",
    "free_delivery_from": "150000",
    "min_order": "20000",
    "support_phone": "+998 90 000 00 00",
    "estimated_delivery": "30–60 daqiqa",
    "is_open": "true",
}


def get_settings(db) -> dict[str, str]:
    values = {x.key: x.value for x in db.scalars(select(Setting)).all()}
    return {**DEFAULT_SETTINGS, **values}


def seed_database() -> None:
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        for key, value in DEFAULT_SETTINGS.items():
            if db.get(Setting, key) is None:
                db.add(Setting(key=key, value=value))
        if db.scalar(select(func.count(Category.id))) == 0:
            categories = [
                Category(name="Ommabop", emoji="🔥"),
                Category(name="Taomlar", emoji="🍔"),
                Category(name="Ichimliklar", emoji="🥤"),
                Category(name="Shirinliklar", emoji="🍰"),
            ]
            db.add_all(categories)
            db.flush()
            cat = {c.name: c.id for c in categories}
            db.add_all([
                Product(category_id=cat["Ommabop"], name="Klassik burger", description="Mol go‘shti kotleti, yangi sabzavotlar va maxsus sous", price=32000, emoji="🍔"),
                Product(category_id=cat["Taomlar"], name="Tovuq lavash", description="Mazali tovuq go‘shti, sabzavotlar va sous", price=28000, emoji="🌯"),
                Product(category_id=cat["Taomlar"], name="Osh", description="An’anaviy o‘zbek palovi", price=30000, emoji="🍛"),
                Product(category_id=cat["Taomlar"], name="Go‘shtli somsa", description="Tandir uslubidagi issiq somsa", price=9000, emoji="🥟"),
                Product(category_id=cat["Ichimliklar"], name="Coca-Cola 1L", description="Sovutilgan gazli ichimlik", price=14000, emoji="🥤"),
                Product(category_id=cat["Ichimliklar"], name="Tabiiy sharbat", description="Mevali sharbat", price=16000, emoji="🧃"),
                Product(category_id=cat["Shirinliklar"], name="Cheesecake", description="Yumshoq kremli desert", price=22000, emoji="🍰"),
                Product(category_id=cat["Shirinliklar"], name="Donut", description="Shirin va yumshoq ponchik", price=12000, emoji="🍩"),
            ])
        db.commit()


def now_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat() if value.tzinfo is None else value.isoformat()


def product_dict(p: Product) -> dict:
    return {"id": p.id, "category_id": p.category_id, "name": p.name, "description": p.description,
            "price": p.price, "emoji": p.emoji, "image_url": p.image_url, "active": p.active}


def category_dict(c: Category) -> dict:
    return {"id": c.id, "name": c.name, "emoji": c.emoji, "active": c.active}


def order_dict(db, order: DeliveryOrder, include_items: bool = True) -> dict:
    out = {"id": order.id, "customer_name": order.customer_name, "phone": order.phone,
           "address": order.address, "comment": order.comment, "payment_method": order.payment_method,
           "promo_code": order.promo_code, "subtotal": order.subtotal, "delivery_fee": order.delivery_fee,
           "discount": order.discount, "total": order.total, "status": order.status,
           "status_label": STATUS_LABELS.get(order.status, order.status), "created_at": now_iso(order.created_at)}
    if include_items:
        items = db.scalars(select(OrderItem).where(OrderItem.order_id == order.id)).all()
        out["items"] = [{"name": x.product_name, "price": x.price, "quantity": x.quantity} for x in items]
    return out


# -----------------------------------------------------------------------------
# Telegram Web App authentication
# -----------------------------------------------------------------------------

def validate_init_data(init_data: str) -> dict:
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Bot token sozlanmagan.")
    if not init_data or len(init_data) > 10_000:
        raise HTTPException(status_code=401, detail="Telegram ma’lumotlari topilmadi. Botni qayta oching.")
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = pairs.pop("hash", "")
        auth_date = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", "{}"))
    except (ValueError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Telegram ma’lumotlari noto‘g‘ri.")
    if not received_hash:
        raise HTTPException(status_code=401, detail="Telegram imzosi mavjud emas.")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(status_code=401, detail="Telegram imzosi tasdiqlanmadi.")
    # Reject stale Mini App sessions (24 hours).
    current = int(datetime.now(timezone.utc).timestamp())
    if auth_date <= 0 or auth_date > current + 60 or current - auth_date > 86_400:
        raise HTTPException(status_code=401, detail="Sessiya eskirgan. Mini App’ni qayta oching.")
    if not isinstance(user, dict) or not user.get("id"):
        raise HTTPException(status_code=401, detail="Telegram foydalanuvchisi aniqlanmadi.")
    return user


def current_user(x_telegram_init_data: Annotated[str, Header(alias="X-Telegram-Init-Data")]) -> dict:
    return validate_init_data(x_telegram_init_data)


def require_admin(user: dict) -> None:
    if not ADMIN_ID or int(user.get("id", 0)) != ADMIN_ID:
        raise HTTPException(status_code=403, detail="Bu bo‘lim faqat administrator uchun.")


# -----------------------------------------------------------------------------
# Telegram Bot API helpers and webhook commands
# -----------------------------------------------------------------------------

async def telegram_call(method: str, payload: dict) -> dict:
    if not BOT_TOKEN or http_client is None:
        return {"ok": False, "description": "Bot hali sozlanmagan"}
    try:
        response = await http_client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            log.warning("Telegram API %s failed: %s", method, result.get("description"))
        return result
    except Exception:
        log.exception("Telegram API request failed: %s", method)
        return {"ok": False, "description": "Telegram API bilan aloqa xatosi"}


async def send_message(chat_id: int, text: str, reply_markup: dict | None = None) -> None:
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await telegram_call("sendMessage", payload)


def main_keyboard() -> dict:
    return {"keyboard": [
        [{"text": "🛍 Buyurtma berish", "web_app": {"url": WEBAPP_URL}}],
        [{"text": "📦 Buyurtmalarim", "web_app": {"url": WEBAPP_URL}}, {"text": "👤 Profil", "web_app": {"url": WEBAPP_URL}}],
    ], "resize_keyboard": True, "is_persistent": True}


async def handle_message(message: dict) -> None:
    chat = message.get("chat") or {}
    user = message.get("from") or {}
    chat_id = chat.get("id")
    if not chat_id or chat.get("type") != "private":
        return
    tg_id = int(user.get("id", 0))
    first = html.escape(user.get("first_name", "do‘st"))
    text = (message.get("text") or "").strip()
    with SessionLocal() as db:
        customer = db.get(Customer, tg_id)
        if customer is None:
            customer = Customer(tg_id=tg_id, full_name=(user.get("first_name", "") + " " + user.get("last_name", "")).strip(), username=user.get("username", ""))
            db.add(customer)
        else:
            customer.username = user.get("username", customer.username or "")
            if not customer.full_name:
                customer.full_name = (user.get("first_name", "") + " " + user.get("last_name", "")).strip()
        db.commit()

    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if command in ("/start", "/menu"):
        await send_message(chat_id,
            f"Assalomu alaykum, <b>{first}!</b> 👋\n\n"
            "Tezda Onlayn Yetkazish xizmatiga xush kelibsiz. Sevimli mahsulotlaringizni tanlang, savatga qo‘shing va buyurtmangizni kuzatib boring.\n\n"
            f"🚚 Yetkazish muddati: {DEFAULT_SETTINGS['estimated_delivery']}\n"
            "👇 Menyuni ochish uchun tugmani bosing.", main_keyboard())
    elif command == "/help":
        await send_message(chat_id,
            "<b>Tezda — yordam</b>\n\n"
            "/start — asosiy menyu\n/menu — Mini App’ni ochish\n/orders — so‘nggi buyurtmalar\n/myid — Telegram ID\n/help — yordam",
            main_keyboard())
    elif command == "/myid":
        await send_message(chat_id, f"Sizning Telegram ID: <code>{tg_id}</code>")
    elif command == "/orders":
        with SessionLocal() as db:
            orders = db.scalars(select(DeliveryOrder).where(DeliveryOrder.tg_id == tg_id).order_by(DeliveryOrder.created_at.desc()).limit(5)).all()
            if not orders:
                body = "Hozircha buyurtmalaringiz yo‘q."
            else:
                body = "<b>So‘nggi buyurtmalaringiz:</b>\n\n" + "\n".join(
                    f"#{o.id} — {html.escape(STATUS_LABELS.get(o.status, o.status))} · {o.total:,} so‘m".replace(",", " ") for o in orders)
        await send_message(chat_id, body, main_keyboard())
    elif command == "/admin":
        if tg_id == ADMIN_ID and WEBAPP_URL:
            await send_message(chat_id, "🛠 <b>Administrator paneli</b>\nBuyurtmalar va mahsulotlarni boshqarish uchun Mini App’ni oching.", main_keyboard())
        else:
            await send_message(chat_id, "Bu buyruq administrator uchun.")
    else:
        await send_message(chat_id, "Buyurtma berish uchun quyidagi menyudan foydalaning 👇", main_keyboard())


async def notify_new_order(order: DeliveryOrder, items: list[OrderItem]) -> None:
    if not ADMIN_ID:
        return
    lines = [f"<b>🆕 Yangi buyurtma #{order.id}</b>",
             f"👤 {html.escape(order.customer_name)}",
             f"📞 {html.escape(order.phone)}",
             f"📍 {html.escape(order.address)}", "", "<b>Buyurtma tarkibi:</b>"]
    lines.extend(f"• {html.escape(i.product_name)} × {i.quantity} — {i.price * i.quantity:,} so‘m".replace(",", " ") for i in items)
    lines += ["", f"Mahsulotlar: {order.subtotal:,} so‘m".replace(",", " "),
              f"Yetkazish: {order.delivery_fee:,} so‘m".replace(",", " "),
              f"Chegirma: {order.discount:,} so‘m".replace(",", " "),
              f"<b>Jami: {order.total:,} so‘m</b>".replace(",", " "),
              f"💳 To‘lov: {'Naqd' if order.payment_method == 'cash' else 'Karta orqali (yetkazishda)'}"]
    if order.comment:
        lines.append(f"📝 Izoh: {html.escape(order.comment)}")
    await send_message(ADMIN_ID, "\n".join(lines))


# -----------------------------------------------------------------------------
# API request schemas
# -----------------------------------------------------------------------------

class CartLine(BaseModel):
    product_id: int
    quantity: int = Field(ge=1, le=50)


class OrderCreate(BaseModel):
    client_key: str = Field(min_length=8, max_length=80)
    customer_name: str = Field(min_length=2, max_length=160)
    phone: str = Field(min_length=7, max_length=40)
    address: str = Field(min_length=8, max_length=600)
    comment: str = Field(default="", max_length=500)
    payment_method: Literal["cash", "card_on_delivery"] = "cash"
    promo_code: str = Field(default="", max_length=40)
    items: list[CartLine] = Field(min_length=1, max_length=40)


class ProfileUpdate(BaseModel):
    full_name: str = Field(min_length=2, max_length=160)
    phone: str = Field(default="", max_length=40)
    address: str = Field(default="", max_length=600)


class PromoCheck(BaseModel):
    code: str = Field(min_length=2, max_length=40)
    subtotal: int = Field(ge=0)


class AdminStatusUpdate(BaseModel):
    status: str


class ProductInput(BaseModel):
    category_id: int
    name: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=1000)
    price: int = Field(gt=0, le=100_000_000)
    emoji: str = Field(default="🍽", max_length=12)
    image_url: str = Field(default="", max_length=1000)
    active: bool = True


class CategoryInput(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    emoji: str = Field(default="🛍", max_length=12)


class SettingsInput(BaseModel):
    delivery_fee: int = Field(ge=0, le=10_000_000)
    free_delivery_from: int = Field(ge=0, le=100_000_000)
    min_order: int = Field(ge=0, le=100_000_000)
    support_phone: str = Field(default="", max_length=40)
    estimated_delivery: str = Field(default="30–60 daqiqa", max_length=80)
    is_open: bool = True


class PromoInput(BaseModel):
    code: str = Field(min_length=2, max_length=40)
    discount_percent: int = Field(default=0, ge=0, le=100)
    discount_amount: int = Field(default=0, ge=0, le=100_000_000)
    min_order: int = Field(default=0, ge=0, le=100_000_000)
    usage_limit: int = Field(default=0, ge=0, le=1_000_000)


# -----------------------------------------------------------------------------
# FastAPI application
# -----------------------------------------------------------------------------

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    if not BOT_TOKEN:
        raise RuntimeError("Render Environment’da BOT_TOKEN kiritilmagan.")
    if ADMIN_ID <= 0:
        raise RuntimeError("Render Environment’da ADMIN_ID to‘g‘ri Telegram raqamli ID bo‘lishi kerak.")
    seed_database()
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0))
    if PUBLIC_URL:
        webhook_url = f"{PUBLIC_URL}{WEBHOOK_PATH}"
        result = await telegram_call("setWebhook", {
            "url": webhook_url,
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message"],
            "drop_pending_updates": False,
        })
        if not result.get("ok"):
            log.error("Webhook o‘rnatilmadi: %s", result.get("description"))
        if WEBAPP_URL.startswith("https://"):
            await telegram_call("setChatMenuButton", {"menu_button": {
                "type": "web_app", "text": "Buyurtma berish", "web_app": {"url": WEBAPP_URL}
            }})
        await telegram_call("setMyCommands", {"commands": [
            {"command": "start", "description": "Botni boshlash"},
            {"command": "menu", "description": "Mini App va menyuni ochish"},
            {"command": "orders", "description": "Buyurtmalarim"},
            {"command": "help", "description": "Yordam"},
            {"command": "myid", "description": "Telegram ID ni ko‘rish"},
        ]})
        log.info("Telegram webhook sozlandi: %s", webhook_url)
    else:
        log.warning("RENDER_EXTERNAL_URL topilmadi; webhook lokal test rejimida sozlanmadi.")
    try:
        yield
    finally:
        if http_client:
            await http_client.aclose()
            http_client = None


app = FastAPI(title="Tezda Onlayn Yetkazish", version="1.0.0", lifespan=lifespan)


@app.get("/", include_in_schema=False)
def mini_app():
    return FileResponse(Path(__file__).parent / "index.html")


@app.get("/health")
def health():
    try:
        with SessionLocal() as db:
            db.execute(select(1))
        return {"status": "ok", "service": "Tezda Onlayn Yetkazish"}
    except Exception as exc:
        log.exception("Health check failed")
        return JSONResponse(status_code=503, content={"status": "error", "detail": str(exc)})


@app.post(WEBHOOK_PATH, include_in_schema=False)
async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str = Header(default="")):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Webhook secret noto‘g‘ri.")
    update = await request.json()
    try:
        if update.get("message"):
            await handle_message(update["message"])
    except Exception:
        log.exception("Update qayta ishlashda xatolik")
    return {"ok": True}


@app.get("/api/bootstrap")
def bootstrap(user: dict = Depends(current_user)):
    tg_id = int(user["id"])
    full_name = " ".join(x for x in [user.get("first_name", ""), user.get("last_name", "")] if x).strip()
    with SessionLocal() as db:
        customer = db.get(Customer, tg_id)
        if customer is None:
            customer = Customer(tg_id=tg_id, full_name=full_name, username=user.get("username", ""))
            db.add(customer)
        else:
            customer.username = user.get("username", customer.username or "")
            if not customer.full_name:
                customer.full_name = full_name
        db.commit()
        categories = db.scalars(select(Category).where(Category.active.is_(True)).order_by(Category.id)).all()
        products = db.scalars(select(Product).where(Product.active.is_(True)).order_by(Product.id.desc())).all()
        favorites = db.scalars(select(Favorite.product_id).where(Favorite.tg_id == tg_id)).all()
        return {"user": {"id": tg_id, "full_name": customer.full_name, "username": customer.username,
                         "phone": customer.phone, "address": customer.address},
                "is_admin": tg_id == ADMIN_ID,
                "categories": [category_dict(x) for x in categories],
                "products": [product_dict(x) for x in products],
                "favorites": favorites, "settings": get_settings(db)}


@app.post("/api/profile")
def update_profile(payload: ProfileUpdate, user: dict = Depends(current_user)):
    with SessionLocal() as db:
        customer = db.get(Customer, int(user["id"]))
        if customer is None:
            customer = Customer(tg_id=int(user["id"]))
            db.add(customer)
        customer.full_name = payload.full_name.strip()
        customer.phone = payload.phone.strip()
        customer.address = payload.address.strip()
        db.commit()
        return {"ok": True}


@app.post("/api/favorites/{product_id}")
def toggle_favorite(product_id: int, user: dict = Depends(current_user)):
    tg_id = int(user["id"])
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product or not product.active:
            raise HTTPException(status_code=404, detail="Mahsulot topilmadi.")
        fav = db.scalar(select(Favorite).where(Favorite.tg_id == tg_id, Favorite.product_id == product_id))
        if fav:
            db.delete(fav)
            added = False
        else:
            db.add(Favorite(tg_id=tg_id, product_id=product_id))
            added = True
        db.commit()
        return {"ok": True, "added": added}


def calculate_discount(db, code: str, subtotal: int) -> tuple[int, str]:
    if not code:
        return 0, ""
    promo = db.get(PromoCode, code.strip().upper())
    if not promo or not promo.active:
        raise HTTPException(status_code=400, detail="Promokod noto‘g‘ri yoki faol emas.")
    if promo.usage_limit and promo.used_count >= promo.usage_limit:
        raise HTTPException(status_code=400, detail="Promokoddan foydalanish limiti tugagan.")
    if subtotal < promo.min_order:
        raise HTTPException(status_code=400, detail=f"Promokod uchun eng kam buyurtma {promo.min_order:,} so‘m.".replace(",", " "))
    discount = int(subtotal * promo.discount_percent / 100) if promo.discount_percent else promo.discount_amount
    discount = min(max(discount, 0), subtotal)
    return discount, promo.code


@app.post("/api/promo/check")
def check_promo(payload: PromoCheck, user: dict = Depends(current_user)):
    with SessionLocal() as db:
        discount, code = calculate_discount(db, payload.code, payload.subtotal)
        return {"ok": True, "code": code, "discount": discount, "message": f"Promokod qo‘llandi: {discount:,} so‘m chegirma".replace(",", " ")}


@app.post("/api/orders")
async def create_order(payload: OrderCreate, user: dict = Depends(current_user)):
    tg_id = int(user["id"])
    if not re.fullmatch(r"\+?[0-9()\-\s]{7,20}", payload.phone.strip()):
        raise HTTPException(status_code=400, detail="Telefon raqamini to‘g‘ri kiriting.")
    # Collapse duplicate product IDs and validate all prices from the database.
    quantities: dict[int, int] = {}
    for line in payload.items:
        quantities[line.product_id] = quantities.get(line.product_id, 0) + line.quantity
    if any(q > 50 for q in quantities.values()):
        raise HTTPException(status_code=400, detail="Bitta mahsulotdan ko‘pi bilan 50 dona buyurtma qilish mumkin.")

    with SessionLocal() as db:
        settings = get_settings(db)
        if settings.get("is_open", "true").lower() != "true":
            raise HTTPException(status_code=400, detail="Hozir buyurtmalar vaqtincha qabul qilinmayapti.")
        existing = db.scalar(select(DeliveryOrder).where(DeliveryOrder.client_key == payload.client_key))
        if existing:
            if existing.tg_id != tg_id:
                raise HTTPException(status_code=409, detail="Buyurtma so‘rovi kaliti band. Qayta urinib ko‘ring.")
            return {"ok": True, "order": order_dict(db, existing)}
        products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(list(quantities)), Product.active.is_(True))).all()}
        if len(products) != len(quantities):
            raise HTTPException(status_code=400, detail="Savatdagi ayrim mahsulotlar mavjud emas yoki vaqtincha sotuvda yo‘q.")
        subtotal = sum(products[pid].price * qty for pid, qty in quantities.items())
        min_order = int(settings.get("min_order", "0"))
        if subtotal < min_order:
            raise HTTPException(status_code=400, detail=f"Eng kam buyurtma summasi {min_order:,} so‘m.".replace(",", " "))
        discount, promo_code = calculate_discount(db, payload.promo_code, subtotal) if payload.promo_code else (0, "")
        free_from = int(settings.get("free_delivery_from", "0"))
        delivery_fee = 0 if free_from > 0 and subtotal >= free_from else int(settings.get("delivery_fee", "0"))
        total = max(0, subtotal + delivery_fee - discount)
        order = DeliveryOrder(client_key=payload.client_key, tg_id=tg_id,
            customer_name=payload.customer_name.strip(), phone=payload.phone.strip(), address=payload.address.strip(),
            comment=payload.comment.strip(), payment_method=payload.payment_method, promo_code=promo_code,
            subtotal=subtotal, delivery_fee=delivery_fee, discount=discount, total=total, status="new")
        db.add(order)
        customer = db.get(Customer, tg_id)
        if customer is None:
            customer = Customer(tg_id=tg_id)
            db.add(customer)
        customer.full_name = payload.customer_name.strip()
        customer.phone = payload.phone.strip()
        customer.address = payload.address.strip()
        if promo_code:
            promo = db.get(PromoCode, promo_code)
            if promo:
                promo.used_count += 1
        db.flush()
        items = [OrderItem(order_id=order.id, product_id=pid, product_name=products[pid].name,
                           price=products[pid].price, quantity=qty) for pid, qty in quantities.items()]
        db.add_all(items)
        db.commit()
        result = order_dict(db, order)
        await notify_new_order(order, items)
        await send_message(tg_id,
            f"✅ <b>Buyurtmangiz qabul qilindi!</b>\n\n"
            f"Buyurtma raqami: <b>#{order.id}</b>\n"
            f"Jami: <b>{order.total:,} so‘m</b>\n"
            "Holatini Mini App ichidagi «Buyurtmalarim» bo‘limidan kuzatishingiz mumkin.".replace(",", " "),
            main_keyboard())
        return {"ok": True, "order": result}


@app.get("/api/orders")
def my_orders(user: dict = Depends(current_user)):
    with SessionLocal() as db:
        orders = db.scalars(select(DeliveryOrder).where(DeliveryOrder.tg_id == int(user["id"])).order_by(DeliveryOrder.created_at.desc()).limit(50)).all()
        return {"orders": [order_dict(db, x) for x in orders]}


@app.post("/api/orders/{order_id}/cancel")
def cancel_my_order(order_id: int, user: dict = Depends(current_user)):
    with SessionLocal() as db:
        order = db.scalar(select(DeliveryOrder).where(DeliveryOrder.id == order_id, DeliveryOrder.tg_id == int(user["id"])))
        if not order:
            raise HTTPException(status_code=404, detail="Buyurtma topilmadi.")
        if order.status not in ("new", "accepted"):
            raise HTTPException(status_code=400, detail="Bu buyurtmani endi bekor qilib bo‘lmaydi. Operator bilan bog‘laning.")
        order.status = "cancelled"
        db.commit()
        return {"ok": True, "order": order_dict(db, order)}


# -----------------------------------------------------------------------------
# Admin API
# -----------------------------------------------------------------------------

@app.get("/api/admin/overview")
def admin_overview(user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        total_orders = db.scalar(select(func.count(DeliveryOrder.id))) or 0
        new_orders = db.scalar(select(func.count(DeliveryOrder.id)).where(DeliveryOrder.status == "new")) or 0
        revenue = db.scalar(select(func.coalesce(func.sum(DeliveryOrder.total), 0)).where(DeliveryOrder.status == "completed")) or 0
        customers = db.scalar(select(func.count(Customer.tg_id))) or 0
        products = db.scalar(select(func.count(Product.id)).where(Product.active.is_(True))) or 0
        recent = db.scalars(select(DeliveryOrder).order_by(DeliveryOrder.created_at.desc()).limit(8)).all()
        return {"total_orders": total_orders, "new_orders": new_orders, "revenue": int(revenue),
                "customers": customers, "products": products, "recent_orders": [order_dict(db, x) for x in recent]}


@app.get("/api/admin/orders")
def admin_orders(user: dict = Depends(current_user), status: str = "all"):
    require_admin(user)
    with SessionLocal() as db:
        query = select(DeliveryOrder).order_by(DeliveryOrder.created_at.desc()).limit(200)
        if status != "all":
            if status not in ALLOWED_STATUSES:
                raise HTTPException(status_code=400, detail="Holat noto‘g‘ri.")
            query = select(DeliveryOrder).where(DeliveryOrder.status == status).order_by(DeliveryOrder.created_at.desc()).limit(200)
        orders = db.scalars(query).all()
        return {"orders": [{**order_dict(db, x), "tg_id": x.tg_id} for x in orders]}


@app.patch("/api/admin/orders/{order_id}")
async def admin_update_order(order_id: int, payload: AdminStatusUpdate, user: dict = Depends(current_user)):
    require_admin(user)
    if payload.status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail="Buyurtma holati noto‘g‘ri.")
    with SessionLocal() as db:
        order = db.get(DeliveryOrder, order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Buyurtma topilmadi.")
        old_status = order.status
        order.status = payload.status
        db.commit()
        result = order_dict(db, order)
        tg_id = order.tg_id
        order_number = order.id
        total = order.total
    if old_status != payload.status:
        await send_message(tg_id,
            f"📦 <b>#{order_number} buyurtmangiz holati yangilandi</b>\n\n"
            f"Yangi holat: <b>{html.escape(STATUS_LABELS[payload.status])}</b>\n"
            f"Buyurtma summasi: {total:,} so‘m".replace(",", " "), main_keyboard())
    return {"ok": True, "order": result}


@app.post("/api/admin/products")
def admin_add_product(payload: ProductInput, user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        category = db.get(Category, payload.category_id)
        if not category or not category.active:
            raise HTTPException(status_code=400, detail="Kategoriya topilmadi.")
        product = Product(**payload.model_dump())
        db.add(product)
        db.commit()
        db.refresh(product)
        return {"ok": True, "product": product_dict(product)}


@app.patch("/api/admin/products/{product_id}")
def admin_edit_product(product_id: int, payload: ProductInput, user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product:
            raise HTTPException(status_code=404, detail="Mahsulot topilmadi.")
        if not db.get(Category, payload.category_id):
            raise HTTPException(status_code=400, detail="Kategoriya topilmadi.")
        for key, value in payload.model_dump().items():
            setattr(product, key, value)
        db.commit()
        return {"ok": True, "product": product_dict(product)}


@app.delete("/api/admin/products/{product_id}")
def admin_delete_product(product_id: int, user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product:
            raise HTTPException(status_code=404, detail="Mahsulot topilmadi.")
        product.active = False
        db.commit()
        return {"ok": True}


@app.post("/api/admin/categories")
def admin_add_category(payload: CategoryInput, user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        category = Category(name=payload.name.strip(), emoji=payload.emoji)
        db.add(category)
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise HTTPException(status_code=400, detail="Bu kategoriya oldin qo‘shilgan bo‘lishi mumkin.")
        db.refresh(category)
        return {"ok": True, "category": category_dict(category)}


@app.post("/api/admin/settings")
def admin_save_settings(payload: SettingsInput, user: dict = Depends(current_user)):
    require_admin(user)
    values = {**payload.model_dump(), "is_open": str(payload.is_open).lower()}
    with SessionLocal() as db:
        for key, value in values.items():
            row = db.get(Setting, key)
            if row is None:
                db.add(Setting(key=key, value=str(value)))
            else:
                row.value = str(value)
        db.commit()
        return {"ok": True, "settings": get_settings(db)}


@app.post("/api/admin/promos")
def admin_add_promo(payload: PromoInput, user: dict = Depends(current_user)):
    require_admin(user)
    code = payload.code.strip().upper()
    if not payload.discount_percent and not payload.discount_amount:
        raise HTTPException(status_code=400, detail="Foiz yoki summa chegirmasini kiriting.")
    if payload.discount_percent and payload.discount_amount:
        raise HTTPException(status_code=400, detail="Foiz va summa chegirmasidan bittasini tanlang.")
    with SessionLocal() as db:
        promo = db.get(PromoCode, code)
        if promo is None:
            promo = PromoCode(code=code)
            db.add(promo)
        promo.discount_percent = payload.discount_percent
        promo.discount_amount = payload.discount_amount
        promo.min_order = payload.min_order
        promo.usage_limit = payload.usage_limit
        promo.active = True
        db.commit()
        return {"ok": True, "code": code}


@app.get("/api/admin/promos")
def admin_list_promos(user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        promos = db.scalars(select(PromoCode).order_by(PromoCode.code)).all()
        return {"promos": [{"code": p.code, "discount_percent": p.discount_percent,
                            "discount_amount": p.discount_amount, "min_order": p.min_order,
                            "usage_limit": p.usage_limit, "used_count": p.used_count,
                            "active": p.active} for p in promos]}


@app.delete("/api/admin/promos/{code}")
def admin_delete_promo(code: str, user: dict = Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        promo = db.get(PromoCode, code.upper())
        if not promo:
            raise HTTPException(status_code=404, detail="Promokod topilmadi.")
        promo.active = False
        db.commit()
        return {"ok": True}


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


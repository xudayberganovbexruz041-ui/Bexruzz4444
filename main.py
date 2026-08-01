import asyncio
import logging
import os
import random
import aiosqlite
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
PREMIUM_DAYS = 30
NOTIFY_BEFORE_DAYS = 3
PAGE_SIZE = 10
REFERRAL_BONUS = 500
DAILY_BONUS_DEFAULT = 200
BOT_USERNAME = ""

API_TIMEOUT = 10  # Telegram API call maksimal kutish vaqti (soniya)
DB_PATH = "bot_data.db"

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN topilmadi! Replit Secrets bo'limiga qo'shing.")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# Global aiosqlite connection
_db: aiosqlite.Connection = None

async def get_db() -> aiosqlite.Connection:
    return _db

async def init_db():
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS channels (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id TEXT,
        title TEXT,
        link TEXT,
        type TEXT DEFAULT 'telegram'
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS manual_confirmations (
        user_id INTEGER,
        channel_id TEXT,
        confirmed_at TEXT,
        PRIMARY KEY (user_id, channel_id)
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS media (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT,
        title TEXT,
        category TEXT,
        file_id TEXT,
        part INTEGER,
        is_premium INTEGER DEFAULT 0,
        views INTEGER DEFAULT 0,
        likes INTEGER DEFAULT 0,
        dislikes INTEGER DEFAULT 0
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS premium_users (
        user_id INTEGER PRIMARY KEY,
        expire_date TEXT,
        notified INTEGER DEFAULT 0
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        first_seen TEXT,
        balance INTEGER DEFAULT 0,
        referred_by INTEGER,
        last_daily_bonus TEXT
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS media_votes (
        user_id INTEGER,
        media_id INTEGER,
        vote INTEGER,
        PRIMARY KEY (user_id, media_id)
    )""")

    await _db.execute("""
    CREATE TABLE IF NOT EXISTS admins (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        added_at TEXT
    )""")

    await _db.commit()

    # Migration: eski ustunlarni qo'shish
    migrations = [
        "ALTER TABLE media ADD COLUMN is_premium INTEGER DEFAULT 0",
        "ALTER TABLE media ADD COLUMN views INTEGER DEFAULT 0",
        "ALTER TABLE media ADD COLUMN likes INTEGER DEFAULT 0",
        "ALTER TABLE media ADD COLUMN dislikes INTEGER DEFAULT 0",
        "ALTER TABLE premium_users ADD COLUMN expire_date TEXT",
        "ALTER TABLE premium_users ADD COLUMN notified INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN balance INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN referred_by INTEGER",
        "ALTER TABLE users ADD COLUMN last_daily_bonus TEXT",
        "ALTER TABLE channels ADD COLUMN type TEXT DEFAULT 'telegram'",
    ]
    for sql in migrations:
        try:
            await _db.execute(sql)
            await _db.commit()
        except Exception:
            pass

    # Eski narxni ko'chirish
    try:
        async with _db.execute("SELECT value FROM settings WHERE key='premium_price'") as cur:
            old_price = await cur.fetchone()
        if old_price:
            await _db.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('premium_price_30', ?)",
                (old_price[0],)
            )
            await _db.commit()
    except Exception:
        pass

# --- FSM HOLATLARI ---
class MediaUpload(StatesGroup):
    category = State()
    title = State()
    code_choice = State()
    manual_code = State()
    is_premium = State()
    parts_count = State()
    waiting_for_videos = State()

class CodeSearch(StatesGroup):
    waiting_for_code = State()

class AdminChannel(StatesGroup):
    waiting_for_type = State()
    waiting_for_id = State()
    waiting_for_link = State()
    waiting_for_manual_title = State()
    waiting_for_manual_link = State()
    waiting_for_invite_title = State()

class AdminDeleteMedia(StatesGroup):
    waiting_for_code = State()

class AdminPremium(StatesGroup):
    waiting_user_id = State()

class AdminBroadcast(StatesGroup):
    waiting_for_message = State()

class AdminPriceChange(StatesGroup):
    waiting_for_plan = State()
    waiting_for_price = State()

class PaymentReceipt(StatesGroup):
    waiting_for_receipt = State()

class AdminCardChange(StatesGroup):
    waiting_for_number = State()
    waiting_for_holder = State()

class AdminManage(StatesGroup):
    waiting_for_add_id = State()
    waiting_for_remove_id = State()

class AdminBonusChange(StatesGroup):
    waiting_for_referral_bonus = State()
    waiting_for_daily_bonus = State()

# --- ASYNC HELPER FUNKSIYALAR ---

async def is_premium_user(user_id: int) -> bool:
    db = await get_db()
    async with db.execute(
        "SELECT user_id, expire_date FROM premium_users WHERE user_id=?", (user_id,)
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return False
    if row["expire_date"]:
        expire = datetime.fromisoformat(row["expire_date"])
        if datetime.now() > expire:
            await db.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
            await db.commit()
            return False
    return True

async def get_expire_date(user_id: int):
    db = await get_db()
    async with db.execute(
        "SELECT expire_date FROM premium_users WHERE user_id=?", (user_id,)
    ) as cur:
        row = await cur.fetchone()
    if row and row["expire_date"]:
        dt = datetime.fromisoformat(row["expire_date"])
        return dt.strftime("%d.%m.%Y %H:%M")
    return None

async def get_premium_price(days: int = 30) -> str:
    db = await get_db()
    async with db.execute(
        "SELECT value FROM settings WHERE key=?", (f"premium_price_{days}",)
    ) as cur:
        row = await cur.fetchone()
    if row:
        return row["value"]
    return "10,000" if days == 15 else "20,000"

async def set_premium_price(price: str, days: int = 30):
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (f"premium_price_{days}", price)
    )
    await db.commit()

async def get_referral_bonus() -> int:
    db = await get_db()
    async with db.execute("SELECT value FROM settings WHERE key='referral_bonus'") as cur:
        row = await cur.fetchone()
    return int(row["value"]) if row else REFERRAL_BONUS

async def set_referral_bonus(amount: int):
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('referral_bonus', ?)",
        (str(amount),)
    )
    await db.commit()

async def get_daily_bonus_amount() -> int:
    db = await get_db()
    async with db.execute("SELECT value FROM settings WHERE key='daily_bonus_amount'") as cur:
        row = await cur.fetchone()
    return int(row["value"]) if row else DAILY_BONUS_DEFAULT

async def set_daily_bonus_amount(amount: int):
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('daily_bonus_amount', ?)",
        (str(amount),)
    )
    await db.commit()

async def is_bot_admin(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    db = await get_db()
    async with db.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)) as cur:
        return (await cur.fetchone()) is not None

def md_escape(text) -> str:
    """Telegram Markdown'da maxsus belgilarni ekranlaydi.
    Kanal/kino nomidagi `_`, `*`, `[`, backtick kabi belgilar
    'can't parse entities' xatosini keltirib chiqarmasligi uchun."""
    if text is None:
        return ""
    text = str(text)
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text

def is_super_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID

async def add_admin(user_id: int, username: str = ""):
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO admins (user_id, username, added_at) VALUES (?, ?, ?)",
        (user_id, username, datetime.now().strftime("%d.%m.%Y %H:%M"))
    )
    await db.commit()

async def remove_admin(user_id: int):
    db = await get_db()
    await db.execute("DELETE FROM admins WHERE user_id=?", (user_id,))
    await db.commit()

async def get_admins_list():
    db = await get_db()
    async with db.execute("SELECT user_id, username, added_at FROM admins ORDER BY added_at") as cur:
        return await cur.fetchall()

async def get_card_info():
    db = await get_db()
    async with db.execute("SELECT value FROM settings WHERE key='card_number'") as cur:
        row = await cur.fetchone()
    card_number = row["value"] if row else "❗️ Karta raqami hali kiritilmagan"
    async with db.execute("SELECT value FROM settings WHERE key='card_holder'") as cur:
        row2 = await cur.fetchone()
    card_holder = row2["value"] if row2 else ""
    return card_number, card_holder

async def set_card_info(card_number=None, card_holder=None):
    db = await get_db()
    if card_number is not None:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('card_number', ?)",
            (card_number,)
        )
    if card_holder is not None:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('card_holder', ?)",
            (card_holder,)
        )
    await db.commit()

async def add_premium(user_id: int, days: int = PREMIUM_DAYS):
    expire = datetime.now() + timedelta(days=days)
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO premium_users (user_id, expire_date, notified) VALUES (?, ?, 0)",
        (user_id, expire.isoformat())
    )
    await db.commit()
    return expire

async def remove_premium(user_id: int):
    db = await get_db()
    await db.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
    await db.commit()

async def safe_get_chat_member(chat_id, user_id: int):
    """Timeout bilan get_chat_member — bot qotmasligi uchun."""
    try:
        return await asyncio.wait_for(
            bot.get_chat_member(chat_id=chat_id, user_id=user_id),
            timeout=API_TIMEOUT
        )
    except asyncio.TimeoutError:
        logging.warning(f"get_chat_member timeout: chat={chat_id}, user={user_id}")
        return None
    except Exception as e:
        logging.error(f"get_chat_member xato ({chat_id}): {e}")
        return None

async def safe_get_chat(chat_id):
    """Timeout bilan get_chat."""
    try:
        return await asyncio.wait_for(
            bot.get_chat(chat_id),
            timeout=API_TIMEOUT
        )
    except asyncio.TimeoutError:
        logging.warning(f"get_chat timeout: {chat_id}")
        return None
    except Exception as e:
        logging.error(f"get_chat xato ({chat_id}): {e}")
        return None

async def get_channel_link(ch_id: str, link: str):
    if link:
        return link
    try:
        chat_id_int = int(ch_id) if str(ch_id).lstrip("-").isdigit() else ch_id
        invite = await asyncio.wait_for(
            bot.create_chat_invite_link(chat_id_int),
            timeout=API_TIMEOUT
        )
        db = await get_db()
        await db.execute("UPDATE channels SET link=? WHERE channel_id=?", (invite.invite_link, ch_id))
        await db.commit()
        return invite.invite_link
    except Exception as e:
        logging.error(f"Kanal ({ch_id}) uchun invite link yaratib bo'lmadi: {e}")
        return None

# --- TUGMALAR ---
def main_menu(user_id: int = 0):
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎬 Kinolar"), KeyboardButton(text="📺 Seriallar")],
            [KeyboardButton(text="⛩ Anime va Multfilm")],
            [KeyboardButton(text="🔍 Kod orqali qidirish"), KeyboardButton(text="🌟 Premium")],
            [KeyboardButton(text="🎁 Referal dasturi"), KeyboardButton(text="📅 Kunlik bonus")]
        ],
        resize_keyboard=True
    )

def admin_menu(user_id: int = 0):
    rows = [
        [KeyboardButton(text="➕ Kino/Serial/Anime qo'shish")],
        [KeyboardButton(text="🗑 Kino/Serial/Anime o'chirish")],
        [KeyboardButton(text="📢 Kanal qo'shish"), KeyboardButton(text="🗑 Kanal o'chirish")],
        [KeyboardButton(text="📋 Kanallar ro'yxati")],
        [KeyboardButton(text="👥 Premium berish"), KeyboardButton(text="❌ Premium olish")],
        [KeyboardButton(text="📊 Premium ro'yxati")],
        [KeyboardButton(text="📊 Statistika")],
        [KeyboardButton(text="📣 Xabar yuborish")],
    ]
    if is_super_admin(user_id):
        rows.append([KeyboardButton(text="💰 Premium narxini o'zgartirish")])
        rows.append([KeyboardButton(text="💳 Karta raqamini o'zgartirish")])
        rows.append([KeyboardButton(text="🎁 Referal bonusini o'zgartirish")])
        rows.append([KeyboardButton(text="📅 Kunlik bonusni o'zgartirish")])
        rows.append([KeyboardButton(text="👨‍💼 Adminlar")])
        rows.append([KeyboardButton(text="🗄 Zaxira olish")])
    rows.append([KeyboardButton(text="🏠 Bosh menyu")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

# --- MAJBURIY OBUNA TEKSHIRISH ---
async def check_subscriptions(user_id: int):
    db = await get_db()
    async with db.execute("SELECT channel_id, link, title, type FROM channels") as cur:
        channels = await cur.fetchall()

    unsubscribed = []
    for ch in channels:
        ch_id, link, title, ch_type = ch["channel_id"], ch["link"], ch["title"], ch["type"]

        if ch_type in ("bot", "instagram", "manual"):
            async with db.execute(
                "SELECT 1 FROM manual_confirmations WHERE user_id=? AND channel_id=?",
                (user_id, ch_id)
            ) as cur:
                confirmed = await cur.fetchone()
            if not confirmed:
                unsubscribed.append((ch_id, link, title, ch_type))
            continue

        # Telegram kanal / guruh — API tekshiruvi (timeout bilan)
        chat_id = int(ch_id) if str(ch_id).lstrip("-").isdigit() else ch_id
        member = await safe_get_chat_member(chat_id, user_id)
        if member is None or member.status in ("left", "kicked"):
            unsubscribed.append((ch_id, link, title, ch_type))

    return unsubscribed

async def build_subscription_keyboard(unsub) -> InlineKeyboardMarkup:
    buttons = []
    for ch_id, link, title, ch_type in unsub:
        if ch_type in ("bot", "instagram", "manual"):
            row = []
            icon = "🤖" if ch_type == "bot" else ("📸" if ch_type == "instagram" else "🔗")
            if link:
                row.append(InlineKeyboardButton(text=f"{icon} {title}", url=link))
            row.append(InlineKeyboardButton(text="✅ Bosdim", callback_data=f"confirm_manual_{ch_id}"))
            buttons.append(row)
        else:
            real_link = await get_channel_link(ch_id, link)
            if real_link:
                buttons.append([InlineKeyboardButton(text=f"📢 {title}", url=real_link)])
            else:
                buttons.append([InlineKeyboardButton(text=f"📢 {title}", callback_data="noop")])
    buttons.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
    buttons.append([InlineKeyboardButton(text="🌟 Premium tarifga obuna bo'lish", callback_data="req_premium")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# --- FON VAZIFALAR ---
async def premium_checker():
    while True:
        await asyncio.sleep(12 * 3600)
        try:
            db = await get_db()
            async with db.execute("SELECT user_id, expire_date FROM premium_users") as cur:
                all_users = await cur.fetchall()
            now = datetime.now()
            notify_threshold = now + timedelta(days=NOTIFY_BEFORE_DAYS)
            for row in all_users:
                user_id = row["user_id"]
                expire_str = row["expire_date"]
                if not expire_str:
                    continue
                expire = datetime.fromisoformat(expire_str)
                if now > expire:
                    await db.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
                    await db.commit()
                    try:
                        await bot.send_message(
                            user_id,
                            "⏰ *Premium obunangiz muddati tugadi.*\n\n"
                            "Davom ettirish uchun 🌟 *Premium* bo'limiga o'ting.",
                            parse_mode="Markdown"
                        )
                    except Exception:
                        pass
                elif expire <= notify_threshold:
                    async with db.execute(
                        "SELECT notified FROM premium_users WHERE user_id=?", (user_id,)
                    ) as cur2:
                        nrow = await cur2.fetchone()
                    if nrow and nrow["notified"] == 0:
                        days_left = (expire - now).days + 1
                        await db.execute(
                            "UPDATE premium_users SET notified=1 WHERE user_id=?", (user_id,)
                        )
                        await db.commit()
                        try:
                            await bot.send_message(
                                user_id,
                                f"⚠️ *Diqqat!* Premium obunangiz *{days_left} kun* ichida tugaydi.\n\n"
                                f"📅 Tugash sanasi: *{expire.strftime('%d.%m.%Y')}*\n\n"
                                f"Uzaytirish uchun @{ADMIN_USERNAME} bilan bog'laning.",
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass
        except Exception as e:
            logging.error(f"Premium checker xatosi: {e}")

async def backup_scheduler():
    while True:
        await asyncio.sleep(24 * 3600)
        try:
            db = await get_db()
            await db.commit()
            backup_name = f"backup_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.db"
            await bot.send_document(
                chat_id=ADMIN_ID,
                document=types.FSInputFile(DB_PATH, filename=backup_name),
                caption=f"🗄 Avtomatik zaxira nusxa\n📅 {datetime.now().strftime('%d.%m.%Y %H:%M')}"
            )
        except Exception as e:
            logging.error(f"Zaxira yuborishda xato: {e}")

@dp.message(F.text == "🗄 Zaxira olish", StateFilter("*"))
async def manual_backup(message: types.Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    await state.clear()
    try:
        db = await get_db()
        await db.commit()
        backup_name = f"backup_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.db"
        await message.answer_document(
            document=types.FSInputFile(DB_PATH, filename=backup_name),
            caption=f"🗄 Qo'lda olingan zaxira\n📅 {datetime.now().strftime('%d.%m.%Y %H:%M')}"
        )
    except Exception as e:
        await message.answer(f"❌ Zaxira olishda xato: {e}")

# --- START ---

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    args = message.text.split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else None
    user_id = message.from_user.id
    db = await get_db()

    async with db.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)) as cur:
        is_new_user = (await cur.fetchone()) is None

    await db.execute(
        "INSERT OR IGNORE INTO users (user_id, first_seen) VALUES (?, ?)",
        (user_id, datetime.now().isoformat())
    )
    await db.commit()

    if is_new_user and payload and payload.startswith("ref_"):
        ref_id_str = payload[4:]
        if ref_id_str.isdigit() and int(ref_id_str) != user_id:
            ref_id = int(ref_id_str)
            async with db.execute("SELECT 1 FROM users WHERE user_id=?", (ref_id,)) as cur:
                ref_exists = await cur.fetchone()
            if ref_exists:
                await db.execute(
                    "UPDATE users SET referred_by=? WHERE user_id=?", (ref_id, user_id)
                )
                bonus = await get_referral_bonus()
                await db.execute(
                    "UPDATE users SET balance = balance + ? WHERE user_id=?", (bonus, ref_id)
                )
                await db.commit()
                try:
                    await bot.send_message(
                        ref_id,
                        f"🎉 Tabriklaymiz! Sizning havolangiz orqali yangi foydalanuvchi qo'shildi.\n"
                        f"💰 Hisobingizga +{bonus:,} so'm qo'shildi."
                    )
                except Exception:
                    pass

    if await is_premium_user(user_id):
        await message.answer("Xush kelibsiz! Kerakli bo'limni tanlang:", reply_markup=main_menu(user_id))
        return

    unsub = await check_subscriptions(user_id)
    if unsub:
        kb = await build_subscription_keyboard(unsub)
        await message.answer(
            "⚠️ Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo'ling:\n\n"
            "ℹ️ _Premium a'zolarga majburiy kanal obunasi talab qilinmaydi!_",
            reply_markup=kb, parse_mode="Markdown"
        )
        return
    await message.answer("Xush kelibsiz! Kerakli bo'limni tanlang:", reply_markup=main_menu(user_id))

@dp.callback_query(F.data == "noop")
async def noop_cb(call: types.CallbackQuery):
    await call.answer("🔒 Bu maxfiy kanal. Admin orqali qo'shiling.", show_alert=True)

@dp.callback_query(F.data.startswith("confirm_manual_"))
async def confirm_manual_cb(call: types.CallbackQuery):
    ch_id = call.data[len("confirm_manual_"):]
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO manual_confirmations (user_id, channel_id, confirmed_at) VALUES (?, ?, ?)",
        (call.from_user.id, ch_id, datetime.now().isoformat())
    )
    await db.commit()
    await call.answer("✅ Belgilandi! Endi \"Tekshirish\" tugmasini bosing.", show_alert=True)

@dp.callback_query(F.data == "check_sub")
async def check_sub_cb(call: types.CallbackQuery):
    if await is_premium_user(call.from_user.id):
        try:
            await call.message.delete()
        except Exception:
            pass
        await call.message.answer(
            "✅ Siz Premium a'zosiz! Menyudan foydalanishingiz mumkin:",
            reply_markup=main_menu(call.from_user.id)
        )
        return
    unsub = await check_subscriptions(call.from_user.id)
    if unsub:
        await call.answer("❌ Hali barcha kanallarga obuna bo'lmadingiz!", show_alert=True)
    else:
        try:
            await call.message.delete()
        except Exception:
            pass
        await call.message.answer(
            "✅ Obuna tasdiqlandi! Menyudan foydalanishingiz mumkin:",
            reply_markup=main_menu(call.from_user.id)
        )

# --- RO'YXATLAR ---

async def deliver_media_by_code(sendable, user_id: int, code: str):
    db = await get_db()
    async with db.execute(
        "SELECT id, file_id, title, part, is_premium, category, views, likes, dislikes "
        "FROM media WHERE code=? ORDER BY part ASC",
        (code,)
    ) as cur:
        results = await cur.fetchall()

    if not results:
        await sendable.answer("❌ Bunday kodli kino, serial yoki anime topilmadi.")
        return

    is_prem_content = results[0]["is_premium"]
    if is_prem_content and not await is_premium_user(user_id):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🌟 Premium olish", callback_data="req_premium")],
            [InlineKeyboardButton(text="👨‍💻 Admin bilan bog'lanish", url=f"https://t.me/{ADMIN_USERNAME}")]
        ])
        await sendable.answer(
            "🔒 Bu *Premium* kontent!\n\nTomosha qilish uchun premium a'zo bo'ling.",
            reply_markup=kb, parse_mode="Markdown"
        )
        return

    user_is_premium = await is_premium_user(user_id)
    for row in results:
        media_id = row["id"]
        file_id = row["file_id"]
        title = row["title"]
        part = row["part"]
        category = row["category"]
        views = row["views"] or 0
        likes = row["likes"] or 0
        dislikes = row["dislikes"] or 0

        new_views = views + 1
        await db.execute("UPDATE media SET views=? WHERE id=?", (new_views, media_id))
        await db.commit()

        cat_icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(category, "🎬")
        caption = (
            f"{cat_icon} {title}\n📌 Qism: {part}\n🔑 Kod: {code}\n"
            f"👁 Ko'rildi: {new_views:,} marta"
        )
        if not user_is_premium:
            caption += "\n\n🔒 _Bu videoni saqlash yoki boshqa joyga uzatish uchun 🌟 Premium tarifga o'ting._"

        rating_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"👍 {likes}", callback_data=f"vote_{media_id}_1"),
            InlineKeyboardButton(text=f"👎 {dislikes}", callback_data=f"vote_{media_id}_0"),
        ]])
        try:
            await sendable.answer_video(
                video=file_id,
                caption=caption,
                parse_mode="Markdown",
                protect_content=not user_is_premium,
                reply_markup=rating_kb
            )
        except Exception as e:
            logging.error(f"Video yuborishda xato (media_id={media_id}): {e}")
            await sendable.answer(f"❌ '{title}' videoni yuborib bo'lmadi.")

CATEGORY_INFO = {
    "kino":   {"icon": "🎬", "label": "Kinolar",              "desc": "Eng saralangan va o'zbek tiliga tarjima qilingan kinolar!"},
    "serial": {"icon": "📺", "label": "Seriallar",            "desc": "Eng mashhur va qiziqarli seriallar!"},
    "anime":  {"icon": "⛩", "label": "Anime va Multfilmlar", "desc": "Afsonaviy anime seriyalar va qiziqarli multfilmlar!"},
}

def build_media_list_kb(items, category: str, page: int):
    start = page * PAGE_SIZE
    page_items = items[start:start + PAGE_SIZE]
    buttons = [
        [InlineKeyboardButton(text=f"🎞 {title}", callback_data=f"getmedia_{code}")]
        for code, title in page_items
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"page_{category}_{page - 1}"))
    if start + PAGE_SIZE < len(items):
        nav.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"page_{category}_{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="close_list")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

async def render_media_list(category: str, page: int = 0):
    db = await get_db()
    async with db.execute(
        "SELECT DISTINCT code, title FROM media WHERE category=? AND is_premium=0 ORDER BY id DESC",
        (category,)
    ) as cur:
        items = await cur.fetchall()
    items = [(row["code"], row["title"]) for row in items]
    info = CATEGORY_INFO[category]

    if not items:
        text = (
            f"{info['icon']} ✦ *{info['label']} Bo'limi* ✦\n"
            f"ℹ️ _{info['desc']}_\n\n"
            f"😔 Hozircha ochiq {info['label'].lower()} mavjud emas."
        )
        return text, None

    total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    text = (
        f"{info['icon']} ✦ *{info['label']} Bo'limi* ✦\n"
        f"ℹ️ _{info['desc']}_\n"
        f"📄 Sahifa {page + 1}/{total_pages}\n\n"
        f"👇 Kerakli tanlang:"
    )
    return text, build_media_list_kb(items, category, page)

@dp.message(F.text == "🎬 Kinolar")
async def list_movies(message: types.Message):
    text, kb = await render_media_list("kino", 0)
    await message.answer(text, parse_mode="Markdown", reply_markup=kb)

@dp.message(F.text == "📺 Seriallar")
async def list_serials(message: types.Message):
    text, kb = await render_media_list("serial", 0)
    await message.answer(text, parse_mode="Markdown", reply_markup=kb)

@dp.message(F.text == "⛩ Anime va Multfilm")
async def list_anime(message: types.Message):
    text, kb = await render_media_list("anime", 0)
    await message.answer(text, parse_mode="Markdown", reply_markup=kb)

@dp.callback_query(F.data.startswith("prempage_"))
async def prempage_cb(call: types.CallbackQuery):
    page = int(call.data[len("prempage_"):])
    text, kb = await render_premium_list(page)
    try:
        await call.message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
    except Exception:
        pass
    await call.answer()

@dp.callback_query(F.data.startswith("page_"))
async def page_cb(call: types.CallbackQuery):
    parts = call.data.split("_", 2)
    category, page_str = parts[1], parts[2]
    text, kb = await render_media_list(category, int(page_str))
    try:
        await call.message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
    except Exception:
        pass
    await call.answer()

@dp.callback_query(F.data.startswith("getmedia_"))
async def getmedia_cb(call: types.CallbackQuery):
    code = call.data[len("getmedia_"):]
    await deliver_media_by_code(call.message, call.from_user.id, code)
    await call.answer()

@dp.callback_query(F.data == "close_list")
async def close_list_cb(call: types.CallbackQuery):
    try:
        await call.message.delete()
    except Exception:
        pass
    await call.answer()

@dp.callback_query(F.data.startswith("vote_"))
async def vote_cb(call: types.CallbackQuery):
    parts = call.data.split("_")
    media_id = int(parts[1])
    vote_value = int(parts[2])
    user_id = call.from_user.id
    db = await get_db()

    async with db.execute(
        "SELECT vote FROM media_votes WHERE user_id=? AND media_id=?", (user_id, media_id)
    ) as cur:
        existing = await cur.fetchone()

    if existing and existing["vote"] == vote_value:
        await call.answer("Siz allaqachon shu ovozni bergansiz.")
        return

    if existing:
        old_col = "likes" if existing["vote"] == 1 else "dislikes"
        await db.execute(f"UPDATE media SET {old_col} = MAX({old_col} - 1, 0) WHERE id=?", (media_id,))
        await db.execute(
            "UPDATE media_votes SET vote=? WHERE user_id=? AND media_id=?", (vote_value, user_id, media_id)
        )
    else:
        await db.execute(
            "INSERT INTO media_votes (user_id, media_id, vote) VALUES (?, ?, ?)", (user_id, media_id, vote_value)
        )

    new_col = "likes" if vote_value == 1 else "dislikes"
    await db.execute(f"UPDATE media SET {new_col} = {new_col} + 1 WHERE id=?", (media_id,))
    await db.commit()

    async with db.execute("SELECT likes, dislikes FROM media WHERE id=?", (media_id,)) as cur:
        row = await cur.fetchone()
    likes = row["likes"] or 0
    dislikes = row["dislikes"] or 0
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"👍 {likes}", callback_data=f"vote_{media_id}_1"),
        InlineKeyboardButton(text=f"👎 {dislikes}", callback_data=f"vote_{media_id}_0"),
    ]])
    try:
        await call.message.edit_reply_markup(reply_markup=kb)
    except Exception:
        pass
    await call.answer("✅ Ovozingiz qabul qilindi!")

# --- QIDIRUV ---

@dp.message(F.text == "🔍 Kod orqali qidirish")
async def ask_code(message: types.Message, state: FSMContext):
    await state.set_state(CodeSearch.waiting_for_code)
    await message.answer(
        "🔍 *Kod orqali qidiruv*\n"
        "ℹ️ _TikTok/Reels da ko'rgan kino kodini kiriting!_\n\n"
        "Kino, Serial yoki Anime kodini kiriting:",
        parse_mode="Markdown"
    )

@dp.message(CodeSearch.waiting_for_code)
async def search_by_code(message: types.Message, state: FSMContext):
    code = message.text.strip()
�    await deliver_media_by_code(message, message.from_user.id, code)
    await state.clear()

# --- PREMIUM BO'LIMI ---

def build_premium_list_kb(items, page: int):
    start = page * PAGE_SIZE
    page_items = items[start:start + PAGE_SIZE]
    icon_map = {"kino": "🎬", "serial": "📺", "anime": "⛩"}
    buttons = [
        [InlineKeyboardButton(
            text=f"{icon_map.get(cat, '🌟')} {title}",
            callback_data=f"getmedia_{code}"
        )]
        for code, title, cat in page_items
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"prempage_{page - 1}"))
    if start + PAGE_SIZE < len(items):
        nav.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"prempage_{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="close_list")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

async def render_premium_list(page: int = 0):
    db = await get_db()
    async with db.execute(
        "SELECT DISTINCT code, title, category FROM media WHERE is_premium=1 ORDER BY id DESC"
    ) as cur:
        rows = await cur.fetchall()
    items = [(row["code"], row["title"], row["category"]) for row in rows]

    if not items:
        return "Hozircha premium kontent joylanmagan.", None

    total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    text = (
        "🔒 *Premium kontent ro'yxati:*\n"
        f"📄 Sahifa {page + 1}/{total_pages}\n\n"
        "👇 Kerakli tanlang:"
    )
    return text, build_premium_list_kb(items, page)

@dp.message(F.text == "🌟 Premium", StateFilter(None))
async def premium_info(message: types.Message):
    user_id = message.from_user.id
    price = await get_premium_price(30)
    text = (
        "🌟 *Premium Kino va Seriallar*\n"
        "ℹ️ _Eksklyuziv premyera kinolar va HD sifatli seriallar faqat Premium a'zolar uchun!_\n"
        "ℹ️ _Premium a'zolarga majburiy kanal obunasi talab qilinmaydi!_\n\n"
        f"💰 *Narxi:* {price} so'm / 30 kun\n"
        f"👨‍💻 *Admin:* @{ADMIN_USERNAME}\n\n"
    )

    if await is_premium_user(user_id):
        expire_str = await get_expire_date(user_id)
        text += f"✅ *Siz Premium a'zosiz!*\n📅 Muddat tugaydi: *{expire_str}*"
        await message.answer(text, parse_mode="Markdown")
        list_text, kb = await render_premium_list(0)
        await message.answer(list_text, parse_mode="Markdown", reply_markup=kb)
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Premium so'rash", callback_data="req_premium")],
            [InlineKeyboardButton(text="👨‍💻 Admin bilan bog'lanish", url=f"https://t.me/{ADMIN_USERNAME}")]
        ])
        await message.answer(text, reply_markup=kb, parse_mode="Markdown")

@dp.message(F.text == "🎁 Referal dasturi")
async def referral_info(message: types.Message):
    user_id = message.from_user.id
    db = await get_db()
    async with db.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)) as cur:
        row = await cur.fetchone()
    balance = (row["balance"] or 0) if row else 0

    async with db.execute("SELECT COUNT(*) as cnt FROM users WHERE referred_by=?", (user_id,)) as cur:
        ref_row = await cur.fetchone()
    ref_count = ref_row["cnt"] if ref_row else 0

    link = (
        f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"
        if BOT_USERNAME
        else "⏳ Havola tayyorlanmoqda..."
    )

    ref_bonus = await get_referral_bonus()
    daily_bonus = await get_daily_bonus_amount()

    text = (
        "🎁 ✦ *Referal Dasturi* ✦\n\n"
        f"👥 Har bir taklif qilingan do'stingiz uchun *{ref_bonus:,} so'm* olasiz!\n"
        f"📅 Har kuni *Kunlik bonus* tugmasidan ham qo'shimcha *{daily_bonus:,} so'm* olishingiz mumkin!\n\n"
        f"🔗 *Sizning havolangiz:*\n`{link}`\n\n"
        f"👤 Taklif qilinganlar: *{ref_count} kishi*\n"
        f"💰 Balansingiz: *{balance:,} so'm*"
    )
    await message.answer(text, parse_mode="Markdown")

@dp.message(F.text == "📅 Kunlik bonus")
async def claim_daily_bonus(message: types.Message):
    user_id = message.from_user.id
    now = datetime.now()
    db = await get_db()
    async with db.execute(
        "SELECT last_daily_bonus, balance FROM users WHERE user_id=?", (user_id,)
    ) as cur:
        row = await cur.fetchone()

    last_str = row["last_daily_bonus"] if row else None
    balance = (row["balance"] or 0) if row else 0

    if last_str:
        last_time = datetime.fromisoformat(last_str)
        elapsed = now - last_time
        if elapsed < timedelta(hours=24):
            remaining = timedelta(hours=24) - elapsed
            hours = remaining.seconds // 3600
            minutes = (remaining.seconds % 3600) // 60
            await message.answer(
                f"⏳ Kunlik bonusni allaqachon olgansiz!\n"
                f"Keyingi bonusgacha: *{hours} soat {minutes} daqiqa* qoldi.",
                parse_mode="Markdown"
            )
            return

    bonus = await get_daily_bonus_amount()
    new_balance = balance + bonus
    await db.execute(
        "UPDATE users SET balance=?, last_daily_bonus=? WHERE user_id=?",
        (new_balance, now.isoformat(), user_id)
    )
    await db.commit()
    await message.answer(
        f"🎉 Kunlik bonusingiz: *+{bonus:,} so'm*!\n"
        f"💰 Yangi balansingiz: *{new_balance:,} so'm*\n\n"
        f"Ertaga yana qaytib keling! 📅",
        parse_mode="Markdown"
    )

@dp.callback_query(F.data == "req_premium")
async def req_premium_cb(call: types.CallbackQuery, state: FSMContext):
    price = await get_premium_price(30)
    db = await get_db()
    async with db.execute("SELECT balance FROM users WHERE user_id=?", (call.from_user.id,)) as cur:
        row = await cur.fetchone()
    balance = (row["balance"] or 0) if row else 0

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Karta orqali to'lash", callback_data="pay_card")],
        [InlineKeyboardButton(text=f"💰 Bot balansidan ({balance:,} so'm)", callback_data="pay_balance")]
    ])
    await call.message.answer(
        f"🌟 *Premium tarifga o'tish*\n\n"
        f"💰 Narxi: *{price} so'm* / {PREMIUM_DAYS} kun\n"
        f"💰 Sizning balansingiz: *{balance:,} so'm*\n\n"
        "Qaysi usul orqali to'lamoqchisiz?",
        parse_mode="Markdown", reply_markup=kb
    )
    await call.answer()

@dp.callback_query(F.data == "pay_card")
async def pay_card_cb(call: types.CallbackQuery, state: FSMContext):
    card_number, card_holder = await get_card_info()
    holder_line = f"\n👤 *Karta egasi:* {card_holder}" if card_holder else ""
    price = await get_premium_price(30)

    await state.set_state(PaymentReceipt.waiting_for_receipt)
    await call.message.answer(
        "💳 *Premium uchun to'lov*\n\n"
        f"💳 Karta raqami: `{card_number}`{holder_line}\n"
        f"💰 Summasi: *{price} so'm* / {PREMIUM_DAYS} kun\n\n"
        "1️⃣ Yuqoridagi kartaga to'lovni amalga oshiring.\n"
        "2️⃣ To'lov chekining *rasmini (screenshot)* shu yerga yuboring.\n\n"
        "⚠️ *Eslatma:* Chekni tashlamasangiz, Premium berilmaydi!",
        parse_mode="Markdown"
    )
    await call.answer()

@dp.callback_query(F.data == "pay_balance")
async def pay_balance_cb(call: types.CallbackQuery, state: FSMContext):
    user_id = call.from_user.id
    price_str = await get_premium_price(30)
    try:
        price = int(price_str.replace(",", "").replace(" ", ""))
    except ValueError:
        price = 0

    db = await get_db()
    async with db.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)) as cur:
        row = await cur.fetchone()
    balance = (row["balance"] or 0) if row else 0

    if balance < price:
        missing = price - balance
        await call.message.answer(
            f"❌ Balansingiz yetarli emas.\n\n"
            f"💰 Balansingiz: *{balance:,} so'm*\n"
            f"💰 Kerak: *{price:,} so'm*\n"
            f"➕ Yetishmayapti: *{missing:,} so'm*\n\n"
            f"🎁 *Referal dasturi* va *Kunlik bonus* orqali to'plashingiz yoki "
    �        f"💳 karta orqali to'lashingiz mumkin.",
            parse_mode="Markdown"
        )
        await call.answer()
        return

    new_balance = balance - price
    await db.execute("UPDATE users SET balance=? WHERE user_id=?", (new_balance, user_id))
    await db.commit()
    expire = await add_premium(user_id, PREMIUM_DAYS)
    expire_str = expire.strftime("%d.%m.%Y")

    await call.message.answer(
        f"🎉 *Tabriklaymiz!* Premium balansingizdan avtomatik faollashtirildi!\n\n"
        f"💰 Yechildi: *{price:,} so'm*\n"
        f"💰 Qolgan balans: *{new_balance:,} so'm*\n"
        f"📅 Muddat: *{expire_str}* gacha\n\n"
        f"🌟 *Premium* tugmasini bosib barcha eksklyuziv kinolarni tomosha qiling!",
        parse_mode="Markdown"
    )
    try:
        await bot.send_message(
            ADMIN_ID,
            f"💰 *Balansdan avtomatik to'lov!*\n\n"
            f"👤 Foydalanuvchi: `{user_id}`\n"
            f"💳 Yechilgan summa: *{price:,} so'm*\n"
            f"💰 Qolgan balans: *{new_balance:,} so'm*\n"
            f"📅 Muddat: *{expire_str}* gacha",
            parse_mode="Markdown"
        )
    except Exception:
        pass
    await call.answer()

@dp.message(PaymentReceipt.waiting_for_receipt, F.photo)
async def receive_payment_receipt(message: types.Message, state: FSMContext):
    user = message.from_user
    uname = f"@{user.username}" if user.username else "username yo'q"
    sent_time = datetime.now().strftime("%d.%m.%Y %H:%M")
    kb_admin = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"approve_prem_{user.id}"),
        InlineKeyboardButton(text="❌ Rad etish", callback_data=f"reject_prem_{user.id}")
    ]])
    try:
        await bot.send_photo(
            chat_id=ADMIN_ID,
            photo=message.photo[-1].file_id,
            caption=(
                f"🧾 *Yangi to'lov cheki!*\n\n"
                f"👤 Ism: {user.full_name}\n"
                f"🔗 Username: {uname}\n"
                f"🆔 ID: `{user.id}`\n"
                f"🕒 Yuborilgan vaqt: {sent_time}\n\n"
                f"✅ Tasdiqlasangiz *{PREMIUM_DAYS} kun* premium beriladi."
            ),
            reply_markup=kb_admin,
            parse_mode="Markdown"
        )
        await message.answer("✅ Chekingiz qabul qilindi va adminga yuborildi!\nTekshirilgach, Premium tasdiqlanadi.")
    except Exception:
        await message.answer(
            f"❌ Xatolik yuz berdi. Iltimos, chekni to'g'ridan-to'g'ri adminga yuboring: @{ADMIN_USERNAME}"
        )
    await state.clear()

@dp.message(PaymentReceipt.waiting_for_receipt)
async def receipt_wrong_format(message: types.Message):
    await message.answer(
        "⚠️ Iltimos, to'lov chekining *rasmini (screenshot)* yuboring — matn qabul qilinmaydi.",
        parse_mode="Markdown"
    )

@dp.callback_query(F.data.startswith("approve_prem_"))
async def approve_premium(call: types.CallbackQuery):
    target_id = int(call.data.split("_")[2])
    expire = await add_premium(target_id, PREMIUM_DAYS)
    expire_str = expire.strftime("%d.%m.%Y")
    await call.message.edit_text(
        f"✅ Foydalanuvchi `{target_id}` Premium a'zolikka qo'shildi!\n📅 Muddat: *{expire_str}* gacha",
        parse_mode="Markdown"
    )
    try:
        await bot.send_message(
            target_id,
            f"🎉 *Tabriklaymiz!* Premium obunangiz tasdiqlandi.\n\n"
            f"📅 *Muddat:* {PREMIUM_DAYS} kun ({expire_str} gacha)\n\n"
            f"🌟 *Premium* tugmasini bosib barcha eksklyuziv kinolarni tomosha qiling!",
            parse_mode="Markdown"
        )
    except Exception:
        pass

@dp.callback_query(F.data.startswith("reject_prem_"))
async def reject_premium(call: types.CallbackQuery):
    target_id = int(call.data.split("_")[2])
    await call.message.edit_text(
        f"❌ Foydalanuvchi `{target_id}` so'rovi rad etildi.", parse_mode="Markdown"
    )
    try:
        await bot.send_message(
            target_id,
            "❌ Premium obuna so'rovingiz rad etildi.\nSavollar uchun adminga murojaat qiling."
        )
    except Exception:
        pass

# --- ADMIN PANEL ---

@dp.message(Command("admin"), StateFilter("*"))
async def admin_panel(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("👨‍💻 Admin panelga xush kelibsiz!", reply_markup=admin_menu(message.from_user.id))

@dp.message(Command("bekor"), StateFilter("*"))
async def cancel_cmd(message: types.Message, state: FSMContext):
    await state.clear()
    is_adm = await is_bot_admin(message.from_user.id)
    menu = admin_menu(message.from_user.id) if is_adm else main_menu(message.from_user.id)
    await message.answer("❌ Amal bekor qilindi.", reply_markup=menu)

@dp.message(F.text == "🏠 Bosh menyu", StateFilter("*"))
async def back_to_main(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Bosh menyu:", reply_markup=main_menu(message.from_user.id))

# --- PREMIUM BERISH (ADMIN) ---

@dp.message(F.text == "👥 Premium berish", StateFilter("*"))
async def admin_give_premium(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await state.update_data(action="give")
    await state.set_state(AdminPremium.waiting_user_id)
    await message.answer(
        "Premium bermoqchi bo'lgan foydalanuvchining *Telegram ID* sini kiriting:\n\n"
        "_(ID ni bilish uchun foydalanuvchi @userinfobot ga yozsin)_",
        parse_mode="Markdown",
        reply_markup=types.ReplyKeyboardRemove()
    )

@dp.message(F.text == "❌ Premium olish", StateFilter("*"))
async def admin_remove_premium_cmd(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await state.update_data(action="remove")
    await state.set_state(AdminPremium.waiting_user_id)
    await message.answer(
        "Premium *olmoqchi* bo'lgan foydalanuvchining *Telegram ID* sini kiriting:",
        parse_mode="Markdown",
        reply_markup=types.ReplyKeyboardRemove()
    )

@dp.message(AdminPremium.waiting_user_id)
async def process_premium_action(message: types.Message, state: FSMContext):
    try:
        target_id = int(message.text.strip())
        data = await state.get_data()
        action = data.get("action", "give")

        if action == "give":
            expire = await add_premium(target_id, PREMIUM_DAYS)
            expire_str = expire.strftime("%d.%m.%Y")
            await message.answer(
                f"✅ Foydalanuvchi `{target_id}` ga {PREMIUM_DAYS} kunlik Premium berildi.\n"
                f"📅 Tugash sanasi: *{expire_str}*",
                reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
            )
            try:
                await bot.send_message(
                    target_id,
                    f"🎉 *Tabriklaymiz!* Sizga {PREMIUM_DAYS} kunlik Premium berildi.\n"
                    f"📅 *Muddat:* {expire_str} gacha\n\n"
                    f"🌟 *Premium* tugmasini bosib tomosha qiling!",
                    parse_mode="Markdown"
                )
            except Exception:
                pass
        else:
            if await is_premium_user(target_id):
                await remove_premium(target_id)
                await message.answer(
                    f"✅ Foydalanuvchi `{target_id}` ning Premium obunasi bekor qilindi.",
                    reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
                )
                try:
                    await bot.send_message(
                        target_id, "❌ Sizning Premium obunangiz admin tomonidan bekor qilindi."
                    )
                except Exception:
                    pass
            else:
                await message.answer(
                    f"⚠️ Foydalanuvchi `{target_id}` Premium a'zo emas.",
                    reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
                )
    except ValueError:
        await message.answer("❌ Noto'g�'ri ID. Faqat raqam kiriting.", reply_markup=admin_menu(message.from_user.id))
    await state.clear()

# --- PREMIUM RO'YXATI (ADMIN) ---

@dp.message(F.text == "📊 Premium ro'yxati", StateFilter("*"))
async def list_premium_users(message: types.Message, state: FSMContext):
    await state.clear()
    if not await is_bot_admin(message.from_user.id):
        return
    db = await get_db()
    async with db.execute(
        "SELECT user_id, expire_date FROM premium_users ORDER BY expire_date ASC"
    ) as cur:
        users = await cur.fetchall()
    if not users:
        await message.answer("Hozircha premium foydalanuvchilar yo'q.")
        return
    now = datetime.now()
    text = f"📊 *Premium foydalanuvchilar:* ({len(users)} ta)\n\n"
    for row in users:
        uid = row["user_id"]
        expire_str = row["expire_date"]
        if expire_str:
            expire = datetime.fromisoformat(expire_str)
            days_left = (expire - now).days
            expire_label = expire.strftime("%d.%m.%Y")
            status = f"✅ {days_left} kun qoldi ({expire_label})"
        else:
            status = "✅ Cheksiz"
        text += f"🆔 `{uid}` — {status}\n"
    await message.answer(text, parse_mode="Markdown")

# --- STATISTIKA ---

@dp.message(F.text == "📊 Statistika", StateFilter("*"))
async def show_stats(message: types.Message, state: FSMContext):
    await state.clear()
    if not await is_bot_admin(message.from_user.id):
        return
    db = await get_db()

    async def count(sql, *args):
        async with db.execute(sql, args) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0

    total_users   = await count("SELECT COUNT(*) FROM users")
    total_premium = await count("SELECT COUNT(*) FROM premium_users")
    kino_count    = await count("SELECT COUNT(DISTINCT code) FROM media WHERE category='kino'")
    serial_count  = await count("SELECT COUNT(DISTINCT code) FROM media WHERE category='serial'")
    anime_count   = await count("SELECT COUNT(DISTINCT code) FROM media WHERE category='anime'")
    ch_count      = await count("SELECT COUNT(*) FROM channels")
    total_views   = await count("SELECT COALESCE(SUM(views), 0) FROM media")

    async with db.execute(
        "SELECT title, views FROM media WHERE views > 0 ORDER BY views DESC LIMIT 5"
    ) as cur:
        top_media = await cur.fetchall()

    text = (
        "📊 ✦ *Bot Statistikasi* ✦\n\n"
        f"👥 Foydalanuvchilar: *{total_users:,}*\n"
        f"🌟 Premium a'zolar: *{total_premium:,}*\n"
        f"📢 Kanallar: *{ch_count:,}*\n\n"
        f"🎬 Kinolar: *{kino_count:,}*\n"
        f"📺 Seriallar: *{serial_count:,}*\n"
        f"⛩ Animelar: *{anime_count:,}*\n\n"
        f"👁 Jami ko'rishlar: *{total_views:,}*\n"
    )
    if top_media:
        text += "\n🔥 *Eng ko'p ko'rilganlar:*\n"
        for row in top_media:
            text += f"• {row['title']} — 👁 {row['views']:,}\n"
    await message.answer(text, parse_mode="Markdown")

# --- NARX O'ZGARTIRISH ---

@dp.message(F.text == "💰 Premium narxini o'zgartirish", StateFilter("*"))
async def start_price_change(message: types.Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    price = await get_premium_price(30)
    await state.set_state(AdminPriceChange.waiting_for_price)
    await message.answer(
        f"💰 Hozirgi narx: *{price}* so'm\n\nYangi narxni kiriting (masalan: 25000):",
        parse_mode="Markdown"
    )

@dp.message(AdminPriceChange.waiting_for_price)
async def finish_price_change(message: types.Message, state: FSMContext):
    new_price = message.text.strip().replace(" ", "")
    if not new_price.isdigit():
        await message.answer("❌ Iltimos faqat raqam kiriting (masalan: 25000).")
        return
    formatted = f"{int(new_price):,}"
    await set_premium_price(formatted, 30)
    await state.clear()
    await message.answer(
        f"✅ Premium narxi *{formatted} so'm* qilib o'zgartirildi.",
        reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
    )

# --- REFERAL BONUS O'ZGARTIRISH ---

@dp.message(F.text == "🎁 Referal bonusini o'zgartirish", StateFilter("*"))
async def start_referral_bonus_change(message: types.Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    bonus = await get_referral_bonus()
    await state.set_state(AdminBonusChange.waiting_for_referral_bonus)
    await message.answer(
        f"🎁 Hozirgi referal bonusi: *{bonus:,} so'm*\n\nYangi miqdorni kiriting (masalan: 1000):",
        parse_mode="Markdown"
    )

@dp.message(AdminBonusChange.waiting_for_referral_bonus)
async def finish_referral_bonus_change(message: types.Message, state: FSMContext):
    new_amount = message.text.strip().replace(" ", "")
    if not new_amount.isdigit():
        await message.answer("❌ Iltimos faqat raqam kiriting (masalan: 1000).")
        return
    await set_referral_bonus(int(new_amount))
    await state.clear()
    await message.answer(
        f"✅ Referal bonusi *{int(new_amount):,} so'm* qilib o'zgartirildi.",
        reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
    )

# --- KUNLIK BONUS O'ZGARTIRISH ---

@dp.message(F.text == "📅 Kunlik bonusni o'zgartirish", StateFilter("*"))
async def start_daily_bonus_change(message: types.Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    bonus = await get_daily_bonus_amount()
    await state.set_state(AdminBonusChange.waiting_for_daily_bonus)
    await message.answer(
        f"📅 Hozirgi kunlik bonus: *{bonus:,} so'm*\n\nYangi miqdorni kiriting (masalan: 300):",
        parse_mode="Markdown"
    )

@dp.message(AdminBonusChange.waiting_for_daily_bonus)
async def finish_daily_bonus_change(message: types.Message, state: FSMContext):
    new_amount = message.text.strip().replace(" ", "")
    if not new_amount.isdigit():
        await message.answer("❌ Iltimos faqat raqam kiriting (masalan: 300).")
        return
    await set_daily_bonus_amount(int(new_amount))
    await state.clear()
    await message.answer(
        f"✅ Kunlik bonus *{int(new_amount):,} so'm* qilib o'zgartirildi.",
        reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
    )

# --- KARTA O'ZGARTIRISH ---

@dp.message(F.text == "💳 Karta raqamini o'zgartirish", StateFilter("*"))
async def start_card_change(message: types.Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    await state.clear()
    card_number, card_holder = await get_card_info()
    holder_line = f"\n👤 Hozirgi egasi: {card_holder}" if card_holder else ""
    await state.set_state(AdminCardChange.waiting_for_number)
    await message.answer(
        f"💳 Hozirgi karta raqami: `{card_number}`{holder_line}\n\n"
        "Yangi karta raqamini kiriting (masalan: 8600 1234 5678 9012):",
        parse_mode="Markdown",
        reply_markup=types.ReplyKeyboardRemove()
    )

@dp.message(AdminCardChange.waiting_for_number)
async def process_card_number(message: types.Message, state: FSMContext):
    await state.update_data(card_number=message.text.strip())
    await state.set_state(AdminCardChange.waiting_for_holder)
    await message.answer("👤 Endi karta egasining F.I.Sh (ism-familiyasi)ni kiriting:")

@dp.message(AdminCardChange.waiting_for_holder)
async def process_card_holder(message: types.Message, state: FSMContext):
    data = await state.get_data()
    card_number = data.get("card_number")
    card_holder = message.text.strip()
    await set_card_info(card_number, card_holder)
    await state.clear()
    await message.answer(
        f"✅ Karta ma'lumotlari yangilandi!\n\n"
        f"💳 `{card_number}`\n"
        f"👤 {card_holder}",
        parse_mode="Markdown",
        reply_markup=admin_menu(message.from_user.id)
    )

# --- ADMINLARNI BOSHQARISH ---

@dp.message(F.text == "👨‍💼 Adminlar", StateFilter("*"))
async def admins_panel(message: types.Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    await state.clear()
    admins = await get_admins_list()
    text = "👨‍💼 *Adminlar ro'yxati:*�\n\n"
    text += f"👑 Asosiy admin: `{ADMIN_ID}`\n\n"
    if admins:
        for row in admins:
            uname_part = f"@{row['username']}" if row["username"] else "username yo'q"
            text += f"🔹 `{row['user_id']}` — {uname_part} ({row['added_at']})\n"
    else:
        text += "Qo'shimcha adminlar yo'q."

    if message.from_user.id == ADMIN_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Admin qo'shish", callback_data="add_admin_start")],
            [InlineKeyboardButton(text="➖ Admin olib tashlash", callback_data="remove_admin_start")]
        ])
        await message.answer(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await message.answer(text, parse_mode="Markdown")

@dp.callback_query(F.data == "add_admin_start")
async def add_admin_start(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("⛔ Faqat asosiy admin yangi admin qo'sha oladi.", show_alert=True)
        return
    await state.set_state(AdminManage.waiting_for_add_id)
    await call.message.answer("➕ Yangi adminning Telegram ID raqamini yuboring:")
    await call.answer()

@dp.message(AdminManage.waiting_for_add_id)
async def process_add_admin(message: types.Message, state: FSMContext):
    try:
        new_id = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Noto'g'ri format. Faqat raqam (ID) yuboring.")
        return
    if new_id == ADMIN_ID or await is_bot_admin(new_id):
        await message.answer("⚠️ Bu foydalanuvchi allaqachon admin.")
        await state.clear()
        return
    chat = await safe_get_chat(new_id)
    uname = chat.username if chat else ""
    await add_admin(new_id, uname or "")
    await state.clear()
    await message.answer(
        f"✅ `{new_id}` endi admin!", parse_mode="Markdown",
        reply_markup=admin_menu(message.from_user.id)
    )
    try:
        await bot.send_message(new_id, "🎉 Sizga bot admin huquqi berildi! /admin buyrug'ini yuboring.")
    except Exception:
        pass

@dp.callback_query(F.data == "remove_admin_start")
async def remove_admin_start(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("⛔ Faqat asosiy admin admin olib tashlay oladi.", show_alert=True)
        return
    admins = await get_admins_list()
    if not admins:
        await call.answer("Qo'shimcha adminlar yo'q.", show_alert=True)
        return
    kb_rows = []
    for row in admins:
        label = f"@{row['username']}" if row["username"] else str(row["user_id"])
        kb_rows.append([InlineKeyboardButton(text=f"❌ {label}", callback_data=f"rm_admin_{row['user_id']}")])
    await call.message.answer(
        "Olib tashlamoqchi bo'lgan adminni tanlang:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
    )
    await call.answer()

@dp.callback_query(F.data.startswith("rm_admin_"))
async def process_remove_admin(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("⛔ Ruxsat yo'q.", show_alert=True)
        return
    target_id = int(call.data.split("_")[2])
    await remove_admin(target_id)
    await call.message.answer(f"✅ `{target_id}` admin huquqidan olib tashlandi.", parse_mode="Markdown")
    await call.answer()
    try:
        await bot.send_message(target_id, "ℹ️ Sizning bot admin huquqingiz olib tashlandi.")
    except Exception:
        pass

# --- XABAR YUBORISH (BROADCAST) ---

@dp.message(F.text == "📣 Xabar yuborish", StateFilter("*"))
async def start_broadcast(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.set_state(AdminBroadcast.waiting_for_message)
    await message.answer(
        "📣 Barcha foydalanuvchilarga yubormoqchi bo'lgan xabaringizni yuboring.\n"
        "(Matn, rasm yoki video bo'lishi mumkin)\n\n"
        "Bekor qilish uchun /cancel yozing."
    )

@dp.message(AdminBroadcast.waiting_for_message)
async def finish_broadcast(message: types.Message, state: FSMContext):
    if message.text and message.text.strip() == "/cancel":
        await state.clear()
        await message.answer("❌ Bekor qilindi.", reply_markup=admin_menu(message.from_user.id))
        return

    await state.clear()
    db = await get_db()
    async with db.execute("SELECT user_id FROM users") as cur:
        all_user_ids = [row["user_id"] for row in await cur.fetchall()]

    await message.answer(f"⏳ {len(all_user_ids)} ta foydalanuvchiga yuborilmoqda...")

    success, failed = 0, 0
    for i, uid in enumerate(all_user_ids):
        try:
            await message.copy_to(chat_id=uid)
            success += 1
        except Exception:
            failed += 1
        # Har 30 ta xabarda bir kichik pauza — Telegram rate limit uchun
        if i % 30 == 0:
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(0.05)

    await message.answer(
        f"✅ Xabar yuborildi!\n\n"
        f"✅ Yetib bordi: {success} ta\n"
        f"❌ Yetib bormadi: {failed} ta",
        reply_markup=admin_menu(message.from_user.id)
    )

# --- MEDIA QO'SHISH ---

@dp.message(F.text == "➕ Kino/Serial/Anime qo'shish", StateFilter("*"))
async def start_add_media(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.clear()
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎬 kino"), KeyboardButton(text="📺 serial")],
            [KeyboardButton(text="⛩ anime")]
        ],
        resize_keyboard=True
    )
    await state.set_state(MediaUpload.category)
    await message.answer("Kategoriyani tanlang:", reply_markup=kb)

@dp.message(MediaUpload.category)
async def process_category(message: types.Message, state: FSMContext):
    raw = message.text.lower().replace("🎬 ", "").replace("📺 ", "").replace("⛩ ", "").strip()
    if raw not in ("kino", "serial", "anime"):
        await message.answer("Iltimos, ro'yxatdan birini tanlang.")
        return
    await state.update_data(category=raw)
    await state.set_state(MediaUpload.title)
    await message.answer("Nomini (sarlavhasini) kiriting:", reply_markup=types.ReplyKeyboardRemove())

@dp.message(MediaUpload.title)
async def process_title(message: types.Message, state: FSMContext):
    await state.update_data(title=message.text)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🎲 Random kod"), KeyboardButton(text="✍️ Qo'lda kiritish")]],
        resize_keyboard=True
    )
    await state.set_state(MediaUpload.code_choice)
    await message.answer("Kodni qanday belgilash kerak?", reply_markup=kb)

@dp.message(MediaUpload.code_choice)
async def process_code_choice(message: types.Message, state: FSMContext):
    if message.text == "🎲 Random kod":
        db = await get_db()
        code = str(random.randint(100, 9999))
        async with db.execute("SELECT id FROM media WHERE code=?", (code,)) as cur:
            while await cur.fetchone():
                code = str(random.randint(100, 9999))
                await cur.close()
        await state.update_data(code=code)
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="🌐 Oddiy (Ochiq)"), KeyboardButton(text="🌟 Premium")]],
            resize_keyboard=True
        )
        await state.set_state(MediaUpload.is_premium)
        await message.answer(
            f"✅ Generatsiya qilingan kod: *{code}*\n\nKino turini tanlang:",
            reply_markup=kb, parse_mode="Markdown"
        )
    else:
        await state.set_state(MediaUpload.manual_code)
        await message.answer("Kod kiriting (raqam):", reply_markup=types.ReplyKeyboardRemove())

@dp.message(MediaUpload.manual_code)
async def process_manual_code(message: types.Message, state: FSMContext):
    code = message.text.strip()
    await state.update_data(code=code)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🌐 Oddiy (Ochiq)"), KeyboardButton(text="🌟 Premium")]],
        resize_keyboard=True
    )
    await state.set_state(MediaUpload.is_premium)
    awai�t message.answer(f"Kod: *{code}*\n\nKino turini tanlang:", reply_markup=kb, parse_mode="Markdown")

@dp.message(MediaUpload.is_premium)
async def process_is_premium(message: types.Message, state: FSMContext):
    is_prem = 1 if "Premium" in message.text else 0
    await state.update_data(is_premium=is_prem)
    await state.set_state(MediaUpload.parts_count)
    await message.answer("Necha qismdan iborat? (masalan: 1, 5, 12):", reply_markup=types.ReplyKeyboardRemove())

@dp.message(MediaUpload.parts_count)
async def process_parts_count(message: types.Message, state: FSMContext):
    try:
        count = int(message.text.strip())
        if count < 1:
            raise ValueError
        await state.update_data(parts_count=count, current_part=1)
        await state.set_state(MediaUpload.waiting_for_videos)
        await message.answer("1-qism videoni yuboring:")
    except ValueError:
        await message.answer("Iltimos, faqat musbat raqam kiriting!")

@dp.message(MediaUpload.waiting_for_videos, F.video)
async def process_video_upload(message: types.Message, state: FSMContext):
    data = await state.get_data()
    current_part = data["current_part"]
    total_parts = data["parts_count"]
    db = await get_db()

    await db.execute(
        "INSERT INTO media (code, title, category, file_id, part, is_premium) VALUES (?, ?, ?, ?, ?, ?)",
        (data["code"], data["title"], data["category"], message.video.file_id, current_part, data["is_premium"])
    )
    await db.commit()

    if current_part < total_parts:
        await state.update_data(current_part=current_part + 1)
        await message.answer(f"✅ {current_part}-qism saqlandi. {current_part + 1}-qism videoni yuboring:")
    else:
        cat_icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(data["category"], "🎬")
        status_str = "🌟 Premium" if data["is_premium"] else "🌐 Oddiy"
        await message.answer(
            f"🎉 Barcha *{total_parts}* ta qism saqlandi!\n\n"
            f"{cat_icon} *{data['title']}*\n"
            f"🔑 Kod: `{data['code']}`\n"
            f"📌 Turi: {status_str}",
            reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
        )
        await state.clear()

# --- MEDIA O'CHIRISH ---

@dp.message(F.text == "🗑 Kino/Serial/Anime o'chirish", StateFilter("*"))
async def delete_media_start(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.clear()
    db = await get_db()
    async with db.execute(
        "SELECT DISTINCT code, title, category, is_premium FROM media ORDER BY category, id DESC"
    ) as cur:
        items = await cur.fetchall()
    if not items:
        await message.answer("Hozircha hech qanday kontent yo'q.")
        return
    text = "🗑 *O'chirish uchun kodni yuboring:*\n\n"
    for row in items:
        icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(row["category"], "🎬")
        prem = " 🌟" if row["is_premium"] else ""
        text += f"{icon}{prem} {row['title']} — `{row['code']}`\n"
    await message.answer(text, parse_mode="Markdown")
    await state.set_state(AdminDeleteMedia.waiting_for_code)

@dp.message(AdminDeleteMedia.waiting_for_code)
async def delete_media_finish(message: types.Message, state: FSMContext):
    code = message.text.strip()
    db = await get_db()
    async with db.execute("SELECT title FROM media WHERE code=? LIMIT 1", (code,)) as cur:
        row = await cur.fetchone()
    if not row:
        await message.answer("❌ Bunday kod topilmadi.")
        await state.clear()
        return
    await db.execute("DELETE FROM media WHERE code=?", (code,))
    await db.commit()
    await message.answer(
        f"✅ *{row['title']}* (kod: `{code}`) o'chirildi.",
        reply_markup=admin_menu(message.from_user.id), parse_mode="Markdown"
    )
    await state.clear()

# ============================================================
# KANAL QO'SHISH
# ============================================================

@dp.message(F.text == "📢 Kanal qo'shish", StateFilter("*"))
async def add_channel_start(message: types.Message, state: FSMContext):
    if not await is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminChannel.waiting_for_type)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📢 Telegram (kanal / guruh / bot)",
            callback_data="chtype_telegram_auto"
        )],
        [InlineKeyboardButton(
            text="📸 Instagram (yoki boshqa tashqi havola)",
            callback_data="chtype_instagram"
        )]
    ])
    await message.answer(
        "📢 *Yangi majburiy obuna qo'shish*\n\nQanday turdagi obuna qo'shmoqchisiz?",
        parse_mode="Markdown", reply_markup=kb
    )

@dp.callback_query(F.data == "chtype_telegram_auto", AdminChannel.waiting_for_type)
async def add_channel_type_telegram_auto(call: types.CallbackQuery, state: FSMContext):
    await state.update_data(ch_type="auto")
    await state.set_state(AdminChannel.waiting_for_id)
    await call.message.answer(
        "📢 *Telegram kanal, guruh yoki bot qo'shish*\n\n"
        "Kanal/guruh/bot *username*, *link* yoki *raqamli ID* sini yuboring:\n\n"
        "📌 Misollar:\n"
        "• `@mychannel` — kanal yoki guruh username\n"
        "• `@mybot` — bot username\n"
        "• `https://t.me/mychannel` — kanal havolasi\n"
        "• `https://t.me/+AbCdEfGh1234` — yopiq kanal taklif havolasi\n"
        "• `-1001234567890` — raqamli ID\n\n"
        "💡 Bot avtomatik ravishda kanal, guruh yoki bot ekanligini aniqlab oladi.\n\n"
        "❗️ Kanal/guruh uchun botni shu kanalga *admin* qilib qo'shishni unutmang.",
        parse_mode="Markdown"
    )
    await call.answer()

@dp.message(AdminChannel.waiting_for_invite_title)
async def add_channel_invite_title(message: types.Message, state: FSMContext):
    data = await state.get_data()
    invite_link = data.get("invite_link")
    title = message.text.strip()
    ch_id = f"manual_{int(datetime.now().timestamp())}"

    db = await get_db()
    await db.execute(
        "INSERT INTO channels (channel_id, title, link, type) VALUES (?, ?, ?, 'manual')",
        (ch_id, title, invite_link)
    )
    await db.commit()
    await state.clear()
    await message.answer(
        f"✅ *Havola qo'shildi!*\n\n"
        f"🔒 Nomi: *{md_escape(title)}*\n"
        f"🔗 {invite_link}\n\n"
        f"ℹ️ Foydalanuvchilar havolani ochib, \"✅ Bosdim\" tugmasini bosib tasdiqlaydi.",
        parse_mode="Markdown",
        reply_markup=admin_menu(message.from_user.id)
    )

@dp.message(AdminChannel.waiting_for_id)
async def add_channel_get_id(message: types.Message, state: FSMContext):
    raw = message.text.strip()

    # t.me/ havolasini normallashtirish:
    # quyidagilarning barchasi bir xil ishlaydi:
    #   https://t.me/channel   →  ochiq kanal
    #   http://t.me/channel    →  ochiq kanal
    #   t.me/channel           →  ochiq kanal
    #   https://t.me/+AbCdEfGh →  yopiq kanal taklif havolasi
    #   t.me/+AbCdEfGh         →  yopiq kanal taklif havolasi
    is_tme_link = (
        raw.startswith("https://t.me/") or
        raw.startswith("http://t.me/") or
        raw.lower().startswith("t.me/")
    )

    if is_tme_link:
        # Barcha formatlardan path ni ajratib olamiz
        path = raw.split("t.me/", 1)[-1].split("?")[0].strip("/")
        full_link = "https://t.me/" + path  # normallashtirish

        if path.startswith("+") or path.lower().startswith("joinchat/"):
            # Yopiq kanal taklif havolasi — API orqali tekshirib bo'lmaydi
            await state.update_data(invite_link=full_link)
            await state.set_state(AdminChannel.waiting_for_invite_title)
            await message.answer(
                "🔒 Bu — yopiq kanalning *taklif havolasi*. Bunday havoladan a'zolikni "
                "avtomatik tekshirib bo'lmaydi, shuning uchun foydalanuvchi o'zi "
                "\"✅ Bosdim\" tugmasi orqali tasdiqlaydi.\n\n"
                "1️⃣ Bu kanal uchun nom kiriting (masalan: `Yopiq kanalimiz`):",
                parse_mode="Markdown"
            )
            return
       � username_input = "@" + path
        chat_id = username_input
    elif raw.lstrip("-").isdigit():
        chat_id = int(raw)
        username_input = None
    else:
        username_input = raw if raw.startswith("@") else "@" + raw
        chat_id = username_input

    chat = await safe_get_chat(chat_id)
    if not chat:
        await message.answer(
            "❌ Bot bu chat/username/ID/havolani topa olmadi.\n\n"
            "Tekshiring:\n"
            "1️⃣ Username yoki havola to'g'ri yozilganmi (masalan `@mychannel`)\n"
            "2️⃣ Kanal/guruh uchun bot shu chatga admin qilib qo'shilganmi\n\n"
            "Qaytadan yuboring yoki /bekor deb yozing.",
            parse_mode="Markdown"
        )
        return

    ch_type_detected = chat.type

    if ch_type_detected in ("channel", "group", "supergroup"):
        title = chat.title or str(chat.id)
        uname = f"@{chat.username}" if chat.username else None

        await state.update_data(
            ch_id=str(chat.id),
            ch_type="telegram",
            detected_title=title,
            detected_username=uname
        )
        await state.set_state(AdminChannel.waiting_for_link)

        type_label = {
            "channel": "📢 Kanal",
            "group": "👥 Guruh",
            "supergroup": "👥 Guruh (supergroup)"
        }.get(ch_type_detected, "Chat")
        uname_str = uname if uname else "_(username yo'q)_"

        await message.answer(
            f"✅ *Aniqlandi!*\n\n"
            f"🏷 Nomi: *{title}*\n"
            f"📌 Turi: {type_label}\n"
            f"👤 Username: {uname_str}\n\n"
            f"Endi qo'shilish havolasini yuboring.\n"
            f"_(Username bo'lsa `yo'q` deb yozing — havola avtomatik yasaladi)_",
            parse_mode="Markdown"
        )

        try:
            me_member = await asyncio.wait_for(
                bot.get_chat_member(chat.id, (await bot.get_me()).id),
                timeout=API_TIMEOUT
            )
            if me_member.status not in ("administrator", "creator"):
                await message.answer(
                    "⚠️ *DIQQAT:* Bot bu kanalda hali *administrator* emas!\n"
                    "Bot admin qilinmaguncha foydalanuvchilar obunasi to'g'ri tekshirilmaydi.",
                    parse_mode="Markdown"
                )
        except Exception as e:
            logging.warning(f"Bot admin holatini tekshirib bo'lmadi ({chat.id}): {e}")

    else:
        uname = chat.username or (username_input.lstrip("@") if username_input else None)
        title = getattr(chat, "full_name", None) or uname or str(chat.id)
        link = f"https://t.me/{uname}" if uname else ""
        ch_id = f"bot_{uname or int(datetime.now().timestamp())}"

        db = await get_db()
        await db.execute(
            "INSERT OR IGNORE INTO channels (channel_id, title, link, type) VALUES (?, ?, ?, 'bot')",
            (ch_id, title, link)
        )
        await db.commit()

        await state.clear()
        await message.answer(
            f"✅ *Telegram bot qo'shildi!*\n\n"
            f"🤖 Nomi: *{title}*\n"
            f"🔗 Havola: {link if link else '_(yo q)_'}\n\n"
            f"ℹ️ Foydalanuvchilar botga o'tib, keyin \"✅ Bosdim\" tugmasini bosib tasdiqlaydi.",
            parse_mode="Markdown",
            reply_markup=admin_menu(message.from_user.id)
        )

@dp.message(AdminChannel.waiting_for_link)
async def add_channel_finish(message: types.Message, state: FSMContext):
    data = await state.get_data()
    ch_id = data["ch_id"]
    detected_username = data.get("detected_username")
    title = data.get("detected_title", "Kanal")
    raw_link = message.text.strip()

    if raw_link.lower() in ("yo'q", "yoq", "-", "yo`q", "yoʻq"):
        link = f"https://t.me/{detected_username.lstrip('@')}" if detected_username else ""
    else:
        link = raw_link

    if not link:
        try:
            invite = await asyncio.wait_for(
                bot.create_chat_invite_link(int(ch_id)),
                timeout=API_TIMEOUT
            )
            link = invite.invite_link
        except Exception as e:
            logging.error(f"Invite link yaratib bo'lmadi ({ch_id}): {e}")
            await message.answer(
                "⚠️ Bot avtomatik qo'shilish havolasini yarata olmadi.\n"
                "Iltimos, kanaldan *qo'lda* invite link olib yuboring\n"
                "(masalan `https://t.me/+abcXYZ`).",
                parse_mode="Markdown"
            )
            return

    db = await get_db()
    await db.execute(
        "INSERT INTO channels (channel_id, title, link, type) VALUES (?, ?, ?, 'telegram')",
        (ch_id, title, link)
    )
    await db.commit()
    await state.clear()
    await message.answer(
        f"✅ *Kanal/guruh qo'shildi!*\n\n"
        f"📢 Nomi: *{title}*\n"
        f"🆔 ID: `{ch_id}`\n"
        f"🔗 Havola: {link}",
        parse_mode="Markdown",
        reply_markup=admin_menu(message.from_user.id)
    )

@dp.callback_query(F.data == "chtype_instagram", AdminChannel.waiting_for_type)
async def add_channel_type_instagram(call: types.CallbackQuery, state: FSMContext):
    await state.update_data(ch_type="instagram")
    await state.set_state(AdminChannel.waiting_for_manual_title)
    await call.message.answer(
        "📸 *Instagram yoki boshqa tashqi havola qo'shish*\n\n"
        "1️⃣ Bu havola uchun nom kiriting:\n"
        "Masalan: `Instagram sahifamiz` yoki `TikTok kanalimiz`",
        parse_mode="Markdown"
    )
    await call.answer()

@dp.message(AdminChannel.waiting_for_manual_title)
async def add_channel_manual_title(message: types.Message, state: FSMContext):
    await state.update_data(manual_title=message.text.strip())
    await state.set_state(AdminChannel.waiting_for_manual_link)
    await message.answer(
        "2️⃣ Havolani (link) yuboring:\n"
        "Masalan: `https://instagram.com/mening_sahifam`\n\n"
        "ℹ️ *Eslatma:* Instagram havolalarga a'zolikni Telegram orqali tekshirib bo'lmaydi.\n"
        "Foydalanuvchi havolani ochib, keyin \"✅ Bosdim\" tugmasini bosadi.",
        parse_mode="Markdown"
    )

@dp.message(AdminChannel.waiting_for_manual_link)
async def add_channel_manual_finish(message: types.Message, state: FSMContext):
    data = await state.get_data()
    title = data.get("manual_title", "Havola")
    link = message.text.strip()
    ch_type = data.get("ch_type", "instagram")

    if not (link.startswith("http://") or link.startswith("https://")):
        await message.answer(
            "❌ Iltimos to'liq havola yuboring:\nMasalan: `https://instagram.com/...`",
            parse_mode="Markdown"
        )
        return

    ch_id = f"{ch_type}_{int(datetime.now().timestamp())}"
    db = await get_db()
    await db.execute(
        "INSERT INTO channels (channel_id, title, link, type) VALUES (?, ?, ?, ?)",
        (ch_id, title, link, ch_type)
    )
    await db.commit()
    icon = "📸" if ch_type == "instagram" else "🔗"
    await state.clear()
    await message.answer(
        f"✅ *Havola qo'shildi!*\n\n"
        f"{icon} Nomi: *{title}*\n"
        f"🔗 {link}\n\n"
        f"ℹ️ Foydalanuvchilar havolani ochib, \"✅ Bosdim\" tugmasini bosib tasdiqlaydi.",
        parse_mode="Markdown",
        reply_markup=admin_menu(message.from_user.id)
    )

# --- KANAL O'CHIRISH ---

@dp.message(F.text == "🗑 Kanal o'chirish", StateFilter("*"))
async def list_del_channels(message: types.Message, state: FSMContext):
    await state.clear()
    if not await is_bot_admin(message.from_user.id):
        return
    db = await get_db()
    async with db.execute("SELECT id, title, channel_id, type FROM channels") as cur:
        channels = await cur.fetchall()
    if not channels:
        await message.answer("Kanallar mavjud emas.")
        return

    type_icons = {"telegram": "📢", "bot": "🤖", "instagram": "📸", "manual": "🔗"}
    buttons = [
        [InlineKeyboardButton(
            text=f"❌ {type_icons.get(row['type'], '🔗')} {row['title']}",
            callback_data=f"del_ch_{row['id']}"
        )]
        for row in channels
    ]
    await message.answer(
        "O'chirmoqchi bo'lgan kanalingizni tanlang:",
        reply_markup=InlineKeyboardMarkup(inl�ine_keyboard=buttons)
    )

@dp.callback_query(F.data.startswith("del_ch_"))
async def delete_channel_cb(call: types.CallbackQuery):
    if not await is_bot_admin(call.from_user.id):
        return
    ch_db_id = call.data.split("_")[2]
    db = await get_db()
    async with db.execute("SELECT title, channel_id FROM channels WHERE id=?", (ch_db_id,)) as cur:
        row = await cur.fetchone()
    await db.execute("DELETE FROM channels WHERE id=?", (ch_db_id,))
    if row:
        await db.execute("DELETE FROM manual_confirmations WHERE channel_id=?", (row["channel_id"],))
    await db.commit()
    name = row["title"] if row else "Kanal"
    try:
        await call.message.edit_text(f"✅ *{name}* o'chirildi.", parse_mode="Markdown")
    except Exception:
        pass

# --- KANALLAR RO'YXATI ---

@dp.message(F.text == "📋 Kanallar ro'yxati", StateFilter("*"))
async def list_channels(message: types.Message):
    if not await is_bot_admin(message.from_user.id):
        return
    db = await get_db()
    async with db.execute("SELECT channel_id, title, link, type FROM channels") as cur:
        channels = await cur.fetchall()
    if not channels:
        await message.answer("Hozircha kanallar yo'q.")
        return

    text = "📋 *Majburiy obuna ro'yxati:*\n\n"
    for row in channels:
        ch_id = row["channel_id"]
        title = row["title"]
        link = row["link"]
        ch_type = row["type"]

        if ch_type == "instagram":
            text += f"📸 *{title}* _(Instagram/tashqi — o'z-o'zini tasdiqlash)_\n🔗 {link}\n\n"
        elif ch_type == "bot":
            text += f"🤖 *{title}* _(Telegram bot — o'z-o'zini tasdiqlash)_\n🔗 {link}\n\n"
        elif ch_type == "manual":
            text += f"🔗 *{title}* _(eski tizim — o'z-o'zini tasdiqlash)_\n{link}\n\n"
        else:
            status_icon = "✅"
            try:
                chat_id = int(ch_id) if str(ch_id).lstrip("-").isdigit() else ch_id
                me = await bot.get_me()
                me_member = await asyncio.wait_for(
                    bot.get_chat_member(chat_id, me.id),
                    timeout=API_TIMEOUT
                )
                if me_member.status not in ("administrator", "creator"):
                    status_icon = "⚠️ _(bot admin emas!)_"
            except asyncio.TimeoutError:
                status_icon = "⏱ _(timeout)_"
            except Exception:
                status_icon = "❌ _(bot topa olmadi!)_"
            text += f"📢 *{title}* {status_icon}\n🆔 `{ch_id}`\n🔗 {link}\n\n"

    await message.answer(text, parse_mode="Markdown")

# --- BUYRUQLAR ---

@dp.message(Command("kino"))
async def cmd_kino(message: types.Message):
    await list_movies(message)

@dp.message(Command("serial"))
async def cmd_serial(message: types.Message):
    await list_serials(message)

@dp.message(Command("anime"))
async def cmd_anime(message: types.Message):
    await list_anime(message)

@dp.message(Command("search"))
async def cmd_search(message: types.Message, state: FSMContext):
    await ask_code(message, state)

@dp.message(Command("premium"))
async def cmd_premium(message: types.Message):
    await premium_info(message)

# --- GLOBAL XATOLIK USHLAGICH ---
# Biror handlerda Markdown parse xatosi yoki kutilmagan exception yuz berganda
# foydalanuvchi hech qanday javob olmay, bot "qotib qolgandek" ko'rinadi.
# Bu handler har qanday xatolikni logga yozib, foydalanuvchiga xabar beradi.
@dp.errors()
async def global_error_handler(event, exception=None):
    exc = exception or getattr(event, "exception", None)
    update = getattr(event, "update", None)
    logging.error(f"Kutilmagan xatolik: {exc}", exc_info=exc)
    try:
        chat_id = None
        if update is not None:
            if getattr(update, "message", None):
                chat_id = update.message.chat.id
            elif getattr(update, "callback_query", None):
                chat_id = update.callback_query.message.chat.id
        if chat_id:
            await bot.send_message(chat_id, "⚠️ Kutilmagan xatolik yuz berdi. Qaytadan urinib ko'ring.")
        if ADMIN_ID and chat_id != ADMIN_ID:
            await bot.send_message(
                ADMIN_ID,
                f"❗️ Botda xatolik:\n<code>{exc}</code>",
                parse_mode="HTML"
            )
    except Exception:
        pass
    return True

async def set_commands():
    user_commands = [
        types.BotCommand(command="start",   description="🏠 Botni boshlash / Bosh menyu"),
        types.BotCommand(command="kino",    description="🎬 Kinolar ro'yxati"),
        types.BotCommand(command="serial",  description="📺 Seriallar ro'yxati"),
        types.BotCommand(command="anime",   description="⛩ Anime va Multfilmlar"),
        types.BotCommand(command="search",  description="🔍 Kod orqali qidirish"),
        types.BotCommand(command="premium", description="🌟 Premium bo'lim"),
    ]
    admin_commands = user_commands + [
        types.BotCommand(command="admin",  description="👨‍💻 Admin panel"),
        types.BotCommand(command="bekor",  description="❌ Amalni bekor qilish"),
    ]
    await bot.set_my_commands(user_commands)
    await bot.set_my_commands(
        admin_commands,
        scope=types.BotCommandScopeChat(chat_id=ADMIN_ID)
    )

async def run_bot():
    global BOT_USERNAME

    await init_db()

    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username
        logging.info(f"Bot: @{BOT_USERNAME} (id={me.id})")
    except Exception as e:
        logging.error(f"Bot username olishda xato: {e}")

    try:
        await bot.set_my_short_description("Kino, Serial va Anime botga xush kelibsiz!")
        await bot.set_my_description(
            "🚀 Kino, serial va animelarni tezkor tomosha qiling!\n"
            "🌟 Premium a'zolik: eksklyuziv HD kinolar!"
        )
        await set_commands()
    except Exception as e:
        logging.error(f"Bot ma'lumotlarini o'rnatishda xato: {e}")

    asyncio.create_task(premium_checker())
    asyncio.create_task(backup_scheduler())

    while True:
        try:
            logging.info("Bot ishga tushmoqda (polling)...")
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        except Exception as e:
            logging.error(f"Polling to'xtadi: {e}. 5 soniyadan keyin qayta urinaladi...")
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(run_bot())

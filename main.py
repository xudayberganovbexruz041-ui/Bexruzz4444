import asyncio
import logging
import os
import random
import sqlite3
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

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
PREMIUM_DAYS = 30  # Premium muddati (kun)
NOTIFY_BEFORE_DAYS = 3  # Muddat tugashidan necha kun oldin xabar
PAGE_SIZE = 10  # Ro'yxatda bir sahifada nechta element ko'rsatilishi
REFERRAL_BONUS = 500  # Har bir referal uchun beriladigan bonus (so'm)
BOT_USERNAME = ""  # run_bot() ichida avtomatik to'ldiriladi

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN topilmadi! Replit Secrets bo'limiga qo'shing.")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# --- MA'LUMOTLAR BAZASI ---
conn = sqlite3.connect("bot_data.db", check_same_thread=False)
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT,
    title TEXT,
    link TEXT
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT,
    title TEXT,
    category TEXT,
    file_id TEXT,
    part INTEGER,
    is_premium INTEGER DEFAULT 0
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS premium_users (
    user_id INTEGER PRIMARY KEY,
    expire_date TEXT,
    notified INTEGER DEFAULT 0
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    first_seen TEXT
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS media_votes (
    user_id INTEGER,
    media_id INTEGER,
    vote INTEGER,
    PRIMARY KEY (user_id, media_id)
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS admins (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    added_at TEXT
)
""")
conn.commit()

# Eski jadvallar uchun ustunlarni qo'shish (migration)
for sql in [
    "ALTER TABLE media ADD COLUMN is_premium INTEGER DEFAULT 0",
    "ALTER TABLE media ADD COLUMN views INTEGER DEFAULT 0",
    "ALTER TABLE media ADD COLUMN likes INTEGER DEFAULT 0",
    "ALTER TABLE media ADD COLUMN dislikes INTEGER DEFAULT 0",
    "ALTER TABLE premium_users ADD COLUMN expire_date TEXT",
    "ALTER TABLE premium_users ADD COLUMN notified INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN balance INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN referred_by INTEGER",
]:
    try:
        cursor.execute(sql)
        conn.commit()
    except Exception:
        pass

# Eski bitta narxli sozlamani 30-kunlik tarifga ko'chirish (bir martalik)
try:
    cursor.execute("SELECT value FROM settings WHERE key='premium_price'")
    old_price = cursor.fetchone()
    if old_price:
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('premium_price_30', ?)", (old_price[0],))
        conn.commit()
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
    waiting_for_id = State()
    waiting_for_username = State()
    waiting_for_link = State()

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

# --- HELPER FUNKSIYALAR ---
def is_premium_user(user_id: int) -> bool:
    cursor.execute(
        "SELECT user_id, expire_date FROM premium_users WHERE user_id=?",
        (user_id,)
    )
    row = cursor.fetchone()
    if not row:
        return False
    if row[1]:
        expire = datetime.fromisoformat(row[1])
        if datetime.now() > expire:
            # Muddati o'tgan — o'chirib yuboramiz
            cursor.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
            conn.commit()
            return False
    return True

def get_expire_date(user_id: int) -> str | None:
    cursor.execute("SELECT expire_date FROM premium_users WHERE user_id=?", (user_id,))
    row = cursor.fetchone()
    if row and row[0]:
        dt = datetime.fromisoformat(row[0])
        return dt.strftime("%d.%m.%Y %H:%M")
    return None

def get_premium_price(days: int = 30) -> str:
    """Admin panelidan o'zgartiriladigan premium narxini qaytaradi (tarif bo'yicha)."""
    cursor.execute("SELECT value FROM settings WHERE key=?", (f"premium_price_{days}",))
    row = cursor.fetchone()
    if row:
        return row[0]
    return "10,000" if days == 15 else "20,000"

def set_premium_price(price: str, days: int = 30):
    cursor.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (f"premium_price_{days}", price)
    )
    conn.commit()

def is_bot_admin(user_id: int) -> bool:
    """ADMIN_ID (asosiy/super admin) yoki admins jadvalidagi foydalanuvchi bo'lsa True qaytaradi."""
    if user_id == ADMIN_ID:
        return True
    cursor.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,))
    return cursor.fetchone() is not None

def add_admin(user_id: int, username: str = ""):
    cursor.execute(
        "INSERT OR REPLACE INTO admins (user_id, username, added_at) VALUES (?, ?, ?)",
        (user_id, username, datetime.now().strftime("%d.%m.%Y %H:%M"))
    )
    conn.commit()

def remove_admin(user_id: int):
    cursor.execute("DELETE FROM admins WHERE user_id=?", (user_id,))
    conn.commit()

def get_admins_list():
    cursor.execute("SELECT user_id, username, added_at FROM admins ORDER BY added_at")
    return cursor.fetchall()

def get_card_info() -> tuple[str, str]:
    """Admin panelidan kiritilgan plastik karta raqami va egasining ismini qaytaradi."""
    cursor.execute("SELECT value FROM settings WHERE key='card_number'")
    row = cursor.fetchone()
    card_number = row[0] if row else "❗️ Karta raqami hali kiritilmagan"

    cursor.execute("SELECT value FROM settings WHERE key='card_holder'")
    row2 = cursor.fetchone()
    card_holder = row2[0] if row2 else ""
    return card_number, card_holder

def set_card_info(card_number: str | None = None, card_holder: str | None = None):
    """Admin panel orqali karta raqami va/yoki egasi ismini yangilaydi."""
    if card_number is not None:
        cursor.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('card_number', ?)",
            (card_number,)
        )
    if card_holder is not None:
        cursor.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('card_holder', ?)",
            (card_holder,)
        )
    conn.commit()

def add_premium(user_id: int, days: int = PREMIUM_DAYS):
    expire = datetime.now() + timedelta(days=days)
    cursor.execute(
        "INSERT OR REPLACE INTO premium_users (user_id, expire_date, notified) VALUES (?, ?, 0)",
        (user_id, expire.isoformat())
    )
    conn.commit()
    return expire

def remove_premium(user_id: int):
    cursor.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
    conn.commit()

async def get_channel_link(ch_id: str, link: str) -> str | None:
    """Kanal uchun bosiladigan link qaytaradi. Agar link bazada saqlanmagan
    bo'lsa, bot admin bo'lgan taqdirda avtomatik invite link yaratadi va
    keyingi safar uchun bazaga yozib qo'yadi."""
    if link:
        return link
    try:
        chat_id_int = int(ch_id) if str(ch_id).lstrip("-").isdigit() else ch_id
        invite = await bot.create_chat_invite_link(chat_id_int)
        cursor.execute("UPDATE channels SET link=? WHERE channel_id=?", (invite.invite_link, ch_id))
        conn.commit()
        return invite.invite_link
    except Exception:
        return None

# --- TUGMALAR ---
def main_menu(user_id: int = 0):
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎬 Kinolar"), KeyboardButton(text="📺 Seriallar")],
            [KeyboardButton(text="⛩ Anime va Multfilm")],
            [KeyboardButton(text="🔍 Kod orqali qidirish"), KeyboardButton(text="🌟 Premium")],
            [KeyboardButton(text="🎁 Referal dasturi")]
        ],
        resize_keyboard=True
    )

def admin_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Kino/Serial/Anime qo'shish")],
            [KeyboardButton(text="🗑 Kino/Serial/Anime o'chirish")],
            [KeyboardButton(text="📢 Kanal qo'shish"), KeyboardButton(text="🗑 Kanal o'chirish")],
            [KeyboardButton(text="📋 Kanallar ro'yxati")],
            [KeyboardButton(text="👥 Premium berish"), KeyboardButton(text="❌ Premium olish")],
            [KeyboardButton(text="📊 Premium ro'yxati")],
            [KeyboardButton(text="💰 Premium narxini o'zgartirish")],
            [KeyboardButton(text="💳 Karta raqamini o'zgartirish")],
            [KeyboardButton(text="👨‍💼 Adminlar")],
            [KeyboardButton(text="📊 Statistika")],
            [KeyboardButton(text="🗄 Zaxira olish")],
            [KeyboardButton(text="📣 Xabar yuborish")],
            [KeyboardButton(text="🏠 Bosh menyu")]
        ],
        resize_keyboard=True
    )

# --- MAJBURIY OBUNA TEKSHIRISH ---
async def check_subscriptions(user_id: int):
    cursor.execute("SELECT channel_id, link, title FROM channels")
    channels = cursor.fetchall()
    unsubscribed = []
    for ch_id, link, title in channels:
        try:
            # Raqamli ID bo'lsa int ga aylantir (maxfiy kanallar uchun zarur)
            chat_id = int(ch_id) if str(ch_id).lstrip("-").isdigit() else ch_id
            member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            if member.status in ["left", "kicked"]:
                unsubscribed.append((ch_id, link, title))
        except Exception:
            # Bot kanalda admin bo'lmasa — obunani talab qil
            unsubscribed.append((ch_id, link, title))
    return unsubscribed

# --- FON VAZIFA: PREMIUM TEKSHIRISH ---
async def premium_checker():
    """Har 12 soatda bir marta premium muddatlarini tekshiradi."""
    while True:
        await asyncio.sleep(12 * 3600)
        try:
            now = datetime.now()
            notify_threshold = now + timedelta(days=NOTIFY_BEFORE_DAYS)

            # Muddati tugaganlarni o'chirish va xabar yuborish
            cursor.execute("SELECT user_id, expire_date FROM premium_users")
            all_users = cursor.fetchall()

            for user_id, expire_str in all_users:
                if not expire_str:
                    continue
                expire = datetime.fromisoformat(expire_str)

                if now > expire:
                    # Muddati tugagan — o'chirish
                    cursor.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
                    conn.commit()
                    try:
                        await bot.send_message(
                            user_id,
                            "⏰ *Premium obunangiz muddati tugadi.*\n\n"
                            "Davom ettirish uchun 🌟 *Premium* bo'limiga o'ting yoki adminga murojaat qiling.",
                            parse_mode="Markdown"
                        )
                    except Exception:
                        pass

                elif expire <= notify_threshold:
                    # Muddat yaqinlashmoqda — eslatma (faqat bir marta)
                    cursor.execute(
                        "SELECT notified FROM premium_users WHERE user_id=?", (user_id,)
                    )
                    row = cursor.fetchone()
                    if row and row[0] == 0:
                        days_left = (expire - now).days + 1
                        cursor.execute(
                            "UPDATE premium_users SET notified=1 WHERE user_id=?", (user_id,)
                        )
                        conn.commit()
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
    """Har 24 soatda bir marta ma'lumotlar bazasini adminga fayl sifatida yuboradi."""
    while True:
        await asyncio.sleep(24 * 3600)
        try:
            conn.commit()  # yozilmagan o'zgarishlar bo'lsa, avval diskka yozib qo'yish
            backup_name = f"backup_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.db"
            await bot.send_document(
                chat_id=ADMIN_ID,
                document=types.FSInputFile("bot_data.db", filename=backup_name),
                caption=f"🗄 Avtomatik zaxira nusxa\n📅 {datetime.now().strftime('%d.%m.%Y %H:%M')}"
            )
        except Exception as e:
            logging.error(f"Zaxira yuborishda xato: {e}")

@dp.message(F.text == "🗄 Zaxira olish", StateFilter("*"))
async def manual_backup(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    try:
        conn.commit()
        backup_name = f"backup_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.db"
        await message.answer_document(
            document=types.FSInputFile("bot_data.db", filename=backup_name),
            caption=f"🗄 Qo'lda olingan zaxira\n📅 {datetime.now().strftime('%d.%m.%Y %H:%M')}"
        )
    except Exception as e:
        await message.answer(f"❌ Zaxira olishda xato: {e}")

# --- START ---

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    args = message.text.split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else None

    cursor.execute("SELECT 1 FROM users WHERE user_id=?", (message.from_user.id,))
    is_new_user = cursor.fetchone() is None

    cursor.execute(
        "INSERT OR IGNORE INTO users (user_id, first_seen) VALUES (?, ?)",
        (message.from_user.id, datetime.now().isoformat())
    )
    conn.commit()

    if is_new_user and payload and payload.startswith("ref_"):
        ref_id_str = payload[4:]
        if ref_id_str.isdigit() and int(ref_id_str) != message.from_user.id:
            ref_id = int(ref_id_str)
            cursor.execute("SELECT 1 FROM users WHERE user_id=?", (ref_id,))
            if cursor.fetchone():
                cursor.execute("UPDATE users SET referred_by=? WHERE user_id=?", (ref_id, message.from_user.id))
                cursor.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (REFERRAL_BONUS, ref_id))
                conn.commit()
                try:
                    await bot.send_message(
                        ref_id,
                        f"🎉 Tabriklaymiz! Sizning havolangiz orqali yangi foydalanuvchi qo'shildi.\n"
                        f"💰 Hisobingizga +{REFERRAL_BONUS:,} so'm qo'shildi."
                    )
                except Exception:
                    pass

    if is_premium_user(message.from_user.id):
        await message.answer("Xush kelibsiz! Kerakli bo'limni tanlang:", reply_markup=main_menu(message.from_user.id))
        return

    unsub = await check_subscriptions(message.from_user.id)
    if unsub:
        buttons = []
        for ch_id, link, title in unsub:
            real_link = await get_channel_link(ch_id, link)
            if real_link:
                buttons.append([InlineKeyboardButton(text=f"📢 {title}", url=real_link)])
            else:
                buttons.append([InlineKeyboardButton(text=f"📢 {title}", callback_data="noop")])
        buttons.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
        buttons.append([InlineKeyboardButton(text="🌟 Premium tarifga obuna bo'lish", callback_data="req_premium")])
        kb = InlineKeyboardMarkup(inline_keyboard=buttons)
        await message.answer(
            "⚠️ Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo'ling:\n\n"
            "ℹ️ _Premium a'zolarga majburiy kanal obunasi talab qilinmaydi!_",
            reply_markup=kb, parse_mode="Markdown"
        )
        return
    await message.answer("Xush kelibsiz! Kerakli bo'limni tanlang:", reply_markup=main_menu(message.from_user.id))

@dp.callback_query(F.data == "noop")
async def noop_cb(call: types.CallbackQuery):
    await call.answer("🔒 Bu maxfiy kanal. Admin orqali qo'shiling.", show_alert=True)

@dp.callback_query(F.data == "check_sub")
async def check_sub_cb(call: types.CallbackQuery):
    if is_premium_user(call.from_user.id):
        await call.message.delete()
        await call.message.answer("✅ Siz Premium a'zosiz! Menyudan foydalanishingiz mumkin:", reply_markup=main_menu(call.from_user.id))
        return
    unsub = await check_subscriptions(call.from_user.id)
    if unsub:
        await call.answer("❌ Hali barcha kanallarga obuna bo'lmadingiz!", show_alert=True)
    else:
        await call.message.delete()
        await call.message.answer("✅ Obuna tasdiqlandi! Menyudan foydalanishingiz mumkin:", reply_markup=main_menu(call.from_user.id))

# --- RO'YXATLAR ---

async def deliver_media_by_code(sendable, user_id: int, code: str):
    """Kodga mos videoni yuboradi. `sendable` — .answer() va .answer_video()
    metodlariga ega obyekt (Message yoki CallbackQuery.message)."""
    cursor.execute(
        "SELECT id, file_id, title, part, is_premium, category, views, likes, dislikes "
        "FROM media WHERE code=? ORDER BY part ASC",
        (code,)
    )
    results = cursor.fetchall()

    if not results:
        await sendable.answer("❌ Bunday kodli kino, serial yoki anime topilmadi.")
        return

    is_prem_content = results[0][4]
    if is_prem_content and not is_premium_user(user_id):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🌟 Premium olish", callback_data="req_premium")],
            [InlineKeyboardButton(text="👨‍💻 Admin bilan bog'lanish", url=f"https://t.me/{ADMIN_USERNAME}")]
        ])
        await sendable.answer(
            "🔒 Bu *Premium* kontent!\n\nTomosha qilish uchun premium a'zo bo'ling.",
            reply_markup=kb, parse_mode="Markdown"
        )
        return

    cat_icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(results[0][5], "🎬")
    user_is_premium = is_premium_user(user_id)
    for media_id, file_id, title, part, _, category, views, likes, dislikes in results:
        new_views = (views or 0) + 1
        cursor.execute("UPDATE media SET views=? WHERE id=?", (new_views, media_id))
        conn.commit()
        caption = (
            f"{cat_icon} {title}\n📌 Qism: {part}\n🔑 Kod: {code}\n"
            f"👁 Ko'rildi: {new_views:,} marta"
        )
        if not user_is_premium:
            caption += "\n\n🔒 _Bu videoni saqlash yoki boshqa joyga uzatish uchun 🌟 Premium tarifga o'ting._"
        rating_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"👍 {likes or 0}", callback_data=f"vote_{media_id}_1"),
            InlineKeyboardButton(text=f"👎 {dislikes or 0}", callback_data=f"vote_{media_id}_0"),
        ]])
        await sendable.answer_video(
            video=file_id,
            caption=caption,
            parse_mode="Markdown",
            protect_content=not user_is_premium,
            reply_markup=rating_kb
        )

CATEGORY_INFO = {
    "kino": {"icon": "🎬", "label": "Kinolar", "desc": "Eng saralangan va o'zbek tiliga tarjima qilingan kinolar!"},
    "serial": {"icon": "📺", "label": "Seriallar", "desc": "Eng mashhur va qiziqarli seriallar!"},
    "anime": {"icon": "⛩", "label": "Anime va Multfilmlar", "desc": "Afsonaviy anime seriyalar va qiziqarli multfilmlar!"},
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

def render_media_list(category: str, page: int = 0):
    cursor.execute(
        "SELECT DISTINCT code, title FROM media WHERE category=? AND is_premium=0 ORDER BY id DESC",
        (category,)
    )
    items = cursor.fetchall()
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
    text, kb = render_media_list("kino", 0)
    await message.answer(text, parse_mode="Markdown", reply_markup=kb)

@dp.message(F.text == "📺 Seriallar")
async def list_serials(message: types.Message):
    text, kb = render_media_list("serial", 0)
    await message.answer(text, parse_mode="Markdown", reply_markup=kb)

@dp.message(F.text == "⛩ Anime va Multfilm")
async def list_anime(message: types.Message):
    text, kb = render_media_list("anime", 0)
    await message.answer(text, parse_mode="Markdown", reply_markup=kb)

@dp.callback_query(F.data.startswith("page_"))
async def page_cb(call: types.CallbackQuery):
    _, category, page_str = call.data.split("_", 2)
    text, kb = render_media_list(category, int(page_str))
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
    await call.message.delete()
    await call.answer()

@dp.callback_query(F.data.startswith("vote_"))
async def vote_cb(call: types.CallbackQuery):
    _, media_id_str, vote_str = call.data.split("_")
    media_id = int(media_id_str)
    vote_value = int(vote_str)  # 1 = like, 0 = dislike
    user_id = call.from_user.id

    cursor.execute("SELECT vote FROM media_votes WHERE user_id=? AND media_id=?", (user_id, media_id))
    existing = cursor.fetchone()

    if existing and existing[0] == vote_value:
        await call.answer("Siz allaqachon shu ovozni bergansiz.")
        return

    if existing:
        old_col = "likes" if existing[0] == 1 else "dislikes"
        cursor.execute(f"UPDATE media SET {old_col} = MAX({old_col} - 1, 0) WHERE id=?", (media_id,))
        cursor.execute("UPDATE media_votes SET vote=? WHERE user_id=? AND media_id=?", (vote_value, user_id, media_id))
    else:
        cursor.execute("INSERT INTO media_votes (user_id, media_id, vote) VALUES (?, ?, ?)", (user_id, media_id, vote_value))

    new_col = "likes" if vote_value == 1 else "dislikes"
    cursor.execute(f"UPDATE media SET {new_col} = {new_col} + 1 WHERE id=?", (media_id,))
    conn.commit()

    cursor.execute("SELECT likes, dislikes FROM media WHERE id=?", (media_id,))
    likes, dislikes = cursor.fetchone()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"👍 {likes or 0}", callback_data=f"vote_{media_id}_1"),
        InlineKeyboardButton(text=f"👎 {dislikes or 0}", callback_data=f"vote_{media_id}_0"),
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
    await deliver_media_by_code(message, message.from_user.id, code)
    await state.clear()

# --- PREMIUM BO'LIMI ---

@dp.message(F.text == "🌟 Premium", StateFilter(None))
async def premium_info(message: types.Message):
    user_id = message.from_user.id
    text = (
        "🌟 *Premium Kino va Seriallar*\n"
        "ℹ️ _Eksklyuziv premyera kinolar va HD sifatli seriallar faqat Premium a'zolar uchun!_\n"
        "ℹ️ _Premium a'zolarga majburiy kanal obunasi talab qilinmaydi!_\n\n"
        f"💰 *Narxi:* {get_premium_price(30)} so'm / 30 kun\n"
        f"👨‍💻 *Admin:* @{ADMIN_USERNAME}\n\n"
    )

    if is_premium_user(user_id):
        expire_str = get_expire_date(user_id)
        text += f"✅ *Siz Premium a'zosiz!*\n📅 Muddat tugaydi: *{expire_str}*\n\n"
        text += "🔒 *Premium kontent ro'yxati:*\n"
        cursor.execute("SELECT DISTINCT code, title, category FROM media WHERE is_premium=1 ORDER BY id DESC")
        p_items = cursor.fetchall()
        if p_items:
            for code, title, cat in p_items:
                icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(cat, "🎬")
                text += f"{icon} {title} — kod: `{code}`\n"
        else:
            text += "Hozircha premium kontent joylanmagan."
        await message.answer(text, parse_mode="Markdown")
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Premium so'rash", callback_data="req_premium")],
            [InlineKeyboardButton(text="👨‍💻 Admin bilan bog'lanish", url=f"https://t.me/{ADMIN_USERNAME}")]
        ])
        await message.answer(text, reply_markup=kb, parse_mode="Markdown")

@dp.message(F.text == "🎁 Referal dasturi")
async def referral_info(message: types.Message):
    user_id = message.from_user.id
    cursor.execute("SELECT balance FROM users WHERE user_id=?", (user_id,))
    row = cursor.fetchone()
    balance = row[0] if row and row[0] else 0

    cursor.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (user_id,))
    ref_count = cursor.fetchone()[0]

    link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}" if BOT_USERNAME else "⏳ Havola tayyorlanmoqda, birozdan so'ng qayta urinib ko'ring."

    text = (
        "🎁 ✦ *Referal Dasturi* ✦\n\n"
        f"👥 Har bir taklif qilingan do'stingiz uchun *{REFERRAL_BONUS:,} so'm* olasiz!\n\n"
        f"🔗 *Sizning havolangiz:*\n`{link}`\n\n"
        f"👤 Taklif qilinganlar: *{ref_count} kishi*\n"
        f"💰 Balansingiz: *{balance:,} so'm*"
    )
    await message.answer(text, parse_mode="Markdown")

@dp.callback_query(F.data == "req_premium")
async def req_premium_cb(call: types.CallbackQuery, state: FSMContext):
    card_number, card_holder = get_card_info()
    holder_line = f"\n👤 *Karta egasi:* {card_holder}" if card_holder else ""
    price = get_premium_price(30)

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

@dp.message(PaymentReceipt.waiting_for_receipt, F.photo)
async def receive_payment_receipt(message: types.Message, state: FSMContext):
    user = message.from_user
    uname = f"@{user.username}" if user.username else "username yo'q"
    sent_time = datetime.now().strftime("%d.%m.%Y %H:%M")
    kb_admin = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"approve_prem_{user.id}"),
            InlineKeyboardButton(text="❌ Rad etish", callback_data=f"reject_prem_{user.id}")
        ]
    ])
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
    expire = add_premium(target_id, PREMIUM_DAYS)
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
    await call.message.edit_text(f"❌ Foydalanuvchi `{target_id}` so'rovi rad etildi.", parse_mode="Markdown")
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
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("👨‍💻 Admin panelga xush kelibsiz!", reply_markup=admin_menu())

@dp.message(Command("bekor"), StateFilter("*"))
async def cancel_cmd(message: types.Message, state: FSMContext):
    await state.clear()
    is_admin_user = is_bot_admin(message.from_user.id)
    menu = admin_menu() if is_admin_user else main_menu(message.from_user.id)
    await message.answer("❌ Amal bekor qilindi.", reply_markup=menu)

@dp.message(F.text == "🏠 Bosh menyu", StateFilter("*"))
async def back_to_main(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Bosh menyu:", reply_markup=main_menu(message.from_user.id))

# --- PREMIUM BERISH (ADMIN) ---

@dp.message(F.text == "👥 Premium berish", StateFilter("*"))
async def admin_give_premium(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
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
async def admin_remove_premium(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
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
            expire = add_premium(target_id, PREMIUM_DAYS)
            expire_str = expire.strftime("%d.%m.%Y")
            await message.answer(
                f"✅ Foydalanuvchi `{target_id}` ga {PREMIUM_DAYS} kunlik Premium berildi.\n"
                f"📅 Tugash sanasi: *{expire_str}*",
                reply_markup=admin_menu(), parse_mode="Markdown"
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
            if is_premium_user(target_id):
                remove_premium(target_id)
                await message.answer(
                    f"✅ Foydalanuvchi `{target_id}` ning Premium obunasi bekor qilindi.",
                    reply_markup=admin_menu(), parse_mode="Markdown"
                )
                try:
                    await bot.send_message(
                        target_id,
                        "❌ Sizning Premium obunangiz admin tomonidan bekor qilindi."
                    )
                except Exception:
                    pass
            else:
                await message.answer(
                    f"⚠️ Foydalanuvchi `{target_id}` Premium a'zo emas.",
                    reply_markup=admin_menu(), parse_mode="Markdown"
                )
    except ValueError:
        await message.answer("❌ Noto'g'ri ID. Faqat raqam kiriting.", reply_markup=admin_menu())
    await state.clear()

# --- PREMIUM RO'YXATI (ADMIN) ---

@dp.message(F.text == "📊 Premium ro'yxati", StateFilter("*"))
async def list_premium_users(message: types.Message, state: FSMContext):
    await state.clear()
    if not is_bot_admin(message.from_user.id):
        return
    cursor.execute("SELECT user_id, expire_date FROM premium_users ORDER BY expire_date ASC")
    users = cursor.fetchall()
    if not users:
        await message.answer("Hozircha premium foydalanuvchilar yo'q.")
        return
    now = datetime.now()
    text = f"📊 *Premium foydalanuvchilar:* ({len(users)} ta)\n\n"
    for uid, expire_str in users:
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
    if not is_bot_admin(message.from_user.id):
        return

    cursor.execute("SELECT COUNT(*) FROM users")
    total_users = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM premium_users")
    total_premium = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(DISTINCT code) FROM media WHERE category='kino'")
    kino_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(DISTINCT code) FROM media WHERE category='serial'")
    serial_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(DISTINCT code) FROM media WHERE category='anime'")
    anime_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM channels")
    channels_count = cursor.fetchone()[0]

    cursor.execute("SELECT COALESCE(SUM(views), 0) FROM media")
    total_views = cursor.fetchone()[0]

    cursor.execute(
        "SELECT title, views FROM media WHERE views > 0 ORDER BY views DESC LIMIT 5"
    )
    top_media = cursor.fetchall()

    text = (
        "📊 ✦ *Bot Statistikasi* ✦\n\n"
        f"👥 Foydalanuvchilar: *{total_users:,}*\n"
        f"🌟 Premium a'zolar: *{total_premium:,}*\n"
        f"📢 Kanallar: *{channels_count:,}*\n\n"
        f"🎬 Kinolar: *{kino_count:,}*\n"
        f"📺 Seriallar: *{serial_count:,}*\n"
        f"⛩ Animelar: *{anime_count:,}*\n\n"
        f"👁 Jami ko'rishlar: *{total_views:,}*\n"
    )
    if top_media:
        text += "\n🔥 *Eng ko'p ko'rilganlar:*\n"
        for title, views in top_media:
            text += f"• {title} — 👁 {views:,}\n"

    await message.answer(text, parse_mode="Markdown")

@dp.message(F.text == "💰 Premium narxini o'zgartirish", StateFilter("*"))
async def start_price_change(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
        return
    await state.set_state(AdminPriceChange.waiting_for_price)
    await message.answer(
        f"💰 Hozirgi narx: *{get_premium_price(30)}* so'm\n\n"
        "Yangi narxni kiriting (masalan: 25000):",
        parse_mode="Markdown"
    )

@dp.message(AdminPriceChange.waiting_for_price)
async def finish_price_change(message: types.Message, state: FSMContext):
    new_price = message.text.strip().replace(" ", "")
    if not new_price.isdigit():
        await message.answer("❌ Iltimos faqat raqam kiriting (masalan: 25000).")
        return
    formatted = f"{int(new_price):,}"
    set_premium_price(formatted, 30)
    await state.clear()
    await message.answer(
        f"✅ Premium narxi *{formatted} so'm* qilib o'zgartirildi.",
        reply_markup=admin_menu(), parse_mode="Markdown"
    )

# --- KARTA RAQAMINI O'ZGARTIRISH (ADMIN) ---

@dp.message(F.text == "💳 Karta raqamini o'zgartirish", StateFilter("*"))
async def start_card_change(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    card_number, card_holder = get_card_info()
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
    set_card_info(card_number, card_holder)
    await state.clear()
    await message.answer(
        f"✅ Karta ma'lumotlari yangilandi!\n\n"
        f"💳 `{card_number}`\n"
        f"👤 {card_holder}",
        parse_mode="Markdown",
        reply_markup=admin_menu()
    )

# --- ADMINLARNI BOSHQARISH (FAQAT ASOSIY ADMIN) ---

@dp.message(F.text == "👨‍💼 Adminlar", StateFilter("*"))
async def admins_panel(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    admins = get_admins_list()
    text = "👨‍💼 *Adminlar ro'yxati:*\n\n"
    text += f"👑 Asosiy admin: `{ADMIN_ID}`\n\n"
    if admins:
        for uid, uname, added_at in admins:
            uname_part = f"@{uname}" if uname else "username yo'q"
            text += f"🔹 `{uid}` — {uname_part} ({added_at})\n"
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
    if new_id == ADMIN_ID or is_bot_admin(new_id):
        await message.answer("⚠️ Bu foydalanuvchi allaqachon admin.")
        await state.clear()
        return
    try:
        chat = await bot.get_chat(new_id)
        uname = chat.username or ""
    except Exception:
        uname = ""
    add_admin(new_id, uname)
    await state.clear()
    await message.answer(f"✅ `{new_id}` endi admin!", parse_mode="Markdown", reply_markup=admin_menu())
    try:
        await bot.send_message(new_id, "🎉 Sizga bot admin huquqi berildi! /admin buyrug'ini yuboring.")
    except Exception:
        pass

@dp.callback_query(F.data == "remove_admin_start")
async def remove_admin_start(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("⛔ Faqat asosiy admin admin olib tashlay oladi.", show_alert=True)
        return
    admins = get_admins_list()
    if not admins:
        await call.answer("Qo'shimcha adminlar yo'q.", show_alert=True)
        return
    kb_rows = []
    for uid, uname, _ in admins:
        label = f"@{uname}" if uname else str(uid)
        kb_rows.append([InlineKeyboardButton(text=f"❌ {label}", callback_data=f"rm_admin_{uid}")])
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
    remove_admin(target_id)
    await call.message.answer(f"✅ `{target_id}` admin huquqidan olib tashlandi.", parse_mode="Markdown")
    await call.answer()
    try:
        await bot.send_message(target_id, "ℹ️ Sizning bot admin huquqingiz olib tashlandi.")
    except Exception:
        pass

# --- BARCHAGA XABAR YUBORISH (BROADCAST) ---

@dp.message(F.text == "📣 Xabar yuborish", StateFilter("*"))
async def start_broadcast(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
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
        await message.answer("❌ Bekor qilindi.", reply_markup=admin_menu())
        return

    await state.clear()
    cursor.execute("SELECT user_id FROM users")
    all_user_ids = [row[0] for row in cursor.fetchall()]

    await message.answer(f"⏳ {len(all_user_ids)} ta foydalanuvchiga yuborilmoqda...")

    success, failed = 0, 0
    for uid in all_user_ids:
        try:
            await message.copy_to(chat_id=uid)
            success += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # Telegram limitiga tegib ketmaslik uchun

    await message.answer(
        f"✅ Xabar yuborildi!\n\n"
        f"✅ Yetib bordi: {success} ta\n"
        f"❌ Yetib bormadi: {failed} ta",
        reply_markup=admin_menu()
    )

# --- MEDIA QO'SHISH ---

@dp.message(F.text == "➕ Kino/Serial/Anime qo'shish", StateFilter("*"))
async def start_add_media(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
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
        code = str(random.randint(100, 9999))
        cursor.execute("SELECT id FROM media WHERE code=?", (code,))
        while cursor.fetchone():
            code = str(random.randint(100, 9999))
        await state.update_data(code=code)
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="🌐 Oddiy (Ochiq)"), KeyboardButton(text="🌟 Premium")]],
            resize_keyboard=True
        )
        await state.set_state(MediaUpload.is_premium)
        await message.answer(f"✅ Generatsiya qilingan kod: *{code}*\n\nKino turini tanlang:", reply_markup=kb, parse_mode="Markdown")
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
    await message.answer(f"Kod: *{code}*\n\nKino turini tanlang:", reply_markup=kb, parse_mode="Markdown")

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

    cursor.execute(
        "INSERT INTO media (code, title, category, file_id, part, is_premium) VALUES (?, ?, ?, ?, ?, ?)",
        (data["code"], data["title"], data["category"], message.video.file_id, current_part, data["is_premium"])
    )
    conn.commit()

    if current_part < total_parts:
        next_part = current_part + 1
        await state.update_data(current_part=next_part)
        await message.answer(f"✅ {current_part}-qism saqlandi. {next_part}-qism videoni yuboring:")
    else:
        cat_icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(data["category"], "🎬")
        status_str = "🌟 Premium" if data["is_premium"] else "🌐 Oddiy"
        await message.answer(
            f"🎉 Barcha *{total_parts}* ta qism saqlandi!\n\n"
            f"{cat_icon} *{data['title']}*\n"
            f"🔑 Kod: `{data['code']}`\n"
            f"📌 Turi: {status_str}",
            reply_markup=admin_menu(), parse_mode="Markdown"
        )
        await state.clear()

# --- MEDIA O'CHIRISH ---

@dp.message(F.text == "🗑 Kino/Serial/Anime o'chirish", StateFilter("*"))
async def delete_media_start(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    cursor.execute("SELECT DISTINCT code, title, category, is_premium FROM media ORDER BY category, id DESC")
    items = cursor.fetchall()
    if not items:
        await message.answer("Hozircha hech qanday kontent yo'q.")
        return
    text = "🗑 *O'chirish uchun kodni yuboring:*\n\n"
    for code, title, cat, is_prem in items:
        icon = {"kino": "🎬", "serial": "📺", "anime": "⛩"}.get(cat, "🎬")
        prem = " 🌟" if is_prem else ""
        text += f"{icon}{prem} {title} — `{code}`\n"
    await message.answer(text, parse_mode="Markdown")
    await state.set_state(AdminDeleteMedia.waiting_for_code)

@dp.message(AdminDeleteMedia.waiting_for_code)
async def delete_media_finish(message: types.Message, state: FSMContext):
    code = message.text.strip()
    cursor.execute("SELECT title FROM media WHERE code=? LIMIT 1", (code,))
    row = cursor.fetchone()
    if not row:
        await message.answer("❌ Bunday kod topilmadi.")
        await state.clear()
        return
    cursor.execute("DELETE FROM media WHERE code=?", (code,))
    conn.commit()
    await message.answer(
        f"✅ *{row[0]}* (kod: `{code}`) o'chirildi.",
        reply_markup=admin_menu(), parse_mode="Markdown"
    )
    await state.clear()

# --- KANAL QO'SHISH ---

@dp.message(F.text == "📢 Kanal qo'shish", StateFilter("*"))
async def add_channel_start(message: types.Message, state: FSMContext):
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminChannel.waiting_for_id)
    await message.answer(
        "📢 *Yangi kanal qo'shish*\n\n"
        "1️⃣ Kanalning *ID* raqamini yuboring.\n"
        "Masalan: `-1001234567890`\n\n"
        "💡 ID'ni bilmasangiz, kanalga istalgan xabarni forward qiling — "
        "@userinfobot shu ID'ni ko'rsatib beradi.\n\n"
        "❗️ Botni kanalga *admin* qilib qo'shishni unutmang.",
        parse_mode="Markdown"
    )

@dp.message(AdminChannel.waiting_for_id)
async def add_channel_get_id(message: types.Message, state: FSMContext):
    ch_id = message.text.strip()
    if not ch_id.lstrip("-").isdigit():
        await message.answer("❌ ID faqat raqamlardan iborat bo'lishi kerak. Masalan: `-1001234567890`", parse_mode="Markdown")
        return
    await state.update_data(ch_id=ch_id)
    await state.set_state(AdminChannel.waiting_for_username)
    await message.answer(
        "2️⃣ Endi kanal *username*'ini yuboring.\n"
        "Masalan: `@mychannel`\n\n"
        "Agar kanalda username bo'lmasa (maxfiy kanal), `yo'q` deb yozing.",
        parse_mode="Markdown"
    )

@dp.message(AdminChannel.waiting_for_username)
async def add_channel_get_username(message: types.Message, state: FSMContext):
    raw = message.text.strip()
    username = None if raw.lower() in ("yo'q", "yoq", "-", "yo`q") else raw
    if username and not username.startswith("@"):
        username = "@" + username
    await state.update_data(username=username)
    await state.set_state(AdminChannel.waiting_for_link)
    await message.answer(
        "3️⃣ Endi kanalga *qo'shilish havolasi (link)*ni yuboring.\n"
        "Masalan: `https://t.me/mychannel` yoki `https://t.me/+abcXYZ`\n\n"
        "Agar username orqali link avtomatik yasalishini xohlasangiz, `yo'q` deb yozing.",
        parse_mode="Markdown"
    )

@dp.message(AdminChannel.waiting_for_link)
async def add_channel_finish(message: types.Message, state: FSMContext):
    data = await state.get_data()
    ch_id = data["ch_id"]
    username = data.get("username")
    raw_link = message.text.strip()

    if raw_link.lower() in ("yo'q", "yoq", "-", "yo`q"):
        link = f"https://t.me/{username.lstrip('@')}" if username else ""
    else:
        link = raw_link

    # Bot orqali kanal nomini olishga urinib ko'rish
    try:
        chat = await bot.get_chat(int(ch_id))
        title = chat.title or (username or str(ch_id))
    except Exception:
        title = username or str(ch_id)

    try:
        cursor.execute(
            "INSERT INTO channels (channel_id, title, link) VALUES (?, ?, ?)",
            (ch_id, title, link)
        )
        conn.commit()
        display_link = link if link else "_(yo'q)_"
        display_username = username if username else "_(yo'q)_"
        await message.answer(
            f"✅ Kanal qo'shildi!\n\n"
            f"📢 *{title}*\n"
            f"🆔 `{ch_id}`\n"
            f"👤 {display_username}\n"
            f"🔗 {display_link}",
            parse_mode="Markdown",
            reply_markup=admin_menu()
        )
    except Exception:
        await message.answer("❌ Xatolik yuz berdi. Qaytadan urinib ko'ring.", reply_markup=admin_menu())
    await state.clear()

# --- KANAL O'CHIRISH ---

@dp.message(F.text == "🗑 Kanal o'chirish", StateFilter("*"))
async def list_del_channels(message: types.Message, state: FSMContext):
    await state.clear()
    if not is_bot_admin(message.from_user.id):
        return
    cursor.execute("SELECT id, title, channel_id FROM channels")
    channels = cursor.fetchall()
    if not channels:
        await message.answer("Kanallar mavjud emas.")
        return
    buttons = [
        [InlineKeyboardButton(text=f"❌ {title} ({ch_id})", callback_data=f"del_ch_{cid}")]
        for cid, title, ch_id in channels
    ]
    await message.answer(
        "O'chirmoqchi bo'lgan kanalingizni tanlang:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )

@dp.callback_query(F.data.startswith("del_ch_"))
async def delete_channel_cb(call: types.CallbackQuery):
    if not is_bot_admin(call.from_user.id):
        return
    ch_db_id = call.data.split("_")[2]
    cursor.execute("SELECT title FROM channels WHERE id=?", (ch_db_id,))
    row = cursor.fetchone()
    cursor.execute("DELETE FROM channels WHERE id=?", (ch_db_id,))
    conn.commit()
    name = row[0] if row else "Kanal"
    await call.message.edit_text(f"✅ *{name}* o'chirildi.", parse_mode="Markdown")

# --- KANALLAR RO'YXATI ---

@dp.message(F.text == "📋 Kanallar ro'yxati", StateFilter("*"))
async def list_channels(message: types.Message):
    if not is_bot_admin(message.from_user.id):
        return
    cursor.execute("SELECT channel_id, title, link FROM channels")
    channels = cursor.fetchall()
    if not channels:
        await message.answer("Hozircha kanallar yo'q.")
        return
    text = "📋 *Majburiy obuna kanallari:*\n\n"
    for ch_id, title, link in channels:
        text += f"📢 {title} — {ch_id}\n🔗 {link}\n\n"
    await message.answer(text, parse_mode="Markdown")

# --- MAIN ---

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

async def set_commands():
    # Barcha foydalanuvchilar uchun ko'rinadigan buyruqlar (/admin yo'q)
    user_commands = [
        types.BotCommand(command="start",   description="🏠 Botni boshlash / Bosh menyu"),
        types.BotCommand(command="kino",    description="🎬 Kinolar ro'yxati"),
        types.BotCommand(command="serial",  description="📺 Seriallar ro'yxati"),
        types.BotCommand(command="anime",   description="⛩ Anime va Multfilmlar"),
        types.BotCommand(command="search",  description="🔍 Kod orqali qidirish"),
        types.BotCommand(command="premium", description="🌟 Premium bo'lim"),
    ]
    # Admin uchun qo'shimcha buyruqlar
    admin_commands = user_commands + [
        types.BotCommand(command="admin",   description="👨‍💻 Admin panel"),
    ]
    await bot.set_my_commands(user_commands)
    await bot.set_my_commands(
        admin_commands,
        scope=types.BotCommandScopeChat(chat_id=ADMIN_ID)
    )

async def run_bot():
    """Botni ishga tushiradi. Agar polling to'xtab qolsa (masalan internet
    uzilishi, Telegram serveridagi vaqtinchalik nosozlik), 5 soniyadan keyin
    avtomatik qayta urinadi — jarayon o'zi hech qachon to'liq o'lmaydi."""
    global BOT_USERNAME
    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username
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

    # Fon vazifa — premium muddatlarini tekshirish
    asyncio.create_task(premium_checker())
    # Fon vazifa — bazani avtomatik zaxiralash (har 24 soatda)
    asyncio.create_task(backup_scheduler())

    while True:
        try:
            logging.info("Bot ishga tushmoqda (polling)...")
            await dp.start_polling(bot)
        except Exception as e:
            logging.error(f"Polling to'xtadi, xato: {e}. 5 soniyadan keyin qayta urinaladi...")
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(run_bot())

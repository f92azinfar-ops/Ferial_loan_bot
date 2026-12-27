#!/usr/bin/env python3
"""
ربات تلگرام یادآوری اقساط شخصی
- ثبت قسط یک‌بارمصرف یا ماهیانه
- تاریخ شمسی و میلادی
- یادآوری ۰، ۱، ۳ یا ۷ روز قبل (و روز سررسید ساعت ۹ صبح)
- دیتابیس SQLite (بدون نیاز به سرور دیتابیس)
اجرا:  TOKEN=توکن_از_بات_فادر python bot.py
"""

import asyncio
import os
import re
import sqlite3
import calendar
from datetime import date, timedelta, datetime, time
from zoneinfo import ZoneInfo

import jdatetime
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

TEHRAN = ZoneInfo("Asia/Tehran")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "installments.db")

TITLE, AMOUNT, DATE, REPEAT, REMIND = range(5)


# ---------------- دیتابیس ----------------

def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS installments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL,
                next_due TEXT NOT NULL,
                repeat_type TEXT NOT NULL DEFAULT 'monthly',
                remind_days INTEGER NOT NULL DEFAULT 1,
                is_active INTEGER NOT NULL DEFAULT 1,
                last_payment TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        # مهاجرت دیتابیس‌های قدیمی (مثل دیتابیس فعلی روی Render)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(installments)")]
        if "last_payment" not in cols:
            conn.execute("ALTER TABLE installments ADD COLUMN last_payment TEXT")
        conn.commit()


def add_installment(user_id, title, amount, due, repeat_type, remind_days, last_payment=None):
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO installments (user_id,title,amount,next_due,repeat_type,remind_days,last_payment,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, title, amount, due.isoformat(), repeat_type, remind_days, last_payment,
             datetime.now(TEHRAN).isoformat()),
        )
        conn.commit()
        return cur.lastrowid


def get_active(user_id):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM installments WHERE user_id=? AND is_active=1 ORDER BY next_due ASC",
            (user_id,),
        ).fetchall()


def get_one(inst_id, user_id):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM installments WHERE id=? AND user_id=?", (inst_id, user_id)
        ).fetchone()


def delete_installment(inst_id, user_id):
    with connect() as conn:
        conn.execute("DELETE FROM installments WHERE id=? AND user_id=?", (inst_id, user_id))
        conn.commit()



# وام‌های پیش‌فرض فریال — اگر دیتابیس خالی بود خودکار ثبت می‌شوند
# (نام وام، روز سررسید ماهانه شمسی، مبلغ تومان، آخرین پرداخت)
DEFAULT_LOANS = [
    ("وام سپه", 21, 4_975_000, "شهریور ۱۴۰۵"),
    ("وام صادرات", 16, 17_400_000, "آبان ۱۴۰۵"),
    ("وام ایران زمین", 7, 27_100_000, "شهریور ۱۴۰۵"),
    ("وام ملل", 14, 15_400_000, "شهریور ۱۴۰۵"),
    ("قسط دانشگاه", 16, 1_370_000, "مرداد ۱۴۰۵"),
    ("وام کارآفرین", 13, 4_970_000, "آذر ۱۴۰۵"),
    ("وام بلو", 13, 7_900_000, "آذر ۱۴۰۵"),
    ("وام رسالت", 6, 13_000_000, "پرداختی نداشته (شروع از آبان ۱۴۰۵)"),
]

SHAMSI_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
                 "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]


def shamsi_month_label(greg_d: date) -> str:
    jd = jdatetime.date.fromgregorian(day=greg_d.day, month=greg_d.month, year=greg_d.year)
    fa_year = str(jd.year).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return f"{SHAMSI_MONTHS[jd.month - 1]} {fa_year}"


def last_payment_text(row) -> str:
    try:
        v = row["last_payment"]
    except Exception:
        v = None
    return v if v else "پرداختی ثبت نشده"


def backfill_last_payments():
    """برای رکوردهای قدیمی که ستون last_payment ندارند، از روی اسم وام پر می‌کند."""
    mapping = {title: last for title, _day, _amt, last in DEFAULT_LOANS}
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, title, last_payment FROM installments WHERE last_payment IS NULL OR last_payment=''"
        ).fetchall()
        for r in rows:
            if r["title"] in mapping:
                conn.execute("UPDATE installments SET last_payment=? WHERE id=?",
                             (mapping[r["title"]], r["id"]))
        conn.commit()


def _next_shamsi_due_greg(day):
    now = datetime.now(TEHRAN)
    today = jdatetime.date.fromgregorian(day=now.day, month=now.month, year=now.year)
    y, m = today.year, today.month
    first = jdatetime.date(y, m, 1)
    nxt_first = jdatetime.date(y + 1, 1, 1) if m == 12 else jdatetime.date(y, m + 1, 1)
    cand = jdatetime.date(y, m, min(day, (nxt_first - first).days))
    if cand <= today:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        f2 = jdatetime.date(ny, nm, 1)
        nf2 = jdatetime.date(ny + 1, 1, 1) if nm == 12 else jdatetime.date(ny, nm + 1, 1)
        cand = jdatetime.date(ny, nm, min(day, (nf2 - f2).days))
    return cand.togregorian()


def seed_default_loans_if_empty():
    with connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM installments").fetchone()[0]
    if n:
        return
    for title, day, amount, last in DEFAULT_LOANS:
        add_installment(0, title, amount, _next_shamsi_due_greg(day), "monthly", 1, last_payment=last)
    print("وام‌های پیش‌فرض ثبت شدند.")


def add_one_month(d: date) -> date:
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def add_one_shamsi_month(d: date) -> date:
    """یک ماه شمسی جلوتر، با حفظ روز ماه شمسی (مثلاً ۲۱ام -> ۲۱ام ماه بعد)."""
    jd = jdatetime.date.fromgregorian(day=d.day, month=d.month, year=d.year)
    y, m, day = jd.year, jd.month, jd.day
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    # طول ماه شمسی مقصد
    first = jdatetime.date(ny, nm, 1)
    if nm == 12:
        nxt_first = jdatetime.date(ny + 1, 1, 1)
    else:
        nxt_first = jdatetime.date(ny, nm + 1, 1)
    month_len = (nxt_first - first).days
    return jdatetime.date(ny, nm, min(day, month_len)).togregorian()


def claim_seeded(user_id):
    """وام‌های از پیش ثبت‌شده (user_id=0) را به اولین کاربری که /start بزند وصل می‌کند."""
    with connect() as conn:
        cur = conn.execute("UPDATE installments SET user_id=? WHERE user_id=0", (user_id,))
        conn.commit()
        return cur.rowcount



MONTH_TO_NUM = {name: i + 1 for i, name in enumerate(
    ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
     "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"])}


def _fa_digits(text: str) -> str:
    table = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
    return text.translate(table)


def parse_last_payment_label(text):
    """از روی «شهریور ۱۴۰۵» ماه و سال شمسی را برمی‌گرداند (یا None)."""
    if not text:
        return None
    t = _fa_digits(str(text))
    month = None
    for name, num in MONTH_TO_NUM.items():
        if name in t:
            month = num
            break
    if month is None:
        return None
    import re as _re
    m = _re.search(r"(1[3-4]\d{2})", t)
    year = int(m.group(1)) if m else 1405
    return year, month


def next_month_label(year, month):
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    fa_year = str(ny).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return f"{SHAMSI_MONTHS[nm - 1]} {fa_year}", ny, nm


def shamsi_to_greg(year, month, day) -> date:
    first = jdatetime.date(year, month, 1)
    nxt = jdatetime.date(year + 1, 1, 1) if month == 12 else jdatetime.date(year, month + 1, 1)
    month_len = (nxt - first).days
    return jdatetime.date(year, month, min(day, month_len)).togregorian()


def advance_last_payment(row, due_greg: date) -> str:
    """آخرین پرداخت = یک ماه بعد از آخرین پرداختِ قبلی (نه ماهِ سررسید جلوتر).

    مثال: قبلی «شهریور ۱۴۰۵» -> پرداخت بعدی «مهر ۱۴۰۵»، حتی اگر سررسید
    فعلی در دیتابیس دی باشد. برای وام بدون پرداخت قبلی، ماهِ سررسید ملاک است.
    """
    prev = None
    try:
        prev = row["last_payment"]
    except Exception:
        prev = None
    parsed = parse_last_payment_label(prev)
    if parsed and "پرداختی نداشته" not in str(prev):
        label, _y, _m = next_month_label(*parsed)
        return label
    return shamsi_month_label(due_greg)


def correct_default_loans_once():
    """اصلاح یک‌باره (نسخه ۵): سررسید بعدی = ماه بعد از آخرین پرداخت.

    مبلغ‌های ثبت‌شده مبلغ یک قسط‌اند و عقب‌افتادگی‌ها پرداخت‌شده فرض نمی‌شوند.
    این تابع فقط یک بار اجرا می‌شود (با فلگ در جدول meta) تا پرداخت‌های بعدی پاک نشوند.
    """
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        done = conn.execute("SELECT value FROM meta WHERE key='v5_month_logic'").fetchone()
        if done:
            return
        seed = {title: (day, last) for title, day, _amt, last in DEFAULT_LOANS}
        rows = conn.execute(
            "SELECT id, title FROM installments WHERE is_active=1").fetchall()
        for r in rows:
            if r["title"] not in seed:
                continue
            day, last = seed[r["title"]]
            parsed = parse_last_payment_label(last)
            if not parsed:
                continue
            if "پرداختی نداشته" in last:
                ty, tm = parsed  # رسالت: اولین سررسید همان ماه شروع (آبان) است
            else:
                _lbl, ty, tm = next_month_label(*parsed)
            due = shamsi_to_greg(ty, tm, day)
            conn.execute(
                "UPDATE installments SET last_payment=?, next_due=? WHERE id=?",
                (last, due.isoformat(), r["id"]))
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('v5_month_logic','1')")
        conn.commit()
    print("اصلاح سررسید وام‌ها بر اساس آخرین پرداخت انجام شد.")


def mark_paid(inst_id, user_id):
    """پرداخت این قسط: ماهیانه‌ها سررسید بعدی، یک‌بارمصرف‌ها غیرفعال می‌شوند."""
    row = get_one(inst_id, user_id)
    if row is None:
        return None
    due = date.fromisoformat(row["next_due"])
    paid_label = advance_last_payment(row, due)
    if row["repeat_type"] == "monthly":
        nxt = add_one_shamsi_month(due)
        with connect() as conn:
            conn.execute("UPDATE installments SET next_due=?, last_payment=? WHERE id=?",
                         (nxt.isoformat(), paid_label, inst_id))
            conn.commit()
        return nxt
    with connect() as conn:
        conn.execute("UPDATE installments SET is_active=0, last_payment=? WHERE id=?",
                     (paid_label, inst_id))
        conn.commit()
    return None


def due_reminders():
    """قسط‌هایی که امروز باید یادآوری شوند (بر اساس remind_days)."""
    today = datetime.now(TEHRAN).date()
    out = []
    with connect() as conn:
        rows = conn.execute("SELECT * FROM installments WHERE is_active=1").fetchall()
    for r in rows:
        due = date.fromisoformat(r["next_due"])
        if due == today + timedelta(days=r["remind_days"]) or due <= today:
            out.append((r, due, (due - today).days))
    return out


# ---------------- ابزار تاریخ و مبلغ ----------------

def parse_date(text: str):
    """پذیرش: 1405/10/05 (شمسی) یا 2026-12-26 (میلادی) یا امروز/فردا"""
    text = text.strip().replace("-", "/")
    if text == "امروز":
        return datetime.now(TEHRAN).date()
    if text == "فردا":
        return datetime.now(TEHRAN).date() + timedelta(days=1)
    parts = text.split("/")
    if len(parts) != 3:
        raise ValueError("قالب تاریخ درست نیست")
    y, m, d = (int(p) for p in parts)
    if y > 1700:  # میلادی
        return date(y, m, d)
    return jdatetime.date(y, m, d).togregorian()


def to_shamsi(iso_date: str) -> str:
    g = date.fromisoformat(iso_date)
    return jdatetime.date.fromgregorian(day=g.day, month=g.month, year=g.year).strftime("%Y/%m/%d")


def fmt_amount(n: int) -> str:
    return f"{n:,}"


def parse_amount(text: str) -> int:
    digits = re.sub(r"[^0-9]", "", text)
    if not digits:
        raise ValueError("مبلغ درست نیست")
    return int(digits)


MAIN_MENU = [
    [InlineKeyboardButton("➕ افزودن قسط", callback_data="menu:add")],
    [InlineKeyboardButton("📋 لیست اقساط", callback_data="menu:list")],
]


async def show_menu(update: Update, text="یکی از گزینه‌ها رو انتخاب کن:"):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    await msg.reply_text(text, reply_markup=InlineKeyboardMarkup(MAIN_MENU))


# ---------------- دستورهای پایه ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    claim_seeded(update.effective_user.id)
    await update.message.reply_text(
        "سلام 👋\nمن ربات شخصی یادآوری اقساط تو هستم.\n\n"
        "قسط‌هات رو ثبت کن؛ من سر وقت و قبل از سررسید بهت یادآوری می‌کنم.\n"
        "برای شروع روی «افزودن قسط» بزن.",
        reply_markup=InlineKeyboardMarkup(MAIN_MENU),
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("عملیات لغو شد.", reply_markup=InlineKeyboardMarkup(MAIN_MENU))
    return ConversationHandler.END


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "دستورها:\n/start شروع\n/add افزودن قسط جدید\n/list لیست اقساط\n/cancel لغو\n\n"
        "تاریخ رو می‌تونی شمسی بنویسی، مثلاً 1405/10/05\nیا میلادی، مثلاً 2026-12-26"
    )


# ---------------- افزودن قسط (گفت‌وگو) ----------------

async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    target = update.callback_query.message if update.callback_query else update.effective_message
    if update.callback_query:
        await update.callback_query.answer()
    await target.reply_text("اسم قسط چیه؟\nمثلاً: قسط موبایل، اجاره، وام ...")
    return TITLE


async def got_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["title"] = update.message.text.strip()[:60]
    await update.message.reply_text("مبلغ قسط چقدره؟ (به تومان، فقط عدد بنویس)")
    return AMOUNT


async def got_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        amount = parse_amount(update.message.text)
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("مبلغ درست نیست. فقط عدد بنویس، مثلاً: 2500000")
        return AMOUNT
    context.user_data["amount"] = amount
    await update.message.reply_text(
        "تاریخ سررسید چیه؟\nشمسی: 1405/10/05\nمیلادی: 2026-12-26\nیا بنویس: امروز / فردا"
    )
    return DATE


async def got_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        due = parse_date(update.message.text)
    except Exception:
        await update.message.reply_text("تاریخ رو درست نفهمیدم. مثلاً بنویس: 1405/10/05")
        return DATE
    if due < datetime.now(TEHRAN).date():
        await update.message.reply_text("این تاریخ گذشته‌ست. یک تاریخ آینده بنویس:")
        return DATE
    context.user_data["due"] = due
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔁 ماهیانه تکرار شود", callback_data="rep:monthly")],
        [InlineKeyboardButton("📌 فقط همین یک بار", callback_data="rep:once")],
    ])
    await update.message.reply_text("این قسط چطور باشه؟", reply_markup=kb)
    return REPEAT


async def got_repeat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["repeat"] = q.data.split(":", 1)[1]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("همان روز سررسید", callback_data="rem:0")],
        [InlineKeyboardButton("۱ روز قبل", callback_data="rem:1")],
        [InlineKeyboardButton("۳ روز قبل", callback_data="rem:3")],
        [InlineKeyboardButton("۷ روز قبل", callback_data="rem:7")],
    ])
    await q.edit_message_text("کی یادآوری کنم؟", reply_markup=kb)
    return REMIND


async def got_remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    remind = int(q.data.split(":", 1)[1])
    d = context.user_data
    inst_id = add_installment(
        update.effective_user.id, d["title"], d["amount"], d["due"], d["repeat"], remind
    )
    await q.edit_message_text(
        f"✅ قسط ثبت شد (شماره {inst_id})\n\n"
        f"📌 {d['title']}\n"
        f"💰 مبلغ: {fmt_amount(d['amount'])} تومان\n"
        f"📅 سررسید: {to_shamsi(d['due'].isoformat())}\n"
        f"🔔 یادآوری: {remind} روز قبل + روز سررسید",
        reply_markup=InlineKeyboardMarkup(MAIN_MENU),
    )
    context.user_data.clear()
    return ConversationHandler.END


# ---------------- لیست / پرداخت / حذف ----------------

def installment_keyboard(row):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ پرداخت کردم", callback_data=f"paid:{row['id']}")],
        [InlineKeyboardButton("🗑 حذف", callback_data=f"del:{row['id']}")],
    ])


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_active(update.effective_user.id)
    target = update.callback_query.message if update.callback_query else update.effective_message
    if update.callback_query:
        await update.callback_query.answer()
    if not rows:
        await target.reply_text("هنوز قسطی نداری. با «افزودن قسط» اولین قسطت رو ثبت کن 👇",
                                 reply_markup=InlineKeyboardMarkup(MAIN_MENU))
        return
    await target.reply_text("📋 اقساط فعال تو (به ترتیب سررسید):")
    for r in rows:
        kind = "ماهیانه 🔁" if r["repeat_type"] == "monthly" else "یک‌بارمصرف 📌"
        days = (date.fromisoformat(r["next_due"]) - datetime.now(TEHRAN).date()).days
        when = "امروز!" if days == 0 else f"{days} روز دیگه" if days > 0 else f"{-days} روز گذشته"
        await target.reply_text(
            f"📌 {r['title']}\n💰 {fmt_amount(r['amount'])} تومان\n"
            f"💳 آخرین پرداخت: {last_payment_text(r)}\n"
            f"📅 سررسید بعدی: {to_shamsi(r['next_due'])} ({when})\n🔁 {kind}",
            reply_markup=installment_keyboard(r),
        )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action, _, val = q.data.partition(":")
    uid = update.effective_user.id
    if action == "menu" and val == "list":
        return await list_cmd(update, context)
    if action == "paid":
        nxt = mark_paid(int(val), uid)
        updated = get_one(int(val), uid)
        last_txt = f"\n💳 آخرین پرداخت: {last_payment_text(updated)}" if updated else ""
        text = ("✅ ثبت شد. سررسید بعدی: " + to_shamsi(nxt.isoformat()) if nxt else "✅ پرداخت ثبت شد و قسط بسته شد.") + last_txt
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(MAIN_MENU))
    elif action == "del":
        row = get_one(int(val), uid)
        delete_installment(int(val), uid)
        name = row["title"] if row else "قسط"
        await q.edit_message_text(f"🗑 «{name}» حذف شد.", reply_markup=InlineKeyboardMarkup(MAIN_MENU))


# ---------------- یادآوری خودکار ----------------

async def daily_reminders(context: ContextTypes.DEFAULT_TYPE):
    for row, due, days_left in due_reminders():
        if days_left == 0:
            when = "امروز سررسیده!"
        elif days_left < 0:
            when = f"{-days_left} روز گذشته (عقب‌افتاده)"
        else:
            when = f"{days_left} روز تا سررسید مونده"
        try:
            await context.bot.send_message(
                chat_id=row["user_id"],
                text=f"⏰ یادآوری قسط\n\n📌 {row['title']}\n💰 مبلغ: {fmt_amount(row['amount'])} تومان\n"
                     f"💳 آخرین پرداخت: {last_payment_text(row)}\n"
                     f"📅 سررسید: {to_shamsi(row['next_due'])} — {when}",
                reply_markup=installment_keyboard(row),
            )
        except Exception as e:  # کاربر ربات را بلاک کرده و... مهم نیست
            print("reminder failed:", e)


# ---------------- اجرا ----------------


def start_health_server():
    """سرور کوچک سلامت برای Render؛ اگر PORT ست شده باشد اجرا می‌شود."""
    port = os.getenv("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    threading.Thread(
        target=lambda: HTTPServer(("0.0.0.0", int(port)), H).serve_forever(),
        daemon=True,
    ).start()
    print(f"health server on port {port}")


async def run_bot():
    token = os.getenv("TOKEN") or os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("توکن رو تنظیم کن:  TOKEN=... python bot.py")
    init_db()
    seed_default_loans_if_empty()
    backfill_last_payments()
    correct_default_loans_once()
    start_health_server()

    app = (
        Application.builder()
        .token(token)
        .connect_timeout(60)
        .read_timeout(60)
        .build()
    )

    app.job_queue.run_daily(daily_reminders, time=time(9, 0, tzinfo=TEHRAN), name="daily_reminders")

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("add", add_start),
            CallbackQueryHandler(add_start, pattern=r"^menu:add$"),
        ],
        states={
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_amount)],
            DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_date)],
            REPEAT: [CallbackQueryHandler(got_repeat, pattern=r"^rep:")],
            REMIND: [CallbackQueryHandler(got_remind, pattern=r"^rem:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button_handler))

    async with app:
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        print("ربات در حال اجراست...", flush=True)
        try:
            await asyncio.Event().wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await app.updater.stop()
            await app.stop()


def main():
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()

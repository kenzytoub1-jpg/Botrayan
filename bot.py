"""
بوت شحن: موبيليس / جيزي / أوريدو أوتوماتيك (OneClickDz API)، واتصالات الجزائر يدوي.
pip install "python-telegram-bot>=21,<23" httpx python-dotenv
متغيرات البيئة:
  BOT_TOKEN  ADMIN_IDS (أو ADMIN_ID / ADMIN_ID_2...)  ALLOWED_IDS  API_KEY
  اختيارية للبقاء شغالاً على Render: KEEP_ALIVE_URL  PING_INTERVAL (بالثواني، الافتراضي 600)
"""
import asyncio
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import sqlite3
import uuid

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, ReplyKeyboardMarkup, Update
from telegram.error import Conflict
from telegram.ext import (
    Application, ApplicationHandlerStop, TypeHandler, CallbackQueryHandler,
    CommandHandler, ConversationHandler, MessageHandler, filters
)

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]


def parse_ids(env_names):
    """يقرأ آيديات مفصولة بفاصلة أو فاصلة منقوطة أو فراغ."""
    ids = set()
    for name in env_names:
        raw = os.getenv(name, "")
        for x in re.split(r"[\s,;]+", raw.strip()):
            if x:
                ids.add(int(x))
    return ids


admin_vars = [
    k for k in os.environ
    if k in ("ADMIN_ID", "ADMIN_IDS") or re.fullmatch(r"ADMIN_ID_\d+", k)
]
ADMIN_IDS = parse_ids(admin_vars)
if not ADMIN_IDS:
    raise RuntimeError("لازم تحط على الأقل آيدي واحد في ADMIN_IDS أو ADMIN_ID")
ALLOWED = ADMIN_IDS | parse_ids(["ALLOWED_IDS"])

API_KEY = os.environ["API_KEY"]
BASE = "https://api.oneclickdz.com/v3/mobile"

OPERATORS = {
    "Djezzy": ("جيزي", r"07\d{8}"),
    "Ooredoo": ("أوريدو", r"05\d{8}"),
    "Mobilis": ("موبيليس", r"06\d{8}"),
    "AT": ("اتصالات الجزائر", r"0[234]\d{7}"),
}
NUMBER, AMOUNT = range(2)
WAIT_PERSON = 10

# Persistent database path: Render/Railway can set DB_PATH to their mounted volume.
DB_PATH = os.getenv(
    "DB_PATH",
    os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "orders_api.db")
)
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA busy_timeout=30000")

db.execute("""CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT UNIQUE, user_id INTEGER,
    operator TEXT, number TEXT, amount INTEGER, plan TEXT, proof TEXT UNIQUE,
    status TEXT DEFAULT 'pending')""")
db.commit()


def db_lock_placeholder():
    # SQLite connection is shared by the bot handlers.
    return None


async def notify_admins(bot, text, reply_markup=None):
    """يبعث إشعار لكل الأدمن (يتجاهل إذا واحد منهم ما دارش /start أو دار بلوك)."""
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=reply_markup)
        except Exception as e:
            logging.warning("ما قدرش نبعث للأدمن %s: %s", aid, e)


async def api(method, path, **kw):
    """يرجع (كود HTTP, JSON) أو (None, {}) إذا ما كانش رد مفهوم."""
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.request(
                method, BASE + path,
                headers={"X-Access-Token": API_KEY}, **kw
            )
        return r.status_code, r.json()
    except (httpx.HTTPError, ValueError):
        return None, {}


def move(oid, new, *old):
    """تغيير الحالة مرة وحدة برك (يمنع الضغط المزدوج)."""
    marks = ",".join("?" * len(old))
    with db:
        return db.execute(
            f"UPDATE orders SET status=? WHERE id=? AND status IN ({marks})",
            (new, oid, *old)
        ).rowcount == 1


def buttons(oid, status):
    if status == "pending":
        return Kb([[Btn("🔁 نفذ", callback_data=f"a:pay:{oid}"),
                    Btn("❌ ألغي", callback_data=f"a:no:{oid}")]])
    if status == "sending":
        return Kb([[Btn("🔄 تحقق من الحالة", callback_data=f"a:check:{oid}")]])
    if status == "manual":
        return Kb([[Btn("📲 تم الشحن", callback_data=f"a:done:{oid}")]])
    return None


db.execute("""CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, balance INTEGER DEFAULT 0,
    debt INTEGER DEFAULT 0, profit INTEGER DEFAULT 0)""")
db.commit()

SUPPORT = os.getenv("SUPPORT", "تواصل مع الإدارة")
GUIDE = (
    "📘 دليل الاستعمال\n\n"
    "فليكسي عادي: رقم*مبلغ  (07XXXXXXXX*100)\n"
    "فاتورة: رقم**مبلغ  (07XXXXXXXX**100)\n"
    "ولا ابعث الرقم وحدو ومن بعد المبلغ.\n\n"
    "من بعد اضغط ✅ أكد.\n"
    "تابع طلبك من: 🔎 حالة طلبي\n/cancel للإلغاء"
)


def wallet(uid):
    with db:
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    return db.execute(
        "SELECT balance,debt,profit FROM users WHERE id=?", (uid,)
    ).fetchone()


def menu(uid):
    bal, debt, profit = wallet(uid)
    rows = [
        ["🎉 عروض", "🎁 بطاقات وألعاب"],
        [f"رصيد : {bal} دج", f"ديون : {debt} دج"],
        ["🔎 حالة طلبي", "📅 سجل التحويلات"],
        ["🧑 حسابك"],
        ["📗 دليل الاستخدام"]
    ]
    if uid in ADMIN_IDS:
        rows.append(["➕ إضافة شخص", "👥 الأشخاص"])
        rows.append(["💰 رصيد المزود"])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


async def home(update, ctx):
    uid = update.effective_user.id
    await update.message.reply_text("القائمة الرئيسية", reply_markup=menu(uid))


async def on_menu(update, ctx):
    uid, t = update.effective_user.id, update.message.text
    reply = "القائمة الرئيسية"
    if t == "🎉 عروض":
        reply = os.getenv("OFFERS", "ما كاين حتى عرض حالياً.")
    elif t == "🔎 حالة طلبي":
        row = db.execute(
            "SELECT id,number,amount,status FROM orders WHERE user_id=? "
            "ORDER BY id DESC LIMIT 1", (uid,)
        ).fetchone()
        names = {
            "pending": "ما تأكدش بعد ⏳", "sending": "الشحن جاري 🔄",
            "manual": "قيد التنفيذ 🔄", "done": "تم ✅",
            "rejected": "ملغى ❌", "refunded": "فشل ❌"
        }
        reply = (
            f"طلب #{row[0]}\n{row[1]} | {row[2]} دج\n{names[row[3]]}"
            if row else "ما عندك حتى طلب."
        )
    elif t == "🎁 بطاقات وألعاب":
        reply = "البطاقات قريباً ⏳"
    elif t == "📅 سجل التحويلات":
        rows = db.execute(
            "SELECT id,number,amount,status FROM orders WHERE user_id=? "
            "ORDER BY id DESC LIMIT 10", (uid,)
        ).fetchall()
        reply = "\n".join(
            f"#{i} | {n} | {a} دج | {st}" for i, n, a, st in rows
        ) or "ما كاين والو."
    elif t == "🧑 حسابك":
        reply = f"الآيدي: {uid}\nالاسم: {update.effective_user.full_name}"
    elif t == "📗 دليل الاستخدام":
        reply = GUIDE
    await update.message.reply_text(reply, reply_markup=menu(uid))


async def add(update, ctx):
    """الأدمن: /add آيدي balance|debt مبلغ."""
    try:
        uid, field, value = ctx.args
        uid, value = int(uid), int(value)
        if field not in ("balance", "debt"):
            raise ValueError
    except ValueError:
        await update.message.reply_text("/add ID balance|debt AMOUNT")
        return
    wallet(uid)
    with db:
        db.execute(
            f"UPDATE users SET {field}={field}+? WHERE id=?", (value, uid)
        )
    await update.message.reply_text(f"تم ✅ (رصيد، ديون): {wallet(uid)[:2]}")


async def get_number(update, ctx):
    number = update.message.text.replace(" ", "")
    op = next((
        k for k, (_, pattern) in OPERATORS.items()
        if re.fullmatch(pattern, number, re.ASCII)
    ), None)
    if not op:
        await update.message.reply_text(
            "الرقم غلط، عاود: (07 جيزي، 05 أوريدو، 06 موبيليس)"
        )
        return NUMBER
    plan, low, high = None, 100, 10000
    if op != "AT":
        _, body = await api("GET", "/plans")
        found = next((
            p for p in body.get("data", {}).get("dynamicPlans", [])
            if p["operator"] == op and p["code"].startswith("PREPAID_")
            and p["isEnabled"]
        ), None)
        if not found:
            await update.message.reply_text(
                f"{OPERATORS[op][0]}: الخدمة غير متوفرة حالياً."
            )
            return ConversationHandler.END
        plan = found["code"]
        low, high = int(found["min_amount"]), int(found["max_amount"])
    ctx.user_data.update(op=op, number=number, plan=plan, low=low, high=high)
    await update.message.reply_text(
        f"{OPERATORS[op][0]} ✅\nالمبلغ؟ ({low} - {high} دج)"
    )
    return AMOUNT


async def quick(update, ctx):
    """رقم*مبلغ = فليكسي عادي، رقم**مبلغ = فاتورة."""
    match = re.fullmatch(
        r"(0[567]\d{8})(\*{1,2})(\d+)",
        update.message.text.strip(), re.ASCII
    )
    if not match:
        await update.message.reply_text("الصيغة غير صحيحة. مثال: 07XXXXXXXX*100")
        return ConversationHandler.END
    number, stars, amount = match.groups()
    op = next(
        k for k, (_, p) in OPERATORS.items() if re.fullmatch(p, number)
    )
    prefix = "PREPAID_" if stars == "*" else "FACTURE_"
    _, body = await api("GET", "/plans")
    plan = next((
        p for p in body.get("data", {}).get("dynamicPlans", [])
        if p["operator"] == op and p["code"].startswith(prefix)
        and p["isEnabled"]
    ), None)
    if not plan:
        await update.message.reply_text("الخدمة غير متوفرة حالياً.")
        return ConversationHandler.END
    low, high = int(plan["min_amount"]), int(plan["max_amount"])
    if not low <= int(amount) <= high:
        await update.message.reply_text(
            f"المبلغ لازم يكون بين {low} و {high} دج."
        )
        return ConversationHandler.END
    ctx.user_data.clear()
    ctx.user_data.update(
        op=op, number=number, plan=plan["code"], amount=int(amount)
    )
    return await ask_payment(update, ctx)


async def ask_payment(update, ctx):
    """يطلب تأكيد قبل ما ينقص من رصيدك."""
    d, uid = ctx.user_data, update.effective_user.id
    key = (uid, d["number"], d["amount"])
    if db.execute(
        "SELECT 1 FROM orders WHERE user_id=? AND number=? AND amount=? "
        "AND status='sending'", key
    ).fetchone():
        await update.message.reply_text(
            "نفس الشحنة مازال جارية، شوف 🔎 حالة طلبي."
        )
        return ConversationHandler.END
    with db:
        db.execute(
            "UPDATE orders SET status='rejected' WHERE user_id=? AND number=? "
            "AND amount=? AND status='pending'", key
        )
        oid = db.execute(
            "INSERT INTO orders(ref,user_id,operator,number,amount,plan) "
            "VALUES(?,?,?,?,?,?)",
            (uuid.uuid4().hex, uid, d["op"], d["number"], d["amount"], d["plan"])
        ).lastrowid
    kind = "فاتورة" if (d["plan"] or "").startswith("FACTURE_") else "شحن"
    await update.message.reply_text(
        f"{OPERATORS[d['op']][0]} ({kind})\n{d['number']}\n"
        f"{d['amount']} دج\nصحيح؟",
        reply_markup=Kb([[
            Btn("✅ أكد", callback_data=f"u:ok:{oid}"),
            Btn("❌ إلغاء", callback_data=f"u:no:{oid}")
        ]])
    )
    return ConversationHandler.END


async def confirm(update, ctx):
    q = update.callback_query
    await q.answer()
    _, action, oid = q.data.split(":")
    oid, uid = int(oid), q.from_user.id
    row = db.execute(
        "SELECT operator,number,amount FROM orders WHERE id=? AND user_id=?",
        (oid, uid)
    ).fetchone()
    if not row:
        return
    op, number, amount = row
    new = "rejected" if action == "no" else (
        "manual" if op == "AT" else "sending"
    )
    if not move(oid, new, "pending"):
        return
    await q.edit_message_reply_markup(None)
    if new == "rejected":
        await tell(ctx.bot, oid, "تلغى ❌")
        return
    await tell(ctx.bot, oid, "الشحن قيد التنفيذ ⏳")
    info = (
        f"طلب #{oid}\n{op} {number}\n{amount} دج\n"
        f"من: {q.from_user.full_name} ({uid})"
    )
    await notify_admins(ctx.bot, info, reply_markup=buttons(oid, new))
    if new == "sending":
        ctx.application.create_task(send(ctx.bot, oid))


db.execute("""CREATE TABLE IF NOT EXISTS clients(
    code INTEGER PRIMARY KEY AUTOINCREMENT, id INTEGER UNIQUE, name TEXT)""")
db.commit()


async def members(update, ctx):
    """للأدمن: Add ID#الاسم | Del كود | .."""
    t = update.message.text.strip()
    if t == "..":
        rows = db.execute(
            "SELECT c.code, c.name, COALESCE(u.balance,0), COALESCE(u.debt,0) "
            "FROM clients c LEFT JOIN users u ON u.id=c.id ORDER BY c.code"
        ).fetchall()
        reply = "\n".join(
            f"{c} : {n} : {b} دج : دين {d} دج"
            for c, n, b, d in rows[:80]
        ) or "ما كاين حتى واحد. Add ID#الاسم"
    elif t[:3].lower() == "add":
        uid, name = t[3:].strip().split("#", 1)
        uid, name = int(uid), name.strip()[:30]
        with db:
            db.execute(
                "INSERT INTO clients(id,name) VALUES(?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name",
                (uid, name)
            )
        wallet(uid)
        code = db.execute(
            "SELECT code FROM clients WHERE id=?", (uid,)
        ).fetchone()[0]
        reply = f"تمت الإضافة ✅ {name}\nالكود: {code}"
    else:
        with db:
            done = db.execute(
                "DELETE FROM clients WHERE code=?", (int(t[3:]),)
            ).rowcount
        reply = "تحذف ✅" if done else "الكود ما كانش."
    await update.message.reply_text(reply)


async def ask_person(update, ctx):
    await update.message.reply_text("اكتب ID ومن بعد الاسم:\n3738383838 lex")
    return WAIT_PERSON


async def save_person(update, ctx):
    try:
        uid, name = update.message.text.split(maxsplit=1)
        uid, name = int(uid), name.strip()[:30]
    except (ValueError, TypeError):
        await update.message.reply_text("الصيغة غير صحيحة. أرسل ID ثم الاسم.")
        return WAIT_PERSON
    with db:
        db.execute(
            "INSERT INTO clients(id,name) VALUES(?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name",
            (uid, name)
        )
    wallet(uid)
    code = db.execute(
        "SELECT code FROM clients WHERE id=?", (uid,)
    ).fetchone()[0]
    await update.message.reply_text(
        f"تمت الإضافة ✅ {name}\nالكود: {code}",
        reply_markup=menu(update.effective_user.id)
    )
    return ConversationHandler.END


def people_keys():
    rows = db.execute(
        "SELECT code,name FROM clients ORDER BY code LIMIT 80"
    ).fetchall()
    return Kb([
        [Btn(f"❌ {c} : {n}", callback_data=f"m:del:{c}")]
        for c, n in rows
    ])


async def show_people(update, ctx):
    keys = people_keys()
    text = "اضغط على شخص باش تنحيه:" if keys.inline_keyboard else "ما كاين حتى واحد."
    await update.message.reply_text(text, reply_markup=keys)


async def delete_person(update, ctx):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        return await q.answer("ممنوع", show_alert=True)
    code = int(q.data.split(":")[2])
    if ctx.user_data.get("del") != code:
        ctx.user_data["del"] = code
        return await q.answer("عاود اضغط باش تأكد الحذف", show_alert=True)
    with db:
        db.execute("DELETE FROM clients WHERE code=?", (code,))
    ctx.user_data.pop("del", None)
    await q.answer("تحذف ✅")
    await q.edit_message_reply_markup(people_keys())


async def gate(update, ctx):
    """يوقف أي واحد ماشي مصرح ليه."""
    user = update.effective_user
    if user and (
        user.id in ALLOWED or db.execute(
            "SELECT 1 FROM clients WHERE id=?", (user.id,)
        ).fetchone()
    ):
        return
    if update.effective_message and user:
        await update.effective_message.reply_text(
            f"غير مصرح ⛔\nID: {user.id}"
        )
    raise ApplicationHandlerStop


def real_id(n):
    """كود الشخص -> ID تيليجرام."""
    row = db.execute("SELECT id FROM clients WHERE code=?", (n,)).fetchone()
    return row[0] if row else n


async def dealer(update, ctx):
    """أوامر الأدمن: S+ID#مبلغ، S-، C+ | #ID | .."""
    t = update.message.text.strip()
    if t.startswith("#"):
        row = db.execute(
            "SELECT balance,debt FROM users WHERE id=?",
            (real_id(int(t[1:])),)
        ).fetchone()
        reply = f"رصيد {row[0]} | دين {row[1]}" if row else "الزبون ما كانش."
    else:
        cmd, rest = t[:2].lower(), t[2:]
        uid, value = map(int, rest.split("#"))
        uid = real_id(uid)
        field = "balance" if cmd[0] == "s" else "debt"
        change = value if cmd in ("s+", "c+") else -value
        if not db.execute(
            "SELECT 1 FROM users WHERE id=?", (uid,)
        ).fetchone():
            reply = "الزبون ما كانش، لازم يبعث /start."
        else:
            with db:
                done = db.execute(
                    f"UPDATE users SET {field}={field}+? "
                    f"WHERE id=? AND {field}+?>=0",
                    (change, uid, change)
                ).rowcount
            bal, debt, _ = wallet(uid)
            reply = (
                f"{'تم ✅' if done else 'المبلغ أكبر من الموجود ❌'}\n"
                f"رصيد {bal} | دين {debt}"
            )
    await update.message.reply_text(reply)


async def get_amount(update, ctx):
    d, text = ctx.user_data, update.message.text.strip()
    if not text.isdecimal() or not d["low"] <= int(text) <= d["high"]:
        await update.message.reply_text("المبلغ غير مقبول، عاود:")
        return AMOUNT
    d["amount"] = int(text)
    return await ask_payment(update, ctx)


async def tell(bot, oid, text):
    row = db.execute(
        "SELECT user_id FROM orders WHERE id=?", (oid,)
    ).fetchone()
    if not row:
        return
    try:
        await bot.send_message(row[0], f"طلب #{oid}: {text}")
    except Exception as e:
        logging.warning("ما قدرش نبعث للزبون %s: %s", row[0], e)


async def check(bot, oid):
    """يسقسي المزود ويرجع الحالة الجديدة تاع الطلب."""
    ref = db.execute(
        "SELECT ref FROM orders WHERE id=?", (oid,)
    ).fetchone()[0]
    code, body = await api("GET", f"/check-ref/{ref}")
    status = body.get("data", {}).get("status")
    if status == "FULFILLED" and move(oid, "done", "sending"):
        await tell(bot, oid, "تم الشحن ✅")
    elif status == "REFUNDED" and move(oid, "refunded", "sending"):
        await tell(bot, oid, "فشل الشحن ❌")
        await notify_admins(bot, f"طلب #{oid} فشل عند المزود.")
    elif code == 404 and body.get("error", {}).get("code") == "NOT_FOUND":
        move(oid, "pending", "sending")
    return db.execute(
        "SELECT status FROM orders WHERE id=?", (oid,)
    ).fetchone()[0]


async def send(bot, oid):
    ref, number, amount, plan = db.execute(
        "SELECT ref,number,amount,plan FROM orders WHERE id=?", (oid,)
    ).fetchone()
    _, body = await api("POST", "/send", json={
        "plan_code": plan, "MSSIDN": number,
        "amount": amount, "ref": ref
    })
    error = body.get("error", {}).get("code")
    if error in ("ERR_VALIDATION", "INSUFFICIENT_BALANCE"):
        move(oid, "pending", "sending")
        await notify_admins(
            bot, f"طلب #{oid} ما تبعثش: {error}",
            reply_markup=buttons(oid, "pending")
        )
        return
    # نجاح أو رد مجهول: نسقسيو برك، ما نعاودوش نبعثو.
    status = "sending"
    for _ in range(12):
        await asyncio.sleep(5)
        status = await check(bot, oid)
        if status != "sending":
            break
    if status in ("sending", "pending"):
        await notify_admins(
            bot, f"طلب #{oid} مازال ما تأكدش ⚠️",
            reply_markup=buttons(oid, status)
        )


async def admin(update, ctx):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        return await q.answer("ممنوع", show_alert=True)
    _, action, oid = q.data.split(":")
    oid = int(oid)
    row = db.execute(
        "SELECT operator, status FROM orders WHERE id=?", (oid,)
    ).fetchone()
    if not row:
        return await q.answer("الطلب غير موجود", show_alert=True)
    op, current = row
    if action == "no":
        if move(oid, "rejected", "pending"):
            await q.answer("تم الإلغاء")
            await q.edit_message_reply_markup(None)
            await tell(ctx.bot, oid, "تلغى الطلب ❌")
        else:
            await q.answer(f"تم التعامل مع الطلب مسبقاً ({current})", show_alert=True)
            try:
                await q.edit_message_reply_markup(buttons(oid, current))
            except Exception:
                pass
    elif action == "pay":
        new = "manual" if op == "AT" else "sending"
        if move(oid, new, "pending"):
            await q.answer("جاري التنفيذ")
            await q.edit_message_reply_markup(buttons(oid, new))
            await tell(ctx.bot, oid, "الشحن قيد التنفيذ ⏳")
            if new == "sending":
                ctx.application.create_task(send(ctx.bot, oid))
        else:
            await q.answer(f"تم التعامل مع الطلب مسبقاً ({current})", show_alert=True)
            try:
                await q.edit_message_reply_markup(buttons(oid, current))
            except Exception:
                pass
    elif action == "done":
        if move(oid, "done", "manual"):
            await q.answer("تم التأكيد")
            await q.edit_message_reply_markup(None)
            await tell(ctx.bot, oid, "تم الشحن ✅")
        else:
            await q.answer(f"تم التعامل مع الطلب مسبقاً ({current})", show_alert=True)
            try:
                await q.edit_message_reply_markup(buttons(oid, current))
            except Exception:
                pass
    elif action == "check":
        await q.answer()
        status = await check(ctx.bot, oid)
        await ctx.bot.send_message(
            q.from_user.id, f"طلب #{oid}: {status}",
            reply_markup=buttons(oid, status)
        )


async def balance(update, ctx):
    """للأدمن فقط: يعرض رصيدك عند المزود مع زر ثابت."""
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        return
    text = "ما قدرتش نجيب الرصيد ⚠️"
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(
                "https://api.oneclickdz.com/v3/account/balance",
                headers={"X-Access-Token": API_KEY}
            )
        body = r.json()
        if body.get("success"):
            text = f"💰 الرصيد: {body['data']['balance']} دج"
    except (httpx.HTTPError, ValueError):
        pass
    await update.message.reply_text(text, reply_markup=menu(uid))


async def cancel(update, ctx):
    ctx.user_data.clear()
    await update.message.reply_text("تلغى.")
    return ConversationHandler.END


async def on_error(update, ctx):
    if isinstance(ctx.error, Conflict):
        logging.warning("تعارض مؤقت: كاين نسختين شغالين فنفس الوقت (إعادة نشر؟).")
    else:
        logging.error("خطأ غير متوقع: %s", ctx.error)


class Ping(BaseHTTPRequestHandler):
    """صفحة صحّة باش Web Service يلقى port مفتوح ويستقبل Ping."""
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()

    def log_message(self, format, *args):
        # يخفّف السبام في Logs تاع Render
        pass


def start_keep_alive():
    """يدير Ping للرابط الخارجي تاع Render باش ما يرقدش البوت."""
    url = (
        os.getenv("KEEP_ALIVE_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")
    if not url:
        logging.info("ما كاينش KEEP_ALIVE_URL أو RENDER_EXTERNAL_URL، الـ Ping الذاتي متوقف.")
        return
    try:
        interval = max(60, int(os.getenv("PING_INTERVAL", "600")))
    except ValueError:
        interval = 600
    ping_url = url if url.endswith("/health") else f"{url}/health"

    def loop():
        time.sleep(20)
        with httpx.Client(timeout=15) as c:
            while True:
                try:
                    r = c.get(ping_url)
                    logging.info("Keep-alive ping %s -> %s", ping_url, r.status_code)
                except Exception as e:
                    logging.warning("فشل الـ keep-alive ping: %s", e)
                time.sleep(interval)

    threading.Thread(target=loop, daemon=True).start()
    logging.info("Keep-alive مفعّل كل %s ثانية على %s", interval, ping_url)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if os.getenv("PORT"):
        server = ThreadingHTTPServer(
            ("0.0.0.0", int(os.environ["PORT"])), Ping
        )
        threading.Thread(
            target=server.serve_forever, daemon=True
        ).start()
    start_keep_alive()

    logging.info("البوت راه يبدا...")
    app = Application.builder().token(TOKEN).build()
    app.add_error_handler(on_error)
    text_filter = filters.TEXT & ~filters.COMMAND

    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CallbackQueryHandler(confirm, pattern="^u:"))
    app.add_handler(CallbackQueryHandler(delete_person, pattern="^m:del:"))

    admin_only = filters.User(user_id=ADMIN_IDS)
    app.add_handler(MessageHandler(
        admin_only & filters.Text(["👥 الأشخاص"]), show_people
    ))
    add_button = MessageHandler(
        admin_only & filters.Text(["➕ إضافة شخص"]), ask_person
    )
    app.add_handler(ConversationHandler(
        entry_points=[add_button],
        states={
            WAIT_PERSON: [MessageHandler(
                admin_only & filters.Regex(r"^[1-9]\d{3,14}\s+\S.*$"),
                save_person
            )]
        },
        fallbacks=[add_button, CommandHandler("cancel", cancel)]
    ))

    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(MessageHandler(
        admin_only & filters.Text(["💰 رصيد المزود"]),
        balance
    ))
    app.add_handler(CommandHandler("start", home))
    app.add_handler(CommandHandler(
        "add", add, filters=admin_only
    ))
    app.add_handler(MessageHandler(
        filters.Regex(
            r"^(🎉 عروض|🔎 حالة طلبي|🎁 بطاقات وألعاب|📅 سجل التحويلات|"
            r"🧑 حسابك|📗 دليل الاستخدام)$|^(رصيد|ديون) : -?\d+ دج$"
        ),
        on_menu
    ))
    app.add_handler(MessageHandler(
        admin_only & filters.Regex(
            r"^([Ss][+-]|[Cc]\+|[Vv]\+)\d{1,15}#\d{1,7}$|^#\d{1,15}$"
        ),
        dealer
    ))
    app.add_handler(MessageHandler(
        admin_only & filters.Regex(
            r"^(?i:add)\s*\d{4,15}#.+$|^(?i:del)\s*\d{1,6}$|^\.\.$"
        ),
        members
    ))

    fast = MessageHandler(
        filters.Regex(r"^\s*0[567]\d{8}\*{1,2}\d{1,6}\s*$"), quick
    )
    charge = MessageHandler(
        filters.Regex(r"^\s*0[2-7][\d ]{7,14}$"), get_number
    )
    app.add_handler(ConversationHandler(
        entry_points=[fast, charge],
        states={
            NUMBER: [MessageHandler(text_filter, get_number)],
            AMOUNT: [MessageHandler(text_filter, get_amount)]
        },
        fallbacks=[fast, charge, CommandHandler("cancel", cancel)]
    ))
    app.add_handler(CallbackQueryHandler(admin, pattern="^a:"))
    app.run_polling(bootstrap_retries=-1, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

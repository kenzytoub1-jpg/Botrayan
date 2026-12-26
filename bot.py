"""
بوت شحن: موبيليس / جيزي / أوريدو أوتوماتيك (OneClickDz API)، واتصالات الجزائر يدوي.
pip install "python-telegram-bot>=21,<23" httpx
متغيرات البيئة: BOT_TOKEN  ADMIN_ID  PAY_INFO  API_KEY  (ابدا بمفتاح sandbox)
"""
import asyncio
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import sqlite3
import uuid

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, ReplyKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ConversationHandler, MessageHandler, filters)

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
PAY_INFO = os.environ["PAY_INFO"]
API_KEY = os.environ["API_KEY"]
BASE = "https://api.oneclickdz.com/v3/mobile"

OPERATORS = {
    "Djezzy": ("جيزي", r"07\d{8}"),
    "Ooredoo": ("أوريدو", r"05\d{8}"),
    "Mobilis": ("موبيليس", r"06\d{8}"),
    "AT": ("اتصالات الجزائر", r"0[234]\d{7}"),
}
NUMBER, AMOUNT, PROOF = range(3)

db = sqlite3.connect(os.path.join(
    os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "orders_api.db"))
db.execute("""CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT UNIQUE, user_id INTEGER,
    operator TEXT, number TEXT, amount INTEGER, plan TEXT, proof TEXT UNIQUE,
    status TEXT DEFAULT 'pending')""")
db.commit()


async def api(method, path, **kw):
    """يرجع (كود HTTP, JSON) أو (None, {}) إذا ما كانش رد مفهوم"""
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.request(method, BASE + path,
                                headers={"X-Access-Token": API_KEY}, **kw)
        return r.status_code, r.json()
    except (httpx.HTTPError, ValueError):
        return None, {}


def move(oid, new, *old):
    """تغيير الحالة مرة وحدة برك (يمنع الضغط المزدوج)"""
    marks = ",".join("?" * len(old))
    with db:
        return db.execute(f"UPDATE orders SET status=? WHERE id=? AND status IN ({marks})",
                          (new, oid, *old)).rowcount == 1


def buttons(oid, status):
    if status == "pending":
        return Kb([[Btn("✅ الدراهم وصلت", callback_data=f"a:pay:{oid}"),
                    Btn("❌ رفض", callback_data=f"a:no:{oid}")]])
    if status == "sending":
        return Kb([[Btn("🔄 تحقق من الحالة", callback_data=f"a:check:{oid}")]])
    if status == "manual":
        return Kb([[Btn("📲 تم الشحن", callback_data=f"a:done:{oid}")]])
    return None


db.execute("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,
    balance INTEGER DEFAULT 0, debt INTEGER DEFAULT 0, profit INTEGER DEFAULT 0)""")
db.commit()
SUPPORT = os.getenv("SUPPORT", "تواصل مع الإدارة")
GUIDE = (
    "📘 دليل الاستعمال\n\n"
    "فليكسي عادي: رقم*مبلغ  (07XXXXXXXX*100)\n"
    "فاتورة: رقم**مبلغ  (07XXXXXXXX**100)\n"
    "ولا ابعث الرقم وحدو ومن بعد المبلغ.\n\n"
    "من بعد خلّص وابعث صورة الوصل.\n"
    "تابع طلبك من: 🔎 حالة طلبي\n/cancel للإلغاء")


def wallet(uid):
    with db:
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    return db.execute("SELECT balance,debt,profit FROM users WHERE id=?", (uid,)).fetchone()


def menu(uid):
    bal, debt, profit = wallet(uid)
    rows = [["🎉 عروض", "🎁 بطاقات وألعاب"],
            [f"رصيد : {bal} دج", f"ديون : {debt} دج"],
            ["🔎 حالة طلبي", "📅 سجل التحويلات"],
            ["🧑 حسابك"],
            ["📗 دليل الاستخدام"]]
    if uid == ADMIN_ID:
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
        row = db.execute("SELECT id,number,amount,status FROM orders WHERE user_id=?"
                         " ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
        names = {"pending": "ننتظرو تأكيد الخلاص ⏳", "sending": "الشحن جاري 🔄",
                 "manual": "قيد التنفيذ 🔄", "done": "تم ✅",
                 "rejected": "مرفوض ❌", "refunded": "فشل، ترجيع الدراهم ↩️"}
        reply = (f"طلب #{row[0]}\n{row[1]} | {row[2]} دج\n{names[row[3]]}"
                 if row else "ما عندك حتى طلب.")
    elif t == "🎁 بطاقات وألعاب":
        reply = "البطاقات قريباً ⏳"
    elif t == "📅 سجل التحويلات":
        rows = db.execute("SELECT id,number,amount,status FROM orders WHERE user_id=?"
                          " ORDER BY id DESC LIMIT 10", (uid,)).fetchall()
        reply = "\n".join(f"#{i} | {n} | {a} دج | {st}" for i, n, a, st in rows) or "ما كاين والو."
    elif t == "🧑 حسابك":
        reply = f"الآيدي: {uid}\nالاسم: {update.effective_user.full_name}"
    elif t == "📗 دليل الاستخدام":
        reply = GUIDE
    await update.message.reply_text(reply, reply_markup=menu(uid))


async def add(update, ctx):
    """الأدمن: /add آيدي balance|debt مبلغ"""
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
        db.execute(f"UPDATE users SET {field}={field}+? WHERE id=?", (value, uid))
    await update.message.reply_text(f"تم ✅ (رصيد، ديون): {wallet(uid)[:2]}")


async def get_number(update, ctx):
    number = update.message.text.replace(" ", "")
    op = next((k for k, (_, pattern) in OPERATORS.items()
               if re.fullmatch(pattern, number, re.ASCII)), None)
    if not op:
        await update.message.reply_text("الرقم غلط، عاود: (07 جيزي، 05 أوريدو، 06 موبيليس)")
        return NUMBER
    plan, low, high = None, 100, 10000
    if op != "AT":
        _, body = await api("GET", "/plans")
        found = next((p for p in body.get("data", {}).get("dynamicPlans", [])
                      if p["operator"] == op and p["code"].startswith("PREPAID_")
                      and p["isEnabled"]), None)
        if not found:
            await update.message.reply_text(f"{OPERATORS[op][0]}: الخدمة غير متوفرة حالياً.")
            return ConversationHandler.END
        plan, low, high = found["code"], int(found["min_amount"]), int(found["max_amount"])
    ctx.user_data.update(op=op, number=number, plan=plan, low=low, high=high)
    await update.message.reply_text(f"{OPERATORS[op][0]} ✅\nالمبلغ؟ ({low} - {high} دج)")
    return AMOUNT


async def quick(update, ctx):
    """رقم*مبلغ = فليكسي عادي ، رقم**مبلغ = فاتورة"""
    number, stars, amount = re.fullmatch(
        r"(0[567]\d{8})(\*{1,2})(\d+)", update.message.text.strip(), re.ASCII).groups()
    op = next(k for k, (_, p) in OPERATORS.items() if re.fullmatch(p, number))
    prefix = "PREPAID_" if stars == "*" else "FACTURE_"
    _, body = await api("GET", "/plans")
    plan = next((p for p in body.get("data", {}).get("dynamicPlans", [])
                 if p["operator"] == op and p["code"].startswith(prefix)
                 and p["isEnabled"]), None)
    if not plan:
        await update.message.reply_text("الخدمة غير متوفرة حالياً.")
        return ConversationHandler.END
    low, high = int(plan["min_amount"]), int(plan["max_amount"])
    if not low <= int(amount) <= high:
        await update.message.reply_text(f"المبلغ لازم يكون بين {low} و {high} دج.")
        return ConversationHandler.END
    ctx.user_data.clear()
    ctx.user_data.update(op=op, number=number, plan=plan["code"], amount=int(amount))
    return await ask_payment(update, ctx)


async def ask_payment(update, ctx):
    d = ctx.user_data
    kind = "فاتورة" if (d["plan"] or "").startswith("FACTURE_") else "شحن"
    await update.message.reply_text(
        f"{OPERATORS[d['op']][0]} ({kind})\nالرقم: {d['number']}\nالمبلغ: {d['amount']} دج\n\n"
        f"خلّص هنا:\n{PAY_INFO}\n\nوابعث صورة الوصل. /cancel للإلغاء")
    return PROOF


async def dealer(update, ctx):
    """أوامر الأدمن: S+ID#مبلغ  s-  c+  v+  |  #ID  |  .."""
    t = update.message.text.strip()
    if t == "..":
        rows = db.execute("SELECT id,balance,debt FROM users ORDER BY id LIMIT 50").fetchall()
        reply = "\n".join(f"{i} | رصيد {b} | دين {d}" for i, b, d in rows) or "ما كاين زبائن."
    elif t.startswith("#"):
        row = db.execute("SELECT balance,debt FROM users WHERE id=?", (t[1:],)).fetchone()
        reply = f"رصيد {row[0]} | دين {row[1]}" if row else "الزبون ما كانش."
    else:
        cmd, rest = t[:2].lower(), t[2:]
        uid, value = map(int, rest.split("#"))
        field = "balance" if cmd[0] == "s" else "debt"
        change = value if cmd in ("s+", "c+") else -value
        if not db.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            reply = "الزبون ما كانش، لازم يبعث /start."
        else:
            with db:
                done = db.execute(
                    f"UPDATE users SET {field}={field}+? WHERE id=? AND {field}+?>=0",
                    (change, uid, change)).rowcount
            bal, debt, _ = wallet(uid)
            reply = f"{'تم ✅' if done else 'المبلغ أكبر من الموجود ❌'}\nرصيد {bal} | دين {debt}"
    await update.message.reply_text(reply)


async def get_amount(update, ctx):
    d, text = ctx.user_data, update.message.text.strip()
    if not text.isdecimal() or not d["low"] <= int(text) <= d["high"]:
        await update.message.reply_text("المبلغ غير مقبول، عاود:")
        return AMOUNT
    d["amount"] = int(text)
    return await ask_payment(update, ctx)


async def get_proof(update, ctx):
    d, photo = ctx.user_data, update.message.photo[-1]
    try:
        with db:
            oid = db.execute(
                "INSERT INTO orders(ref,user_id,operator,number,amount,plan,proof)"
                " VALUES(?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, update.effective_user.id, d["op"], d["number"],
                 d["amount"], d["plan"], photo.file_unique_id)).lastrowid
    except sqlite3.IntegrityError:
        await update.message.reply_text("هذا الوصل تبعث من قبل ❌")
        return PROOF
    await ctx.bot.send_photo(
        ADMIN_ID, photo.file_id, reply_markup=buttons(oid, "pending"),
        caption=f"طلب #{oid}\n{d['plan'] or d['op']} {d['number']}\n{d['amount']} دج")
    await update.message.reply_text(f"وصلنا الطلب #{oid} ⏳")
    return ConversationHandler.END


async def tell(bot, oid, text):
    user_id = db.execute("SELECT user_id FROM orders WHERE id=?", (oid,)).fetchone()[0]
    await bot.send_message(user_id, f"طلب #{oid}: {text}")


async def check(bot, oid):
    """يسقسي المزود ويرجع الحالة الجديدة تاع الطلب"""
    ref = db.execute("SELECT ref FROM orders WHERE id=?", (oid,)).fetchone()[0]
    code, body = await api("GET", f"/check-ref/{ref}")
    status = body.get("data", {}).get("status")
    if status == "FULFILLED" and move(oid, "done", "sending"):
        await tell(bot, oid, "تم الشحن ✅")
    elif status == "REFUNDED" and move(oid, "refunded", "sending"):
        await tell(bot, oid, "فشل الشحن، راح نرجعولك دراهمك.")
        await bot.send_message(ADMIN_ID, f"طلب #{oid} فشل: رجّع الدراهم للزبون.")
    elif code == 404 and body.get("error", {}).get("code") == "NOT_FOUND":
        move(oid, "pending", "sending")  # ما وصلش للمزود، تقدر تعاود بنفس ref
    return db.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0]


async def send(bot, oid):
    ref, number, amount, plan = db.execute(
        "SELECT ref,number,amount,plan FROM orders WHERE id=?", (oid,)).fetchone()
    _, body = await api("POST", "/send", json={
        "plan_code": plan, "MSSIDN": number, "amount": amount, "ref": ref})
    error = body.get("error", {}).get("code")
    if error in ("ERR_VALIDATION", "INSUFFICIENT_BALANCE"):  # أكيد ما تشحنش
        move(oid, "pending", "sending")
        await bot.send_message(ADMIN_ID, f"طلب #{oid} ما تبعثش: {error}",
                               reply_markup=buttons(oid, "pending"))
        return
    # نجاح أو رد مجهول: نسقسيو برك، ما نعاودوش نبعثو
    for _ in range(12):
        await asyncio.sleep(5)
        status = await check(bot, oid)
        if status != "sending":
            break
    if status in ("sending", "pending"):
        await bot.send_message(ADMIN_ID, f"طلب #{oid} مازال ما تأكدش ⚠️",
                               reply_markup=buttons(oid, status))


async def admin(update, ctx):
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        return await q.answer("ممنوع", show_alert=True)
    await q.answer()
    _, action, oid = q.data.split(":")
    oid = int(oid)
    row = db.execute("SELECT operator FROM orders WHERE id=?", (oid,)).fetchone()
    if not row:
        return
    if action == "no" and move(oid, "rejected", "pending"):
        await q.edit_message_reply_markup(None)
        await tell(ctx.bot, oid, "مرفوض ❌ الخلاص ما تأكدش.")
    elif action == "pay":
        new = "manual" if row[0] == "AT" else "sending"
        if move(oid, new, "pending"):
            await q.edit_message_reply_markup(buttons(oid, new))
            await tell(ctx.bot, oid, "تأكد الخلاص ✅ الشحن قيد التنفيذ.")
            if new == "sending":
                ctx.application.create_task(send(ctx.bot, oid))
    elif action == "done" and move(oid, "done", "manual"):
        await q.edit_message_reply_markup(None)
        await tell(ctx.bot, oid, "تم الشحن ✅")
    elif action == "check":
        status = await check(ctx.bot, oid)
        await ctx.bot.send_message(ADMIN_ID, f"طلب #{oid}: {status}",
                                   reply_markup=buttons(oid, status))


async def balance(update, ctx):
    """للأدمن فقط: يعرض رصيدك عند المزود مع زر ثابت"""
    if update.effective_user.id != ADMIN_ID:
        return
    text = "ما قدرتش نجيب الرصيد ⚠️"
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get("https://api.oneclickdz.com/v3/account/balance",
                            headers={"X-Access-Token": API_KEY})
        body = r.json()
        if body.get("success"):
            text = f"💰 الرصيد: {body['data']['balance']} دج"
    except (httpx.HTTPError, ValueError):
        pass
    await update.message.reply_text(
        text, reply_markup=menu(ADMIN_ID))


async def cancel(update, ctx):
    ctx.user_data.clear()
    await update.message.reply_text("تلغى.")
    return ConversationHandler.END


class Ping(BaseHTTPRequestHandler):
    """صفحة صغيرة باش Web Service يلقى port مفتوح"""
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    do_HEAD = do_GET


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # باش التوكن ما يبانش في اللوغ
    if os.getenv("PORT"):
        server = ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), Ping)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info("البوت راه يبدا...")
    app = Application.builder().token(TOKEN).build()
    text = filters.TEXT & ~filters.COMMAND
    # لازم قبل المحادثة باش الزر يخدم في أي وقت
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(MessageHandler(
        filters.User(ADMIN_ID) & filters.Text(["💰 رصيد المزود"]), balance))
    app.add_handler(CommandHandler("start", home))
    app.add_handler(CommandHandler("add", add, filters=filters.User(ADMIN_ID)))
    app.add_handler(MessageHandler(filters.Regex(
        r"^(🎉 عروض|🔎 حالة طلبي|🎁 بطاقات وألعاب|📅 سجل التحويلات|🧑 حسابك|📗 دليل الاستخدام)$"
        r"|^(رصيد|ديون) : -?\d+ دج$"), on_menu))
    app.add_handler(MessageHandler(filters.User(ADMIN_ID) & filters.Regex(
        r"^([Ss][+-]|[Cc]\+|[Vv]\+)\d{1,15}#\d{1,7}$|^#\d{1,15}$|^\.\.$"), dealer))
    fast = MessageHandler(filters.Regex(r"^\s*0[567]\d{8}\*{1,2}\d{1,6}\s*$"), quick)
    charge = MessageHandler(filters.Regex(r"^\s*0[2-7][\d ]{7,14}$"), get_number)
    app.add_handler(ConversationHandler(
        entry_points=[fast, charge],
        states={
            NUMBER: [MessageHandler(text, get_number)],
            AMOUNT: [MessageHandler(text, get_amount)],
            PROOF: [MessageHandler(filters.PHOTO, get_proof)],
        },
        fallbacks=[fast, charge, CommandHandler("cancel", cancel)],
    ))
    app.add_handler(CallbackQueryHandler(admin, pattern="^a:"))
    app.run_polling()


if __name__ == "__main__":
    main()

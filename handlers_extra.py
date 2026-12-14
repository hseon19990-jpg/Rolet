"""⏰ جدولة النشر + 🚫 قائمة الحظر الخاصة بالمنظّم."""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from html import escape as esc

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import ctx
from richtext import plain_text, rich_html
from services import audit, now, safe_send, withdraw_user

log = logging.getLogger("extra")
router = Router()
router.message.filter(F.chat.type == "private")
NOT_CMD = ~F.text.startswith("/")
TZ = timezone(timedelta(hours=config.TZ_OFFSET))
MAX_SCHEDULED = 10


class Sched(StatesGroup):
    time = State()


class Block(StatesGroup):
    wait = State()


# ───── جدولة النشر ─────
def parse_when(text, ts=None):
    """"30" = بعد 30 دقيقة • "21:30" = اليوم أو غداً • "2026-12-20 21:30". يرجع وقت يونكس أو None."""
    ts = ts or time.time()
    text = (text or "").strip()
    if text.isdecimal():
        mins = int(text)
        return int(ts + mins * 60) if 1 <= mins <= 60 * 24 * 60 else None
    base = datetime.fromtimestamp(ts, TZ)
    try:
        if re.fullmatch(r"\d{1,2}:\d{2}", text):
            h, m = map(int, text.split(":"))
            when = base.replace(hour=h, minute=m, second=0, microsecond=0)
            if when <= base:
                when += timedelta(days=1)
        else:
            when = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    except ValueError:
        return None
    if not ts < when.timestamp() <= ts + 60 * 86400:
        return None
    return int(when.timestamp())


def fmt_local(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


async def ask_time(target, state):
    await state.set_state(Sched.time)
    await target.answer("⏰ <b>متى أنشرها؟</b>\nأرسل وقت مثل <code>21:30</code>، أو تاريخ ووقت "
                        "<code>2026-12-20 21:30</code>، أو عدد دقائق مثل <code>30</code>.\n"
                        f"التوقيت: UTC{config.TZ_OFFSET:+d}. (للإلغاء: /cancel)")


@router.message(StateFilter(Sched.time), F.text, NOT_CMD)
async def in_time(m: Message, state: FSMContext):
    when = parse_when(m.text)
    if not when:
        return await m.answer("ما فهمت الوقت. مثال: 21:30 أو 30")
    uid = m.from_user.id
    n = await ctx.db.val("SELECT COUNT(*) FROM scheduled WHERE owner_id=?", uid)
    if n >= MAX_SCHEDULED and not ctx.is_admin(uid):
        return await m.answer(f"وصلت للحد الأقصى ({MAX_SCHEDULED} مجدولة).")
    data = await state.get_data()
    sid = await ctx.db.insert("INSERT INTO scheduled(owner_id,publish_at,data) VALUES(?,?,?)",
                              uid, when, json.dumps(data, ensure_ascii=False))
    await state.clear()
    await audit(ctx.db, uid, "scheduled", sid)
    kb = InlineKeyboardBuilder()
    kb.button(text="⏰ المجدولة", callback_data="sc:list")
    kb.button(text="🏠", callback_data="m:home")
    kb.adjust(2)
    await m.answer(f"✅ انجدولت «{rich_html(data['title'])}» للنشر في {fmt_local(when)}.", reply_markup=kb.as_markup())


class _Target:
    def __init__(self, bot, uid):
        self.bot, self.uid = bot, uid

    async def answer(self, text, **kw):
        await safe_send(self.bot, self.uid, text, **kw)


class _Data:
    def __init__(self, data):
        self.data = data

    async def get_data(self):
        return dict(self.data)

    async def clear(self):
        pass


async def run_due(bot, db):
    from handlers_events import publish_event
    for row in await db.all("SELECT * FROM scheduled WHERE publish_at<=? ORDER BY publish_at", now()):
        if not await db.run("DELETE FROM scheduled WHERE id=?", row["id"]):   # نحجزها حتى لا تُنشر مرتين
            continue
        uid = row["owner_id"]
        try:
            d = json.loads(row["data"])
            active = await db.val("SELECT COUNT(*) FROM events WHERE owner_id=? AND status='active'", uid)
            if active >= int(db.get("max_active_events")) and not ctx.is_admin(uid):
                await safe_send(bot, uid, f"❌ ما انتشرت «{rich_html(d['title'])}»: وصلت لحد الفعاليات النشطة.")
                continue
            await publish_event(_Target(bot, uid), uid, _Data(d), bot)
        except Exception:
            log.exception("scheduled publish %s failed", row["id"])
            await safe_send(bot, uid, "❌ تعذر نشر فعالية مجدولة، أنشئها من جديد.")


async def schedule_watcher(bot, db):
    while True:
        try:
            await run_due(bot, db)
        except Exception:
            log.exception("schedule watcher error")
        await asyncio.sleep(20)


async def scheduled_view(cb):
    rows = await ctx.db.all("SELECT * FROM scheduled WHERE owner_id=? ORDER BY publish_at", cb.from_user.id)
    kb = InlineKeyboardBuilder()
    lines = ["⏰ <b>المجدولة</b>"]
    for r in rows:
        title = json.loads(r["data"]).get("title", "")
        lines.append(f"• {rich_html(title)} — {fmt_local(r['publish_at'])}")
        kb.button(text=f"🗑 {plain_text(title)[:20]}", callback_data=f"sc:del:{r['id']}")
    if not rows:
        lines.append("ماكو شي مجدول.")
    kb.button(text="⬅️ رجوع", callback_data="m:events")
    kb.adjust(2)
    await cb.message.answer("\n".join(lines), reply_markup=kb.as_markup())


@router.callback_query(F.data == "sc:list")
async def sc_list(cb: CallbackQuery):
    await scheduled_view(cb)
    await cb.answer()


@router.callback_query(F.data.startswith("sc:del:"))
async def sc_del(cb: CallbackQuery):
    n = await ctx.db.run("DELETE FROM scheduled WHERE id=? AND owner_id=?", int(cb.data[7:]), cb.from_user.id)
    await cb.answer("🗑 انلغت" if n else "نُشرت أو انلغت مسبقاً")
    await scheduled_view(cb)


# ───── قائمة الحظر ─────
async def block(bot, db, owner_id, uid):
    await db.run("INSERT OR IGNORE INTO blocked(owner_id,user_id) VALUES(?,?)", owner_id, uid)
    for ev in await db.all("SELECT * FROM events WHERE owner_id=? AND status='active'", owner_id):
        await withdraw_user(bot, db, ev, uid, "blocked", notify=False)


async def block_view(target, owner_id):
    rows = await ctx.db.all("SELECT b.user_id, u.first_name, u.username FROM blocked b "
                            "LEFT JOIN users u ON u.user_id=b.user_id WHERE b.owner_id=? LIMIT 80", owner_id)
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"✅ فك {r['first_name'] or r['username'] or r['user_id']}", callback_data=f"bl:del:{r['user_id']}")
    kb.button(text="➕ حظر شخص", callback_data="bl:add")
    kb.button(text="⬅️ رجوع", callback_data="m:events")
    kb.adjust(2)
    await target.answer("🚫 <b>قائمة الحظر</b>\nالمحظور ما يگدر يشارك أو يصوّت أو يفوز بفعالياتك."
                        + ("" if rows else "\n\nالقائمة فارغة."), reply_markup=kb.as_markup())


@router.callback_query(F.data == "bl:list")
async def bl_list(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await block_view(cb.message, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "bl:add")
async def bl_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Block.wait)
    await cb.answer()
    await cb.message.answer("أرسل ايدي الشخص أو @يوزره، أو حوّل رسالة منه. (للإلغاء: /cancel)")


@router.message(StateFilter(Block.wait), F.forward_origin | (F.text & NOT_CMD))
async def bl_input(m: Message, state: FSMContext, bot: Bot):
    fwd = getattr(m.forward_origin, "sender_user", None) if m.forward_origin else None
    txt = (m.text or "").strip()
    uid = None
    if fwd:
        uid = fwd.id
    elif not m.forward_origin and txt.isdecimal():
        uid = int(txt)
    elif not m.forward_origin and txt.startswith("@"):
        uid = await ctx.db.val("SELECT user_id FROM users WHERE lower(username)=lower(?)", txt[1:])
    if not uid:
        return await m.answer("ما عرفته. أرسل الايدي الرقمي (اليوزر يشتغل بس إذا الشخص فاتح البوت، "
                              "والرسالة المحوّلة إذا حسابه ما يخفي هويته).")
    if uid == m.from_user.id:
        return await m.answer("ما تگدر تحظر نفسك.")
    await block(bot, ctx.db, m.from_user.id, uid)
    await audit(ctx.db, m.from_user.id, "block", uid)
    await state.clear()
    await block_view(m, m.from_user.id)


@router.callback_query(F.data.startswith("bl:del:"))
async def bl_del(cb: CallbackQuery):
    await ctx.db.run("DELETE FROM blocked WHERE owner_id=? AND user_id=?", cb.from_user.id, int(cb.data[7:]))
    await cb.answer("✅ انفك الحظر")
    await block_view(cb.message, cb.from_user.id)


# ───── أيقونات الأزرار المميزة (للمالك) ─────
ICON_KEYS = {"btn_new": "إنشاء فعالية", "btn_events": "فعالياتي", "btn_channels": "قنواتي", "btn_links": "روابطي ومكافآتي",
             "btn_wd": "السحب", "btn_dir": "الأقسام والترتيب", "btn_me": "ملفي", "btn_share": "انشر البوت",
             "btn_rules": "القواعد", "btn_lang": "اللغة", "btn_admin": "لوحة المالك"}


@router.message(Command("emojiid"))
async def cmd_emojiid(m: Message):
    """أرسل /emojiid مع إيموجي مميز بنفس الرسالة (أو رد بها على رسالة فيها إيموجي مميز) ليعطيك معرّفاته."""
    if not ctx.is_owner(m.from_user.id):
        return
    srcs = [m] + ([m.reply_to_message] if m.reply_to_message else [])
    ids = []
    for x in srcs:
        for e in (x.entities or []) + (x.caption_entities or []):
            if e.type == "custom_emoji" and e.custom_emoji_id not in ids:
                ids.append(e.custom_emoji_id)
    if not ids:
        return await m.answer("أرسل <code>/emojiid</code> ومعها إيموجي مميز بنفس الرسالة، أو رد بالأمر على رسالة فيها إيموجي مميز.")
    await m.answer("\n".join(f"<code>{i}</code>" for i in ids) + "\n\nاستعملها هكذا: <code>/icon btn_new المعرّف</code>")


@router.message(Command("icon"))
async def cmd_icon(m: Message, command: CommandObject):
    """/icon  ← يعرض الأزرار • /icon btn_new 5368324170671202286 ← يضبط أيقونة • /icon btn_new - ← يحذفها"""
    if not ctx.is_owner(m.from_user.id):
        return
    try:
        cur = json.loads(ctx.db.get("icons") or "{}") or {}
    except Exception:
        cur = {}
    args = (command.args or "").split()
    if len(args) < 2:
        lines = [f"<code>{k}</code> — {v}: {'✅ ' + cur[k] if cur.get(k) else '—'}" for k, v in ICON_KEYS.items()]
        return await m.answer("🎨 <b>أيقونات الأزرار</b>\n\n" + "\n".join(lines) +
                              "\n\n<code>/icon btn_new المعرّف</code> لضبط أيقونة\n<code>/icon btn_new -</code> لحذفها\n"
                              "للحصول على المعرّف: <code>/emojiid</code> مع إيموجي مميز")
    key, val = args[0], args[1]
    if key not in ICON_KEYS:
        return await m.answer("مفتاح غير معروف. أرسل /icon لعرض القائمة.")
    if val == "-":
        cur.pop(key, None)
    elif val.isdigit():
        cur[key] = val
    else:
        return await m.answer("المعرّف أرقام فقط.")
    await ctx.db.set("icons", json.dumps(cur))
    await m.answer("✅ تم. أرسل /start لترى النتيجة.")

import random
import time
from urllib.parse import quote
from html import escape as esc

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import ctx
from richtext import plain_text, rich_html
import userbot
from webcaptcha import google_url, google_enabled
from config import OWNER_IDS
from i18n import t
from services import (cand_label, repost_candidate, SHARE_BTN, event_tickets, invited_counts, record_invite, notify_vote, post_candidate, schedule_cand_refresh, verify_mode, KIND_ICON, check_spike, check_user, clear_gate, event_text, gate_missing, mention, notify_join,
                      now, owner_links, refresh_post, schedule_refresh, owner_quality, record_referral, finish_event, check_join_goal, resolve_source, retention_sample, safe_send,
                      on_left_chat, winner_link, top_channels, create_payout, ensure_default_link, audit, points_balance, request_withdraw, decide_withdraw, withdraw_amounts)
from ui import gate_screen, home_kb, menu_kb, show

router = Router()


class CandName(StatesGroup):
    name = State()
EMOJIS = list("🍎🚗🐶🌙⭐🔥🎈🍕⚽🎧🌹🐱🍉🚀🎲")
_last_vote = {}


async def lang_of(uid):
    return await ctx.db.val("SELECT lang FROM users WHERE user_id=?", uid) or "ar"


# ───────────── البداية والكابتشا ─────────────
@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, bot: Bot):
    if m.chat.type != "private":
        return
    db = ctx.db
    u = m.from_user
    payload = (command.args or "").strip()[:64]
    is_new = await db.touch_user(u)
    if is_new and payload:   # أول تفعيل للبوت فقط: يُحتسب لصاحب الرابط ولا يتغير بعدها
        src = await resolve_source(db, payload)
        if src:
            await record_referral(db, u.id, src)
    await record_invite(db, u.id, payload)   # يُحفظ قبل أي بوابة حتى لا يضيع حق الداعي
    await db.run("UPDATE users SET payload=? WHERE user_id=?", payload, u.id)
    await gate(m, u.id, bot)


def is_join_payload(payload):
    """ev_<الفعالية>_j: تحويل من زر «انضم» بالقناة."""
    return payload.startswith("ev_") and payload.endswith("_j")


async def gate(target, uid, bot):
    db = ctx.db
    user = await db.one("SELECT * FROM users WHERE user_id=?", uid)
    lang = user["lang"]
    if user["banned"]:
        return await target.answer(t(lang, "banned"))
    if not ctx.is_admin(uid):
        if db.get("maintenance") == "1":
            return await target.answer(t(lang, "maint"))
        # رابط الانضمام: قنوات الإجباري تظهر ضمن شاشة الشروط الواحدة (check_user يفحصها)
        missing = None if is_join_payload(user["payload"] or "") else await gate_missing(bot, db, uid)   # الاشتراك الإجباري العام
        if missing:
            return await gate_screen(target, lang, missing)
    if not user["verified"] and db.get("captcha_on") == "1":   # كابتشا عامة اختيارية؛ الأصل أن التحقق يُطلب حسب الفعالية
        return await send_captcha(target, uid, lang)
    payload = user["payload"] or ""
    await db.run("UPDATE users SET payload='' WHERE user_id=?", uid)
    await route(target, uid, lang, payload, bot)


async def send_captcha(target, uid, lang):
    choices = random.sample(EMOJIS, 6)
    answer = random.choice(choices)
    await ctx.db.run("UPDATE users SET captcha_answer=? WHERE user_id=?", answer, uid)
    kb = InlineKeyboardBuilder()
    for e in choices:
        kb.button(text=e, callback_data=f"cap:{e}")
    g = google_url(uid, 0)
    if g:
        kb.button(text=t(lang, "btn_google"), url=g)
    kb.adjust(3)
    await target.answer(t(lang, "captcha", e=answer), reply_markup=kb.as_markup())


_EV_RETRY = {}   # uid -> زر الفعالية الأصلي ليُكمل بعد التحقق (للمسابقات)


async def edit_screen(message, text, kb=None):
    """يعدّل نفس الرسالة بدل إرسال جديدة؛ «لم تتغير» ليست خطأ."""
    try:
        await message.edit_text(text, reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e):
            await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("ecap:"))
async def ecap(cb: CallbackQuery, bot: Bot):
    db = ctx.db
    uid = cb.from_user.id
    user = await db.one("SELECT * FROM users WHERE user_id=?", uid)
    if not user:
        return await cb.answer()
    try:
        _, ev_id, choice = cb.data.split(":", 2)
        ev_id = int(ev_id)
    except ValueError:
        return await cb.answer()
    lang = user["lang"]
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    if not ev:
        return await cb.answer(t(lang, "ev_none"), show_alert=True)
    roulette = ev["kind"] == "roulette"
    per_ev = ev["kind"] == "votes"   # مسابقة الأصوات: تحقق مستقل لكل مسابقة
    done = await db.val("SELECT 1 FROM ev_verified WHERE event_id=? AND user_id=?", ev_id, uid) if per_ev else user["verified"]
    if not done:
        if choice != user["captcha_answer"]:
            await cb.answer(t(lang, "captcha_bad"), show_alert=True)
            if roulette:
                return await edit_screen(cb.message, *await join_step(bot, uid, ev_id))
            _, retry = _EV_RETRY.get(uid, (ev_id, f"ev:{ev_id}"))
            fails = await check_user(bot, db, ev, uid)
            return await edit_screen(cb.message, *await requirements_screen(uid, ev, fails, retry))
        await db.run("UPDATE users SET verified=1, captcha_answer=NULL WHERE user_id=?", uid)
        if per_ev:
            await db.run("INSERT OR IGNORE INTO ev_verified(event_id,user_id) VALUES(?,?)", ev_id, uid)
    await cb.answer(t(lang, "captcha_ok"))
    if roulette:
        return await edit_screen(cb.message, *await join_step(bot, uid, ev_id))
    _, retry = _EV_RETRY.pop(uid, (ev_id, f"ev:{ev_id}"))
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_continue"), callback_data=retry)
    await edit_screen(cb.message, t(lang, "captcha_ok"), kb.as_markup())


@router.callback_query(F.data.startswith("cap:"))
async def cap(cb: CallbackQuery, bot: Bot):
    db = ctx.db
    uid = cb.from_user.id
    user = await db.one("SELECT * FROM users WHERE user_id=?", uid)
    if not user:
        return await cb.answer()
    if user["verified"]:
        return await cb.answer("✅")
    if cb.data[4:] == user["captcha_answer"]:
        await db.run("UPDATE users SET verified=1, captcha_answer=NULL WHERE user_id=?", uid)
        await cb.answer(t(user["lang"], "captcha_ok"))
        await gate(cb.message, uid, bot)
    else:
        await cb.answer(t(user["lang"], "captcha_bad"), show_alert=True)
        await send_captcha(cb.message, uid, user["lang"])


@router.callback_query(F.data == "gcont")
async def gcont(cb: CallbackQuery, bot: Bot):
    """متابعة بعد التحقق عبر صفحة جوجل (كابتشا عامة)."""
    await cb.answer()
    await gate(cb.message, cb.from_user.id, bot)


@router.callback_query(F.data == "m:wd")
async def m_wd(cb: CallbackQuery):
    await wd_screen(cb)
    await cb.answer()


async def wd_screen(cb: CallbackQuery):
    db, uid = ctx.db, cb.from_user.id
    lang = await lang_of(uid)
    bal, earned, used = await points_balance(db, uid)
    kb = InlineKeyboardBuilder()
    for a in withdraw_amounts(db):
        kb.button(text=f"{'⭐' if bal >= a else '🔒'} سحب {a} نجمة", callback_data=f"wd:ask:{a}")
    kb.button(text=t(lang, "btn_home"), callback_data="m:home")
    kb.adjust(2)
    await show(cb, f"💸 <b>السحب</b>\n\n⭐ رصيدك: <b>{bal}</b> نقطة (النجمة = نقطة)\n"
                   f"📥 المكتسب من الإحالات المؤكدة: {earned} • المسحوب/قيد السحب: {used}\n\n"
                   "اختر عدد النجوم التي تريد سحبها، وتُخصم نقاطك عند الطلب.\n"
                   "النجوم تُهدى لك إهداءً رسمياً من تيليجرام وليست مجرد هدية رمزية.", kb.as_markup())


@router.callback_query(F.data.startswith("wd:ask:"))
async def wd_ask(cb: CallbackQuery, bot: Bot):
    db, uid = ctx.db, cb.from_user.id
    res = await request_withdraw(db, uid, int(cb.data.split(":")[2]))
    if res == "bad":
        return await cb.answer("مبلغ غير متاح", show_alert=True)
    if res == "exists":
        return await cb.answer("لديك طلب سحب قيد المراجعة.", show_alert=True)
    if res == "low":
        return await cb.answer("رصيدك لا يكفي لهذا المبلغ.", show_alert=True)
    await cb.answer(f"✅ تم طلب سحب {res['stars']} نجمة", show_alert=True)
    u = await db.one("SELECT user_id,username,first_name FROM users WHERE user_id=?", uid)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ تم إرسال النجوم", callback_data=f"wd:sent:{res['id']}")
    kb.button(text="❌ رفض", callback_data=f"wd:rej:{res['id']}")
    kb.adjust(2)
    for oid in set(OWNER_IDS):
        await safe_send(bot, oid, f"💸 طلب سحب #{res['id']}\nالعضو: {mention(u)} ({uid})\n"
                                  f"المبلغ: {res['stars']} نجمة • المتبقي له: {res['left']} نقطة", reply_markup=kb.as_markup())
    await audit(db, uid, "withdraw_request", res["id"])
    await wd_screen(cb)


@router.callback_query(F.data.startswith("wd:sent:") | F.data.startswith("wd:rej:"))
async def wd_decide(cb: CallbackQuery, bot: Bot):
    if not ctx.is_owner(cb.from_user.id):
        return await cb.answer()
    _, action, wid = cb.data.split(":")
    w = await decide_withdraw(ctx.db, int(wid), "sent" if action == "sent" else "rej")
    if not w:
        return await cb.answer("تمت معالجته", show_alert=True)
    await audit(ctx.db, cb.from_user.id, f"withdraw_{w['status']}", wid)
    if w["status"] == "sent":
        await safe_send(bot, w["user_id"], f"🎁 تم إرسال {w['stars']} نجمة ⭐ كإهداء رسمي. مبروك!")
    else:
        await safe_send(bot, w["user_id"], f"❌ رُفض طلب سحب {w['stars']} نجمة، وأُعيدت نقاطك لرصيدك.")
    await cb.answer("✅")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


async def route(target, uid, lang, payload, bot):
    try:
        if payload.startswith("ev_"):
            parts = payload.split("_")
            eid = int(parts[1])
            if is_join_payload(payload):
                text, markup = await join_step(bot, uid, eid)
                return await target.answer(text, reply_markup=markup)
            return await show_event(target, lang, eid)
        if payload.startswith("sh_"):
            return await show_share(target, uid, int(payload.split("_")[1]))
        if payload.startswith("v_"):
            _, e, c = payload.split("_")
            return await show_candidate(target, lang, int(e), int(c))
    except ValueError:
        pass
    await target.answer(t(lang, "welcome"), reply_markup=menu_kb(lang, ctx.is_admin(uid)))


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    lang = await lang_of(m.from_user.id)
    await m.answer(t(lang, "welcome"), reply_markup=menu_kb(lang, ctx.is_admin(m.from_user.id)))


@router.message(Command("menu"))
async def cmd_menu(m: Message):
    lang = await lang_of(m.from_user.id)
    await m.answer(t(lang, "welcome"), reply_markup=menu_kb(lang, ctx.is_admin(m.from_user.id)))


# ───────────── القائمة الرئيسية ─────────────
@router.callback_query(F.data == "m:home")
async def m_home(cb: CallbackQuery):
    lang = await lang_of(cb.from_user.id)
    await show(cb, t(lang, "welcome"), menu_kb(lang, ctx.is_admin(cb.from_user.id)))
    await cb.answer()


@router.callback_query(F.data == "m:rules")
async def m_rules(cb: CallbackQuery):
    db = ctx.db
    lang = await lang_of(cb.from_user.id)
    txt = t(lang, "rules", days=db.get("hold_days"), reward=db.get("ref_reward"), thr=db.get("ref_threshold"))
    await show(cb, txt, home_kb(lang))
    await cb.answer()


@router.callback_query(F.data.in_({"m:lang", "lang:ar", "lang:en"}))
async def set_lang(cb: CallbackQuery):
    """الواجهة عربية فقط: أي زر لغة قديم يرجع للقائمة بالعربية."""
    await ctx.db.run("UPDATE users SET lang='ar' WHERE user_id=?", cb.from_user.id)
    await show(cb, t("ar", "welcome"), menu_kb("ar", ctx.is_admin(cb.from_user.id)))
    await cb.answer()


# ───────────── صفحة الفعالية والمشاركة ─────────────
async def show_event(target, lang, ev_id):
    db = ctx.db
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    if not ev:
        return await target.answer(t(lang, "ev_none"))
    text = await event_text(db, ev)
    kb = InlineKeyboardBuilder()
    if ev["kind"] in ("roulette", "chroulette"):
        n = await db.val("SELECT COUNT(*) FROM participants WHERE event_id=?", ev_id)
        text += f"\n\n👥 المشاركون: {n}"
        if ev["status"] == "active":
            if ev["kind"] == "chroulette":
                kb.button(text="✅ شارك بقناتي", callback_data=f"cadd:{ev_id}")
                kb.button(text="📋 قنواتي المشاركة", callback_data=f"cmine:{ev_id}")
            else:
                kb.button(text=t(lang, "btn_join"), callback_data=f"join:{ev_id}")
            kb.button(text=SHARE_BTN, callback_data=f"chs:{ev_id}")
    else:
        rows = await db.all(
            "SELECT c.id,c.name,c.num,COUNT(v.voter_id) AS votes FROM candidates c LEFT JOIN votes v ON v.candidate_id=c.id "
            "WHERE c.approved=1 AND c.event_id=? GROUP BY c.id ORDER BY votes DESC, c.created_at LIMIT 15", ev_id)
        text += f"\n\n🙋 المتسابقون: {len(rows)}"
        if ev["status"] == "active":
            kb.button(text=t(lang, "btn_cand"), callback_data=f"cand:{ev_id}")
            for r in rows:
                kb.button(text=f"🗳 {cand_label(ev, r)} • {r['votes']}", callback_data=f"vote:{ev_id}:{r['id']}")
    if ev["status"] == "ended":
        ws = await db.all("SELECT u.user_id,u.first_name,u.username FROM winners w JOIN users u ON u.user_id=w.user_id "
                          "WHERE w.event_id=? ORDER BY w.place", ev_id)
        if ws:
            text += "\n\n🏆 الفائزون:\n" + "\n".join(f"{i}. {winner_link(w)}" for i, w in enumerate(ws, 1))
    if ev["status"] != "active":
        text += "\n\n" + t(lang, "ev_ended")
    kb.button(text="🚩", callback_data=f"rep:{ev_id}")
    kb.button(text=t(lang, "btn_home"), callback_data="m:home")
    kb.adjust(2)
    await target.answer(text, reply_markup=kb.as_markup())


async def show_candidate(target, lang, ev_id, cand_id):
    ev = await ctx.db.one("SELECT * FROM events WHERE id=?", ev_id)
    c = await ctx.db.one("SELECT c.*, (SELECT COUNT(*) FROM votes v WHERE v.candidate_id=c.id) AS votes "
                         "FROM candidates c WHERE c.approved=1 AND c.id=? AND c.event_id=?", cand_id, ev_id)
    if not c:
        return await target.answer(t(lang, "ev_none"))
    kb = InlineKeyboardBuilder()
    label = cand_label(ev, c)
    kb.button(text=f"🗳 {label}", callback_data=f"vote:{ev_id}:{cand_id}")
    kb.button(text="📋", callback_data=f"ev:{ev_id}")
    kb.adjust(2)
    if target.chat.id == c["user_id"] and ev["channel_id"]:
        kb.button(text=REPOST_BTN, callback_data=f"rpq:{cand_id}")
    await target.answer(f"🏆 <b>{esc(label)}</b>\n🗳 {c['votes']}", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("ev:") & ~F.data.startswith("ev:menu"))
async def open_event(cb: CallbackQuery):
    try:
        await show_event(cb.message, await lang_of(cb.from_user.id), int(cb.data[3:]))
    except ValueError:
        pass
    await cb.answer()


async def requirements_screen(uid, ev, fails, retry_cb):
    """رسالة واحدة تجمع كل الشروط الناقصة + رموز التحقق. يرجع (النص, الأزرار)."""
    lang = await lang_of(uid)
    lines, kb, captcha = [], InlineKeyboardBuilder(), False
    for code, data in fails:
        if code == "captcha":
            captcha = True
        elif code == "channel":
            lines.append(t(lang, "f_channel", title=esc(data.get("title") or "")))
            if data.get("url"):
                kb.button(text=f"📢 {data.get('title') or ''}", url=data["url"])
        elif code == "premium":
            lines.append(t(lang, "f_premium"))
            if ctx.is_admin(uid):
                kb.button(text="👑 اعتماد بريميوم", callback_data=f"aprv:{ev['id']}:premium")
        elif code == "comment":
            lines.append(t(lang, "f_comment"))
            if ev["comment_url"]:
                kb.button(text="💬 علق هنا", url=ev["comment_url"])
            if (ev["comment_text"] == "confirm" or not ev["comment_chat"]) and await userbot.commenters(ev) is None:
                kb.button(text="✅ علّقت", callback_data=f"cconf:{ev['id']}")
            if ctx.is_admin(uid):
                kb.button(text="👑 اعتماد تعليق", callback_data=f"aprv:{ev['id']}:comment")
        elif code == "botconfirm":
            lines.append(t(lang, "f_bot"))
            kb.button(text="🤖", url=data)
            kb.button(text=t(lang, "btn_confirm"), callback_data=f"conf:{ev['id']}")
        elif code == "voteconfirm":
            lines.append("🗳 صوّت ثم اضغط «صوّتت»")
            kb.button(text="🗳 رابط التصويت", url=data)
            kb.button(text="✅ صوّتت", callback_data=f"vconf:{ev['id']}")
        elif code == "username":
            lines.append(t(lang, "f_username"))
        elif code == "photo":
            lines.append(t(lang, "f_photo"))
        elif code == "blocked":
            lines.append("🚫 منظّم هذه الفعالية منعك من المشاركة.")
        elif code == "banned":
            lines.append(t(lang, "banned"))
    kb.adjust(2)
    if lines:
        lines.insert(0, t(lang, "fail_title"))

    mode = verify_mode(ctx.db, ev) if captcha else 0
    google = mode == 2 and google_enabled(ctx.db)
    if google:
        lines.append(t(lang, "captcha_g"))
        kb.row(InlineKeyboardButton(text=t(lang, "btn_google"), url=google_url(uid, ev["id"])))
    elif captcha:
        choices = random.sample(EMOJIS, 6)
        answer = random.choice(choices)
        await ctx.db.run("UPDATE users SET captcha_answer=? WHERE user_id=?", answer, uid)
        lines.append(t(lang, "captcha_ev", e=answer))
        emojis = [InlineKeyboardButton(text=e, callback_data=f"ecap:{ev['id']}:{e}") for e in choices]
        kb.row(*emojis[:3])
        kb.row(*emojis[3:])
    if captcha:
        _EV_RETRY[uid] = (ev["id"], retry_cb)
    # التحقق بالإيموجي وحده يكمل تلقائياً، فلا داعي لزر «تحقق»
    if google or any(code != "captcha" for code, _ in fails):
        kb.row(InlineKeyboardButton(text=t(lang, "btn_retry"), callback_data=retry_cb))
    return "\n".join(lines), kb.as_markup()


async def fails_screen(cb, ev, fails, retry_cb):
    screen = await requirements_screen(cb.from_user.id, ev, fails, retry_cb)
    old = getattr(cb.message, "text", None) or ""
    if old.startswith(("⚠️", "🔐")):   # إعادة محاولة من نفس شاشة الشروط: نعدّلها
        await edit_screen(cb.message, *screen)
    else:
        await cb.message.answer(screen[0], reply_markup=screen[1])
    await cb.answer()


async def is_joined(ev_id, uid):
    return bool(await ctx.db.val("SELECT 1 FROM participants WHERE event_id=? AND user_id=?", ev_id, uid))


async def add_participant(bot, ev, uid):
    """يسجل المشارك ويحدّث المنشور ويبلغ المنظّم. يرجع False إذا كان مسجلاً."""
    db = ctx.db
    n = await db.run("INSERT OR IGNORE INTO participants(event_id,user_id,joined_at) VALUES(?,?,?)",
                     ev["id"], uid, now())
    if n:
        schedule_refresh(bot, db, ev["id"])
        await notify_join(bot, db, ev, uid)
        await check_join_goal(bot, db, ev["id"])
    return bool(n)


async def join_step(bot, uid, ev_id):
    """الانضمام داخل البوت: ينضم مباشرة إن استوفى الشروط، وإلا يعرض الناقص. يرجع (النص, الأزرار)."""
    db = ctx.db
    lang = await lang_of(uid)
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    if not ev or ev["kind"] != "roulette":
        return t(lang, "ev_none"), None
    if ev["status"] != "active" or ev["end_at"] <= now():
        return t(lang, "ev_ended"), None
    if await is_joined(ev_id, uid):
        text = t(lang, "already")
    else:
        fails = await check_user(bot, db, ev, uid)
        if fails:
            return await requirements_screen(uid, ev, fails, f"join:{ev_id}")
        await add_participant(bot, ev, uid)
        text = t(lang, "joined")
    _cnt, chances = await chances_of(db, ev, uid)
    text += f"\n\n🎟 كل صديق ينضم من رابطك = اسم إضافي • أسماؤك: {chances}\n🔗 {invite_link(ev_id, uid)}"
    kb = InlineKeyboardBuilder()
    kb.button(text=SHARE_BTN, callback_data=f"chs:{ev_id}")
    return text, kb.as_markup()


async def load_active(cb, ev_id):
    ev = await ctx.db.one("SELECT * FROM events WHERE id=?", ev_id)
    lang = await lang_of(cb.from_user.id)
    if not ev:
        await cb.answer(t(lang, "ev_none"), show_alert=True)
        return None, lang
    if ev["status"] != "active" or ev["end_at"] <= now():
        await cb.answer(t(lang, "ev_ended"), show_alert=True)
        return None, lang
    return ev, lang


@router.callback_query(F.data.startswith("join:") | F.data.startswith("joinok:"))
async def join(cb: CallbackQuery, bot: Bot):
    """زر الانضمام داخل البوت: ضغطة واحدة بدون رسالة تأكيد. (joinok للرسائل القديمة)"""
    await ctx.db.touch_user(cb.from_user)
    ev_id = int(cb.data.split(":")[1])
    ev, lang = await load_active(cb, ev_id)
    if not ev:
        return
    if ev["kind"] != "roulette":
        return await cb.answer("استخدم زر «شارك بقناتي».", show_alert=True)
    text, markup = await join_step(bot, cb.from_user.id, ev_id)
    await cb.answer(None if await is_joined(ev_id, cb.from_user.id) else "⚠️ باقي شروط")
    await edit_screen(cb.message, text, markup)


@router.callback_query(F.data == "joinno")
async def join_no(cb: CallbackQuery):
    await cb.answer("تم الإلغاء")


def invite_link(ev_id, uid):
    """رابط يحمل الفعالية + صاحب الدعوة: t.me/البوت?start=ev_<الفعالية>_<الداعي>"""
    return f"https://t.me/{ctx.bot_username}?start=ev_{ev_id}_{uid}"


async def chances_of(db, ev, uid):
    """(عدد من دعاهم وانضموا، عدد أسمائه في السحب)."""
    cnt = (await invited_counts(db, ev["id"])).get(uid, 0)
    return cnt, (await event_tickets(db, ev)).get(uid, 0)


def channel_alert(ev, uid, fails, lang):
    """نص تنبيه إذا كانت كل النواقص تُحل بدون فتح البوت، وإلا None."""
    lines = []
    for code, data in fails:
        if code == "channel" and data["chat_id"] == ev["channel_id"]:
            lines.append("📢 اشترك بهذي القناة أولاً")
        elif code == "premium" and not ctx.is_admin(uid):
            lines.append(t(lang, "f_premium"))
        elif code in ("username", "photo"):
            lines.append(t(lang, "f_" + code))
        elif code == "blocked":
            return "🚫 منظّم هذه الفعالية منعك من المشاركة."
        elif code == "banned":
            return t(lang, "banned")
        else:   # تحقق، قناة ثانية، تعليق، بوت، تصويت: تحتاج أزرار داخل البوت
            return None
    return "\n".join(lines) + "\nثم اضغط «انضم» مرة ثانية."


@router.callback_query(F.data.startswith("chj:"))
async def ch_join(cb: CallbackQuery, bot: Bot):
    """زر «انضم» داخل القناة: ينضم فوراً، ولا يفتح البوت إلا إذا بقي شرط يحتاجه."""
    db = ctx.db
    await db.touch_user(cb.from_user, started=False)
    ev_id = int(cb.data[4:])
    ev, lang = await load_active(cb, ev_id)
    if not ev:
        return
    uid = cb.from_user.id
    if ev["kind"] != "roulette":
        return await cb.answer("غير متاح.", show_alert=True)
    if db.get("maintenance") == "1" and not ctx.is_admin(uid):
        return await cb.answer(t(lang, "maint"), show_alert=True)
    if await is_joined(ev_id, uid):
        return await cb.answer(t(lang, "already"), show_alert=True)
    fails = await check_user(bot, db, ev, uid)
    if fails:
        alert = channel_alert(ev, uid, fails, lang)
        if alert:
            return await cb.answer(alert[:200], show_alert=True)
        return await cb.answer(url=f"https://t.me/{ctx.bot_username}?start=ev_{ev_id}_j")
    added = await add_participant(bot, ev, uid)
    text = t(lang, "joined" if added else "already")
    if added:
        text += "\n🎟 زِد فرصك من زر «شارك وعزّز فرصتك»."
    await cb.answer(text, show_alert=True)


@router.callback_query(F.data.startswith("chl:"))
async def ch_leave(cb: CallbackQuery, bot: Bot):
    """زر «انسحب» داخل القناة."""
    db = ctx.db
    ev, lang = await load_active(cb, int(cb.data[4:]))
    if not ev:
        return
    n = await db.run("DELETE FROM participants WHERE event_id=? AND user_id=?", ev["id"], cb.from_user.id)
    await cb.answer("🚪 تم انسحابك من الفعالية." if n else "أنت غير منضم أصلاً.", show_alert=True)
    if n:
        schedule_refresh(bot, db, ev["id"])


@router.callback_query(F.data.startswith("chs:"))
async def ch_share(cb: CallbackQuery):
    """زر «شارك»: يفتح البوت ليعطيه رابطه الخاص بهذه الفعالية."""
    ev, lang = await load_active(cb, int(cb.data[4:]))
    if not ev:
        return
    if ev["kind"] == "votes":
        return await cb.answer("غير متاح.", show_alert=True)
    if cb.message and cb.message.chat.type == "private":   # داخل البوت: نعرض الرابط مباشرة
        await show_share(cb.message, cb.from_user.id, ev["id"])
        return await cb.answer()
    await cb.answer(url=f"https://t.me/{ctx.bot_username}?start=sh_{ev['id']}")


async def show_share(target, uid, ev_id):
    db = ctx.db
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    if not ev or ev["status"] != "active" or ev["kind"] == "votes":
        return await target.answer("الدعوات غير متاحة لهذه الفعالية.")
    cnt, chances = await chances_of(db, ev, uid)
    link = invite_link(ev_id, uid)
    joined = await db.val("SELECT 1 FROM participants WHERE event_id=? AND user_id=?", ev_id, uid)
    kb = InlineKeyboardBuilder()
    kb.button(text="📤 شارك رابطك", url="https://t.me/share/url?url=" + quote(link))
    if not joined:
        kb.button(text="✅ انضم للفعالية",
                  callback_data=f"{'cadd' if ev['kind'] == 'chroulette' else 'join'}:{ev_id}")
    kb.adjust(2)
    await target.answer(
        f"🎟 <b>رابطك الخاص بفعالية «{rich_html(ev['title'])}»</b>\n\n🔗 {link}\n\n"
        f"كل صديق يدخل من رابطك وينضم = اسم إضافي لك في السحب، بلا حد.\n"
        f"👥 انضموا عن طريقك: {cnt}\n🎯 أسماؤك في السحب: {chances}"
        + ("" if joined else "\n\n⚠️ انضم أنت أيضاً حتى تدخل السحب."),
        reply_markup=kb.as_markup())


async def after_confirm(cb, bot, ev_id, note):
    """بعد تأكيد شرط: الروليت يُحدّث نفس الرسالة (وينضم إن اكتملت)، وغيره ينتظر «تحقق»."""
    kind = await ctx.db.val("SELECT kind FROM events WHERE id=?", ev_id)
    if kind != "roulette":
        return await cb.answer(note)
    await cb.answer("✅")
    await edit_screen(cb.message, *await join_step(bot, cb.from_user.id, ev_id))


@router.callback_query(F.data.startswith("aprv:"))
async def admin_approve(cb: CallbackQuery, bot: Bot):
    """المالك/المشرف يعتمد شرط بريميوم أو تعليق يدوياً لنفسه ثم يضغط «تحقق»."""
    if not ctx.is_admin(cb.from_user.id):
        return await cb.answer("🚫 للمالك والمشرفين فقط.", show_alert=True)
    try:
        _, ev_id, code = cb.data.split(":")
        ev_id = int(ev_id)
    except ValueError:
        return await cb.answer()
    if code not in ("premium", "comment"):
        return await cb.answer()
    await ctx.db.run("INSERT OR IGNORE INTO admin_overrides(event_id,user_id,code) VALUES(?,?,?)",
                     ev_id, cb.from_user.id, code)
    await audit(ctx.db, cb.from_user.id, "admin_approve", f"event={ev_id} code={code}")
    await after_confirm(cb, bot, ev_id, "✅ تم الاعتماد، اضغط «تحقق».")


@router.callback_query(F.data.startswith("cconf:"))
async def cconf(cb: CallbackQuery, bot: Bot):
    """تأكيد التعليق بالزر (عندما لا يكون البوت مشرفاً بمجموعة التعليق)."""
    await ctx.db.run("INSERT OR IGNORE INTO comment_hits(event_id,user_id) VALUES(?,?)",
                     int(cb.data[6:]), cb.from_user.id)
    await after_confirm(cb, bot, int(cb.data[6:]), "✅ اضغط «تحقق» للمتابعة.")


@router.callback_query(F.data.startswith("vconf:"))
async def vconf(cb: CallbackQuery, bot: Bot):
    await ctx.db.run("INSERT OR IGNORE INTO vote_confirms(event_id,user_id) VALUES(?,?)",
                     int(cb.data[6:]), cb.from_user.id)
    await after_confirm(cb, bot, int(cb.data[6:]), "✅ اضغط «تحقق» للمتابعة.")


@router.callback_query(F.data.startswith("conf:"))
async def conf(cb: CallbackQuery, bot: Bot):
    ev_id = int(cb.data[5:])
    await ctx.db.run("INSERT OR IGNORE INTO confirms(event_id,user_id) VALUES(?,?)", ev_id, cb.from_user.id)
    await after_confirm(cb, bot, ev_id, "✅")


@router.callback_query(F.data.startswith("cand:"))
async def cand(cb: CallbackQuery, bot: Bot, state: FSMContext):
    db = ctx.db
    await db.touch_user(cb.from_user)
    ev_id = int(cb.data[5:])
    ev, lang = await load_active(cb, ev_id)
    if not ev:
        return
    fails = await check_user(bot, db, ev, cb.from_user.id)
    if fails:
        return await fails_screen(cb, ev, fails, cb.data)
    if await db.one("SELECT 1 FROM candidates WHERE event_id=? AND user_id=?", ev_id, cb.from_user.id):
        return await finish_candidate(bot, cb.message, cb.from_user, ev, lang, None, cb)
    await state.set_state(CandName.name)
    await state.update_data(cand_ev=ev_id)
    u = cb.from_user
    default = f"@{u.username}" if u.username else (u.first_name or str(u.id))
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ نعم، انضم باسمي", callback_data="cname:auto")
    kb.button(text="✍️ باسم آخر", callback_data="cname:own")
    kb.button(text="❌ لا", callback_data="cname:no")
    kb.adjust(1)
    shown = ("ستظهر في القناة برقم فقط (المشترك رقم …)، ولا ينكشف اسمك إلا إذا فزت.\n" if ev["anon"]
             else f"سيظهر اسمك في القناة هكذا: <b>{esc(default)}</b>\n")
    await cb.message.answer(f"🙋 هل تريد الانضمام إلى مسابقة «{rich_html(ev['title'])}»؟\n\n"
                            f"{shown}"
                            "بعد التأكيد ينشر البوت منشوراً خاصاً بك في القناة ليصوّت لك الناس.",
                            reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(StateFilter(CandName.name), F.data == "cname:own")
async def cand_name_own(cb: CallbackQuery):
    await cb.message.answer("✍️ اكتب الاسم الذي تريده (حتى 40 حرفاً):")
    await cb.answer()


@router.callback_query(StateFilter(CandName.name), F.data == "cname:no")
async def cand_name_no(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.answer("تم الإلغاء، لم يُسجَّل اسمك.")
    await cb.answer()


@router.callback_query(StateFilter(CandName.name), F.data == "cname:auto")
async def cand_name_auto(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await _cand_name_done(bot, cb.message, cb.from_user, state, None, cb)


@router.message(StateFilter(CandName.name), F.text, ~F.text.startswith("/"))
async def cand_name_text(m: Message, bot: Bot, state: FSMContext):
    await _cand_name_done(bot, m, m.from_user, state, m.text.strip()[:40], None)


async def _cand_name_done(bot, msg, u, state, name, cb):
    d = await state.get_data()
    await state.clear()
    ev, lang = await load_active_by_id(d.get("cand_ev", 0), u.id)
    if not ev:
        return await msg.answer("⌛ الفعالية غير متاحة.")
    await finish_candidate(bot, msg, u, ev, lang, name, cb)


async def load_active_by_id(ev_id, uid):
    ev = await ctx.db.one("SELECT * FROM events WHERE id=? AND status='active' AND end_at>?", ev_id, now())
    return ev, await lang_of(uid)


async def finish_candidate(bot, msg, u, ev, lang, name, cb):
    db = ctx.db
    ev_id = ev["id"]
    if not name:
        name = f"@{u.username}" if u.username else (u.first_name or str(u.id))
    need_ok = int(ev["approve_mode"] or 0)
    await db.run("INSERT OR IGNORE INTO candidates(event_id,user_id,name,created_at,approved) VALUES(?,?,?,?,?)",
                 ev_id, u.id, name, now(), 0 if need_ok else 1)
    cid = await db.val("SELECT id FROM candidates WHERE event_id=? AND user_id=?", ev_id, u.id)
    if need_ok and not await db.val("SELECT approved FROM candidates WHERE id=?", cid):
        okb = InlineKeyboardBuilder()
        okb.button(text="✅ قبول", callback_data=f"capp:ok:{cid}")
        okb.button(text="❌ رفض", callback_data=f"capp:no:{cid}")
        targets = {ev["owner_id"]}
        for r in await db.all("SELECT user_id FROM event_managers WHERE event_id=?", ev_id):
            targets.add(r["user_id"])
        for tid in targets:
            try:
                await bot.send_message(tid, f"🙋 طلب مشاركة بمسابقة «{rich_html(ev['title'])}»\nالاسم: {esc(name)}\nID: {u.id}",
                                       reply_markup=okb.as_markup())
            except Exception:
                pass
        await msg.answer("⏳ تم إرسال طلبك، بانتظار موافقة المنظّم.")
        return await cb.answer() if cb else None
    link = f"https://t.me/{ctx.bot_username}?start=v_{ev_id}_{cid}"
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 ترتيبي", callback_data=f"myrank:{ev_id}")
    kb.button(text="📤 شارك رابطي", url="https://t.me/share/url?url=" + quote(link))
    if ev["channel_id"]:
        kb.button(text=REPOST_BTN, callback_data=f"rpq:{cid}")
    kb.adjust(2)
    await msg.answer(t(lang, "cand_ok", link=link), reply_markup=kb.as_markup())
    await post_candidate(bot, db, ev, cid)   # منشور باسمه في قناة المسابقة: ❤️ + نسخ الكود
    await refresh_post(bot, db, ev_id, force=True)
    if cb:
        await cb.answer()


@router.callback_query(F.data.startswith("vote:"))
async def vote(cb: CallbackQuery, bot: Bot):
    db = ctx.db
    uid = cb.from_user.id
    if time.time() - _last_vote.get(uid, 0) < 1:
        return await cb.answer(t(await lang_of(uid), "slow"))
    _last_vote[uid] = time.time()
    await db.touch_user(cb.from_user)
    _, e, c = cb.data.split(":")
    ev, lang = await load_active(cb, int(e))
    if not ev or ev["kind"] != "votes":
        return
    age = now() - (await db.val("SELECT created_at FROM users WHERE user_id=?", uid) or 0)
    need = int(float(db.get("vote_min_age")) * 60)
    if age < need and not ctx.is_admin(uid):   # حسابات جديدة بالبوت لا تصوّت فوراً (ضد الرشق)
        return await cb.answer(t(lang, "vote_wait", m=(need - age) // 60 + 1), show_alert=True)
    cand_row = await db.one("SELECT * FROM candidates WHERE approved=1 AND id=? AND event_id=?", int(c), ev["id"])
    if not cand_row:
        return await cb.answer(t(lang, "ev_none"), show_alert=True)
    if cand_row["user_id"] == uid:
        return await cb.answer(t(lang, "self_vote"), show_alert=True)
    fails = await check_user(bot, db, ev, uid)
    if fails:
        return await fails_screen(cb, ev, fails, cb.data)
    n = await db.run("INSERT OR IGNORE INTO votes(event_id,voter_id,candidate_id,created_at) VALUES(?,?,?,?)",
                     ev["id"], uid, cand_row["id"], now())
    if not n:
        return await cb.answer(t(lang, "voted_before"), show_alert=True)
    await cb.answer(t(lang, "voted", name=cand_label(ev, cand_row)), show_alert=True)
    schedule_cand_refresh(bot, db, cand_row["id"])
    await notify_vote(bot, db, ev, cb.from_user, cand_row)   # لمالك المسابقة وللمتسابق
    await check_spike(bot, db, ev, cand_row["id"])
    if ev["vote_goal"]:   # وصل أحد المتسابقين للعدد المطلوب: تنتهي المسابقة
        got = await db.val("SELECT COUNT(*) FROM votes WHERE candidate_id=?", cand_row["id"])
        if got >= ev["vote_goal"]:
            return await finish_event(bot, db, ev["id"])
    await refresh_post(bot, db, ev["id"])


@router.callback_query(F.data.startswith("evstat:"))
async def evstat(cb: CallbackQuery):
    """زر «إحصائيات المسابقة» بالقناة: أعلى المتسابقين وإجمالي الأصوات."""
    db = ctx.db
    ev_id = int(cb.data[7:])
    n = await db.val("SELECT COUNT(*) FROM candidates WHERE approved=1 AND event_id=?", ev_id) or 0
    total = await db.val("SELECT COUNT(*) FROM votes WHERE event_id=?", ev_id) or 0
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    rows = await db.all(
        "SELECT c.name, c.num, COUNT(v.voter_id) AS votes FROM candidates c LEFT JOIN votes v ON v.candidate_id=c.id "
        "WHERE c.approved=1 AND c.event_id=? GROUP BY c.id ORDER BY votes DESC, c.created_at LIMIT 3", ev_id)
    txt = f"📊 المتسابقون: {n} • الأصوات: {total}\n" + "\n".join(
        f"{i}. {cand_label(ev, r)[:20]} — {r['votes']}" for i, r in enumerate(rows, 1))
    await cb.answer(txt[:195], show_alert=True)


@router.callback_query(F.data.startswith("rank:"))
async def rank(cb: CallbackQuery):
    ev_id = int(cb.data[5:])
    ev = await ctx.db.one("SELECT * FROM events WHERE id=?", ev_id)
    rows = await ctx.db.all(
        "SELECT c.name, c.num, COUNT(v.voter_id) AS votes FROM candidates c LEFT JOIN votes v ON v.candidate_id=c.id "
        "WHERE c.approved=1 AND c.event_id=? GROUP BY c.id ORDER BY votes DESC, c.created_at LIMIT 5", ev_id)
    txt = "\n".join(f"{i}. {cand_label(ev, r)} — {r['votes']}" for i, r in enumerate(rows, 1)) or "—"
    await cb.answer(txt[:190], show_alert=True)


@router.callback_query(F.data.startswith("rep:"))
async def report(cb: CallbackQuery, bot: Bot):
    ev_id = int(cb.data[4:])
    await ctx.db.run("INSERT INTO reports(reporter_id,event_id,reason,created_at) VALUES(?,?,?,?)",
                     cb.from_user.id, ev_id, "report", now())
    for uid in ctx.mods | set(OWNER_IDS):
        await safe_send(bot, uid, f"🚩 بلاغ جديد على الفعالية #{ev_id}")
    await cb.answer(t(await lang_of(cb.from_user.id), "reported"), show_alert=True)


# ───────────── الأقسام والترتيب ─────────────
@router.callback_query(F.data == "m:dir")
async def m_dir(cb: CallbackQuery):
    lang = await lang_of(cb.from_user.id)
    if ctx.db.get("feat_directory") != "1":
        return await cb.answer(t(lang, "feat_off"), show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔴 الفعاليات الجارية الآن", callback_data="dir:live")
    kb.button(text="🏆 قنوات المسابقات", callback_data="dir:votes")
    kb.button(text="🎡 قنوات الروليت", callback_data="dir:roulette")
    kb.button(text="🌐 قنوات رولت القنوات", callback_data="dir:chroulette")
    kb.button(text="🏅 سجل الفائزين", callback_data="dir:wins")
    kb.button(text="🔥 الأكثر جلباً للأعضاء", callback_data="dir:top:all")
    kb.button(text="🥇 أفضل المنظّمين", callback_data="dir:lead")
    kb.button(text=t(lang, "btn_home"), callback_data="m:home")
    kb.adjust(2)
    await show(cb, "🌟 <b>الأقسام</b>", kb.as_markup())
    await cb.answer()


def channel_buttons(kb, rows):
    for r in rows:
        kb.button(text=r["title"] or "?", callback_data=f"dir:ch:{r['chat_id']}")


@router.callback_query(F.data.in_({"dir:votes", "dir:roulette", "dir:chroulette"}))
async def dir_kind(cb: CallbackQuery):
    kind = cb.data[4:]
    rows = await ctx.db.all(
        "SELECT c.chat_id, c.title, COUNT(*) AS n FROM events e JOIN channels c ON c.chat_id=e.channel_id "
        "WHERE e.kind=? AND e.status='active' AND c.active=1 GROUP BY c.chat_id ORDER BY n DESC LIMIT 20", kind)
    kb = InlineKeyboardBuilder()
    channel_buttons(kb, rows)
    kb.button(text="⬅️", callback_data="m:dir")
    kb.adjust(2)
    title = {"votes": "🏆 قنوات المسابقات النشطة", "roulette": "🎡 قنوات الروليت النشطة",
             "chroulette": "🌐 قنوات رولت القنوات النشطة"}[kind]
    await show(cb, title + ("" if rows else "\n\nلا توجد قنوات الآن."), kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("dir:top:"))
async def dir_top(cb: CallbackQuery):
    period = cb.data.split(":")[2]
    since = {"day": now() - 86400, "week": now() - 7 * 86400}.get(period, 0)
    rows = await top_channels(ctx.db, since)
    kb = InlineKeyboardBuilder()
    for label, p in (("اليوم", "day"), ("الأسبوع", "week"), ("الكل", "all")):
        kb.button(text=label, callback_data=f"dir:top:{p}")
    for r in rows:
        kb.button(text=f"{r['title']} • {r['brought']}", callback_data=f"dir:ch:{r['channel_id']}")
    kb.button(text="⬅️", callback_data="m:dir")
    kb.adjust(3, 1)
    await show(cb, "🔥 <b>الأكثر جلباً للأعضاء</b>" + ("" if rows else "\n\nلا بيانات بعد."), kb.as_markup())
    await cb.answer()


@router.callback_query(F.data == "dir:lead")
async def dir_lead(cb: CallbackQuery):
    rows = await ctx.db.all(
        "SELECT u.user_id,u.first_name,u.username, COUNT(*) AS n FROM referrals r JOIN users u ON u.user_id=r.owner_id "
        "WHERE r.status IN ('pending','valid') GROUP BY r.owner_id ORDER BY n DESC LIMIT 10")
    txt = "🥇 <b>أفضل المنظّمين</b>\n\n" + ("\n".join(f"{i}. {esc(r['first_name'] or r['username'] or str(r['user_id']))} — {r['n']}"
                                                      for i, r in enumerate(rows, 1)) or "لا بيانات بعد.")
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️", callback_data="m:dir")
    await show(cb, txt, kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("dir:ch:"))
async def dir_channel(cb: CallbackQuery):
    db = ctx.db
    chat_id = int(cb.data.split(":")[2])
    ch = await db.one("SELECT * FROM channels WHERE chat_id=?", chat_id)
    if not ch:
        return await cb.answer("—", show_alert=True)
    brought = await db.one(
        "SELECT SUM(CASE WHEN r.status IN ('pending','valid') THEN 1 ELSE 0 END) AS b, "
        "SUM(CASE WHEN r.status='valid' THEN 1 ELSE 0 END) AS v FROM referrals r "
        "JOIN invite_links l ON l.code=r.link_code WHERE l.channel_id=?", chat_id)
    active = await db.all("SELECT id,kind,title FROM events WHERE channel_id=? AND status='active' LIMIT 10", chat_id)
    ended = await db.val("SELECT COUNT(*) FROM events WHERE channel_id=? AND status='ended'", chat_id)
    txt = (f"📺 <b>{esc(ch['title'] or '')}</b>\n\n👥 جلبت للبوت: {brought['b'] or 0} (معتمد: {brought['v'] or 0})\n"
           f"🏁 فعاليات منتهية: {ended}\n\n🔴 النشطة الآن:" + ("" if active else " —"))
    kb = InlineKeyboardBuilder()
    for e in active:
        kb.button(text=f"{KIND_ICON.get(e['kind'], '')} {plain_text(e['title'])}", callback_data=f"ev:{e['id']}")
    if ch["username"]:
        kb.button(text="↗️ فتح القناة", url=f"https://t.me/{ch['username']}")
    kb.button(text="⬅️", callback_data="m:dir")
    kb.adjust(2)
    await show(cb, txt, kb.as_markup())
    await cb.answer()


# ───────────── روابطي ومكافآتي ─────────────
@router.callback_query(F.data == "m:links")
async def m_links(cb: CallbackQuery):
    db = ctx.db
    uid = cb.from_user.id
    lang = await lang_of(uid)
    await ensure_default_link(db, uid)
    links = await owner_links(db, uid)
    lines = ["🔗 <b>روابطك ومكافآتك</b>\n"]
    for l in links:
        name = "الرابط العام" if l["is_default"] else (l["ch_title"] or l["title"] or "قناة")
        url = f"https://t.me/{ctx.bot_username}?start=ref_{l['code']}"
        lines.append(f"<b>{esc(name)}</b>\n{url}\n"
                     f"✅ معتمد: {l['valid']} • ⏳ بالانتظار: {l['pending']}\n")
    lines.append("كل من يفعّل البوت لأول مرة عبر رابطك يُحتسب لك مرة وحدة فقط.")
    bal, _, _ = await points_balance(db, uid)
    lines.append(f"\n⭐ رصيدك: {bal} نقطة (كل إحالة مؤكدة = نقطة، والنجمة = نقطة)")
    kb = InlineKeyboardBuilder()
    kb.button(text="💸 السحب", callback_data="m:wd")
    kb.button(text=t(lang, "btn_home"), callback_data="m:home")
    kb.adjust(2)
    await show(cb, "\n".join(lines), kb.as_markup())
    await cb.answer()


@router.callback_query(F.data == "pay:req")
async def pay_req(cb: CallbackQuery, bot: Bot):
    db = ctx.db
    res = await create_payout(db, cb.from_user.id)
    if res == "exists":
        return await cb.answer("لديك طلب صرف قيد المراجعة.", show_alert=True)
    if not res:
        return await cb.answer("لا يوجد رصيد مستحق بعد. أكمل العدد المطلوب أولاً.", show_alert=True)
    await cb.answer("✅ تم إرسال طلب الصرف للمراجعة", show_alert=True)
    owner = await db.one("SELECT user_id,username,first_name FROM users WHERE user_id=?", cb.from_user.id)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ موافقة", callback_data=f"pay:approve:{res['id']}")
    kb.button(text="❌ رفض", callback_data=f"pay:reject:{res['id']}")
    kb.adjust(2)
    q = await owner_quality(db, cb.from_user.id)
    ret = await retention_sample(bot, db, res["id"])
    flag = await db.val("SELECT reason FROM flags WHERE owner_id=?", cb.from_user.id)
    report = (f"\n📈 الجودة: معتمد {q['valid']} • انتظار {q['pending']} • ملغي {q['invalid']} • قليلو التفاعل {q['inactive']}")
    if ret:
        report += f"\n🔎 عيّنة البقاء بقنواتك الإجبارية: {ret[1]} من {ret[0]}"
    if flag:
        report += f"\n🚨 مُعلَّم: {flag}"
    for uid in set(OWNER_IDS):
        await safe_send(bot, uid, f"💰 طلب صرف #{res['id']}\nالمستخدم: {mention(owner)} ({owner['user_id']})\n"
                                  f"المبلغ: {res['amount']}$ عن {res['count']} عضو معتمد{report}", reply_markup=kb.as_markup())
    await audit(db, cb.from_user.id, "payout_request", res["id"])


# ───────────── تتبع حالة البوت والقنوات والتعليقات ─────────────
@router.my_chat_member()
async def on_my_chat_member(ev: ChatMemberUpdated):
    st = ev.new_chat_member.status
    if ev.chat.type == "private":
        if st in ("kicked", "left"):
            await ctx.db.run("UPDATE users SET blocked_bot=1 WHERE user_id=?", ev.chat.id)
        elif st == "member":
            await ctx.db.run("UPDATE users SET blocked_bot=0 WHERE user_id=?", ev.chat.id)
    elif ev.chat.type == "channel":
        if st in ("kicked", "left"):
            await ctx.db.run("UPDATE channels SET active=0 WHERE chat_id=?", ev.chat.id)
        elif st == "administrator":
            await ctx.db.run("UPDATE channels SET active=1 WHERE chat_id=?", ev.chat.id)


def _inside(member):
    return member.status in ("member", "administrator", "creator") or \
        (member.status == "restricted" and bool(getattr(member, "is_member", False)))


@router.chat_member()
async def on_chat_member(upd: ChatMemberUpdated, bot: Bot):
    if _inside(upd.old_chat_member) and not _inside(upd.new_chat_member):
        await on_left_chat(bot, ctx.db, upd.chat.id, upd.new_chat_member.user.id)


@router.message(F.chat.type.in_({"group", "supergroup"}), F.text)
async def group_text(m: Message):
    if not m.from_user or m.from_user.is_bot:
        return
    if m.sender_chat or getattr(m, "is_automatic_forward", False):
        return
    rows = await ctx.db.all("SELECT id FROM events WHERE status='active' AND comment_chat=?", m.chat.id)
    for r in rows:
        await ctx.db.run("INSERT OR IGNORE INTO comment_hits(event_id,user_id) VALUES(?,?)", r["id"], m.from_user.id)


# ───────────── البوابة، ملفي، النشر، الفعاليات الجارية، سجل الفائزين ─────────────
@router.callback_query(F.data == "gate:check")
async def gate_check(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    await ctx.db.touch_user(cb.from_user)
    clear_gate(uid)
    lang = await lang_of(uid)
    if not ctx.is_admin(uid) and await gate_missing(bot, ctx.db, uid):
        return await cb.answer(t(lang, "gate_no"), show_alert=True)
    await cb.answer("✅")
    await gate(cb.message, uid, bot)


REPOST_BTN = "🔁 إعادة نشر تصويتي بالقناة"
REPOST_GAP = 3600   # مدة الانتظار بين إعادتي نشر لنفس المتسابق


@router.callback_query(F.data.regexp(r"^rpq:\d+$"))
async def repost_ask(cb: CallbackQuery, bot: Bot):
    """المتسابق يطلب إعادة نشر منشوره؛ لا يُنشر شيء قبل موافقة المنظّم."""
    db = ctx.db
    c = await db.one("SELECT * FROM candidates WHERE id=? AND approved=1", int(cb.data[4:]))
    if not c or c["user_id"] != cb.from_user.id:
        return await cb.answer("هذا الزر لصاحب المشاركة فقط.", show_alert=True)
    ev = await db.one("SELECT * FROM events WHERE id=? AND status='active' AND end_at>?", c["event_id"], now())
    if not ev or not ev["channel_id"]:
        return await cb.answer("المسابقة انتهت.", show_alert=True)
    if now() - (c["repost_at"] or 0) < REPOST_GAP:
        return await cb.answer("أُعيد نشر تصويتك قبل قليل، حاول بعد ساعة.", show_alert=True)
    if not await db.run("UPDATE candidates SET repost_req=? WHERE id=? AND COALESCE(repost_req,0)<?",
                        now(), c["id"], now() - REPOST_GAP):
        return await cb.answer("طلبك بانتظار موافقة المنظّم.", show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ موافق", callback_data=f"rpd:ok:{c['id']}")
    kb.button(text="❌ رفض", callback_data=f"rpd:no:{c['id']}")
    targets = {ev["owner_id"]} | {r["user_id"] for r in
                                  await db.all("SELECT user_id FROM event_managers WHERE event_id=?", ev["id"])}
    label = f" ({cand_label(ev, c)})" if ev["anon"] else ""
    sent = False
    for tid in targets:
        if await safe_send(bot, tid, f"🔁 طلب إعادة نشر تصويت في «{rich_html(ev['title'])}»\n"
                                     f"المتسابق: {esc(c['name'])}{label}", reply_markup=kb.as_markup()):
            sent = True
    if not sent:
        await db.run("UPDATE candidates SET repost_req=0 WHERE id=?", c["id"])
        return await cb.answer("تعذر الوصول للمنظّم.", show_alert=True)
    await cb.answer("✅ أُرسل طلبك للمنظّم.", show_alert=True)


@router.callback_query(F.data.regexp(r"^rpd:(ok|no):\d+$"))
async def repost_decide(cb: CallbackQuery, bot: Bot):
    db = ctx.db
    _, act, cid = cb.data.split(":")
    c = await db.one("SELECT * FROM candidates WHERE id=?", int(cid))
    ev = await db.one("SELECT * FROM events WHERE id=?", c["event_id"]) if c else None
    if not ev:
        return await cb.answer("المشاركة لم تعد موجودة.", show_alert=True)
    uid = cb.from_user.id
    if ev["owner_id"] != uid and not ctx.is_admin(uid) and not await db.one(
            "SELECT 1 FROM event_managers WHERE event_id=? AND user_id=?", ev["id"], uid):
        return await cb.answer("غير مسموح", show_alert=True)
    if not await db.run("UPDATE candidates SET repost_req=0 WHERE id=? AND repost_req>0", c["id"]):
        return await cb.answer("تم الرد على هذا الطلب مسبقاً.", show_alert=True)
    title = rich_html(ev["title"])
    if act == "no":
        note, msg = "❌ تم الرفض", f"❌ لم يوافق المنظّم على إعادة نشر تصويتك في «{title}»."
    elif ev["status"] != "active":
        note, msg = "⌛ المسابقة انتهت", f"⌛ انتهت مسابقة «{title}»."
    elif await repost_candidate(bot, db, ev, c["id"]):
        await db.run("UPDATE candidates SET repost_at=? WHERE id=?", now(), c["id"])
        note, msg = "✅ تم النشر", f"✅ وافق المنظّم وأُعيد نشر تصويتك في «{title}»."
    else:
        note, msg = "⚠️ تعذر النشر، تأكد من صلاحيات البوت", f"⚠️ تعذرت إعادة نشر تصويتك في «{title}»."
    await safe_send(bot, c["user_id"], msg)
    await cb.message.edit_text(f"{cb.message.html_text}\n\n{note}")
    await cb.answer()


@router.callback_query(F.data.startswith("myrank:"))
async def myrank(cb: CallbackQuery):
    rows = await ctx.db.all(
        "SELECT c.user_id, COUNT(v.voter_id) AS votes FROM candidates c LEFT JOIN votes v ON v.candidate_id=c.id "
        "WHERE c.approved=1 AND c.event_id=? GROUP BY c.id ORDER BY votes DESC, c.created_at", int(cb.data[7:]))
    for i, r in enumerate(rows):
        if r["user_id"] == cb.from_user.id:
            txt = f"📊 ترتيبك: {i + 1} من {len(rows)}\n🗳 أصواتك: {r['votes']}"
            if i > 0:
                txt += f"\n⬆️ تحتاج {rows[i - 1]['votes'] - r['votes'] + 1} صوت للمركز الأعلى"
            return await cb.answer(txt, show_alert=True)
    await cb.answer("لست مسجلاً كمتسابق", show_alert=True)


@router.callback_query(F.data == "m:me")
async def m_me(cb: CallbackQuery):
    db, uid = ctx.db, cb.from_user.id
    lang = await lang_of(uid)
    joined = await db.val("SELECT COUNT(*) FROM participants WHERE user_id=?", uid)
    voted = await db.val("SELECT COUNT(*) FROM votes WHERE voter_id=?", uid)
    wins = await db.val("SELECT COUNT(*) FROM winners WHERE user_id=?", uid)
    made = await db.val("SELECT COUNT(*) FROM events WHERE owner_id=?", uid)
    q = await owner_quality(db, uid)
    txt = (f"👤 <b>ملفي</b>\n\n🎡 شاركت بـ {joined} فعالية • 🏆 فزت {wins} مرة • 🗳 صوّتّ {voted} مرة\n"
           f"🎯 فعالياتي: {made}\n🔗 جلبت للبوت: {q['valid'] + q['pending']} (معتمد {q['valid']})")
    await show(cb, txt, home_kb(lang))
    await cb.answer()


@router.callback_query(F.data == "m:share")
async def m_share(cb: CallbackQuery):
    uid = cb.from_user.id
    lang = await lang_of(uid)
    code = await ensure_default_link(ctx.db, uid)
    link = f"https://t.me/{ctx.bot_username}?start=ref_{code}"
    promo = "🎡 بوت روليت ومسابقات: انشر فعاليتك بقناتك وكبّرها، وشارك واربح جوائز!"
    kb = InlineKeyboardBuilder()
    kb.button(text="📤 شارك الآن", url="https://t.me/share/url?url=" + quote(link) + "&text=" + quote(promo))
    kb.button(text=t(lang, "btn_home"), callback_data="m:home")
    kb.adjust(2)
    await show(cb, f"📣 <b>انشر البوت</b>\nكل من يفعّل البوت عبر رابطك يُحتسب لك.\n\n{promo}\n{link}", kb.as_markup())
    await cb.answer()


@router.callback_query(F.data == "dir:live")
async def dir_live(cb: CallbackQuery):
    rows = await ctx.db.all("SELECT id,kind,title,featured FROM events WHERE status='active' AND end_at>? "
                            "ORDER BY featured DESC, end_at LIMIT 15", now())
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"{'⭐ ' if r['featured'] else ''}{KIND_ICON.get(r['kind'], '')} {plain_text(r['title'])}", callback_data=f"ev:{r['id']}")
    kb.button(text="⬅️", callback_data="m:dir")
    kb.adjust(2)
    await show(cb, "🔴 <b>الفعاليات الجارية الآن</b>" + ("" if rows else "\n\nلا توجد فعاليات حالياً."), kb.as_markup())
    await cb.answer()


@router.callback_query(F.data == "dir:wins")
async def dir_wins(cb: CallbackQuery):
    rows = await ctx.db.all(
        "SELECT e.title, w.place, u.user_id, u.first_name, u.username FROM winners w JOIN events e ON e.id=w.event_id "
        "JOIN users u ON u.user_id=w.user_id ORDER BY e.end_at DESC, w.place LIMIT 15")
    txt = "🏅 <b>سجل الفائزين</b>\n\n" + ("\n".join(f"{rich_html(r['title'])} — #{r['place']} {mention(r)}" for r in rows) or "لا فائزين بعد.")
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️", callback_data="m:dir")
    await show(cb, txt, kb.as_markup())
    await cb.answer()

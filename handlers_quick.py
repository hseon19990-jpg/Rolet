"""⚡ رولت سريع + تعديل شروط فعالية منشورة."""
from html import escape as esc

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import ctx
from richtext import rich_html
from handlers_events import (lang_of, publish_event, register_channel, resolve_group)
from i18n import t
from services import audit, refresh_post, reroll_winner, user_row, winner_markups
from ui import channel_url, is_channel_admin, resolve_channel, show

router = Router()
NOT_CMD = ~F.text.startswith("/")


class Quick(StatesGroup):
    winners = State()
    goal = State()
    channel = State()


class EvCond(StatesGroup):
    wait = State()


# ───── رولت سريع ─────
@router.callback_query(F.data == "quick:start")
async def quick_start(cb: CallbackQuery, state: FSMContext):
    db, uid = ctx.db, cb.from_user.id
    lang = await lang_of(uid)
    if db.get("feat_roulette") != "1":
        return await cb.answer(t(lang, "feat_off"), show_alert=True)
    mx = int(db.get("max_active_events"))
    n = await db.val("SELECT COUNT(*) FROM events WHERE owner_id=? AND status='active'", uid)
    if n >= mx and not ctx.is_admin(uid):
        return await cb.answer(t(lang, "limit", n=mx), show_alert=True)
    await state.clear()
    await state.set_state(Quick.winners)
    kb = InlineKeyboardBuilder()
    for k in (1, 2, 3, 5, 10):
        kb.button(text=str(k), callback_data=f"qw:{k}")
    kb.adjust(5)
    await cb.answer()
    await cb.message.answer("⚡ <b>رولت سريع</b>\n👑 كم عدد الفائزين؟", reply_markup=kb.as_markup())


async def ask_goal(target, state, winners):
    await state.update_data(winners=winners)
    await state.set_state(Quick.goal)
    kb = InlineKeyboardBuilder()
    kb.button(text="♾ مفتوح", callback_data="qg:0")
    await target.answer("👥 كم عدد المشاركين؟ أرسل رقماً أو اضغط «مفتوح».", reply_markup=kb.as_markup())


@router.callback_query(StateFilter(Quick.winners), F.data.startswith("qw:"))
async def cb_winners(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await ask_goal(cb.message, state, int(cb.data[3:]))


@router.message(StateFilter(Quick.winners), F.text, NOT_CMD)
async def in_winners(m: Message, state: FSMContext):
    txt = m.text.strip()
    if not txt.isdecimal() or not 1 <= int(txt) <= 100:
        return await m.answer("اكتب رقماً من 1 إلى 100")
    await ask_goal(m, state, int(txt))


async def pick_channel(target, uid, state, bot, goal):
    await state.update_data(goal=goal)
    await state.set_state(Quick.channel)
    rows = await ctx.db.all("SELECT c.chat_id,c.title FROM channels c JOIN channel_admins a ON a.chat_id=c.chat_id "
                            "WHERE a.user_id=? AND c.active=1", uid)
    if len(rows) == 1:   # قناة واحدة: ننشر مباشرة
        return await finish_quick(target, uid, state, bot, rows[0]["chat_id"])
    if not rows:
        return await target.answer("📺 أرسل @يوزر القناة أو حوّل منشوراً منها (البوت وأنت مشرفان فيها).")
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"📺 {r['title']}", callback_data=f"qch:{r['chat_id']}")
    kb.adjust(2)
    await target.answer("📺 وين أنشرها؟", reply_markup=kb.as_markup())


async def finish_quick(target, uid, state, bot, channel_id):
    d = await state.get_data()
    await state.set_data({"kind": "roulette", "title": "رولت سريع", "winners": d["winners"], "goal": d["goal"],
                          "hours": 24 * 365 * 10, "draw_mode": "auto", "channel": channel_id, "extra": []})
    await publish_event(target, uid, state, bot)


@router.callback_query(StateFilter(Quick.goal), F.data == "qg:0")
async def cb_goal(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await cb.answer()
    await pick_channel(cb.message, cb.from_user.id, state, bot, 0)


@router.message(StateFilter(Quick.goal), F.text, NOT_CMD)
async def in_goal(m: Message, state: FSMContext, bot: Bot):
    txt = m.text.strip()
    if not txt.isdecimal() or not 1 <= int(txt) <= 10_000_000:
        return await m.answer("اكتب رقماً صحيحاً أو اضغط «مفتوح».")
    await pick_channel(m, m.from_user.id, state, bot, int(txt))


@router.callback_query(StateFilter(Quick.channel), F.data.startswith("qch:"))
async def cb_channel(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await cb.answer()
    await finish_quick(cb.message, cb.from_user.id, state, bot, int(cb.data[4:]))


@router.message(StateFilter(Quick.channel), F.text | F.forward_origin)
async def in_channel(m: Message, state: FSMContext, bot: Bot):
    chat, err = await resolve_channel(m, bot)
    if err:
        return await m.answer(err)
    await register_channel(m.from_user.id, chat)
    await finish_quick(m, m.from_user.id, state, bot, chat.id)


# ───── تعديل شروط فعالية منشورة ─────
async def can_manage(ev, uid):
    return bool(ev) and ev["status"] == "active" and (
        ev["owner_id"] == uid or ctx.is_admin(uid) or bool(await ctx.db.one(
            "SELECT 1 FROM event_managers WHERE event_id=? AND user_id=?", ev["id"], uid)))


async def get_event(ev_id):
    return await ctx.db.one("SELECT * FROM events WHERE id=?", ev_id)


async def conditions_view(ev):
    eid = ev["id"]
    own = await ctx.db.val("SELECT 1 FROM event_channels WHERE event_id=? AND chat_id=?", eid, ev["channel_id"])

    def mark(v):
        return "✅" if v else "❌"

    kb = InlineKeyboardBuilder()
    for text, data in (
            (f"🔐 التحقق {mark(ev['verify'])}", f"evct:{eid}:ver"),
            (f"📺 قناتي {mark(own)}", f"evct:{eid}:own"),
            (f"💎 بريميوم {mark(ev['need_premium'])}", f"evct:{eid}:prem"),
            (f"💬 تعليق {mark(ev['comment_url'] or ev['comment_chat'])}", f"evct:{eid}:com"),
            (f"🤖 تفعيل بوت {mark(ev['need_bot_url'])}", f"evct:{eid}:bot"),
            (f"🗳 تصويت {mark(ev['vote_url'])}", f"evct:{eid}:vote")):
        kb.button(text=text, callback_data=data)
    if ev["kind"] == "roulette":
        kb.button(text=f"🎟 الدعوات {mark(ev['invite_bonus'])}", callback_data=f"evct:{eid}:inv")
    kb.button(text="📢 القنوات", callback_data=f"evmc:{eid}")
    kb.button(text="✏️ الوصف", callback_data=f"evdesc:{eid}")
    kb.button(text="⬅️ رجوع", callback_data=f"evm:{eid}")
    kb.adjust(2)
    return (f"📌 <b>شروط «{rich_html(ev['title'])}»</b> (#{eid})\n"
            "اضغط الشرط لتفعيله أو إلغائه. يتحدث المنشور مباشرة، ومن لا يستوفي الشروط لا يفوز بالسحب."), kb.as_markup()


@router.callback_query(F.data.startswith("evc:"))
async def ev_conditions(cb: CallbackQuery, state: FSMContext):
    ev = await get_event(int(cb.data[4:]))
    if not await can_manage(ev, cb.from_user.id):
        return await cb.answer("غير مسموح", show_alert=True)
    await state.clear()
    await show(cb, *await conditions_view(ev))
    await cb.answer()


async def changed(bot, ev_id, uid, what):
    await audit(ctx.db, uid, "event_cond_edit", f"{ev_id}:{what}")
    await refresh_post(bot, ctx.db, ev_id, force=True)


async def set_comment(ev_id, chat_id, url):
    await ctx.db.run("UPDATE events SET comment_chat=?, comment_url=?, comment_text=? WHERE id=?",
                     chat_id, url, None if chat_id or not url else "confirm", ev_id)
    await ctx.db.run("DELETE FROM comment_hits WHERE event_id=?", ev_id)   # تأكيدات المنشور القديم لا تنتقل


ASK = {"com": "💬 أرسل <b>رابط المنشور</b> المطلوب التعليق عليه (مثل https://t.me/channel/123).",
       "bot": "🤖 أرسل رابط البوت المطلوب تفعيله (يبدأ بـ https://t.me/).",
       "vote": "🗳 أرسل رابط التعليق المطلوب التصويت عليه (يبدأ بـ https://t.me/)."}


@router.callback_query(F.data.startswith("evct:"))
async def ev_toggle(cb: CallbackQuery, state: FSMContext, bot: Bot):
    _, eid, act = cb.data.split(":")
    db, uid = ctx.db, cb.from_user.id
    ev = await get_event(int(eid))
    if not await can_manage(ev, uid):
        return await cb.answer("غير مسموح", show_alert=True)
    eid = ev["id"]
    current = {"com": ev["comment_url"] or ev["comment_chat"], "bot": ev["need_bot_url"], "vote": ev["vote_url"]}
    if act == "ver":
        await db.run("UPDATE events SET verify=1-COALESCE(verify,1) WHERE id=?", eid)
    elif act == "prem":
        await db.run("UPDATE events SET need_premium=1-COALESCE(need_premium,0) WHERE id=?", eid)
    elif act == "inv":
        await db.run("UPDATE events SET invite_bonus=? WHERE id=?", 0 if ev["invite_bonus"] else 5, eid)
    elif act == "own":
        if not await db.run("DELETE FROM event_channels WHERE event_id=? AND chat_id=?", eid, ev["channel_id"]):
            try:
                ch = await bot.get_chat(ev["channel_id"])
                await db.run("INSERT OR IGNORE INTO event_channels(event_id,chat_id,title,username,url) VALUES(?,?,?,?,?)",
                             eid, ch.id, ch.title, ch.username, await channel_url(bot, ch))
            except Exception:
                return await cb.answer("❌ تعذر الوصول للقناة.", show_alert=True)
    elif act in current:
        if current[act]:   # مفعّل: الضغط يلغيه
            if act == "com":
                await set_comment(eid, None, None)
            elif act == "bot":
                await db.run("UPDATE events SET need_bot_url=NULL WHERE id=?", eid)
                await db.run("DELETE FROM confirms WHERE event_id=?", eid)
            else:
                await db.run("UPDATE events SET vote_url=NULL WHERE id=?", eid)
                await db.run("DELETE FROM vote_confirms WHERE event_id=?", eid)
        else:
            await state.set_state(EvCond.wait)
            await state.update_data(ev_id=eid, ask=act)
            await cb.answer()
            return await cb.message.answer(ASK[act] + "\n(للإلغاء: /cancel)")
    else:
        return await cb.answer()
    await changed(bot, eid, uid, act)
    await show(cb, *await conditions_view(await get_event(eid)))
    await cb.answer("✅")


@router.message(StateFilter(EvCond.wait), F.text | F.forward_origin)
async def ev_cond_input(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    ev = await get_event(d.get("ev_id", 0))
    if not await can_manage(ev, m.from_user.id):
        await state.clear()
        return await m.answer("غير مسموح أو انتهت الفعالية.")
    eid, ask = ev["id"], d.get("ask")
    if ask == "com":
        chat, url, err = await resolve_group(m, bot)
        if err:
            return await m.answer(err)
        await set_comment(eid, chat.id if chat else None, url)
    else:
        url = (m.text or "").strip()
        if not url.startswith("https://t.me/"):
            return await m.answer("أرسل رابط يبدأ بـ https://t.me/")
        column = "need_bot_url" if ask == "bot" else "vote_url"
        await ctx.db.run(f"UPDATE events SET {column}=? WHERE id=?", url, eid)
    await state.clear()
    await changed(bot, eid, m.from_user.id, ask)
    text, markup = await conditions_view(await get_event(eid))
    await m.answer(text, reply_markup=markup)


# ───── اختيار فائز آخر (على رسالة النتيجة) ─────
async def can_reroll(ev_id, uid):
    ev = await get_event(ev_id)
    return bool(ev) and ev["status"] == "ended" and (
        ev["owner_id"] == uid or ctx.is_admin(uid) or bool(await ctx.db.one(
            "SELECT 1 FROM event_managers WHERE event_id=? AND user_id=?", ev_id, uid)))


async def winner_rows(ev_id):
    return [await user_row(ctx.db, r["user_id"]) for r in
            await ctx.db.all("SELECT user_id FROM winners WHERE event_id=? ORDER BY place", ev_id)]


async def do_reroll(cb, bot, ev_id, old_uid):
    await cb.answer("جاري الاختيار...")
    ok, res = await reroll_winner(bot, ctx.db, ev_id, old_uid)
    if ok:
        return await audit(ctx.db, cb.from_user.id, "reroll", f"{ev_id}:{old_uid}>{res}")
    try:
        await bot.send_message(cb.from_user.id, f"⚠️ {res}")
    except Exception:
        pass


@router.callback_query(F.data.startswith("rr:"))
async def reroll_start(cb: CallbackQuery, bot: Bot):
    ev_id = int(cb.data[3:])
    if not await can_reroll(ev_id, cb.from_user.id):
        return await cb.answer("🚫 للمنظّم فقط.", show_alert=True)
    rows = await winner_rows(ev_id)
    if not rows:
        return await cb.answer("ماكو فائز.", show_alert=True)
    if len(rows) == 1:
        return await do_reroll(cb, bot, ev_id, rows[0]["user_id"])
    kb = InlineKeyboardBuilder()   # أكثر من فائز: المنظّم يحدد من يُستبدل
    for w in rows:
        kb.button(text=f"🔄 {w['first_name'] or w['username'] or w['user_id']}", callback_data=f"rrp:{ev_id}:{w['user_id']}")
    kb.button(text="↩️ رجوع", callback_data=f"rrb:{ev_id}")
    kb.adjust(2)
    await cb.message.edit_reply_markup(reply_markup=kb.as_markup())
    await cb.answer("اختر الفائز اللي تريد تستبدله")


@router.callback_query(F.data.startswith("rrp:") | F.data.startswith("rrb:"))
async def reroll_pick(cb: CallbackQuery, bot: Bot):
    parts = cb.data.split(":")
    ev_id = int(parts[1])
    if not await can_reroll(ev_id, cb.from_user.id):
        return await cb.answer("🚫 للمنظّم فقط.", show_alert=True)
    if parts[0] == "rrp":
        return await do_reroll(cb, bot, ev_id, int(parts[2]))
    for markup in winner_markups(await winner_rows(ev_id), ev_id):
        try:
            await cb.message.edit_reply_markup(reply_markup=markup)
            break
        except Exception:
            pass
    await cb.answer()

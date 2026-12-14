from aiogram.utils.keyboard import InlineKeyboardBuilder

from i18n import t


import json
import re

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton

import ctx

# ───────────── أزرار ملونة + أيقونات مميزة (Bot API 9.4: style / icon_custom_emoji_id) ─────────────
# style: primary = أزرق • success = أخضر • danger = أحمر
MENU_LAYOUT = (
    (("btn_new", "m:new", "success"),),
    (("btn_events", "m:events", "primary"), ("btn_channels", "m:channels", "primary")),
    (("btn_links", "m:links", "primary"), ("btn_wd", "m:wd", "success")),
    (("btn_dir", "m:dir", "primary"),),
    (("btn_me", "m:me", "success"), ("btn_share", "m:share", "primary")),
    (("btn_rules", "m:rules", "primary"), ("btn_lang", "m:lang", "primary")),
)


def icon_id(key):
    """معرّف الإيموجي المميز لزر معيّن (يُضبط من داخل البوت بالأمر /icon)."""
    try:
        return (json.loads(ctx.db.get("icons") or "{}") or {}).get(key) if ctx.db else None
    except Exception:
        return None


def _drop_leading_emoji(text):
    parts = text.split(" ", 1)
    if len(parts) == 2 and not any(c.isalnum() for c in parts[0]):
        return parts[1]
    return text


def sbtn(text, *, cb=None, url=None, style=None, icon_key=None):
    """زر بلون وأيقونة مميزة. إن لم تُضبط أيقونة يبقى الإيموجي العادي بالنص."""
    extra = {}
    if style:
        extra["style"] = style
    ic = icon_id(icon_key) if icon_key else None
    if ic:
        extra["icon_custom_emoji_id"] = str(ic)
        text = _drop_leading_emoji(text)   # الأيقونة تحلّ محل الإيموجي العادي حتى لا يتكرر
    if url:
        return InlineKeyboardButton(text=text, url=url, **extra)
    return InlineKeyboardButton(text=text, callback_data=cb, **extra)


def menu_kb(lang, admin=False):
    kb = InlineKeyboardBuilder()
    for row in MENU_LAYOUT:
        kb.row(*[sbtn(t(lang, key), cb=cb, style=st, icon_key=key) for key, cb, st in row])
    if admin:
        kb.row(sbtn(t(lang, "btn_admin"), cb="adm:home", style="primary", icon_key="btn_admin"))
    return kb.as_markup()


def _strip_fancy(markup):
    changed = False
    for row in getattr(markup, "inline_keyboard", None) or []:
        for b in row:
            ex = getattr(b, "__pydantic_extra__", None) or {}
            for k in ("style", "icon_custom_emoji_id"):
                if k in ex:
                    ex.pop(k)
                    changed = True
    return changed


class StripFancyOnError(BaseRequestMiddleware):
    """شبكة أمان: إن رفض تليجرام اللون أو الأيقونة لأي سبب، يعيد إرسال نفس الرسالة بدونهما
    بدل أن يتعطل البوت."""

    async def __call__(self, make_request, bot, method):
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as e:
            msg = str(e).lower()
            markup = getattr(method, "reply_markup", None)
            if markup is not None and any(w in msg for w in ("icon", "style", "button", "emoji", "unknown field")):
                if _strip_fancy(markup):
                    return await make_request(bot, method)
            raise


def home_kb(lang):
    kb = InlineKeyboardBuilder()
    kb.button(text=t(lang, "btn_home"), callback_data="m:home")
    return kb.as_markup()


async def gate_screen(target, lang, missing):
    kb = InlineKeyboardBuilder()
    for ch in missing:
        if ch.get("url"):
            kb.button(text=f"📢 {ch.get('title') or ''}", url=ch["url"])
    kb.button(text=t(lang, "btn_retry"), callback_data="gate:check")
    kb.adjust(2)
    await target.answer(t(lang, "gate"), reply_markup=kb.as_markup())


async def show(cb, text, kb=None):
    """يعدّل الرسالة الحالية، وإذا تعذر يرسل رسالة جديدة."""
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        await cb.message.answer(text, reply_markup=kb)


async def resolve_channel(m, bot, need_user_admin=True):
    """يستخرج القناة من منشور محوّل أو @يوزر أو ايدي ويتحقق من الصلاحيات.
    يرجع (chat, None) أو (None, رسالة_خطأ)"""
    chat = None
    fo = getattr(m, "forward_origin", None)
    if fo is not None and getattr(fo, "chat", None) is not None:
        chat = fo.chat
    else:
        txt = (m.text or "").strip()
        if txt.startswith("https://t.me/"):
            txt = "@" + txt.rstrip("/").rsplit("/", 1)[-1]
        if txt.startswith("@") or txt.lstrip("-").isdigit():
            try:
                chat = await bot.get_chat(int(txt) if txt.lstrip("-").isdigit() else txt)
            except Exception:
                return None, "❌ لم أجد القناة. تأكد من اليوزر وأن البوت مشرف فيها."
    if chat is None or chat.type != "channel":
        return None, "أرسل @يوزر القناة، أو حوّل لي منشوراً منها."
    try:
        me = await bot.get_chat_member(chat.id, bot.id)
        if me.status != "administrator":
            return None, "❌ اجعل البوت مشرفاً في القناة أولاً."
        if need_user_admin:
            um = await bot.get_chat_member(chat.id, m.from_user.id)
            if um.status not in ("administrator", "creator"):
                return None, "❌ لازم تكون مشرفاً في هذي القناة."
    except Exception:
        return None, "❌ ما قدرت أتحقق من الصلاحيات. تأكد أن البوت مشرف."
    return chat, None


async def is_channel_admin(bot, chat_id, user_id):
    try:
        m = await bot.get_chat_member(chat_id, user_id)
    except Exception:
        return False
    return m.status in ("administrator", "creator")


async def channel_url(bot, chat):
    if getattr(chat, "username", None):
        return f"https://t.me/{chat.username}"
    try:
        return await bot.export_chat_invite_link(chat.id)
    except Exception:
        return None


async def resolve_channel_loose(m, bot):
    """يقبل القناة بأي شكل (رابط / منشور / @يوزر / ايدي / منشور محوّل) حتى لو البوت غير مشرف.
    يرجع (chat, ملاحظة_أو_None, خطأ_أو_None)."""
    import re
    chat = None
    fo = getattr(m, "forward_origin", None)
    if fo is not None and getattr(fo, "chat", None) is not None:
        chat = fo.chat
    else:
        txt = (getattr(m, "text", None) or getattr(m, "caption", None) or "").strip()
        ref = None
        mm = re.search(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/([^\s/?]+)", txt, re.I)
        if mm:
            name = mm.group(1)
            if name == "c":
                mc = re.search(r"/c/(\d+)", txt)
                ref = int("-100" + mc.group(1)) if mc else None
            elif name.startswith("+") or name == "joinchat":
                return None, None, "❌ روابط الدعوة الخاصة لا أستطيع قراءتها. أرسل @يوزر القناة أو ايديها أو حوّل منشوراً منها."
            else:
                ref = "@" + name
        else:
            u = re.search(r"@([A-Za-z][\w]{3,})", txt)
            i = re.search(r"(?<![\w/])-?\d{6,}(?!\w)", txt)
            ref = ("@" + u.group(1)) if u else (int(i.group(0)) if i else None)
        if ref is None:
            return None, None, "أرسل رابط القناة أو @يوزرها أو ايديها أو حوّل منشوراً منها."
        try:
            chat = await bot.get_chat(ref)
        except Exception:
            return None, None, "❌ لم أجد القناة. تأكد من الرابط/اليوزر."
    if chat.type not in ("channel", "supergroup", "group"):
        return None, None, "❌ أرسل قناة أو مجموعة."
    try:
        admin = (await bot.get_chat_member(chat.id, bot.id)).status == "administrator"
    except Exception:
        admin = False
    note = None if admin else ("⚠️ البوت ليس مشرفاً هناك، فلن يستطيع فحص الاشتراك تلقائياً (يُسمح للجميع بالمرور). "
                               "اجعله مشرفاً ليعمل الفحص.")
    return chat, note, None

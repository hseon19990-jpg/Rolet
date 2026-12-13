"""عين البوت على التعليقات: حساب المالك عبر MTProto (Telethon).
لا يستقبل أي تحديثات (receive_updates=False)؛ يقرأ عند الحاجة فقط، لذلك تكلفته صغيرة.
كل دالة ترجع None عند تعذر الفحص، وعندها لا يُعاقَب أي مشارك."""
import asyncio
import logging
import os
import re
import time

import config

log = logging.getLogger("userbot")

client = None
_pending = {}          # خطوات تسجيل الدخول
_cache = {}            # event_id -> (وقت, comment_url, مجموعة المعلّقين, القراءة كاملة؟)
_lock = asyncio.Lock()
_blocked_until = 0     # FloodWait
MAX_MESSAGES = 10000
FRESH = 10             # أقل فاصل (ثانية) بين قراءتين لنفس الفعالية


def configured():
    return bool(config.API_ID and config.API_HASH)


def session_path():
    # ملف منفصل عن قاعدة البيانات حتى لا تنتقل الجلسة مع النسخ الاحتياطية
    return os.path.join(os.path.dirname(config.DB_PATH) or ".", "owner.session")


def ready():
    return client is not None


def _new_client(session=""):
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    return TelegramClient(StringSession(session), config.API_ID, config.API_HASH,
                          receive_updates=False, flood_sleep_threshold=5)


async def start():
    global client
    if not configured():
        log.info("API_ID/API_HASH غير موجودة: فحص التعليقات بحساب المالك معطّل")
        return
    session = config.TG_SESSION
    if not session and os.path.exists(session_path()):
        with open(session_path()) as f:
            session = f.read().strip()
    if not session:
        return
    try:
        c = _new_client(session)
        await c.connect()
        if await c.is_user_authorized():
            client = c
            log.info("تم ربط حساب المالك")
        else:
            await c.disconnect()
            log.warning("جلسة حساب المالك منتهية: أرسل /userbot")
    except Exception:
        log.exception("userbot start failed")


# ───── تسجيل الدخول ─────
async def send_code(phone):
    await cancel_login()
    c = _new_client()
    await c.connect()
    sent = await c.send_code_request(phone)
    _pending.update(client=c, phone=phone, hash=sent.phone_code_hash)


async def sign_in(code=None, password=None):
    """يرجع "ok" أو "password" (الحساب عليه تحقق بخطوتين)."""
    from telethon.errors import SessionPasswordNeededError
    c = _pending["client"]
    try:
        if password:
            await c.sign_in(password=password)
        else:
            await c.sign_in(_pending["phone"], code, phone_code_hash=_pending["hash"])
    except SessionPasswordNeededError:
        return "password"
    await _save(c)
    return "ok"


async def _save(c):
    global client
    fd = os.open(session_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(c.session.save())
    client = c
    _pending.clear()
    _cache.clear()


async def cancel_login():
    c = _pending.get("client")
    _pending.clear()
    if c:
        try:
            await c.disconnect()
        except Exception:
            pass


async def logout():
    global client
    if client:
        try:
            await client.log_out()
        except Exception:
            log.warning("logout failed", exc_info=True)
    client = None
    _cache.clear()
    if os.path.exists(session_path()):
        os.remove(session_path())


# ───── قراءة التعليقات ─────
def parse_target(url):
    """رابط منشور/قناة → (القناة, رقم المنشور أو None)."""
    m = re.match(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/([^?#]+)", (url or "").strip(), re.I)
    if not m:
        return None
    parts = m.group(1).strip("/").split("/")
    if parts[0] == "c":
        if len(parts) < 2 or not parts[1].isdigit():
            return None
        target, rest = int("-100" + parts[1]), parts[2:]
    elif parts[0].startswith("+") or parts[0] == "joinchat":
        return None
    else:
        target, rest = parts[0], parts[1:]
    post = int(rest[-1]) if rest and rest[-1].isdigit() else None
    return target, post


async def _entity(target):
    try:
        return await client.get_entity(target)
    except ValueError:   # قناة خاصة غير مخزنة بالجلسة بعد
        await client.get_dialogs()
        return await client.get_entity(target)


async def _read(ev):
    target, post = parse_target(ev["comment_url"])
    entity = await _entity(target)
    seen, count = set(), 0
    kw = {"limit": MAX_MESSAGES}
    since = None
    if post:
        kw["reply_to"] = post
    else:   # رابط قناة/كروب بدون منشور: نقرأ رسائل مجموعة النقاش منذ إنشاء الفعالية
        since = ev.get("created_at") or 0
        if getattr(entity, "broadcast", False):
            from telethon.tl.functions.channels import GetFullChannelRequest
            full = await client(GetFullChannelRequest(entity))
            if not full.full_chat.linked_chat_id:
                return None
            entity = next(c for c in full.chats if c.id == full.full_chat.linked_chat_id)
    async for msg in client.iter_messages(entity, **kw):
        if since is not None and msg.date.timestamp() < since:
            return seen, True
        count += 1
        if msg.sender_id and msg.sender_id > 0:
            seen.add(msg.sender_id)
    return seen, count < MAX_MESSAGES


async def commenters(ev, max_age=60):
    """(مجموعة ايديات المعلّقين, هل القراءة كاملة) أو None إذا تعذر الفحص."""
    global _blocked_until
    url = ev.get("comment_url")
    if not ready() or not parse_target(url):
        return None
    async with _lock:
        hit = _cache.get(ev["id"])
        if hit and hit[1] == url and time.time() - hit[0] < max_age:
            return None if hit[2] is None else (hit[2], hit[3])
        if time.time() < _blocked_until:
            return None
        try:
            res = await asyncio.wait_for(_read(ev), 60)
        except Exception as e:
            wait = getattr(e, "seconds", None)
            if wait:
                _blocked_until = time.time() + wait
            log.warning("cannot read comments of event %s: %s", ev["id"], e)
            res = None
        _cache[ev["id"]] = (time.time(), url, res[0] if res else None, res[1] if res else False)
        return res


async def has_commented(ev, uid):
    """True / False / None (تعذر الجزم)."""
    res = await commenters(ev)
    if res and uid not in res[0]:
        res = await commenters(ev, max_age=FRESH)   # ربما علّق قبل لحظات
    if res is None:
        return None
    if uid in res[0]:
        return True
    return False if res[1] else None

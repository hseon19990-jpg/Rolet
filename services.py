"""منطق البوت الأساسي (بدون اعتماد مباشر على aiogram حتى يسهل اختباره)."""
import asyncio
import asyncio as _aio   # نسخة ثابتة (الاختبارات تستبدل asyncio أعلاه)
import hashlib
import logging
import random
import secrets
import string
import time
from html import escape as esc

import ctx
import userbot
from richtext import rich_html
from config import COMMENT_EVERY, OWNER_IDS

log = logging.getLogger("bot")


def now():
    return int(time.time())


def rand_code(n=8):
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(n))


def fmt_time(ts):
    if ts - time.time() > 86400 * 365 * 5:
        return "♾ مفتوحة (ينهيها المنظّم)"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def mention(u):
    name = esc(u.get("first_name") or u.get("username") or str(u["user_id"]))
    return f'<a href="tg://user?id={u["user_id"]}">{name}</a>'


async def audit(db, actor, action, detail=""):
    await db.run("INSERT INTO audit(actor_id,action,detail,created_at) VALUES(?,?,?,?)",
                 actor, action, str(detail), now())


async def safe_send(bot, uid, text, **kw):
    try:
        await bot.send_message(uid, text, **kw)
        return True
    except Exception as e:
        log.info("send to %s failed: %s", uid, e)
        return False


# ───────────── روابط الدعوة والإحالات ─────────────
async def ensure_default_link(db, owner_id):
    await db.run("INSERT OR IGNORE INTO invite_links(code,owner_id,title,is_default,created_at) VALUES(?,?,?,1,?)",
                 rand_code(), owner_id, "default", now())
    return await db.val("SELECT code FROM invite_links WHERE owner_id=? AND is_default=1", owner_id)


async def ensure_channel_link(db, owner_id, chat_id, title):
    await db.run("INSERT OR IGNORE INTO invite_links(code,owner_id,channel_id,title,created_at) VALUES(?,?,?,?,?)",
                 rand_code(), owner_id, chat_id, title, now())
    return await db.val("SELECT code FROM invite_links WHERE owner_id=? AND channel_id=?", owner_id, chat_id)


async def resolve_source(db, payload):
    """يحدد صاحب الرابط من رابط البداية: (owner_id, link_code, source, source_id) أو None."""
    try:
        if payload.startswith("ref_"):
            row = await db.one("SELECT code, owner_id FROM invite_links WHERE code=? AND active=1", payload[4:])
            if row:
                return row["owner_id"], row["code"], "link", None
        elif payload.startswith("ev_") or payload.startswith("v_"):
            eid = int(payload.split("_")[1])
            ev = await db.one("SELECT id, owner_id, channel_id FROM events WHERE id=?", eid)
            if ev:
                code = None
                if ev["channel_id"]:
                    code = await db.val("SELECT code FROM invite_links WHERE owner_id=? AND channel_id=?",
                                        ev["owner_id"], ev["channel_id"])
                if not code:
                    code = await ensure_default_link(db, ev["owner_id"])
                return ev["owner_id"], code, "event", eid
    except (ValueError, IndexError):
        pass
    return None


async def record_referral(db, user_id, src):
    """يسجل الإحالة مرة وحدة فقط لكل مستخدم (user_id مفتاح أساسي) ويمنع الإحالة الذاتية."""
    owner, code, source, sid = src
    if owner == user_id:
        return False
    n = await db.run(
        "INSERT OR IGNORE INTO referrals(user_id,owner_id,link_code,source,source_id,created_at) VALUES(?,?,?,?,?,?)",
        user_id, owner, code, source, sid, now())
    return n == 1


def withdraw_amounts(db):
    out = []
    for x in (db.get("withdraw_amounts") or "").replace(" ", "").split(","):
        if x.isdigit() and int(x) > 0:
            out.append(int(x))
    return sorted(set(out))


def _balance(c, uid, per):
    earned = c.execute("SELECT COUNT(*) FROM referrals WHERE owner_id=? AND status='valid'", (uid,)).fetchone()[0]
    used = c.execute("SELECT COALESCE(SUM(stars),0) FROM star_withdrawals WHERE user_id=? AND status IN ('pending','sent')",
                     (uid,)).fetchone()[0]
    return earned * per, used


async def points_balance(db, uid):
    """يرجع (المتاح, المكتسب, المسحوب/قيد السحب). النجمة = نقطة، والنقاط من الإحالات المؤكدة."""
    per = max(1, int(float(db.get("points_per_ref") or 1)))
    earned, used = await db.tx(lambda c: _balance(c, uid, per))
    return earned - used, earned, used


async def request_withdraw(db, uid, stars):
    """يخصم النقاط بإنشاء طلب سحب. يرجع dict أو \"bad\" (مبلغ غير مسموح) أو \"low\" (رصيد غير كافٍ) أو \"exists\"."""
    if stars not in withdraw_amounts(db):
        return "bad"
    per = max(1, int(float(db.get("points_per_ref") or 1)))

    def fn(c):
        if c.execute("SELECT 1 FROM star_withdrawals WHERE user_id=? AND status='pending'", (uid,)).fetchone():
            return "exists"
        earned, used = _balance(c, uid, per)
        if earned - used < stars:
            return "low"
        wid = c.execute("INSERT INTO star_withdrawals(user_id,stars,created_at) VALUES(?,?,?)", (uid, stars, now())).lastrowid
        return {"id": wid, "stars": stars, "left": earned - used - stars}

    return await db.tx(fn)


async def decide_withdraw(db, wid, action):
    w = await db.one("SELECT * FROM star_withdrawals WHERE id=?", wid)
    if not w or w["status"] != "pending":
        return None
    new = "sent" if action == "sent" else "rejected"   # الرفض يرجّع النقاط تلقائياً (لا تُحسب ضمن المسحوب)
    await db.run("UPDATE star_withdrawals SET status=?, decided_at=? WHERE id=?", new, now(), wid)
    return {**w, "status": new}


async def validate_referrals(db, bot=None):
    """pending → valid بعد: التحقق + مرور أيام الانتظار + عدم حظر البوت + بقائه بالقنوات الإجبارية العامة.
    من يغادر قناتك قبل الاعتماد يُلغى (يمنع الرشق)."""
    cutoff = now() - int(float(db.get("hold_days")) * 86400)
    await db.run("UPDATE referrals SET status='invalid' WHERE status='pending' AND user_id IN "
                 "(SELECT user_id FROM users WHERE banned=1 OR blocked_bot=1)")
    need_captcha = db.get("captcha_on") == "1"   # التحقق صار يُطلب لكل فعالية، فلا نُسقط الإحالات بسببه إلا مع الكابتشا العامة
    if need_captcha:
        await db.run("UPDATE referrals SET status='invalid' WHERE status='pending' AND created_at<=? AND user_id IN "
                     "(SELECT user_id FROM users WHERE verified=0)", cutoff)
    ready = [r["user_id"] for r in await db.all(
        "SELECT r.user_id FROM referrals r JOIN users u ON u.user_id=r.user_id WHERE r.status='pending' "
        "AND r.created_at<=? AND (u.verified=1 OR ?=0) AND u.banned=0 AND u.blocked_bot=0 ORDER BY r.created_at LIMIT 300",
        cutoff, 1 if need_captcha else 0)]
    if not ready:
        return 0
    chans = await global_mandatory(db) if bot is not None else []
    good, bad = [], []
    for uid in ready:
        left = False
        for ch in chans:
            if await is_member(bot, ch["chat_id"], uid) is False:
                left = True
                break
        if chans:
            await asyncio.sleep(0.04)
        (bad if left else good).append(uid)

    def fn(c):
        c.executemany("UPDATE referrals SET status='valid' WHERE user_id=? AND status='pending'", [(u,) for u in good])
        c.executemany("UPDATE referrals SET status='invalid' WHERE user_id=? AND status='pending'", [(u,) for u in bad])

    await db.tx(fn)
    return len(good)


async def owner_links(db, owner_id):
    rows = await db.all(
        """SELECT l.*, c.title AS ch_title,
        (SELECT COUNT(*) FROM referrals r WHERE r.link_code=l.code AND r.status='valid' AND r.claim_id IS NULL) AS valid,
        (SELECT COUNT(*) FROM referrals r WHERE r.link_code=l.code AND r.status='pending') AS pending,
        (SELECT COUNT(*) FROM referrals r WHERE r.link_code=l.code AND r.claim_id IS NOT NULL) AS claimed
        FROM invite_links l LEFT JOIN channels c ON c.chat_id=l.channel_id
        WHERE l.owner_id=? AND l.active=1 ORDER BY l.is_default DESC, l.created_at""", owner_id)
    for r in rows:
        r["thr"] = r["threshold"] or int(db.get("ref_threshold"))
        r["prc"] = r["price"] if r["price"] is not None else float(db.get("ref_reward"))
    return rows


async def create_payout(db, owner_id):
    """يحجز أعضاء معتمدين (كل threshold عضو = وحدة بسعر الرابط) ويفتح طلب صرف.
    يرجع dict أو "exists" أو None إذا ما في شي مستحق."""
    def fn(c):
        if c.execute("SELECT 1 FROM payouts WHERE owner_id=? AND status='pending'", (owner_id,)).fetchone():
            return "exists"
        links = [dict(r) for r in c.execute("SELECT * FROM invite_links WHERE owner_id=? AND active=1", (owner_id,))]
        pid = c.execute("INSERT INTO payouts(owner_id,amount,count,created_at) VALUES(?,0,0,?)",
                        (owner_id, now())).lastrowid
        total, cnt = 0.0, 0
        for l in links:
            thr = l["threshold"] or int(db.get("ref_threshold"))
            price = l["price"] if l["price"] is not None else float(db.get("ref_reward"))
            rows = c.execute("SELECT user_id FROM referrals WHERE link_code=? AND status='valid' AND claim_id IS NULL "
                             "ORDER BY created_at, user_id", (l["code"],)).fetchall()
            units = len(rows) // thr
            if units <= 0:
                continue
            take = rows[:units * thr]
            c.executemany("UPDATE referrals SET claim_id=? WHERE user_id=?", [(pid, r["user_id"]) for r in take])
            c.execute("UPDATE invite_links SET notified90=0, notified100=0 WHERE code=?", (l["code"],))
            total += units * price
            cnt += units * thr
        if cnt == 0:
            c.execute("DELETE FROM payouts WHERE id=?", (pid,))
            return None
        c.execute("UPDATE payouts SET amount=?, count=? WHERE id=?", (total, cnt, pid))
        return {"id": pid, "amount": total, "count": cnt}

    return await db.tx(fn)


async def decide_payout(db, pid, action, actor):
    p = await db.one("SELECT * FROM payouts WHERE id=?", pid)
    if not p:
        return None
    rules = {"approve": ("pending", "approved"), "reject": ("pending", "rejected"), "paid": ("approved", "paid")}
    need, new = rules[action]
    if p["status"] != need:
        return "bad_state"

    def fn(c):
        c.execute("UPDATE payouts SET status=?, decided_at=?, decided_by=? WHERE id=?", (new, now(), actor, pid))
        if action == "reject":
            c.execute("UPDATE referrals SET claim_id=NULL WHERE claim_id=?", (pid,))

    await db.tx(fn)
    await audit(db, actor, f"payout_{action}", pid)
    return await db.one("SELECT * FROM payouts WHERE id=?", pid)


async def top_channels(db, since=0, limit=10):
    return await db.all(
        """SELECT l.channel_id, c.title, c.username,
        SUM(CASE WHEN r.status IN ('pending','valid') THEN 1 ELSE 0 END) AS brought,
        SUM(CASE WHEN r.status='valid' THEN 1 ELSE 0 END) AS valid
        FROM referrals r JOIN invite_links l ON l.code=r.link_code
        JOIN channels c ON c.chat_id=l.channel_id
        WHERE r.created_at>=? AND c.active=1 GROUP BY l.channel_id
        HAVING brought>0 ORDER BY brought DESC LIMIT ?""", since, limit)


# ───────────── شروط المشاركة ─────────────
async def is_member(bot, chat_id, user_id):
    """True/False، أو None إذا تعذر الفحص (البوت مو مشرف مثلاً)."""
    try:
        m = await bot.get_chat_member(chat_id, user_id)
        st = m.status
        return st in ("member", "administrator", "creator") or (st == "restricted" and bool(getattr(m, "is_member", False)))
    except Exception as e:
        log.warning("cannot check chat %s: %s", chat_id, e)
        return None


async def global_mandatory(db):
    return await db.all("SELECT chat_id,title,username,url FROM mandatory_channels")


GATE_CACHE = {}


def clear_gate(uid):
    GATE_CACHE.pop(uid, None)


async def gate_missing(bot, db, uid):
    """القنوات الإجبارية العامة التي لم يشترك بها المستخدم بعد (فارغة = مسموح)."""
    if db.get("gate_on") != "1":
        return []
    if GATE_CACHE.get(uid, 0) > now():
        return []
    missing = [ch for ch in await global_mandatory(db) if await is_member(bot, ch["chat_id"], uid) is False]
    if not missing:
        GATE_CACHE[uid] = now() + 120
    return missing


async def mandatory_list(db, ev=None):
    rows = await db.all("SELECT chat_id,title,username,url FROM mandatory_channels")
    if ev:
        rows += await db.all("SELECT chat_id,title,username,url FROM event_channels WHERE event_id=?", ev["id"])
    return rows


def verify_mode(db, ev):
    """نوع تحقق الفعالية: 0 بدون، 1 إيموجي، 2 رابط جوجل (يرجع للإيموجي إن لم يُضبط جوجل)."""
    m = int(ev.get("verify", 1) or 0)
    if m >= 2:
        from webcaptcha import google_enabled
        return 2 if google_enabled(db) else 1
    return m


async def check_user(bot, db, ev, user_id):
    """يرجع قائمة الشروط الناقصة [(code, data)]؛ فارغة = مؤهل.
    المالك والمشرفون: يتجاوزون الكابتشا واليوزر والصورة تلقائياً،
    وشروط بريميوم/تعليق يعتمدونها يدوياً بزر (جدول admin_overrides)."""
    is_adm = ctx.is_admin(user_id)
    u = await db.one("SELECT * FROM users WHERE user_id=?", user_id)
    if not u or u["banned"]:
        return [("banned", None)]

    async def approved(code):
        return is_adm and await db.val(
            "SELECT 1 FROM admin_overrides WHERE event_id=? AND user_id=? AND code=?", ev["id"], user_id, code)

    if await db.val("SELECT 1 FROM blocked WHERE owner_id=? AND user_id=?", ev["owner_id"], user_id):
        return [("blocked", None)]

    fails = []
    # التحقق (كابتشا) اختياري لكل فعالية: يقرره منظّمها (events.verify). إن طُلب فهو على الجميع بمن فيهم المشرفون
    vmode = verify_mode(db, ev)
    if vmode:
        if ev["kind"] == "votes":   # مسابقة الأصوات: لازم يتحقق كل شخص داخل كل مسابقة (يُلغى إن غادر)
            ok = await db.val("SELECT 1 FROM ev_verified WHERE event_id=? AND user_id=?", ev["id"], user_id)
        else:
            ok = u["verified"] if vmode == 1 else u["verified_g"]
        if not ok:
            fails.append(("captcha", None))
    channels = {c["chat_id"]: c for c in await mandatory_list(db, ev)}   # بدون تكرار نفس القناة
    for ch in channels.values():
        if await is_member(bot, ch["chat_id"], user_id) is False:
            fails.append(("channel", ch))
    if ev["need_premium"] and not u["is_premium"] and not await approved("premium"):
        fails.append(("premium", None))
    if (ev["comment_chat"] or ev["comment_url"]) and not await approved("comment"):
        seen = await userbot.has_commented(ev, user_id)   # None = تعذر الفحص بحساب المالك
        if seen:
            await db.run("INSERT OR IGNORE INTO comment_hits(event_id,user_id) VALUES(?,?)", ev["id"], user_id)
        elif seen is False or not await db.val(
                "SELECT 1 FROM comment_hits WHERE event_id=? AND user_id=?", ev["id"], user_id):
            fails.append(("comment", ev["comment_url"]))
    if ev["need_bot_url"] and not await db.val(
            "SELECT 1 FROM confirms WHERE event_id=? AND user_id=?", ev["id"], user_id):
        fails.append(("botconfirm", ev["need_bot_url"]))
    if ev["vote_url"] and not await db.val(
            "SELECT 1 FROM vote_confirms WHERE event_id=? AND user_id=?", ev["id"], user_id):
        fails.append(("voteconfirm", ev["vote_url"]))
    if (ev.get("need_username") or db.get("require_username") == "1") and not u["username"] and not is_adm:
        fails.append(("username", None))
    if db.get("require_photo") == "1" and not is_adm:
        try:
            photos = await bot.get_user_profile_photos(user_id, limit=1)
            if photos.total_count == 0:
                fails.append(("photo", None))
        except Exception:
            pass
    return fails


KIND_LABEL = {"roulette": "🎡 روليت", "votes": "🏆 مسابقة أصوات", "chroulette": "🌐 رولت القنوات"}
KIND_ICON = {"roulette": "🎡", "votes": "🏆", "chroulette": "🌐"}


async def event_text(db, ev):
    lines = [f"{KIND_LABEL.get(ev['kind'], '')}\n\n<b>{rich_html(ev['title'])}</b>"]
    if ev["prize"]:
        lines.append(f"🎁 الجائزة: {rich_html(ev['prize'])}")
    lines.append(f"👑 عدد الفائزين: {ev['winners']}")
    lines.append(f"⏰ تنتهي: {fmt_time(ev['end_at'])}")
    if ev["kind"] != "votes" and ev["join_goal"]:
        lines.append(f"👥 تنتهي الفعالية عند وصول المنضمين إلى {ev['join_goal']}")
    if ev["kind"] == "votes" and ev["vote_goal"]:
        lines.append(f"🗳 تنتهي المسابقة عند وصول أحد المتسابقين إلى {ev['vote_goal']} صوت")
    if ev["kind"] == "chroulette":
        lines.append("\n🌐 <b>إمكانية مشاركة مشرفين ومالك القناة</b>")
    if ev["kind"] != "votes":
        lines.append("🎟 شارك رابطك: كل صديق ينضم عن طريقك = اسم إضافي لك في السحب")
    # الوصف المخصّص من المالك يحلّ محلّ الشروط تماماً
    custom = (ev.get("custom_desc") or "").strip() if hasattr(ev, "get") else (ev["custom_desc"] or "").strip()
    if custom:
        lines.append("\n📌 " + rich_html(custom))
        return "\n".join(lines)
    # شرط واحد فقط (الأهم). التحقق والاشتراك الإجباري العام وصلاحية الإرسال لا تظهر؛ تُفحص بصمت داخل البوت
    cond = None
    if ev["kind"] == "chroulette":
        cond = "يجب رفع البوت مشرفاً"
    else:
        for ch in await db.all("SELECT chat_id,title,username,url FROM event_channels WHERE event_id=?", ev["id"]):
            url = ch["url"] or (f"https://t.me/{ch['username']}" if ch["username"] else None)
            cond = f'<a href="{url}">اشترك في هذه القناة</a>' if url else f"اشترك في {esc(ch['title'] or '')}"
            break
        if not cond and (ev["comment_chat"] or ev["comment_url"]):
            cond = f'<a href="{ev["comment_url"]}">علق هنا</a>' if ev["comment_url"] else "علق هنا"
        elif not cond and ev["vote_url"]:
            cond = f'<a href="{ev["vote_url"]}">صوّت هنا</a>'
        elif not cond and ev["need_bot_url"]:
            cond = f'<a href="{ev["need_bot_url"]}">يجب تفعيل هذا البوت</a>'
        elif not cond and ev["need_premium"]:
            cond = "حساب تليجرام بريميوم"
    if cond:
        lines.append("\n📌 " + cond)
    return "\n".join(lines)


# ───────────── منشور القناة: أسماء المتسابقين + تحديث ─────────────
def cand_label(ev, c):
    """الاسم الظاهر للناس: «المشترك رقم N» إن أخفى المنظّم الأسماء."""
    return f"المشترك رقم {c['num']}" if ev["anon"] else c["name"]


def cand_post_text(ev, c):
    if ev["anon"]:
        return f"🏆 <b>{cand_label(ev, c)}</b>"
    return f"🏆 المتسابق: <b>{esc(c['name'])}</b>"


_post_last = {}


def is_manual(ev):
    """التحديد اليدوي للفائز متاح فقط لفعاليات مالك البوت الأصلي. غير ذلك: سحب عشوائي دائماً."""
    return ev["draw_mode"] == "manual" and ev["owner_id"] in OWNER_IDS


async def joined_count(db, ev):
    if ev["kind"] == "votes":
        return await db.val("SELECT COUNT(*) FROM candidates WHERE approved=1 AND event_id=?", ev["id"]) or 0
    return await db.val("SELECT COUNT(*) FROM participants WHERE event_id=?", ev["id"]) or 0


async def post_text(db, ev):
    text = await event_text(db, ev)
    n = await joined_count(db, ev)
    text += f"\n\n👥 <b>{'المتسابقون' if ev['kind'] == 'votes' else 'المنضمون'}: {n}</b>"
    if ev["kind"] == "votes":
        rows = await db.all(
            "SELECT c.name, c.num, COUNT(v.voter_id) AS n FROM candidates c LEFT JOIN votes v ON v.candidate_id=c.id "
            "WHERE c.approved=1 AND c.event_id=? GROUP BY c.id ORDER BY n DESC, c.created_at LIMIT 25", ev["id"])
        if rows:
            text += "\n\n🙋 <b>المتسابقون:</b>\n" + "\n".join(
                f"{i}. {esc(cand_label(ev, r))} — {r['n']} صوت" for i, r in enumerate(rows, 1))
    return text


def post_markup(ev):
    import ctx
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    link = f"https://t.me/{ctx.bot_username}?start=ev_{ev['id']}"
    kb = InlineKeyboardBuilder()
    if ev["kind"] == "roulette":   # واجهة القناة: انضم | انسحب، شارك (إن فُعّلت الدعوات)، وزر المسؤول
        kb.button(text="✅ انضم", callback_data=f"chj:{ev['id']}", style="success")
        kb.button(text="🚪 انسحب", callback_data=f"chl:{ev['id']}", style="danger")
        kb.button(text=SHARE_BTN, callback_data=f"chs:{ev['id']}", style="primary")
        kb.button(text="👑 اسحب فائز", callback_data=f"chwin:{ev['id']}", style="primary")
        kb.adjust(2, 1, 1)
        return kb.as_markup()
    if ev["kind"] != "votes":
        kb.button(text="🎡 شارك الآن", url=link, style="success")
        kb.button(text=SHARE_BTN, callback_data=f"chs:{ev['id']}", style="primary")
    else:
        kb.button(text="🙋 المشاركة في المسابقة", url=link, style="success")
        kb.button(text="📊 إحصائيات المسابقة", callback_data=f"evstat:{ev['id']}", style="primary")
    kb.button(text="👑 اسحب فائز", callback_data=f"chwin:{ev['id']}", style="primary")
    kb.adjust(1)
    return kb.as_markup()


# ───────────── منشور لكل متسابق داخل قناة المسابقة ─────────────
def cand_vote_link(ev_id, cid):
    import ctx
    return f"https://t.me/{ctx.bot_username}?start=v_{ev_id}_{cid}"


def cand_markup(ev_id, cid, votes):
    """❤️ عدد الأصوات (يفتح البوت للتصويت) + نسخ كود/رابط المتسابق."""
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    link = cand_vote_link(ev_id, cid)
    kb = InlineKeyboardBuilder()
    kb.button(text=f"❤️ {votes}", url=link, style="success")
    try:
        from aiogram.types import CopyTextButton
        kb.button(text="📋 انسخ كود المتسابق", copy_text=CopyTextButton(text=link))
    except Exception:
        pass
    kb.adjust(1)
    return kb.as_markup()


async def post_candidate(bot, db, ev, cid):
    """ينشر باسم المتسابق منشوراً في قناة المسابقة (مرة واحدة فقط لكل متسابق)."""
    if not ev["channel_id"]:
        return
    if not await db.run("UPDATE candidates SET post_mid=-1 WHERE id=? AND approved=1 AND post_mid IS NULL", cid):
        return   # منشور سابقاً/قيد النشر، أو غير معتمد بعد
    c = await db.one("SELECT * FROM candidates WHERE id=?", cid)
    votes = await db.val("SELECT COUNT(*) FROM votes WHERE candidate_id=?", cid)
    try:
        m = await bot.send_message(ev["channel_id"], cand_post_text(ev, c),
                                   reply_markup=cand_markup(ev["id"], cid, votes))
    except Exception as e:
        log.info("post_candidate failed: %s", e)
        await db.run("UPDATE candidates SET post_mid=NULL WHERE id=?", cid)
        return
    await db.run("UPDATE candidates SET post_mid=? WHERE id=?", m.message_id, cid)


async def refresh_cand_post(bot, db, cid):
    c = await db.one("SELECT * FROM candidates WHERE id=?", cid)
    if not c or not c["post_mid"] or c["post_mid"] < 0:
        return
    ev = await db.one("SELECT * FROM events WHERE id=?", c["event_id"])
    if not ev or not ev["channel_id"]:
        return
    votes = await db.val("SELECT COUNT(*) FROM votes WHERE candidate_id=?", cid)
    for attempt in range(3):
        try:
            await bot.edit_message_reply_markup(chat_id=ev["channel_id"], message_id=c["post_mid"],
                                                reply_markup=cand_markup(ev["id"], cid, votes))
            return
        except Exception as e:
            wait = getattr(e, "retry_after", None)
            if wait and attempt < 2:
                await _aio.sleep(min(int(wait) + 1, 30))
                continue
            if "not modified" not in str(e):
                log.info("refresh_cand_post failed: %s", e)
            return


_cand_pending = {}


def schedule_cand_refresh(bot, db, cid, delay=2.0):
    """يحدّث عدّاد ❤️ بمنشور المتسابق (يجمع التغييرات المتقاربة بتحديث واحد)."""
    if cid in _cand_pending:
        return

    async def _run():
        try:
            await _aio.sleep(delay)
        finally:
            _cand_pending.pop(cid, None)
        try:
            await refresh_cand_post(bot, db, cid)
        except Exception:
            log.exception("schedule_cand_refresh failed")

    _cand_pending[cid] = _aio.create_task(_run())


async def refresh_post(bot, db, ev_id, force=False):
    """يحدّث منشور القناة (أسماء المتسابقين/الأصوات) مع حدّ زمني ضد الإغراق."""
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    if not ev or ev["status"] != "active" or not ev["channel_id"] or not ev["message_id"]:
        return
    if not force and time.time() - _post_last.get(ev_id, 0) < 45:
        return
    _post_last[ev_id] = time.time()
    for attempt in range(3):
        try:
            await bot.edit_message_text(await post_text(db, ev), chat_id=ev["channel_id"],
                                        message_id=ev["message_id"], reply_markup=post_markup(ev))
            return
        except Exception as e:
            wait = getattr(e, "retry_after", None)
            if wait and attempt < 2:   # حد تليجرام للتعديل: ننتظر ونعيد المحاولة
                await _aio.sleep(min(int(wait) + 1, 30))
                continue
            if "not modified" not in str(e):
                log.info("refresh_post failed: %s", e)
            return


async def check_join_goal(bot, db, ev_id):
    """عند بلوغ عدد المنضمين المطلوب تنتهي الفعالية (أو ينبَّه مالك البوت إن كانت يدوية)."""
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    if not ev or ev["status"] != "active" or ev["kind"] == "votes" or not ev["join_goal"]:
        return
    n = await db.val("SELECT COUNT(*) FROM participants WHERE event_id=?", ev_id)
    if n < ev["join_goal"]:
        return
    if is_manual(ev):
        if await db.run("UPDATE events SET draw_notified=1 WHERE id=? AND draw_notified=0", ev_id):
            from aiogram.utils.keyboard import InlineKeyboardBuilder
            kb = InlineKeyboardBuilder()
            kb.button(text="🎯 اختيار الفائز بنفسي", callback_data=f"evpick:{ev_id}")
            kb.button(text="🎡 تدوير العجلة (عشوائي)", callback_data=f"evend:{ev_id}")
            kb.adjust(2)
            await safe_send(bot, ev["owner_id"],
                            f"👥 وصل المنضمون إلى {ev['join_goal']} في «{rich_html(ev['title'])}» (#{ev_id}).\nاختر طريقة تحديد الفائز:",
                            reply_markup=kb.as_markup())
        return
    await finish_event(bot, db, ev_id)


_pending_refresh = {}


def schedule_refresh(bot, db, ev_id, delay=1.0):
    """تحديث فوري تقريباً لمنشور القناة عند انضمام/مغادرة أحد.
    يجمع التغييرات المتقاربة بتحديث واحد (ثانية) لتفادي حدود تليجرام، والعدد يكون دائماً الأحدث."""
    if ev_id in _pending_refresh:
        return

    async def _run():
        try:
            await _aio.sleep(delay)
        finally:
            _pending_refresh.pop(ev_id, None)
        try:
            await refresh_post(bot, db, ev_id, force=True)
        except Exception:
            log.exception("schedule_refresh failed")

    _pending_refresh[ev_id] = _aio.create_task(_run())


# ───────────── سحب من ألغى شرطاً بعد انضمامه ─────────────
# سبب السحب بصيغة الغائب (لإشعار المتسابق الذي خُصم منه صوت)
_VOTE_LOST_WHY = {"غادرت قناة إجبارية": "قد غادر القناة", "مسحت تعليقك": "قد مسح تعليقه"}


async def notify_vote_lost(bot, db, ev, voter_id, cand_uid, reason):
    """يبلغ المتسابق بخصم صوت منه، ومن صاحب الصوت، ولماذا."""
    u = await db.one("SELECT first_name, username FROM users WHERE user_id=?", voter_id) or {}
    name = esc(u.get("first_name") or u.get("username") or str(voter_id))
    who = f'<a href="tg://user?id={voter_id}">{name}</a>'
    if u.get("username"):
        who += f" (@{esc(u['username'])})"
    if reason == "blocked":   # المحظور لا يستطيع التصويت من جديد
        why, tail = "منظّم المسابقة قام بحظره", ""
    else:
        why = _VOTE_LOST_WHY.get(reason, "لم يعد مستوفياً للشروط")
        tail = "\n\n🔁 دعه يعيد الشرط ثم يصوّت لك من جديد."
        why = f"هذا الشخص {why}"
    votes = await db.val("SELECT COUNT(*) FROM votes v JOIN candidates c ON c.id=v.candidate_id "
                         "WHERE c.event_id=? AND c.user_id=?", ev["id"], cand_uid)
    await safe_send(bot, cand_uid,
                    f"⚠️ <b>تم خصم صوت منك</b> في «{rich_html(ev['title'])}»\n\n"
                    f"👤 {who}\n"
                    f"السبب: {why}.\n"
                    f"🗳 أصواتك الآن: {votes}{tail}")


async def withdraw_user(bot, db, ev, uid, reason, notify=True):
    """يزيل المستخدم من فعالية نشطة (مشاركة/قنوات/ترشيح/أصوات) ويبلغه. يرجع True إذا أُزيل شيء."""
    my_posts = [r["post_mid"] for r in await db.all(
        "SELECT post_mid FROM candidates WHERE event_id=? AND user_id=?", ev["id"], uid)]
    voted_for = []   # (رقم الترشيح، ايدي المتسابق) لمن صوّت لهم

    def fn(c):
        key = (ev["id"], uid)
        voted_for.extend((r[0], r[1]) for r in c.execute(
            "SELECT c.id, c.user_id FROM votes v JOIN candidates c ON c.id=v.candidate_id "
            "WHERE v.event_id=? AND v.voter_id=?", key))
        c.execute("DELETE FROM ev_verified WHERE event_id=? AND user_id=?", key)
        n = c.execute("DELETE FROM participants WHERE event_id=? AND user_id=?", key).rowcount
        n += c.execute("DELETE FROM event_entries WHERE event_id=? AND user_id=?", key).rowcount
        c.execute("DELETE FROM entry_removals WHERE event_id=? AND user_id=?", key)
        c.execute("DELETE FROM votes WHERE candidate_id IN "
                  "(SELECT id FROM candidates WHERE event_id=? AND user_id=?)", key)
        n += c.execute("DELETE FROM candidates WHERE event_id=? AND user_id=?", key).rowcount
        n += c.execute("DELETE FROM votes WHERE event_id=? AND voter_id=?", key).rowcount
        return n

    if not await db.tx(fn):
        return False
    for mid in my_posts:   # يُحذف منشور المتسابق من القناة، وتتحدث عدّادات من كان صوّت لهم
        if mid and mid > 0 and ev["channel_id"]:
            try:
                await bot.delete_message(ev["channel_id"], mid)
            except Exception:
                pass
    for cid, cand_uid in voted_for:
        schedule_cand_refresh(bot, db, cid)
        if cand_uid != uid:
            await notify_vote_lost(bot, db, ev, uid, cand_uid, reason)
    schedule_refresh(bot, db, ev["id"])
    await audit(db, 0, "withdrawn", f"{ev['id']}:{uid}:{reason}")
    if notify:
        await safe_send(bot, uid, f"⚠️ تم سحبك من «{rich_html(ev['title'])}» لأنك {reason}.\n"
                                  "أعد الشرط ثم انضم من جديد.")
    return True


async def on_left_chat(bot, db, chat_id, uid):
    """غادر قناة إجبارية (عامة أو خاصة بفعالية): يُسحب من كل فعالية تشترطها."""
    clear_gate(uid)
    if await db.val("SELECT 1 FROM mandatory_channels WHERE chat_id=?", chat_id):
        events = await db.all("SELECT * FROM events WHERE status='active'")
    else:
        events = await db.all("SELECT e.* FROM events e JOIN event_channels c ON c.event_id=e.id "
                              "WHERE e.status='active' AND c.chat_id=?", chat_id)
    for ev in events:
        await withdraw_user(bot, db, ev, uid, "غادرت قناة إجبارية")


async def sweep_comments(bot, db, ev):
    """يسحب من سبق أن علّق ثم مسح تعليقه. لا يفعل شيئاً إذا كانت القراءة ناقصة."""
    involved = [r["user_id"] for r in await db.all(
        "SELECT user_id FROM comment_hits WHERE event_id=? AND user_id IN ("
        "SELECT user_id FROM participants WHERE event_id=? UNION "
        "SELECT user_id FROM candidates WHERE event_id=? UNION "
        "SELECT voter_id FROM votes WHERE event_id=?)", *([ev["id"]] * 4))]
    if not involved:
        return 0
    res = await userbot.commenters(ev, max_age=userbot.FRESH)
    if res is None or not res[1]:
        return 0
    removed = 0
    for uid in involved:
        if uid in res[0] or await db.val(
                "SELECT 1 FROM admin_overrides WHERE event_id=? AND user_id=? AND code='comment'", ev["id"], uid):
            continue
        await db.run("DELETE FROM comment_hits WHERE event_id=? AND user_id=?", ev["id"], uid)
        removed += await withdraw_user(bot, db, ev, uid, "مسحت تعليقك")
    return removed


async def comment_watcher(bot, db):
    while True:
        await asyncio.sleep(COMMENT_EVERY)
        try:
            if userbot.ready():
                for ev in await db.all("SELECT * FROM events WHERE status='active' AND comment_url IS NOT NULL"):
                    await sweep_comments(bot, db, ev)
                    await asyncio.sleep(1)
        except Exception:
            log.exception("comment watcher error")


# ───────────── إنهاء الفعاليات والسحب ─────────────
async def user_row(db, uid):
    return await db.one("SELECT user_id,username,first_name FROM users WHERE user_id=?", uid) or \
        {"user_id": uid, "username": None, "first_name": str(uid)}


SHARE_BTN = "📤 شارك وعزّز فرصتك"


async def record_invite(db, user_id, payload):
    """رابط ev_<الفعالية>_<الداعي>: يُحفظ الداعي. من هو منضم أصلاً لا يُحتسب، وأول داعٍ هو المعتمد."""
    parts = payload.split("_")
    if len(parts) != 3 or parts[0] != "ev" or not (parts[1].isdigit() and parts[2].isdigit()):
        return
    eid, inviter = int(parts[1]), int(parts[2])
    if inviter == user_id:
        return
    await db.run(
        "INSERT OR IGNORE INTO event_invites(event_id,user_id,inviter_id) "
        "SELECT ?,?,? WHERE EXISTS(SELECT 1 FROM events WHERE id=? AND status='active' AND kind!='votes') "
        "AND NOT EXISTS(SELECT 1 FROM participants WHERE event_id=? AND user_id=?)",
        eid, user_id, inviter, eid, eid, user_id)


async def invited_counts(db, ev_id):
    """{الداعي: عدد من دعاهم وما زالوا منضمين}."""
    rows = await db.all(
        "SELECT i.inviter_id AS u, COUNT(*) AS n FROM event_invites i JOIN participants p "
        "ON p.event_id=i.event_id AND p.user_id=i.user_id WHERE i.event_id=? GROUP BY i.inviter_id", ev_id)
    return {r["u"]: r["n"] for r in rows}


async def event_tickets(db, ev):
    """{مشارك: عدد أسمائه في السحب} = أسماؤه الأساسية + اسم عن كل صديق دعاه (بلا حد)."""
    if ev["kind"] == "chroulette":
        rows = await db.all("SELECT user_id, COUNT(*) AS n FROM event_entries WHERE event_id=? GROUP BY user_id", ev["id"])
        tickets = {r["user_id"]: min(r["n"], ev["max_channels"]) for r in rows}
    else:
        rows = await db.all("SELECT user_id FROM participants WHERE event_id=?", ev["id"])
        tickets = {r["user_id"]: 1 for r in rows}
    for uid, n in (await invited_counts(db, ev["id"])).items():
        if uid in tickets:
            tickets[uid] += n
    return tickets


def draw_order(ids, seed, tickets=None):
    """ترتيب عشوائي قابل للتحقق. tickets = {مستخدم: عدد الفرص}: كل فرصة تزيد احتمال فوزه."""
    tickets = tickets or {}
    pool = []
    for u in sorted(ids):
        pool += [u] * max(1, int(tickets.get(u, 1)))
    random.Random(seed).shuffle(pool)
    seen, order = set(), []
    for u in pool:
        if u not in seen:
            seen.add(u)
            order.append(u)
    return order


async def has_valid_entry(bot, db, ev, uid):
    """رولت القنوات: يبقى مؤهلاً فقط إذا ما زال مشرفاً بقناة واحدة على الأقل من قنواته المسجلة."""
    for e in await db.all("SELECT chat_id FROM event_entries WHERE event_id=? AND user_id=?", ev["id"], uid):
        try:
            m = await bot.get_chat_member(e["chat_id"], uid)
            if m.status in ("administrator", "creator"):
                return True
        except Exception:
            pass
    return False


async def finish_event(bot, db, event_id, manual=None):
    """manual = قائمة ايديات فائزين يحددها المنظّم (بدل السحب التلقائي)."""
    active = await db.one("SELECT * FROM events WHERE id=? AND status='active'", event_id)
    if active and userbot.ready() and active.get("comment_url"):
        await sweep_comments(bot, db, active)   # آخر فحص للتعليقات قبل السحب
    if not await db.run("UPDATE events SET status='ending' WHERE id=? AND status='active'", event_id):
        return None
    ev = await db.one("SELECT * FROM events WHERE id=?", event_id)
    winners, proof, ranking = [], None, []
    if manual:
        winners = list(dict.fromkeys(manual))[:ev["winners"]]
        proof = "manual"
        if ev["kind"] == "votes":
            ranking = await db.all(
                "SELECT c.user_id, c.name, c.num, COUNT(v.voter_id) AS votes FROM candidates c "
                "LEFT JOIN votes v ON v.candidate_id=c.id WHERE c.approved=1 AND c.event_id=? GROUP BY c.id "
                "ORDER BY votes DESC, c.created_at", event_id)
    elif ev["kind"] in ("roulette", "chroulette"):
        tickets = await event_tickets(db, ev)
        ids = list(tickets)
        seed = secrets.token_hex(8)
        digest = hashlib.sha256(",".join(f"{u}:{tickets.get(u, 1)}" for u in sorted(ids)).encode()).hexdigest()[:16]
        for uid in draw_order(ids, seed, tickets):
            if len(winners) >= ev["winners"]:
                break
            # نعيد فحص الشروط لحظة السحب؛ الفائز المخالف يُستبدل تلقائياً
            ok = not await check_user(bot, db, ev, uid)
            if ok and ev["kind"] == "chroulette":
                ok = await has_valid_entry(bot, db, ev, uid)
            if ok:
                winners.append(uid)
            await asyncio.sleep(0.05)
        proof = f"{len(ids)}:{digest}:{seed}"
    else:
        ranking = await db.all(
            "SELECT c.user_id, c.name, c.num, COUNT(v.voter_id) AS votes FROM candidates c "
            "LEFT JOIN votes v ON v.candidate_id=c.id WHERE c.approved=1 AND c.event_id=? GROUP BY c.id "
            "ORDER BY votes DESC, c.created_at", event_id)
        for r in ranking:
            if len(winners) >= ev["winners"]:
                break
            if r["votes"] > 0 and not await check_user(bot, db, ev, r["user_id"]):
                winners.append(r["user_id"])
    for i, uid in enumerate(winners, 1):
        await db.run("INSERT OR IGNORE INTO winners(event_id,user_id,place) VALUES(?,?,?)", event_id, uid, i)
    await db.run("UPDATE events SET status='ended', proof=? WHERE id=?", proof, event_id)
    await announce(bot, db, ev, winners, proof, ranking)
    await audit(db, 0, "event_finished", event_id)
    return winners


async def wheel_animation(bot, chat_id, names):
    try:
        msg = await bot.send_message(chat_id, "🎡 <b>العجلة تدور...</b>")
    except Exception:
        return None
    frames = ["🎡", "🎰", "🎡", "🎰"]
    for i in range(7):
        pick = random.choice(names) if names else "..."
        try:
            await bot.edit_message_text(f"{frames[i % 4]} <b>العجلة تدور...</b>\n\n➡️ {esc(pick)}",
                                        chat_id=chat_id, message_id=msg.message_id)
        except Exception:
            pass
        await asyncio.sleep(1.2)
    return msg


def winner_link(u):
    """اسم الفائز كرابط يفتح محادثته."""
    name = esc(u.get("first_name") or u.get("username") or str(u["user_id"]))
    return f'<a href="tg://openmessage?user_id={u["user_id"]}">{name}</a>'


REROLL_TEXT = "🔄 اختيار فائز آخر"


def winner_markups(wrows, ev_id):
    """أزرار بأسماء الفائزين، بعدة بدائل: تليجرام قد يرفض بعض أنواع الروابط."""
    if not wrows:
        return [None]
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    out = []
    for url_of in (lambda w: f"tg://openmessage?user_id={w['user_id']}",
                   lambda w: f"tg://user?id={w['user_id']}",
                   lambda w: f"https://t.me/{w['username']}" if w.get("username") else None):
        kb = InlineKeyboardBuilder()
        added = 0
        for w in wrows[:30]:
            url = url_of(w)
            if url:
                kb.button(text=f"🏆 {w.get('first_name') or w.get('username') or w['user_id']}", url=url)
                added += 1
        if added:
            kb.button(text=REROLL_TEXT, callback_data=f"rr:{ev_id}")
            kb.adjust(*([2] * (added // 2) + [1] * (added % 2) + [1]))
            out.append(kb.as_markup())
    last = InlineKeyboardBuilder()   # إن رُفضت كل روابط الأسماء يبقى زر الإعادة
    last.button(text=REROLL_TEXT, callback_data=f"rr:{ev_id}")
    return out + [last.as_markup()]


async def show_result(bot, ev, text, wrows):
    """يحوّل رسالة الرولت نفسها إلى إعلان الفائز؛ إن تعذر (محذوفة مثلاً) يرسل رسالة جديدة."""
    chat = ev["channel_id"]
    markups = winner_markups(wrows, ev["id"])
    if ev["message_id"]:
        for markup in markups:
            for attempt in range(2):
                try:
                    await bot.edit_message_text(text, chat_id=chat, message_id=ev["message_id"], reply_markup=markup)
                    return
                except Exception as e:
                    wait = getattr(e, "retry_after", None)
                    if wait and not attempt:
                        await _aio.sleep(min(int(wait) + 1, 30))
                        continue
                    log.warning("edit result failed: %s", e)
                    break
    for markup in markups:
        if await safe_send(bot, chat, text, reply_markup=markup):
            return


def result_text(ev, wrows, ranking, rerolled=False):
    lines = [f"🏁 <b>انتهت الفعالية</b>\n\n<b>{rich_html(ev['title'])}</b>"]
    if ev["prize"]:
        lines.append(f"🎁 الجائزة: {rich_html(ev['prize'])}")
    if ev["kind"] == "votes" and ranking:
        lines.append("\n📊 الترتيب:")
        won = {w["user_id"] for w in wrows}   # اسم الفائز فقط ينكشف
        for i, r in enumerate(ranking[:10], 1):
            name = r["name"] if r["user_id"] in won else cand_label(ev, r)
            if ev["anon"] and r["user_id"] in won:
                name = f"{cand_label(ev, r)}: {r['name']}"
            lines.append(f"{i}. {esc(name)} — {r['votes']} صوت")
    if wrows:
        lines.append("\n🏆 " + ("الفائز:" if len(wrows) == 1 else "الفائزون:"))
        lines += [f"{i}. {winner_link(w)}" for i, w in enumerate(wrows, 1)]
    else:
        lines.append("\nلا يوجد فائزون مؤهلون.")
    if rerolled:
        lines.append("\n🔄 تم اختيار فائز آخر من قبل المنظّم.")
    return "\n".join(lines)


async def announce(bot, db, ev, winners, proof, ranking):
    wrows = [await user_row(db, w) for w in winners]
    text = result_text(ev, wrows, ranking)
    if ev["channel_id"]:
        await show_result(bot, ev, text, wrows)
    owner_note = f"✅ انتهت فعاليتك #{ev['id']}\n\n" + text
    silent = [w for w in wrows if await db.val("SELECT started FROM users WHERE user_id=?", w["user_id"]) == 0]
    if silent:
        owner_note += "\n\n⚠️ انضموا من القناة ولم يفتحوا البوت، راسلهم بنفسك: " + "، ".join(map(winner_link, silent))
    await safe_send(bot, ev["owner_id"], owner_note)
    owner = await user_row(db, ev["owner_id"])
    for w in winners:
        prize = f"\n🎁 الجائزة: {rich_html(ev['prize'])}" if ev["prize"] else ""
        await safe_send(bot, w, f"🎉 مبروك! فزت في «{rich_html(ev['title'])}»{prize}\n\nتواصل مع المنظّم: {mention(owner)}")


_reroll_lock = asyncio.Lock()


async def reroll_winner(bot, db, ev_id, old_uid):
    """يستبدل فائزاً بآخر مؤهل ويعدّل رسالة النتيجة. يرجع (True, ايدي الجديد) أو (False, سبب)."""
    async with _reroll_lock:
        ev = await db.one("SELECT * FROM events WHERE id=? AND status='ended'", ev_id)
        if not ev:
            return False, "الفعالية غير منتهية."
        place = await db.val("SELECT place FROM winners WHERE event_id=? AND user_id=?", ev_id, old_uid)
        if place is None:
            return False, "هذا الفائز استُبدل مسبقاً."
        skip = {r["user_id"] for r in await db.all(
            "SELECT user_id FROM winners WHERE event_id=? UNION SELECT user_id FROM replaced_winners WHERE event_id=?",
            ev_id, ev_id)}
        ranking = []
        if ev["kind"] == "votes":   # التالي بالترتيب حسب الأصوات
            ranking = await db.all(
                "SELECT c.user_id, c.name, c.num, COUNT(v.voter_id) AS votes FROM candidates c "
                "LEFT JOIN votes v ON v.candidate_id=c.id WHERE c.approved=1 AND c.event_id=? GROUP BY c.id "
                "ORDER BY votes DESC, c.created_at", ev_id)
            order = [r["user_id"] for r in ranking if r["votes"] > 0]
        else:
            tickets = await event_tickets(db, ev)
            ids = list(tickets)
            order = draw_order(ids, secrets.token_hex(8), tickets)
        new = None
        for uid in order:
            if uid in skip or await check_user(bot, db, ev, uid):
                continue
            if ev["kind"] == "chroulette" and not await has_valid_entry(bot, db, ev, uid):
                continue
            new = uid
            break
        if new is None:
            return False, "ماكو مشارك آخر مستوفي للشروط."

        def fn(c):
            c.execute("INSERT OR IGNORE INTO replaced_winners(event_id,user_id) VALUES(?,?)", (ev_id, old_uid))
            c.execute("DELETE FROM winners WHERE event_id=? AND user_id=?", (ev_id, old_uid))
            c.execute("INSERT INTO winners(event_id,user_id,place) VALUES(?,?,?)", (ev_id, new, place))
        await db.tx(fn)
        wrows = [await user_row(db, r["user_id"]) for r in
                 await db.all("SELECT user_id FROM winners WHERE event_id=? ORDER BY place", ev_id)]
        if ev["channel_id"]:
            await show_result(bot, ev, result_text(ev, wrows, ranking, rerolled=True), wrows)
    owner = await user_row(db, ev["owner_id"])
    await safe_send(bot, new, f"🎉 مبروك! فزت في «{rich_html(ev['title'])}»\n\nتواصل مع المنظّم: {mention(owner)}")
    await safe_send(bot, old_uid, f"ℹ️ اختار المنظّم فائزاً آخر في «{rich_html(ev['title'])}».")
    return True, new


async def check_spike(bot, db, ev, cand_id):
    n = await db.val("SELECT COUNT(*) FROM votes WHERE candidate_id=? AND created_at>=?", cand_id, now() - 60)
    if n >= int(db.get("vote_spike")) and not ev["spike_alerted"]:
        await db.run("UPDATE events SET spike_alerted=1 WHERE id=?", ev["id"])
        name = await db.val("SELECT name FROM candidates WHERE id=?", cand_id)
        for uid in {ev["owner_id"]} | set(OWNER_IDS):
            await safe_send(bot, uid, f"🚨 نشاط تصويت مشبوه في الفعالية #{ev['id']}: "
                                      f"{esc(name or '')} حصل على {n} صوت خلال دقيقة. راجع الأصوات.")


# ───────────── تحديث منشورات المتسابقين وإعادة نشرها ─────────────
async def refresh_all_cand_posts(bot, db, ev_id):
    """بعد تغيير خيار إخفاء الأسماء: يعدّل نص كل منشورات المتسابقين."""
    ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
    for c in await db.all("SELECT c.*, (SELECT COUNT(*) FROM votes v WHERE v.candidate_id=c.id) AS votes "
                          "FROM candidates c WHERE c.event_id=? AND c.post_mid>0", ev_id):
        for attempt in range(3):
            try:
                await bot.edit_message_text(cand_post_text(ev, c), chat_id=ev["channel_id"], message_id=c["post_mid"],
                                            reply_markup=cand_markup(ev_id, c["id"], c["votes"]))
                break
            except Exception as e:
                wait = getattr(e, "retry_after", None)
                if wait and attempt < 2:
                    await _aio.sleep(min(int(wait) + 1, 30))
                    continue
                log.info("refresh_all_cand_posts: %s", e)
                break
        await _aio.sleep(0.1)


async def repost_candidate(bot, db, ev, cid):
    """ينشر منشور المتسابق من جديد بأسفل القناة ويحذف القديم. الأصوات تبقى. يرجع True عند النجاح."""
    old = await db.val("SELECT post_mid FROM candidates WHERE id=?", cid)
    if old == -1:
        return False
    await db.run("UPDATE candidates SET post_mid=NULL WHERE id=?", cid)
    await post_candidate(bot, db, ev, cid)
    if not await db.val("SELECT post_mid FROM candidates WHERE id=?", cid):
        await db.run("UPDATE candidates SET post_mid=? WHERE id=?", old, cid)
        return False
    if old:
        try:
            await bot.delete_message(ev["channel_id"], old)
        except Exception as e:
            log.info("delete old cand post failed: %s", e)
    return True


# ───────────── المهام الدورية ─────────────
async def send_reminders(bot, db):
    rows = await db.all("SELECT * FROM events WHERE status='active' AND reminded=0 AND end_at-?<=3600", now())
    for ev in rows:
        await db.run("UPDATE events SET reminded=1 WHERE id=?", ev["id"])
        if ev["kind"] == "votes":
            cnt = await db.val("SELECT COUNT(*) FROM candidates WHERE approved=1 AND event_id=?", ev["id"])
        else:
            cnt = await db.val("SELECT COUNT(*) FROM participants WHERE event_id=?", ev["id"])
        await safe_send(bot, ev["owner_id"], f"⏰ فعاليتك «{rich_html(ev['title'])}» تنتهي خلال أقل من ساعة. المشاركون: {cnt}")
        if ev["kind"] != "votes":   # تذكير للمشاركين (حتى 300)
            ps = await db.all("SELECT p.user_id FROM participants p JOIN users u ON u.user_id=p.user_id "
                              "WHERE p.event_id=? AND u.started=1 AND u.blocked_bot=0 AND u.banned=0 LIMIT 300", ev["id"])
            for p in ps:
                await safe_send(bot, p["user_id"], f"⏰ الروليت «{rich_html(ev['title'])}» ينتهي خلال أقل من ساعة. حظاً موفقاً 🍀")
                await asyncio.sleep(0.05)


async def notify_thresholds(bot, db):
    rows = await db.all("SELECT * FROM invite_links WHERE active=1 AND notified100=0")
    for l in rows:
        thr = l["threshold"] or int(db.get("ref_threshold"))
        valid = await db.val("SELECT COUNT(*) FROM referrals WHERE link_code=? AND status='valid' AND claim_id IS NULL",
                             l["code"])
        if valid >= thr:
            await db.run("UPDATE invite_links SET notified90=1, notified100=1 WHERE code=?", l["code"])
            await safe_send(bot, l["owner_id"], f"🎉 وصلت إلى {thr} عضو معتمد! افتح «روابطي ومكافآتي» واطلب الصرف.")
        elif valid >= 0.9 * thr and not l["notified90"]:
            await db.run("UPDATE invite_links SET notified90=1 WHERE code=?", l["code"])
            await safe_send(bot, l["owner_id"], f"🔥 اقتربت! وصلت إلى {valid} من {thr} عضو معتمد.")


_warned_comment = set()


async def check_channels(bot, db):
    for ch in await db.all("SELECT * FROM channels WHERE active=1"):
        try:
            me = await bot.get_chat_member(ch["chat_id"], bot.id)
            ok = me.status == "administrator"
        except Exception:
            ok = False
        if not ok:
            await db.run("UPDATE channels SET active=0 WHERE chat_id=?", ch["chat_id"])
            await safe_send(bot, ch["owner_id"], f"⚠️ البوت لم يعد مشرفاً في «{esc(ch['title'] or '')}». "
                                                 f"تم إخفاء القناة من الأقسام حتى تعيد إضافتي كمشرف.")
    for ev in await db.all("SELECT id,owner_id,title,comment_chat FROM events "
                           "WHERE status='active' AND comment_chat IS NOT NULL AND COALESCE(comment_text,'')!='confirm'"):
        try:
            me = await bot.get_chat_member(ev["comment_chat"], bot.id)
            ok = me.status == "administrator"
        except Exception:
            ok = False
        if not ok and ev["id"] not in _warned_comment:
            _warned_comment.add(ev["id"])
            await safe_send(bot, ev["owner_id"], f"⚠️ البوت لم يعد مشرفاً بكروب التعليق في فعالية «{rich_html(ev['title'])}» "
                                                 f"(#{ev['id']}). لن تُحتسب التعليقات حتى تعيده مشرفاً.")
        elif ok:
            _warned_comment.discard(ev["id"])
    for ch in await db.all("SELECT * FROM mandatory_channels"):
        try:
            me = await bot.get_chat_member(ch["chat_id"], bot.id)
            ok = me.status == "administrator"
        except Exception:
            ok = False
        if not ok:
            for uid in OWNER_IDS:
                await safe_send(bot, uid, f"⚠️ القناة الإجبارية «{esc(ch['title'] or '')}» البوت ليس مشرفاً فيها، "
                                          f"لن يعمل فحص الاشتراك لها.")


async def daily_backup(bot, db):
    if db.get("backup_daily") != "1" or not OWNER_IDS:
        return
    if now() - int(db.get("last_backup")) < 86400:
        return
    from aiogram.types import FSInputFile
    path = f"/tmp/backup_{now()}.db"
    await asyncio.to_thread(db.backup_to, path)
    await db.set("last_backup", now())
    try:
        await bot.send_document(min(OWNER_IDS), FSInputFile(path), caption="🗄 نسخة احتياطية يومية")
    except Exception as e:
        log.warning("backup send failed: %s", e)


def open_link(u):
    """اسم الشخص كرابط tg://openmessage?user_id=ID + اليوزر + الايدي."""
    name = esc(u.get("first_name") or u.get("username") or str(u["user_id"]))
    uname = f" • @{esc(u['username'])}" if u.get("username") else ""
    return f'<a href="tg://openmessage?user_id={u["user_id"]}">{name}</a>{uname} • <code>{u["user_id"]}</code>'


def person_link(uid, username, first_name):
    """اسم الشخص كرابط: باليوزر (t.me/username) إن وُجد، وإلا بالآيدي (tg://user?id=)."""
    name = esc(first_name or (f"@{username}" if username else str(uid)))
    url = f"https://t.me/{username}" if username else f"tg://user?id={uid}"
    return f'<a href="{url}">{name}</a>'


async def notify_vote(bot, db, ev, voter, cand_row):
    """إشعار تصويت: لمالك المسابقة (لا مالك البوت) وللمتسابق الذي صُوّت له."""
    link = person_link(voter.id, voter.username, voter.first_name)
    votes = await db.val("SELECT COUNT(*) FROM votes WHERE candidate_id=?", cand_row["id"])
    title = rich_html(ev["title"])
    if ev["owner_id"] != cand_row["user_id"]:
        await safe_send(bot, ev["owner_id"],
                        f"🗳 تصويت جديد في «{title}» (#{ev['id']})\n👤 المصوّت: {link} • <code>{voter.id}</code>\n"
                        f"🏆 لصالح: {esc(cand_row['name'])}" + (f" ({cand_label(ev, cand_row)})" if ev["anon"] else "") + f"\n🔢 أصواته الآن: {votes}")
    await safe_send(bot, cand_row["user_id"], f"🗳 {link} صوّت لك في «{title}»!\n🔢 أصواتك الآن: {votes}")


async def notify_join(bot, db, ev, uid, extra=""):
    """إشعار لصاحب الروليت عند انضمام أي شخص."""
    if not ev["notify_owner"] or ev["owner_id"] == uid:
        return
    u = await user_row(db, uid)
    n = await db.val("SELECT COUNT(*) FROM participants WHERE event_id=?", ev["id"])
    await safe_send(bot, ev["owner_id"], f"🔔 انضمام جديد للفعالية «{rich_html(ev['title'])}» (#{ev['id']})\n"
                                         f"👤 {open_link(u)}{extra}\n👥 المشاركون: {n}")


# ───────────── رولت القنوات: مراقبة حذف رسالة الفعالية من قنوات المشاركين ─────────────
REPOST_DELAY = 180      # بعد كم ثانية من الحذف يعيد البوت نشر الرسالة تلقائياً
WATCH_EVERY = 60        # كل كم ثانية يفحص البوت وجود الرسائل
_entry_lock = asyncio.Lock()


def promo_text(ev):
    return rich_html(ev["promo_text"] or ev["title"])


def promo_markup(ev_id):
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="🎡 شارك بالروليت", url=f"https://t.me/{ctx.bot_username}?start=ev_{ev_id}", style="success")
    return kb.as_markup()


def return_markup(ev_id, chat_id):
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 إعادة الإرسال", callback_data=f"cret:{ev_id}:{chat_id}")
    return kb.as_markup()


async def msg_exists(bot, chat_id, message_id, ev_id):
    """True = الرسالة موجودة، False = محذوفة، None = لا يمكن الجزم (البوت فقد الصلاحية أو خطأ مؤقت).
    تليجرام لا يرسل تحديثاً عند حذف رسائل القنوات، فنحاول تعديل أزرار الرسالة بنفس الأزرار:
    «not modified» = موجودة، «not found» = محذوفة."""
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=promo_markup(ev_id))
        return True
    except Exception as e:
        s = str(e).lower()
        if "not modified" in s:
            return True
        if "message to edit not found" in s or "message_id_invalid" in s or "message not found" in s:
            return False
        return None


async def bot_can_post(bot, chat_id):
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        return False
    if me.status == "creator":
        return True
    return me.status == "administrator" and getattr(me, "can_post_messages", None) is not False


async def remove_entry(bot, db, e):
    """تُحذف رسالة الفعالية من القناة ⇒ يُزال المشترك من الفعالية ويُبلَّغ مع زر إرجاع."""
    async with _entry_lock:
        def fn(c):
            cur = c.execute("DELETE FROM event_entries WHERE event_id=? AND chat_id=? AND message_id=?",
                            (e["event_id"], e["chat_id"], e["message_id"]))
            if not cur.rowcount:
                return False
            c.execute("INSERT OR REPLACE INTO entry_removals(event_id,chat_id,user_id,title,members,removed_at,repost_msg_id) "
                      "VALUES(?,?,?,?,?,?,NULL)",
                      (e["event_id"], e["chat_id"], e["user_id"], e["title"], e["members"], now()))
            if not c.execute("SELECT 1 FROM event_entries WHERE event_id=? AND user_id=?",
                             (e["event_id"], e["user_id"])).fetchone():
                c.execute("DELETE FROM participants WHERE event_id=? AND user_id=?", (e["event_id"], e["user_id"]))
            return True
        if not await db.tx(fn):
            return False
    ev = await db.one("SELECT title FROM events WHERE id=?", e["event_id"])
    schedule_refresh(bot, db, e["event_id"])
    await audit(db, 0, "entry_removed", f"{e['event_id']}:{e['chat_id']}:{e['user_id']}")
    await safe_send(
        bot, e["user_id"],
        f"⚠️ <b>حُذفت رسالة الفعالية</b> «{rich_html(ev['title'] if ev else '')}» من قناتك «{esc(e['title'] or '')}»، "
        f"لذلك <b>أُزيلت مشاركتك</b> من الفعالية.\n\n"
        f"للعودة للروليت اضغط زر «🔄 إعادة الإرسال» بالأسفل.\n"
        f"⏳ أو يعيد البوت إرسال الرسالة في قناتك تلقائياً بعد 3 دقائق (بشرط أن يبقى مشرفاً بصلاحية النشر)، "
        f"وبعدها اضغط الزر ليعود اسمك للمسابقة.",
        reply_markup=return_markup(e["event_id"], e["chat_id"]))
    return True


async def restore_entry(bot, db, ev_id, chat_id, uid):
    """زر «إرجاع»: يعيد نشر الرسالة (أو يستخدم المنشورة تلقائياً) ويُعيد المشترك للمسابقة. يرجع (ok, نص)."""
    async with _entry_lock:
        rem = await db.one("SELECT * FROM entry_removals WHERE event_id=? AND chat_id=?", ev_id, chat_id)
        if not rem:
            return False, "لا يوجد طلب إرجاع لهذه القناة (ربما أُرجعت بالفعل)."
        if rem["user_id"] != uid:
            return False, "هذا الزر لصاحب المشاركة فقط."
        ev = await db.one("SELECT * FROM events WHERE id=?", ev_id)
        if not ev or ev["status"] != "active" or ev["end_at"] <= now():
            await db.run("DELETE FROM entry_removals WHERE event_id=? AND chat_id=?", ev_id, chat_id)
            return False, "انتهت الفعالية."
        if await db.val("SELECT 1 FROM event_entries WHERE event_id=? AND chat_id=?", ev_id, chat_id):
            return False, "هذي القناة مسجلة مسبقاً بالفعالية."
        if await check_user(bot, db, ev, uid):
            return False, "لم تعد تستوفي شروط الفعالية (مثل الاشتراك الإجباري). أكملها ثم اضغط «إرجاع»."
        try:
            m = await bot.get_chat_member(chat_id, uid)
            if m.status not in ("administrator", "creator"):
                return False, "لم تعد مشرفاً بهذه القناة."
        except Exception:
            return False, "تعذر التحقق من إشرافك بالقناة."
        if not await bot_can_post(bot, chat_id):
            return False, "❌ البوت ليس مشرفاً بالقناة أو بلا صلاحية نشر الرسائل. أعطه الصلاحية ثم اضغط «إرجاع» مرة ثانية."
        mid = rem["repost_msg_id"] or 0
        if not (mid and await msg_exists(bot, chat_id, mid, ev_id)):
            try:
                mid = (await bot.send_message(chat_id, promo_text(ev), reply_markup=promo_markup(ev_id))).message_id
            except Exception:
                return False, "❌ تعذر النشر بقناتك. تأكد أن البوت مشرف وله صلاحية نشر الرسائل."

        def fn(c):
            if not c.execute("DELETE FROM entry_removals WHERE event_id=? AND chat_id=?", (ev_id, chat_id)).rowcount:
                return False
            c.execute("INSERT OR IGNORE INTO event_entries(event_id,chat_id,user_id,title,members,message_id,created_at) "
                      "VALUES(?,?,?,?,?,?,?)", (ev_id, chat_id, uid, rem["title"], rem["members"], mid, now()))
            c.execute("INSERT OR IGNORE INTO participants(event_id,user_id,joined_at) VALUES(?,?,?)", (ev_id, uid, now()))
            return True
        await db.tx(fn)
    schedule_refresh(bot, db, ev_id)
    await check_join_goal(bot, db, ev_id)
    await audit(db, uid, "entry_restored", f"{ev_id}:{chat_id}")
    return True, "✅ أُعيدت الرسالة بقناتك وعدت للمسابقة."


async def repost_removed(bot, db):
    """بعد 3 دقائق من الحذف: إعادة نشر الرسالة بالقناة تلقائياً إن بقي البوت مشرفاً بصلاحية النشر."""
    for rem in await db.all("SELECT * FROM entry_removals WHERE repost_msg_id IS NULL AND removed_at<=?",
                            now() - REPOST_DELAY):
        async with _entry_lock:
            cur = await db.one("SELECT * FROM entry_removals WHERE event_id=? AND chat_id=?", rem["event_id"], rem["chat_id"])
            if not cur or cur["repost_msg_id"] is not None:
                continue   # أُرجعت بالزر أو عُولجت
            ev = await db.one("SELECT * FROM events WHERE id=?", rem["event_id"])
            if not ev or ev["status"] != "active" or ev["end_at"] <= now():
                await db.run("DELETE FROM entry_removals WHERE event_id=? AND chat_id=?", rem["event_id"], rem["chat_id"])
                continue
            mid = 0   # 0 = جرت المحاولة (فشلت أو لا صلاحية) فلا نكررها
            if await bot_can_post(bot, rem["chat_id"]):
                try:
                    mid = (await bot.send_message(rem["chat_id"], promo_text(ev),
                                                  reply_markup=promo_markup(ev["id"]))).message_id
                except Exception as e:
                    log.info("repost to %s failed: %s", rem["chat_id"], e)
            await db.run("UPDATE entry_removals SET repost_msg_id=? WHERE event_id=? AND chat_id=?",
                         mid, rem["event_id"], rem["chat_id"])
        if mid:
            await safe_send(bot, rem["user_id"],
                            f"📣 أعاد البوت نشر رسالة الفعالية «{rich_html(ev['title'])}» بقناتك «{esc(rem['title'] or '')}».\n"
                            f"لتعود للمسابقة اضغط «🔄 إعادة الإرسال» (ولا تحذف الرسالة مرة ثانية).",
                            reply_markup=return_markup(rem["event_id"], rem["chat_id"]))
        await asyncio.sleep(0.05)


async def watch_entries(bot, db):
    """دورة واحدة: كشف الرسائل المحذوفة ثم إعادة النشر التلقائي."""
    rows = await db.all(
        "SELECT en.* FROM event_entries en JOIN events ev ON ev.id=en.event_id "
        "WHERE ev.kind='chroulette' AND ev.status='active' AND ev.end_at>? AND en.message_id IS NOT NULL", now())
    for e in rows:
        if await msg_exists(bot, e["chat_id"], e["message_id"], e["event_id"]) is False:
            await remove_entry(bot, db, e)
        await asyncio.sleep(0.05)
    await repost_removed(bot, db)


async def entry_watcher(bot, db):
    while True:
        try:
            await watch_entries(bot, db)
        except Exception:
            log.exception("entry watcher error")
        await asyncio.sleep(WATCH_EVERY)


async def detect_bursts(bot, db):
    """رشق مشبوه: منظّم جلب عدداً كبيراً من المستخدمين خلال 10 دقائق."""
    limit = int(db.get("burst_limit"))
    rows = await db.all("SELECT owner_id, created_at/600 AS b, COUNT(*) AS n FROM referrals WHERE created_at>=? "
                        "GROUP BY owner_id, b HAVING n>=?", now() - 3600, limit)
    for r in rows:
        if await db.val("SELECT 1 FROM flags WHERE owner_id=?", r["owner_id"]):
            continue
        reason = f"{r['n']} إحالة خلال 10 دقائق"
        await db.run("INSERT OR IGNORE INTO flags(owner_id,reason,created_at) VALUES(?,?,?)", r["owner_id"], reason, now())
        for uid in OWNER_IDS:
            await safe_send(bot, uid, f"🚨 اشتباه رشق: <code>{r['owner_id']}</code> جلب {reason}.\n"
                                      f"راجع /user {r['owner_id']} قبل أي صرف. لإزالة العلامة: /unflag {r['owner_id']}")
    return len(rows)


async def owner_quality(db, owner_id):
    q = await db.one(
        """SELECT COUNT(*) AS total,
        SUM(CASE WHEN r.status='valid' THEN 1 ELSE 0 END) AS valid,
        SUM(CASE WHEN r.status='pending' THEN 1 ELSE 0 END) AS pending,
        SUM(CASE WHEN r.status='invalid' THEN 1 ELSE 0 END) AS invalid,
        SUM(CASE WHEN u.last_seen-u.created_at<120 THEN 1 ELSE 0 END) AS inactive
        FROM referrals r JOIN users u ON u.user_id=r.user_id WHERE r.owner_id=?""", owner_id)
    return {k: (v or 0) for k, v in q.items()}


async def retention_sample(bot, db, claim_id, n=60):
    """عيّنة عشوائية من الأعضاء المطلوب الدفع عنهم: كم منهم ما زال بالقنوات الإجبارية؟ → (فُحص, بقي)"""
    chans = await global_mandatory(db)
    if not chans:
        return None
    ids = [r["user_id"] for r in await db.all("SELECT user_id FROM referrals WHERE claim_id=? ORDER BY RANDOM() LIMIT ?",
                                              claim_id, n)]
    known = stayed = 0
    for uid in ids:
        res = [await is_member(bot, c["chat_id"], uid) for c in chans]
        if any(x is None for x in res):
            continue
        known += 1
        stayed += all(res)
        await asyncio.sleep(0.04)
    return known, stayed


async def weekly_post(bot, db):
    """ينشر أفضل المنظّمين أسبوعياً بقناتك الإجبارية (منافسة + ترويج للبوت)."""
    if db.get("weekly_post") != "1":
        return
    last = int(db.get("last_weekly"))
    if last == 0:
        return await db.set("last_weekly", now())
    if now() - last < 7 * 86400:
        return
    await db.set("last_weekly", now())
    chans = await global_mandatory(db)
    rows = await db.all("SELECT u.user_id,u.first_name,u.username, COUNT(*) AS n FROM referrals r JOIN users u "
                        "ON u.user_id=r.owner_id WHERE r.created_at>=? AND r.status IN ('pending','valid') "
                        "GROUP BY r.owner_id ORDER BY n DESC LIMIT 5", now() - 7 * 86400)
    if not chans or not rows:
        return
    lines = ["🏆 <b>أفضل المنظّمين هذا الأسبوع</b>\n"]
    lines += [f"{i}. {mention(r)} — {r['n']}" for i, r in enumerate(rows, 1)]
    lines.append(f"\n🎡 أنشئ روليتك وانمِ قناتك: https://t.me/{ctx.bot_username}")
    await safe_send(bot, chans[0]["chat_id"], "\n".join(lines))


async def daily_digest(bot, db):
    last = int(db.get("last_digest"))
    if last == 0:
        return await db.set("last_digest", now())
    if now() - last < 86400:
        return
    await db.set("last_digest", now())
    day = now() - 86400
    v = db.val
    txt = (f"🗞 <b>ملخص اليوم</b>\n👥 مستخدمون جدد: {await v('SELECT COUNT(*) FROM users WHERE started=1 AND created_at>=?', day)}\n"
           f"🔗 إحالات جديدة: {await v('SELECT COUNT(*) FROM referrals WHERE created_at>=?', day)}\n"
           f"🎯 فعاليات جديدة: {await v('SELECT COUNT(*) FROM events WHERE created_at>=?', day)} • "
           f"نشطة الآن: {await v('SELECT COUNT(*) FROM events WHERE status=?', 'active')}\n"
           f"💰 طلبات صرف معلقة: {await v('SELECT COUNT(*) FROM payouts WHERE status=?', 'pending')}\n"
           f"🚨 منظّمون مُعلَّمون: {await v('SELECT COUNT(*) FROM flags')}")
    for uid in OWNER_IDS:
        await safe_send(bot, uid, txt)


async def scheduler(bot, db):
    last_chan = last_thr = last_burst = 0
    while True:
        try:
            for e in await db.all("SELECT id,owner_id,title,draw_mode,draw_notified FROM events "
                                  "WHERE status='active' AND end_at<=?", now()):
                if is_manual(e):   # لا سحب تلقائي (لمالك البوت فقط): ننبّه المنظّم مرة واحدة
                    if not e["draw_notified"]:
                        await db.run("UPDATE events SET draw_notified=1 WHERE id=?", e["id"])
                        from aiogram.utils.keyboard import InlineKeyboardBuilder
                        kb = InlineKeyboardBuilder()
                        kb.button(text="🎯 اختيار الفائز بنفسي", callback_data=f"evpick:{e['id']}")
                        kb.button(text="🎡 تدوير العجلة (تلقائي)", callback_data=f"evend:{e['id']}")
                        kb.adjust(2)
                        await safe_send(bot, e["owner_id"],
                                        f"⏰ انتهى وقت «{rich_html(e['title'])}» (#{e['id']}).\nاختر طريقة تحديد الفائز:",
                                        reply_markup=kb.as_markup())
                    continue
                await finish_event(bot, db, e["id"])
            await send_reminders(bot, db)
            await validate_referrals(db, bot)
            if now() - last_burst > 600:
                last_burst = now()
                await detect_bursts(bot, db)
            if now() - last_thr > 600:
                last_thr = now()
                await notify_thresholds(bot, db)
            if now() - last_chan > 6 * 3600:
                last_chan = now()
                await check_channels(bot, db)
            await weekly_post(bot, db)
            await daily_digest(bot, db)
            await daily_backup(bot, db)
        except Exception:
            log.exception("scheduler error")
        await asyncio.sleep(30)


async def sync_commands(bot):
    """قائمة الاختصارات (زر Menu / علامة /): للجميع /start و/menu، وللمالك أوامر الإدارة، وللمشرفين /admin."""
    from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault
    base = [BotCommand(command="start", description="🏠 القائمة الرئيسية"),
            BotCommand(command="menu", description="📋 فتح القائمة")]
    owner = base + [BotCommand(command="admin", description="⚙️ لوحة المالك"),
                    BotCommand(command="set", description="🔧 تعديل الإعدادات"),
                    BotCommand(command="broadcast", description="📢 إذاعة للأعضاء"),
                    BotCommand(command="backup", description="🗄 نسخة احتياطية"),
                    BotCommand(command="user", description="🔎 بحث عن مستخدم"),
                    BotCommand(command="flags", description="🚩 المنظّمون المعلَّمون")]
    owner.append(BotCommand(command="userbot", description="📱 ربط حساب فحص التعليقات"))
    mod = base + [BotCommand(command="admin", description="⚙️ لوحة الإدارة")]
    try:
        await bot.set_my_commands(base, scope=BotCommandScopeDefault())
        for uid in OWNER_IDS:
            await bot.set_my_commands(owner, scope=BotCommandScopeChat(chat_id=uid))
        for uid in set(ctx.mods) - set(OWNER_IDS):
            await bot.set_my_commands(mod, scope=BotCommandScopeChat(chat_id=uid))
    except Exception:
        log.info("set_my_commands failed", exc_info=True)

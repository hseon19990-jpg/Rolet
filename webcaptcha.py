"""التحقق الثاني: صفحة reCAPTCHA من جوجل يفتحها العضو من زر بالبوت ثم يرجع للبوت.
الرمز (token) موقّع بـ HMAC فلا يحتاج تخزين، وصالح 15 دقيقة."""
import hashlib
import hmac
import json
import logging
import time
from html import escape

import aiohttp
from aiohttp import web

import config
import ctx

TTL = 900


def _key():
    return (config.BOT_TOKEN or "x").encode()


def make_token(uid: int, ev_id: int = 0) -> str:
    exp = int(time.time()) + TTL
    body = f"{uid}.{ev_id}.{exp}"
    sig = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()[:24]
    return f"{body}.{sig}"


def read_token(tok: str):
    """يرجع (uid, ev_id) أو None."""
    try:
        uid, ev_id, exp, sig = str(tok).split(".")
        body = f"{uid}.{ev_id}.{exp}"
        good = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(sig, good) or int(exp) < time.time():
            return None
        return int(uid), int(ev_id)
    except Exception:
        return None


def google_enabled(db) -> bool:
    return bool((db.get("public_url") or "").strip() and db.get("recaptcha_site") and db.get("recaptcha_secret"))


def google_url(uid: int, ev_id: int = 0):
    """رابط صفحة التحقق، أو None إذا الميزة غير مضبوطة بالكامل."""
    db = ctx.db
    base = (db.get("public_url") or "").strip().rstrip("/")
    if not (base and db.get("recaptcha_site") and db.get("recaptcha_secret")):
        return None
    return f"{base}/verify?t={make_token(uid, ev_id)}"


_PAGE = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>التحقق</title>
<style>body{font-family:system-ui,sans-serif;background:#f3f4f6;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}
.c{background:#fff;border-radius:16px;padding:24px;max-width:340px;width:90%%;text-align:center;box-shadow:0 2px 12px #0002}
h2{margin:0 0 8px}p{color:#555}a.b{display:inline-block;margin-top:14px;background:#2481cc;color:#fff;text-decoration:none;padding:12px 22px;border-radius:10px}
#w{display:flex;justify-content:center;margin-top:14px}#m{margin-top:10px;color:#c0392b}</style>
<script src="https://www.google.com/recaptcha/api.js?hl=ar" async defer></script></head><body><div class="c">
<h2>🔐 التحقق</h2><p>اضغط المربع للتأكد أنك لست روبوتاً، وحرّك/اختر الصور إن طُلب منك.</p>
<div id="w"><div class="g-recaptcha" data-sitekey="%(site)s" data-callback="ok"></div></div><div id="m"></div>
<div id="d" style="display:none"><h2>✅ تم التحقق</h2><p>ارجع الآن إلى البوت وسيُقبل حسابك.</p>
<a class="b" href="%(bot)s">↩️ الرجوع إلى البوت</a></div></div>
<script>var T=%(tok)s;
function ok(r){fetch('/verify/submit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({t:T,response:r})})
.then(function(x){return x.json()}).then(function(d){if(d.ok){document.getElementById('w').style.display='none';
document.getElementById('m').textContent='';document.getElementById('d').style.display='block'}
else{document.getElementById('m').textContent=d.error||'فشل التحقق، جرّب مرة ثانية';grecaptcha.reset()}})
.catch(function(){document.getElementById('m').textContent='تعذّر الاتصال، جرّب مرة ثانية'})}</script></body></html>"""

_MSG = "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><body dir=rtl style='font-family:sans-serif;text-align:center;padding:40px'>%s</body>"


async def page(request):
    tok = request.query.get("t", "")
    if not read_token(tok):
        return web.Response(text=_MSG % "⌛ الرابط منتهي أو غير صالح. ارجع للبوت واطلب التحقق من جديد.",
                            content_type="text/html", status=400)
    site = ctx.db.get("recaptcha_site") or ""
    if not site or not ctx.db.get("recaptcha_secret"):
        return web.Response(text=_MSG % "التحقق عبر جوجل غير مفعّل.", content_type="text/html", status=404)
    bot_link = f"https://t.me/{ctx.bot_username}" if getattr(ctx, "bot_username", None) else "https://t.me/"
    html = _PAGE % {"site": escape(site, quote=True), "bot": escape(bot_link, quote=True), "tok": json.dumps(tok)}
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def _siteverify(secret: str, response: str) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.post("https://www.google.com/recaptcha/api/siteverify",
                              data={"secret": secret, "response": response}) as r:
                j = await r.json(content_type=None)
        return bool(j.get("success"))
    except Exception:
        logging.exception("recaptcha siteverify failed")
        return False


def submit_handler(bot):
    async def submit(request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "طلب غير صالح"}, status=400)
        info = read_token(data.get("t", ""))
        resp = str(data.get("response", ""))
        secret = ctx.db.get("recaptcha_secret") or ""
        if not info or not resp or not secret:
            return web.json_response({"ok": False, "error": "الرابط منتهي، اطلب التحقق من جديد من البوت"}, status=400)
        if not await _siteverify(secret, resp):
            return web.json_response({"ok": False, "error": "فشل التحقق، جرّب مرة ثانية"})
        uid, ev_id = info
        await ctx.db.run("UPDATE users SET verified=1, verified_g=1, captcha_answer=NULL WHERE user_id=?", uid)
        if ev_id:
            await ctx.db.run("INSERT OR IGNORE INTO ev_verified(event_id,user_id) VALUES(?,?)", ev_id, uid)
        try:
            from aiogram.utils.keyboard import InlineKeyboardBuilder
            from i18n import t
            import handlers_user
            row = await ctx.db.one("SELECT lang FROM users WHERE user_id=?", uid)
            lang = row["lang"] if row else "ar"
            if ev_id and await ctx.db.val("SELECT kind FROM events WHERE id=?", ev_id) == "roulette":
                # روليت: ينضم مباشرة برسالة واحدة
                text, markup = await handlers_user.join_step(bot, uid, ev_id)
                await bot.send_message(uid, text, reply_markup=markup)
                return web.json_response({"ok": True})
            if ev_id:
                _, retry = handlers_user._EV_RETRY.pop(uid, (ev_id, f"ev:{ev_id}"))
            else:
                retry = "gcont"
            kb = InlineKeyboardBuilder()
            kb.button(text=t(lang, "btn_continue"), callback_data=retry)
            await bot.send_message(uid, t(lang, "captcha_ok"), reply_markup=kb.as_markup())
        except Exception:
            logging.exception("notify after web verify failed")
        return web.json_response({"ok": True})
    return submit


def register(app, bot):
    app.router.add_get("/verify", page)
    app.router.add_post("/verify/submit", submit_handler(bot))

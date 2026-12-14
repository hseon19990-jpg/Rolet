"""حفظ النص مع الإيموجي المميز (Premium custom emoji) كما كتبه العضو، وعرضه بنفس الشكل بالقناة.

القاعدة: إذا احتوت رسالة العضو على إيموجي مميز نخزّنها كـ HTML (مع علامة بالبداية).
غير ذلك تُخزَّن كنص عادي كما كانت، فلا يتأثر أي شيء قديم.
"""
import re
from html import escape, unescape

MARK = "\u2060\u2060H\u2060"   # علامة غير مرئية تدل أن النص المخزّن HTML جاهز


def has_custom_emoji(m):
    ents = (getattr(m, "entities", None) or []) + (getattr(m, "caption_entities", None) or [])
    return any(e.type == "custom_emoji" for e in ents)


def pack(m, limit, strip=True):
    """يرجع (القيمة_المخزّنة, طويل_جداً). طول الحد يُحسب على النص الظاهر وليس على وسوم HTML."""
    raw = (m.text or m.caption or "")
    raw = raw.strip() if strip else raw
    too_long = len(raw) > limit
    if has_custom_emoji(m):
        html = (getattr(m, "html_text", None) or escape(raw)).strip()
        return MARK + html, too_long
    return raw[:limit], False   # السلوك القديم: قصّ هادئ للنص العادي


def rich_html(s):
    """للعرض داخل رسائل HTML: يحفظ الإيموجي المميز، ويهرّب النص العادي."""
    s = s or ""
    if s.startswith(MARK):
        return s[len(MARK):]
    return escape(s)


def plain_text(s):
    """للأزرار وكل مكان لا يقبل HTML: نص بسيط (الإيموجي المميز يتحول لإيموجي عادي)."""
    s = s or ""
    if not s.startswith(MARK):
        return s
    s = re.sub(r"<[^>]+>", "", s[len(MARK):])
    return unescape(s)

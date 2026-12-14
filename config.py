import os


def _ids(v):
    out = set()
    for x in (v or "").replace(" ", "").split(","):
        if x.lstrip("-").isdigit():
            out.add(int(x))
    return out


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# ايدي المالك/المالكين (مفصولة بفاصلة)
OWNER_IDS = _ids(os.getenv("ADMIN_IDS", ""))
# على Railway اربط Volume على المسار /data حتى ما تضيع البيانات
# سر مشترك مع بوت ستارت لتأكيد إكمال الإحالة هناك (ضع نفس القيمة بالبوتين)
STRAT_SECRET = os.getenv("STRAT_SECRET", "").strip()
# من my.telegram.org — لربط حساب المالك (فحص التعليقات)
API_ID = int(os.getenv("API_ID", "0").strip() or 0)
API_HASH = os.getenv("API_HASH", "").strip()
TG_SESSION = os.getenv("TG_SESSION", "").strip()   # اختياري: جلسة Telethon جاهزة
# كل كم ثانية يعيد فحص مسح التعليقات
COMMENT_EVERY = max(120, int(os.getenv("COMMENT_EVERY", "600") or 600))
# فرق توقيت جدولة النشر عن UTC (العراق +3)
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "3") or 3)
PORT = int(os.getenv("PORT", "8080") or 8080)
DB_PATH = os.getenv("DB_PATH") or ("/data/bot.db" if os.path.isdir("/data") else "bot.db")

# كل هذي الإعدادات تتغير من داخل البوت بالأمر /set
DEFAULTS = {
    "ref_threshold": "1500",   # عدد الأعضاء المعتمدين لكل مكافأة
    "ref_reward": "5",         # المكافأة بالدولار لكل دفعة
    "hold_days": "7",          # أيام انتظار قبل اعتماد العضو
    "captcha_on": "0",         # كابتشا عامة عند /start (الافتراضي مطفأة: التحقق صار يُطلب حسب كل فعالية يحددها منظّمها)
    "require_username": "0",   # اشتراط يوزر للمشاركة
    "require_photo": "0",      # اشتراط صورة للمشاركة
    "max_active_events": "5",  # الحد الأقصى للفعاليات النشطة لكل عضو
    "vote_spike": "30",        # أصوات بدقيقة وحدة تعتبر مشبوهة
    "backup_daily": "1",       # نسخة احتياطية يومية ترسل للمالك
    "feat_roulette": "1",
    "feat_votes": "1",
    "feat_directory": "1",
    "feat_chroulette": "1",     # رولت القنوات (للمشرفين)
    "chroulette_max_channels": "10",  # أقصى عدد قنوات لكل مشارك = أقصى عدد فرص
    "gate_on": "1",            # اشتراك إجباري عام: لا أحد يستخدم البوت قبل الاشتراك
    "maintenance": "0",        # وضع الصيانة: يوقف البوت عن غير المشرفين
    "vote_min_age": "10",      # دقائق لازم تمر على دخول الحساب للبوت قبل ما يصوّت
    "burst_limit": "40",       # عدد إحالات بـ10 دقائق لنفس المنظّم يعتبر رشق مشبوه
    "weekly_post": "1",        # نشر أفضل المنظّمين أسبوعياً بقناتك الإجبارية
    "strat_link": "",          # رابط إحالة حسابك الثاني ببوت ستارت (يظهر للمحال الجديد). فارغ = الميزة مطفأة
    "withdraw_amounts": "50,100,150,250",   # مبالغ السحب بالنجوم المتاحة للعضو (النجمة = نقطة)
    "strat_secret": "",        # سر الربط مع ستارت (يُضبط من زر بالإعدادات، لا يُعرض)
    "points_per_ref": "1",     # نقاط المحيل عن كل إحالة مؤكدة
    "icons": "{}",             # أيقونات الأزرار المميزة {مفتاح_الزر: custom_emoji_id} (تُضبط بالأمر /icon)
    "last_backup": "0",
    "last_weekly": "0",
    "last_digest": "0",
}
EDITABLE = [k for k in DEFAULTS if not k.startswith("last_") and k not in ("strat_secret", "icons")]

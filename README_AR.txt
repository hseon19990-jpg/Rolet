ملفات روليت المعدلة (ارفعها فوق نفس المسارات): config.py, db.py, services.py, handlers_user.py, handlers_admin.py, main.py, ui.py, i18n.py, requirements.txt

الإعداد من داخل البوت: لوحة المالك ← الإعدادات
 🔗 رابط البوت الثاني (ستارت)
 ⭐ نقاط كل إحالة
 🔑 سر الربط مع ستارت
الشيء الوحيد خارج البوت: Railway ← خدمة روليت ← Settings ← Networking ← Generate Domain

قائمة الاختصارات (زر Menu): للجميع /start و/menu • للمالك أيضاً /admin /set /broadcast /backup /user /flags • للمشرفين /admin.
ملفات هذه الإضافة: services.py, main.py, handlers_admin.py (تحدّث القائمة عند تشغيل البوت وعند /addmod و/delmod)

## تحديث: السحب التلقائي + فحص التعليقات + رولت سريع
- Variables في Railway: API_ID و API_HASH (بهذين الاسمين).
- بعد النشر أرسل للبوت /userbot (للمالك): رقم الحساب ثم الكود بفراغات بين أرقامه ثم كلمة التحقق بخطوتين إن وجدت. للفصل /userbot_off.
- الجلسة تُحفظ في /data/owner.session (لازم Volume). لا ترسلها لأحد.
- فحص مسح التعليق كل 10 دقائق وقبل السحب (COMMENT_EVERY بالثواني لتغييره).
- البوت لازم يكون مشرفاً بالقنوات الإجبارية حتى يعرف من غادر.

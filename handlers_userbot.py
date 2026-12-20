"""ربط حساب المالك من داخل البوت: /userbot (للمالك فقط، بالخاص)."""
from html import escape as esc

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

import ctx
import userbot

router = Router()
router.message.filter(F.chat.type == "private")
NOT_CMD = ~F.text.startswith("/")


class Login(StatesGroup):
    phone = State()
    code = State()
    password = State()


@router.message(Command("userbot"))
async def cmd_userbot(m: Message, state: FSMContext):
    if not ctx.is_owner(m.from_user.id):
        return
    if not userbot.configured():
        return await m.answer("❌ أضف المتغيرين API_ID و API_HASH في الاستضافة ثم أعد التشغيل.")
    if userbot.ready():
        return await m.answer("✅ الحساب مربوط. لفصله: /userbot_off")
    await state.set_state(Login.phone)
    await m.answer("📱 أرسل رقم الحساب مع رمز الدولة (مثل +9647xxxxxxxxx).\n(للإلغاء: /cancel)")


@router.message(Command("userbot_off"))
async def cmd_userbot_off(m: Message, state: FSMContext):
    if not ctx.is_owner(m.from_user.id):
        return
    await state.clear()
    await userbot.cancel_login()
    await userbot.logout()
    await m.answer("✅ تم فصل الحساب وحذف الجلسة.")


async def _wipe(m):
    try:
        await m.delete()
    except Exception:
        pass


@router.message(StateFilter(Login.phone), F.text, NOT_CMD)
async def in_phone(m: Message, state: FSMContext):
    if not ctx.is_owner(m.from_user.id):
        return
    phone = m.text.replace(" ", "")
    await _wipe(m)
    try:
        await userbot.send_code(phone)
    except Exception as e:
        return await m.answer(f"❌ تعذر إرسال الكود: {esc(str(e))}")
    await state.set_state(Login.code)
    await m.answer("🔢 أرسل الكود <b>وبين أرقامه فراغات</b> (مثل: 1 2 3 4 5).\n"
                   "إذا أرسلته متصلاً تلغيه تليجرام فوراً.")


async def _finish(m, state, **kw):
    try:
        res = await userbot.sign_in(**kw)
    except Exception as e:
        return await m.answer(f"❌ فشل الدخول: {esc(str(e))}\nللبدء من جديد: /cancel ثم /userbot")
    if res == "password":
        await state.set_state(Login.password)
        return await m.answer("🔒 أرسل كلمة مرور التحقق بخطوتين (أحذف رسالتك فوراً).")
    await state.clear()
    await m.answer("✅ تم ربط الحساب. صار البوت يفحص التعليقات ومسحها من خلاله.")


@router.message(StateFilter(Login.code), F.text, NOT_CMD)
async def in_code(m: Message, state: FSMContext):
    if not ctx.is_owner(m.from_user.id):
        return
    code = "".join(ch for ch in m.text if ch.isdigit())
    await _wipe(m)
    await _finish(m, state, code=code)


@router.message(StateFilter(Login.password), F.text, NOT_CMD)
async def in_password(m: Message, state: FSMContext):
    if not ctx.is_owner(m.from_user.id):
        return
    password = m.text
    await _wipe(m)
    await _finish(m, state, password=password)

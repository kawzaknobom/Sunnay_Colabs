import nest_asyncio, os, asyncio, gc
nest_asyncio.apply()

#########################################################

Bot_Token = os.getenv('TOKEN')
Admin_Id = int(os.getenv('Admin_Id', '0'))
Splittor = os.getenv('splittor') or '♦️'

########################################################

from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, Message
from pyrogram import Client, filters
from pyrogram.errors import FloodWait, MessageTooLong
from pyrogram import idle

Api_Id = 15952578
Api_Hash = '3600ce5f8f9b9e18cba0f318fa0e3600'

# تخزين حالة الاستقبال والنصوص لكل مستخدم
# { user_id: {"receiving": bool, "texts": list[str], "processing": bool} }
User_Sessions = {}

Global_Main_Queue = []
Public_Loop = False


def Pyrogram_Client(Bot_Token):
    Bot_Identifier = Bot_Token.split(':')[0]
    Session_file = Bot_Identifier + '_955hyh95|session_prm_bot'
    bot = Client(Session_file, api_id=Api_Id, api_hash=Api_Hash, bot_token=Bot_Token, in_memory=True)
    return bot, Bot_Identifier


bot, Bot_Identifier = Pyrogram_Client(Bot_Token)


def split_long_message(text, max_len=4096):
    """تقسيم الرسالة إذا تجاوزت الحد الأقصى المسموح به في تيليجرام (4096 حرف)"""
    if len(text) <= max_len:
        return [text]
    chunks = []
    while len(text) > max_len:
        split_at = text.rfind('\n', 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(text[:split_at].strip())
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return chunks


async def safe_send_message(chat_id, text):
    """إرسال الرسالة مع معالجة FloodWait و MessageTooLong"""
    parts = split_long_message(text)
    for part in parts:
        if not part:
            continue
        while True:
            try:
                await bot.send_message(chat_id, part)
                break
            except FloodWait as e:
                wait_time = int(getattr(e, "value", 5)) + 1
                print(f"⏳ FloodWait detected: sleeping for {wait_time}s...")
                await asyncio.sleep(wait_time)
            except MessageTooLong:
                for sub_part in split_long_message(part, max_len=3500):
                    await safe_send_message(chat_id, sub_part)
                break
        await asyncio.sleep(0.6)


async def safe_edit_text(message, text, reply_markup=None):
    """تعديل رسالة الحالة مع معالجة FloodWait"""
    while True:
        try:
            await message.edit_text(text, reply_markup=reply_markup)
            break
        except FloodWait as e:
            wait_time = int(getattr(e, "value", 5)) + 1
            await asyncio.sleep(wait_time)
        except Exception:
            break


# ==================== نظام الـ Global List Loop ==================== #

def Item_add(Item):
    global Global_Main_Queue, Public_Loop
    Global_Main_Queue.append(Item)
    if not Public_Loop:
        Public_Loop = True
        asyncio.create_task(Multi_loop_async())


async def Multi_loop_async():
    global Global_Main_Queue, Public_Loop
    Public_Loop = True

    while len(Global_Main_Queue) > 0:
        task = Global_Main_Queue[0]
        user_id = task["user_id"]
        status_msg = task["status_msg"]
        texts = task["texts"]

        try:
            await safe_edit_text(status_msg, "جارِ تقسيم النصوص وإرسالها الآن ☕...")

            combined_text = "\n".join(texts)
            parts = [p.strip() for p in combined_text.split(Splittor) if p.strip()]

            if not parts:
                await safe_edit_text(status_msg, "⚠️ لم يتم العثور على نصوص صالحة بعد التقسيم.")
            else:
                total = len(parts)
                await safe_edit_text(
                    status_msg,
                    f"جارِ إرسال {total} رسالة مقسّمة وفقاً للفاصل (`{Splittor}`)..."
                )

                for part in parts:
                    await safe_send_message(user_id, part)

                await safe_edit_text(
                    status_msg,
                    f"تمت العملية بنجاح ☑️\nتم إرسال {total} رسالة."
                )

        except Exception as err:
            err_text = str(err)[:3000]
            await safe_edit_text(status_msg, f"حدث خطأ أثناء المعالجة:\n`{err_text}`")

        finally:
            if user_id in User_Sessions:
                User_Sessions[user_id]["processing"] = False

        Global_Main_Queue.pop(0)

    gc.collect()
    Public_Loop = False


# ==================================================================== #

@bot.on_message(filters.command('start') & filters.private)
async def start_command(client, message: Message):
    await message.reply(
        f"أهلاً بك! 👋\n\n"
        f"اضغط على الأمر /receive لتفعيل وضع استقبال النصوص.\n"
        f"الفاصل المستخدم حالياً للتقسيم: `{Splittor}`"
    )


@bot.on_message(filters.command('receive') & filters.private)
async def receive_command(client, message: Message):
    user_id = message.from_user.id
    User_Sessions[user_id] = {
        "receiving": True,
        "texts": [],
        "processing": False,
    }

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✂️ إنهاء الاستقبال وتقسيم النصوص", callback_data="split_and_send")]
    ])

    await message.reply(
        "✅ تم تفعيل **وضع استقبال النصوص**.\n\n"
        "أرسل الآن ما تريد من الرسائل النصية، وعند الانتهاء اضغط على الزر أدناه لتقسيمها وإرسالها لك.\n"
        "يمكنك الإلغاء في أي وقت عبر /cancel.",
        reply_markup=keyboard
    )


@bot.on_message(filters.command('cancel') & filters.private)
async def cancel_command(client, message: Message):
    user_id = message.from_user.id
    User_Sessions.pop(user_id, None)
    await message.reply("❌ تم إلغاء وضع استقبال النصوص ومسح النصوص المؤقتة.")


@bot.on_message(filters.private & filters.incoming & filters.text & ~filters.command(['start', 'receive', 'cancel']))
async def collect_texts(client, message: Message):
    user_id = message.from_user.id
    session = User_Sessions.get(user_id)

    if not session or not session.get("receiving"):
        return

    session["texts"].append(message.text)


@bot.on_callback_query(filters.regex("^split_and_send$"))
async def handle_split_callback(client, callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    session = User_Sessions.get(user_id)

    if not session or not session.get("texts"):
        await callback_query.answer("⚠️ لم تقم بإرسال أي نصوص بعد!", show_alert=True)
        return

    if session.get("processing"):
        await callback_query.answer("⏳ جاري معالجة طلبك بالفعل...", show_alert=True)
        return

    texts_to_process = list(session["texts"])
    session["receiving"] = False
    session["texts"] = []
    session["processing"] = True

    await callback_query.answer("تم استلام الطلب ✅")
    await safe_edit_text(
        callback_query.message,
        f"تمت الإضافة لصف الانتظار ☕\nعدد الرسائل المستلمة: {len(texts_to_process)}"
    )

    Item_add({
        "user_id": user_id,
        "status_msg": callback_query.message,
        "texts": texts_to_process,
    })


async def start_bot_async():
    try:
        await bot.start()
        if Admin_Id != 0:
            await bot.send_message(Admin_Id, f'Split Bot Started ✅ (splittor: {Splittor})')
        print(f"✅ Text Splitter Bot is ONLINE! (splittor={Splittor})")
        await idle()
    finally:
        if bot.is_connected:
            await bot.stop()


if __name__ == '__main__':
    asyncio.run(start_bot_async())
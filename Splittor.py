import nest_asyncio, os, re, asyncio, gc
nest_asyncio.apply()

#########################################################

Bot_Token = os.getenv('TOKEN')
Admin_Id = int(os.getenv('Admin_Id') or '0')
Splittor = os.getenv('splittor') or '♦️'
Raw_Text = os.getenv('TEXT') or os.getenv('Text') or os.getenv('text') or ''

########################################################

from pyrogram import Client
from pyrogram.errors import FloodWait, MessageTooLong

Api_Id = 15952578
Api_Hash = '3600ce5f8f9b9e18cba0f318fa0e3600'


def normalize_colab_text(raw_text: str) -> str:
    """معالجة النص القادم من Colab وتنظيف فواصل الأسطر المضاعفة."""
    if not raw_text:
        return ""
    text = (
        raw_text
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
    )
    # تقليص الأسطر الفارغة الزائدة (3 أسطر أو أكثر -> سطر فارغ واحد)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def Pyrogram_Client(bot_token):
    bot_identifier = bot_token.split(':')[0]
    session_file = bot_identifier + '_955hyh95|session_prm_bot'
    client = Client(
        session_file,
        api_id=Api_Id,
        api_hash=Api_Hash,
        bot_token=bot_token,
        in_memory=True,
    )
    return client, bot_identifier


def split_long_message(text, max_len=4096):
    """تقسيم الرسالة إذا تجاوزت الحد الأقصى المسموح به في تيليجرام (4096 حرف)."""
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


async def safe_send_message(bot, chat_id, text):
    """إرسال الرسالة مع معالجة FloodWait و MessageTooLong."""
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
                    await safe_send_message(bot, chat_id, sub_part)
                break
        await asyncio.sleep(0.6)


async def safe_edit_text(message, text, reply_markup=None):
    """تعديل رسالة الحالة مع معالجة FloodWait."""
    while True:
        try:
            await message.edit_text(text, reply_markup=reply_markup)
            break
        except FloodWait as e:
            wait_time = int(getattr(e, "value", 5)) + 1
            await asyncio.sleep(wait_time)
        except Exception:
            break


async def start_bot_async():
    if not Bot_Token:
        print("❌ خطأ: المتغير البيئي TOKEN غير موجود أو فارغ.")
        return

    if Admin_Id == 0:
        print("❌ خطأ: المتغير البيئي Admin_Id غير موجود أو يساوي 0.")
        return

    text_content = normalize_colab_text(Raw_Text)
    if not text_content:
        print("⚠️ المتغير البيئي TEXT فارغ، لا يوجد نص لإرساله.")
        return

    parts = [p.strip() for p in text_content.split(Splittor) if p.strip()]
    if not parts:
        print("⚠️ لم يتم العثور على نصوص صالحة بعد التقسيم.")
        return

    bot, _ = Pyrogram_Client(Bot_Token)
    try:
        await bot.start()
        total = len(parts)
        print(f"✅ تم تشغيل البوت. جارِ إرسال {total} رسالة مقسّمة بالفاصل ({Splittor})...")

        status_msg = await bot.send_message(
            Admin_Id,
            f"جارِ تقسيم النصوص وإرسالها الآن ☕...\nعدد الأجزاء: {total} (الفاصل: `{Splittor}`)"
        )

        for idx, part in enumerate(parts, start=1):
            await safe_send_message(bot, Admin_Id, part)
            print(f"📤 تم إرسال الجزء {idx}/{total}")

        await safe_edit_text(
            status_msg,
            f"تمت العملية بنجاح ☑️\nتم إرسال {total} رسالة."
        )
        print(f"☑️ تمت العملية بنجاح! تم إرسال {total} رسالة.")

    except Exception as err:
        err_text = str(err)[:3000]
        print(f"❌ حدث خطأ أثناء المعالجة:\n{err_text}")
    finally:
        if bot.is_connected:
            await bot.stop()
        gc.collect()


if __name__ == '__main__':
    asyncio.run(start_bot_async())
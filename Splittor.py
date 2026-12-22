import nest_asyncio, os, re, asyncio, gc
nest_asyncio.apply()

#########################################################

Bot_Token = os.getenv('TOKEN')
Admin_Id = int(os.getenv('Admin_Id') or '0')
Splittor = os.getenv('splittor') or '♦️'
File_Name = (
    os.getenv('FILE_NAME')
    or os.getenv('File_Name')
    or os.getenv('file_name')
    or ''
).strip()
Channel_Username = (
    os.getenv('CHANNEL')
    or os.getenv('Channel')
    or os.getenv('channel')
    or os.getenv('CHANNEL_USERNAME')
    or os.getenv('channel_username')
    or ''
).strip()

########################################################

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import (
    FloodWait,
    MessageTooLong,
    ChatAdminRequired,
    UserNotParticipant,
    ChannelPrivate,
    UsernameNotOccupied,
    UsernameInvalid,
)

Api_Id = 15952578
Api_Hash = '3600ce5f8f9b9e18cba0f318fa0e3600'


def resolve_txt_filename(raw_name: str) -> str:
    """تنظيف اسم الملف والتأكد من أنه ينتهي بالامتداد .txt."""
    if not raw_name:
        return ""
    name = raw_name.strip().strip('"').strip("'")
    if not name:
        return ""
    if not name.lower().endswith('.txt'):
        name = f"{name}.txt"
    return name


def load_text_from_file(raw_name: str):
    """قراءة النص من ملف txt وإرجاع (المحتوى، اسم الملف، رسالة الخطأ)."""
    file_path = resolve_txt_filename(raw_name)
    if not file_path:
        return "", "", "⚠️ المتغير البيئي FILE_NAME فارغ، لم يتم تحديد اسم ملف txt."
    if not os.path.isfile(file_path):
        return "", file_path, f"❌ الملف غير موجود: `{file_path}`"
    try:
        with open(file_path, 'r', encoding='utf-8-sig') as f:
            content = f.read()
        return content, file_path, ""
    except Exception as e:
        return "", file_path, f"❌ تعذر قراءة الملف `{file_path}`:\n{str(e)[:500]}"


def normalize_channel_username(raw_channel: str) -> str:
    """توحيد صيغة معرف القناة ليبدأ بـ @ أو إرجاع نص فارغ إذا لم يُحدد."""
    if not raw_channel:
        return ""
    ch = raw_channel.strip()
    ch = re.sub(r'^https?://t\.me/', '', ch, flags=re.IGNORECASE)
    ch = re.sub(r'^t\.me/', '', ch, flags=re.IGNORECASE)
    ch = ch.strip().lstrip('/')
    if not ch:
        return ""
    if not ch.startswith('@'):
        ch = '@' + ch
    return ch


def normalize_colab_text(raw_text: str) -> str:
    """معالجة النص وتنظيف فواصل الأسطر المضاعفة."""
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


async def check_bot_is_channel_admin(bot, channel_username: str):
    """التحقق من أن البوت مشرف في القناة ولديه صلاحية النشر."""
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(channel_username, me.id)
        if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return False, f"⚠️ تحذير: البوت ليس مشرفاً (Admin) في القناة `{channel_username}`."
        if member.privileges and member.privileges.can_post_messages is False:
            return False, f"⚠️ تحذير: البوت مشرف في القناة `{channel_username}` لكنه لا يملك صلاحية إرسال الرسائل."
        return True, ""
    except (UserNotParticipant, ChatAdminRequired, ChannelPrivate):
        return False, f"⚠️ تحذير: البوت ليس مشرفاً في القناة `{channel_username}` أو لم تتم إضافته إليها."
    except (UsernameNotOccupied, UsernameInvalid):
        return False, f"⚠️ تحذير: معرف القناة `{channel_username}` غير صحيح أو غير موجود."
    except Exception as e:
        return False, f"⚠️ تعذر التحقق من صلاحيات البوت في القناة `{channel_username}`:\n`{str(e)[:500]}`"


async def start_bot_async():
    if not Bot_Token:
        print("❌ خطأ: المتغير البيئي TOKEN غير موجود أو فارغ.")
        return

    if Admin_Id == 0:
        print("❌ خطأ: المتغير البيئي Admin_Id غير موجود أو يساوي 0.")
        return

    raw_text, resolved_file, load_err = load_text_from_file(File_Name)
    if load_err:
        print(load_err)
        return

    text_content = normalize_colab_text(raw_text)
    if not text_content:
        print(f"⚠️ الملف `{resolved_file}` فارغ، لا يوجد نص لإرساله.")
        return

    parts = [p.strip() for p in text_content.split(Splittor) if p.strip()]
    if not parts:
        print("⚠️ لم يتم العثور على نصوص صالحة بعد التقسيم.")
        return

    target_channel = normalize_channel_username(Channel_Username)

    bot, _ = Pyrogram_Client(Bot_Token)
    try:
        await bot.start()

        if target_channel:
            is_admin, warning_msg = await check_bot_is_channel_admin(bot, target_channel)
            if not is_admin:
                print(warning_msg)
                await safe_send_message(bot, Admin_Id, warning_msg)
                return
            target_chat = target_channel
            target_label = f"القناة {target_channel}"
        else:
            target_chat = Admin_Id
            target_label = "الخاص (المستخدم)"

        total = len(parts)
        print(
            f"✅ تم تشغيل البوت وقراءة الملف `{resolved_file}`. "
            f"جارِ إرسال {total} رسالة إلى {target_label} بالفاصل ({Splittor})..."
        )

        status_msg = await bot.send_message(
            Admin_Id,
            f"جارِ تقسيم النصوص وإرسالها الآن إلى {target_label} ☕...\n"
            f"الملف: `{resolved_file}`\n"
            f"عدد الأجزاء: {total} (الفاصل: `{Splittor}`)"
        )

        for idx, part in enumerate(parts, start=1):
            await safe_send_message(bot, target_chat, part)
            print(f"📤 تم إرسال الجزء {idx}/{total} إلى {target_label}")

        await safe_edit_text(
            status_msg,
            f"تمت العملية بنجاح ☑️\nتم إرسال {total} رسالة إلى {target_label}."
        )
        print(f"☑️ تمت العملية بنجاح! تم إرسال {total} رسالة إلى {target_label}.")

    except Exception as err:
        err_text = str(err)[:3000]
        print(f"❌ حدث خطأ أثناء المعالجة:\n{err_text}")
        try:
            await safe_send_message(bot, Admin_Id, f"❌ حدث خطأ أثناء المعالجة:\n`{err_text}`")
        except Exception:
            pass
    finally:
        if bot.is_connected:
            await bot.stop()
        gc.collect()


if __name__ == '__main__':
    asyncio.run(start_bot_async())
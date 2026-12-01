import asyncio
import datetime
import os
import shutil
import subprocess
import time
import uuid
import nest_asyncio

nest_asyncio.apply()

#########################################################
Bot_Token = os.getenv('TOKEN')
Admin_Id = int(os.getenv('Admin_Id', '0'))
#########################################################

from pyrogram import Client, filters, idle
from pyrogram.errors import FloodWait
from pyrogram.types import KeyboardButton, ReplyKeyboardMarkup
from pathlib import Path
import audioread
import cv2
import torch

######### Constants

Api_Id = 15952578
Api_Hash = '3600ce5f8f9b9e18cba0f318fa0e3600'
Audio_Forms = (".mp3", ".ogg", ".m4a", ".aac", ".flac", ".wav", ".wma", ".opus", ".3gpp")
Video_Forms = (".mp4", ".mkv", ".mov", ".avi", ".wmv", ".avchd", ".webm", ".flv")
Image_forms = (".jpg", ".png", ".tif", "webp")
seg_per_sec = 1200
DEMUCS_MODEL = os.getenv('DEMUCS_MODEL', 'mdx_extra')

FORCE_GPU_ENV = os.getenv('USE_GPU', '').strip().lower()
TORCH_HAS_CUDA = torch.cuda.is_available()

def _has_opencv_cuda() -> bool:
    try:
        return hasattr(cv2, 'cuda') and cv2.cuda.getCudaEnabledDeviceCount() > 0
    except Exception:
        return False

OPENCV_HAS_CUDA = _has_opencv_cuda()

def _detect_ffmpeg_nvenc() -> bool:
    if FORCE_GPU_ENV in ('0', 'false', 'no', 'off'):
        return False
    if not TORCH_HAS_CUDA and FORCE_GPU_ENV not in ('1', 'true', 'yes', 'on'):
        return False
    try:
        enc_res = subprocess.run(
            ['ffmpeg', '-hide_banner', '-encoders'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if 'h264_nvenc' not in (enc_res.stdout or ''):
            return False
        test_res = subprocess.run(
            [
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=64x64:d=0.1',
                '-c:v', 'h264_nvenc', '-f', 'null', '-',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=8,
        )
        return test_res.returncode == 0
    except Exception:
        return False

FFMPEG_USE_NVENC = _detect_ffmpeg_nvenc()
print(
    f"⚙️ GPU Status -> CUDA: {TORCH_HAS_CUDA} | FFmpeg NVENC: {FFMPEG_USE_NVENC} | OpenCV CUDA: {OPENCV_HAS_CUDA}",
    flush=True,
)

Token = str(Bot_Token or "")
Token_Identifier = Token.split(':')[0] if ':' in Token else 'demucs_bot'
Music_Rmv_Path = f'./Music_Rmv_{Token_Identifier}/'
Session_file = Token_Identifier + '_session_bot'

User_Settings = {}

################ Helpers

def get_user_cfg(user_id: int) -> dict:
    if user_id not in User_Settings:
        User_Settings[user_id] = {
            'mode': 'full',          # 'full' | 'ranges'
            'awaiting_ranges': False,
            'ranges_str': '',
        }
    return User_Settings[user_id]

async def run_cmd(cmd: list):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd[:2])}): {stderr.decode(errors='ignore')[-400:]}")

async def Create_Dir(Dir):
    if not os.path.isdir(Dir):
        os.makedirs(Dir, exist_ok=True)

async def Check_Dir(Dir):
    if os.path.isdir(Dir):
        shutil.rmtree(Dir, ignore_errors=True)
    await Create_Dir(Dir)

async def Check_File(File):
    if File and os.path.isfile(File):
        try:
            os.remove(File)
        except OSError:
            pass

async def get_seconds(clock_time: str) -> float:
    parts = clock_time.strip().split(':')
    if len(parts) == 3:
        hours, minutes, seconds = map(float, parts)
    elif len(parts) == 2:
        hours = 0.0
        minutes, seconds = map(float, parts)
    else:
        hours = 0.0
        minutes = 0.0
        seconds = float(parts[0])
    return max(0.0, (hours * 3600.0) + (minutes * 60.0) + seconds)

def fmt_clock(seconds: float) -> str:
    sec = max(0, int(seconds))
    hrs = sec // 3600
    mins = (sec % 3600) // 60
    secs = sec % 60
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"

async def parse_ranges(ranges_str: str):
    """تحليل النطاقات الزمنية مثل: 00:00-00:25 4:15-4:32 ودمج المتداخل منها."""
    if not ranges_str or not ranges_str.strip():
        return []
    raw_ranges = []
    for token in ranges_str.strip().split():
        if '-' not in token:
            continue
        s_str, e_str = token.split('-', 1)
        start_s = await get_seconds(s_str)
        end_s = await get_seconds(e_str)
        if end_s > start_s:
            raw_ranges.append((start_s, end_s))

    if not raw_ranges:
        return []

    raw_ranges.sort(key=lambda x: (x[0], x[1]))
    merged = [raw_ranges[0]]
    for s, e in raw_ranges[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 0.05:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged

async def Aud_Merge(Txt_File: str, out_path: str = None) -> str:
    mainDir = os.path.dirname(os.path.abspath(Txt_File))
    Mp3_File = out_path or os.path.join(mainDir, f"{Path(Txt_File).stem}_Merged.mp3")
    await run_cmd([
        'ffmpeg', '-y', '-f', 'concat', '-safe', '0',
        '-i', Txt_File, '-c:a', 'libmp3lame', '-q:a', '2', Mp3_File,
    ])
    await Check_File(Txt_File)
    return Mp3_File

async def Encode_Vid(File: str) -> str:
    p = Path(File)
    Mp4_File = str(p.with_name(f"{p.stem}_encoded.mp4"))
    if FFMPEG_USE_NVENC:
        try:
            await run_cmd([
                'ffmpeg', '-y', '-hwaccel', 'cuda', '-i', File,
                '-c:a', 'aac', '-b:a', '128k',
                '-c:v', 'h264_nvenc', '-preset', 'p4', '-cq', '23', '-pix_fmt', 'yuv420p',
                Mp4_File,
            ])
            return Mp4_File
        except Exception as e:
            print(f"⚠️ Encode_Vid NVENC fallback to CPU libx264: {e}", flush=True)

    await run_cmd([
        'ffmpeg', '-y', '-i', File,
        '-c:a', 'aac', '-codec:v', 'h264', '-b:v', '1000k', Mp4_File,
    ])
    return Mp4_File

async def Get_Stream_Dur(File: str) -> int:
    probe_file = File
    temp_mp3 = None
    try:
        if os.path.basename(File).lower().endswith(Video_Forms):
            temp_mp3 = await Mp3_Conv(File)
            probe_file = temp_mp3
        with audioread.audio_open(probe_file) as f:
            return int(f.duration or 0)
    finally:
        await Check_File(temp_mp3)

def _read_first_frame_gpu_or_cpu(media_path: str):
    """قراءة أول إطار من الفيديو باستخدام OpenCV CUDA عند توفره أو CPU كبديل."""
    if OPENCV_HAS_CUDA:
        try:
            reader = cv2.cudacodec.createVideoReader(media_path)
            ok, gpu_frame = reader.nextFrame()
            if ok and gpu_frame is not None and not gpu_frame.empty():
                frame = gpu_frame.download()
                if frame is not None and getattr(frame, 'size', 0) > 0:
                    return frame
        except Exception as e:
            print(f"⚠️ OpenCV CUDA reader fallback to CPU: {e}", flush=True)

    cam = cv2.VideoCapture(media_path)
    try:
        ret, frame = cam.read()
        if ret and frame is not None and getattr(frame, 'size', 0) > 0:
            return frame
        return None
    finally:
        cam.release()

def resize_frame_gpu_or_cpu(frame, width: int, height: int):
    """تغيير أبعاد الإطار على GPU عبر cv2.cuda عند توفره أو CPU كبديل."""
    if frame is None or getattr(frame, 'size', 0) == 0:
        return frame
    if OPENCV_HAS_CUDA:
        try:
            g_src = cv2.cuda_GpuMat()
            g_src.upload(frame)
            g_dst = cv2.cuda.resize(g_src, (width, height), interpolation=cv2.INTER_LINEAR)
            return g_dst.download()
        except Exception:
            pass
    return cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)

async def Cv2_PicCap(Media_Path: str) -> str:
    p = Path(Media_Path)
    Thumb_Nail = str(p.with_name(f"{p.stem}_Thumb.jpg"))
    frame = _read_first_frame_gpu_or_cpu(Media_Path)
    if frame is not None:
        cv2.imwrite(Thumb_Nail, frame)
        return Thumb_Nail

    encoded = await Encode_Vid(Media_Path)
    try:
        frame2 = _read_first_frame_gpu_or_cpu(encoded)
        if frame2 is not None:
            cv2.imwrite(Thumb_Nail, frame2)
    finally:
        await Check_File(encoded)
    return Thumb_Nail

async def Thumbnail_Get(Media_Path: str) -> str:
    if Media_Path.lower().endswith(Video_Forms):
        return await Cv2_PicCap(Media_Path)
    Thumb_Nail = 'Sunnay_Logo.jpg'
    if not os.path.isfile(Thumb_Nail):
        Thumb_Link = 'https://img1.teletype.in/files/81/52/81521984-f683-4a99-88ff-0c5c8896fd8b.jpeg'
        await run_cmd(['wget', '-O', Thumb_Nail, Thumb_Link])
    return os.path.abspath(Thumb_Nail)

async def Upld_File(file: str, Msg):
    try:
        if file is not None:
            lower = file.lower()
            if lower.endswith(Audio_Forms):
                RMsg = await Msg.reply_audio(file)
            elif lower.endswith(Video_Forms):
                Dur = await Get_Stream_Dur(file)
                Thumb = await Thumbnail_Get(file)
                RMsg = await Msg.reply_video(
                    file, caption=os.path.basename(file), duration=Dur, thumb=Thumb
                )
                if os.path.basename(Thumb).endswith('_Thumb.jpg'):
                    await Check_File(Thumb)
            elif lower.endswith(Image_forms):
                RMsg = await Msg.reply_photo(file)
            else:
                RMsg = await Msg.reply_document(file)
            return RMsg.id
    except FloodWait as e:
        await asyncio.sleep(float(e.value) + 0.5)
        return await Upld_File(file, Msg)
    except Exception as err:
        raise Exception(f"حدث خطأ ما 😞\n\n{err}")

async def Msg_Dur(Msg) -> int:
    if Msg.audio:
        dur = Msg.audio.duration
    elif Msg.video:
        dur = Msg.video.duration
    elif Msg.voice:
        dur = Msg.voice.duration
    else:
        dur = 0
    return int(dur or 0)

async def Vid_Mk(Vid: str, Aud: str, out_path: str = None) -> str:
    p = Path(Vid)
    Vid_Res = out_path or str(p.with_name(f"{p.stem}_Merged.mp4"))

    if FFMPEG_USE_NVENC:
        try:
            await run_cmd([
                'ffmpeg', '-y', '-hwaccel', 'cuda', '-i', Vid, '-i', Aud,
                '-c:v', 'h264_nvenc', '-preset', 'p4', '-cq', '23', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k',
                '-map', '0:v:0', '-map', '1:a:0', '-shortest', Vid_Res,
            ])
            return Vid_Res
        except Exception as e:
            print(f"⚠️ Vid_Mk NVENC fallback to CPU copy/encode: {e}", flush=True)

    await run_cmd([
        'ffmpeg', '-y', '-i', Vid, '-i', Aud,
        '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k',
        '-map', '0:v:0', '-map', '1:a:0', '-shortest', Vid_Res,
    ])
    return Vid_Res

async def Mp3_Conv(File: str, start_sec: float = None, end_sec: float = None, out_path: str = None) -> str:
    p = Path(File)
    suffix = f"_{start_sec:.2f}_{end_sec:.2f}" if (start_sec is not None and end_sec is not None) else ""
    Mp3_File = out_path or str(p.with_name(f"{p.stem}{suffix}_Conv.mp3"))
    cmd = ['ffmpeg', '-y']
    if start_sec is not None and start_sec > 0:
        cmd += ['-ss', f"{start_sec:.3f}"]
    cmd += ['-i', File]
    if end_sec is not None and (start_sec is None or end_sec > start_sec):
        if start_sec is not None:
            cmd += ['-t', f"{max(0.05, end_sec - start_sec):.3f}"]
        else:
            cmd += ['-to', f"{end_sec:.3f}"]
    cmd += ['-vn', '-q:a', '0', '-map', 'a', Mp3_File]
    await run_cmd(cmd)
    return Mp3_File

async def Extract_Uniform_Wav(File: str, start_sec: float, end_sec: float, out_wav: str) -> str:
    """استخراج مقطع صوتي بزمن دقيق بصيغة WAV موحدة لتفادي أي فروقات عند الدمج."""
    duration = max(0.05, end_sec - start_sec)
    await run_cmd([
        'ffmpeg', '-y',
        '-ss', f"{start_sec:.3f}",
        '-t', f"{duration:.3f}",
        '-i', File,
        '-vn', '-ac', '2', '-ar', '44100', '-c:a', 'pcm_s16le',
        out_wav,
    ])
    return out_wav

async def Aud_Scatter(File: str, Seg_Per_Sec: int) -> str:
    p = Path(File)
    Parts_Dir = str(p.with_name(f"{p.stem}_Parts"))
    await Check_Dir(Parts_Dir)
    conv_mp3 = await Mp3_Conv(File)
    try:
        out_pattern = os.path.join(Parts_Dir, "rmvd%09d.wav")
        await run_cmd([
            'ffmpeg', '-y', '-i', conv_mp3,
            '-f', 'segment', '-segment_time', str(Seg_Per_Sec),
            '-c:a', 'pcm_s16le', out_pattern,
        ])
    finally:
        await Check_File(conv_mp3)
    return Parts_Dir

#### Token & Client

if not Bot_Token or ':' not in Bot_Token:
    raise ValueError("متغير البيئة TOKEN غير مضبوط بشكل صحيح.")

bot = Client(Session_file, api_id=Api_Id, api_hash=Api_Hash, bot_token=Token)

######## Music Funcs

async def random_name() -> str:
    timestamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S%f")
    return f"file_{timestamp}_{uuid.uuid4().hex[:6]}"

async def demucs_func(file_path: str, to_uniform_wav: bool = False) -> str:
    """تشغيل Demucs وإرجاع مسار الأصوات البشرية (vocals)."""
    conv_mp3 = await Mp3_Conv(file_path)
    File_Dir = os.path.dirname(os.path.abspath(conv_mp3))
    New_Name = await random_name()
    New_File = os.path.join(File_Dir, f"{New_Name}.mp3")
    os.rename(conv_mp3, New_File)

    demucs_out_root = os.path.join('/content/separated', DEMUCS_MODEL, New_Name)
    vocal_wav = os.path.join(demucs_out_root, 'vocals.wav')

    try:
        await run_cmd(['demucs', '-n', DEMUCS_MODEL, New_File])
        if not os.path.exists(vocal_wav):
            raise FileNotFoundError(f"لم يتم العثور على vocals.wav للملف {New_Name}")

        if to_uniform_wav:
            res_path = os.path.join(File_Dir, f"{New_Name}_vocals.wav")
            await run_cmd([
                'ffmpeg', '-y', '-i', vocal_wav,
                '-ac', '2', '-ar', '44100', '-c:a', 'pcm_s16le', res_path,
            ])
        else:
            res_path = os.path.join(File_Dir, f"{New_Name}_vocals.mp3")
            await run_cmd([
                'ffmpeg', '-y', '-i', vocal_wav,
                '-q:a', '0', res_path,
            ])
        return res_path
    finally:
        await Check_File(New_File)
        if os.path.isdir(demucs_out_root):
            shutil.rmtree(demucs_out_root, ignore_errors=True)

async def build_ranges_vocal_track(rmvpath: str, ranges: list, streamdur: int, work_dir: str, replied) -> str:
    """
    يبني مساراً صوتياً كاملاً بحيث:
    - خارج النطاقات المحددة: يبقى الصوت الأصلي كما هو.
    - داخل النطاقات المحددة: يتم عزل الموسيقا عبر Demucs والإبقاء على vocals فقط.
    """
    total_dur = float(streamdur) if streamdur and streamdur > 0 else float(await Get_Stream_Dur(rmvpath))
    if total_dur <= 0:
        raise ValueError("تعذر تحديد مدة الملف الصوتي/المرئي.")

    clamped_ranges = []
    for s, e in ranges:
        s_c = max(0.0, min(s, total_dur))
        e_c = max(0.0, min(e, total_dur))
        if e_c > s_c + 0.05:
            clamped_ranges.append((s_c, e_c))

    if not clamped_ranges:
        raise ValueError("جميع النطاقات الزمنية خارج مدة المقطع أو غير صالحة.")

    segments = []
    cursor = 0.0
    for s, e in clamped_ranges:
        if s > cursor + 0.02:
            segments.append((cursor, s, False))
        segments.append((s, e, True))
        cursor = e
    if total_dur > cursor + 0.02:
        segments.append((cursor, total_dur, False))

    temp_files = []
    concat_list_path = os.path.join(work_dir, f"ranges_concat_{uuid.uuid4().hex[:8]}.txt")
    final_track_path = os.path.join(work_dir, f"{Path(rmvpath).stem}_Ranges_Vocals.mp3")

    try:
        demucs_count = sum(1 for _, _, is_rng in segments if is_rng)
        cur_demucs = 0

        for idx, (s, e, is_rng) in enumerate(segments):
            raw_seg_wav = os.path.join(work_dir, f"seg_{idx:03d}_raw.wav")
            await Extract_Uniform_Wav(rmvpath, s, e, raw_seg_wav)
            temp_files.append(raw_seg_wav)

            if is_rng:
                cur_demucs += 1
                await replied.edit_text(
                    f"🎧 عزل الموسيقا للنطاق ({cur_demucs}/{demucs_count}): `{fmt_clock(s)} - {fmt_clock(e)}`..."
                )
                vocal_seg_wav = await demucs_func(raw_seg_wav, to_uniform_wav=True)
                temp_files.append(vocal_seg_wav)
                chosen_wav = vocal_seg_wav
            else:
                chosen_wav = raw_seg_wav

            aligned_wav = os.path.join(work_dir, f"seg_{idx:03d}_aligned.wav")
            dur_target = max(0.05, e - s)
            await run_cmd([
                'ffmpeg', '-y', '-i', chosen_wav,
                '-af', f"apad=whole_dur={dur_target:.3f},atrim=duration={dur_target:.3f}",
                '-ac', '2', '-ar', '44100', '-c:a', 'pcm_s16le',
                aligned_wav,
            ])
            temp_files.append(aligned_wav)

        with open(concat_list_path, 'w', encoding='utf-8') as f:
            for idx in range(len(segments)):
                aligned_wav = os.path.join(work_dir, f"seg_{idx:03d}_aligned.wav")
                abs_p = os.path.abspath(aligned_wav).replace("'", "'\\''")
                f.write(f"file '{abs_p}'\n")

        await replied.edit_text("🔗 جاري دمج المقاطع الصوتية للنطاقات مع بقية المقطع...")
        await Aud_Merge(concat_list_path, out_path=final_track_path)
        return final_track_path
    finally:
        await Check_File(concat_list_path)
        for tf in temp_files:
            await Check_File(tf)

async def Music_Rmv(rmvmessage, rmvpath: str, streamdur: int, mode: str = 'full', ranges_str: str = '', replied=None):
    streamdur = int(streamdur or 0)
    if streamdur == 0:
        streamdur = await Get_Stream_Dur(rmvpath)

    p = Path(rmvpath)
    mainDir = str(p.parent)
    is_video = rmvpath.lower().endswith(Video_Forms)
    copymp4 = None
    vocal_path = None
    result_path = None

    try:
        if is_video:
            copymp4 = str(p.with_name(f"{p.stem}_Copy.mp4"))
            shutil.copy2(rmvpath, copymp4)

        if mode == 'ranges':
            parsed_ranges = await parse_ranges(ranges_str)
            if not parsed_ranges:
                raise ValueError("لم يتم العثور على نطاقات زمنية صالحة. استخدم صيغة مثل: 00:00-00:25 01:10-01:40")
            vocal_path = await build_ranges_vocal_track(
                rmvpath=rmvpath,
                ranges=parsed_ranges,
                streamdur=streamdur,
                work_dir=mainDir,
                replied=replied,
            )
        else:
            if streamdur <= seg_per_sec:
                vocal_path = await demucs_func(rmvpath, to_uniform_wav=False)
            else:
                musicrmvlist = os.path.join(mainDir, f"{p.stem}_Mlist.txt")
                Parts_Dir = await Aud_Scatter(rmvpath, seg_per_sec)
                try:
                    part_files = sorted(
                        f for f in os.listdir(Parts_Dir)
                        if f.lower().endswith(Audio_Forms)
                    )
                    vocal_parts = []
                    for idx, fname in enumerate(part_files, start=1):
                        if replied:
                            await replied.edit_text(f"🎧 عزل الموسيقا للجزء ({idx}/{len(part_files)})...")
                        seg_path = os.path.join(Parts_Dir, fname)
                        v_part = await demucs_func(seg_path, to_uniform_wav=False)
                        vocal_parts.append(v_part)

                    with open(musicrmvlist, 'w', encoding='utf-8') as f:
                        for vp in vocal_parts:
                            abs_vp = os.path.abspath(vp).replace("'", "'\\''")
                            f.write(f"file '{abs_vp}'\n")

                    vocal_path = await Aud_Merge(musicrmvlist)
                    for vp in vocal_parts:
                        await Check_File(vp)
                finally:
                    if os.path.isdir(Parts_Dir):
                        shutil.rmtree(Parts_Dir, ignore_errors=True)

        if is_video:
            if replied:
                await replied.edit_text("🎬 جاري تركيب المسار الصوتي على الفيديو...")
            result_path = await Vid_Mk(copymp4, vocal_path)
            await Upld_File(result_path, rmvmessage)
        else:
            result_path = vocal_path
            await Upld_File(result_path, rmvmessage)
    finally:
        await Check_File(copymp4)
        if result_path and result_path != vocal_path:
            await Check_File(vocal_path)
        await Check_File(result_path)
        if torch.cuda.is_available():
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass

######## Bot Cmds

def mode_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton("Full Media"), KeyboardButton("Ranges")]],
        resize_keyboard=True,
    )

@bot.on_message(filters.command('start') & filters.private)
async def command1(bot, message):
    user_id = message.from_user.id
    User_Settings[user_id] = {
        'mode': 'full',
        'awaiting_ranges': False,
        'ranges_str': '',
    }
    await message.reply_text(
        "👋 أهلاً بك في بوت عزل الموسيقا (Demucs).\n"
        "اختر نمط المعالجة:\n"
        "• **Full Media**: عزل الموسيقا للمقطع بالكامل.\n"
        "• **Ranges**: عزل الموسيقا داخل النطاقات الزمنية المحددة فقط مع بقاء باقي المقطع كما هو.\n\n"
        "لبقية البوتات: @sunnaybots",
        reply_markup=mode_keyboard(),
    )

@bot.on_message(filters.private & filters.incoming & filters.text)
async def _text_handler(client, message):
    user_id = message.from_user.id
    cfg = get_user_cfg(user_id)
    text = message.text.strip()

    if text == "إلغاء":
        cfg['awaiting_ranges'] = False
        cfg['mode'] = 'full'
        cfg['ranges_str'] = ''
        await message.reply_text(
            "تم الإلغاء والعودة إلى وضع **Full Media**.",
            reply_markup=mode_keyboard(),
        )
        return

    if text == "Full Media":
        cfg['mode'] = 'full'
        cfg['awaiting_ranges'] = False
        cfg['ranges_str'] = ''
        await message.reply_text(
            "✅ تم اختيار **Full Media**. أرسل الملف الصوتي أو الفيديو الآن!",
            reply_markup=mode_keyboard(),
        )
        return

    if text == "Ranges":
        cfg['mode'] = 'ranges'
        cfg['awaiting_ranges'] = True
        await message.reply_text(
            "أرسل النطاقات الزمنية في رسالة واحدة (سيتم عزل الموسيقا داخلها فقط مع بقاء بقية المقطع كما هو):\n"
            "مثال:\n`00:00-00:25 01:10-01:45 03:05-03:30`",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("إلغاء")]], resize_keyboard=True),
        )
        return

    if cfg.get('awaiting_ranges') or (cfg.get('mode') == 'ranges' and '-' in text and ':' in text):
        parsed = await parse_ranges(text)
        if not parsed:
            await message.reply_text(
                "⚠️ صيغة النطاقات غير صحيحة. أرسلها مثل:\n`00:00-00:25 01:10-01:45`",
                reply_markup=ReplyKeyboardMarkup([[KeyboardButton("إلغاء")]], resize_keyboard=True),
            )
            return
        cfg['mode'] = 'ranges'
        cfg['awaiting_ranges'] = False
        cfg['ranges_str'] = text
        formatted_ranges = " | ".join(f"`{fmt_clock(s)}-{fmt_clock(e)}`" for s, e in parsed)
        await message.reply_text(
            f"✅ تم حفظ النطاقات: {formatted_ranges}\n"
            "سيتم عزل الموسيقا داخل هذه النطاقات فقط مع بقاء باقي المقطع كما هو. أرسل الملف الآن!",
            reply_markup=mode_keyboard(),
        )
        return

    await message.reply_text(
        "⚠️ اختر **Full Media** أو **Ranges** من الأزرار أولاً.",
        reply_markup=mode_keyboard(),
    )

@bot.on_message(filters.private & filters.incoming & (filters.audio | filters.video | filters.voice))
async def _telegram_file(client, message):
    user_id = message.from_user.id
    cfg = get_user_cfg(user_id)
    mode = cfg.get('mode', 'full')
    ranges_str = cfg.get('ranges_str', '')

    if mode == 'ranges' and not (await parse_ranges(ranges_str)):
        await message.reply_text(
            "⚠️ لقد اخترت **Ranges** ولكن لم تحدد نطاقات صالحة بعد. اضغط على **Ranges** لإرسال النطاقات.",
            reply_markup=mode_keyboard(),
        )
        return

    user_dir = os.path.join(Music_Rmv_Path, f"user_{user_id}_{uuid.uuid4().hex[:6]}")
    await Create_Dir(user_dir)
    status_msg = "جاري عزل الموسيقا للنطاقات المحددة ☕️" if mode == 'ranges' else "جاري إزالة الموسيقا ☕️"
    replied = await message.reply(status_msg)

    Vid_File = None
    try:
        Vid_File = await message.download(file_name=os.path.join(user_dir, ""))
        if Vid_File and ' ' in Vid_File:
            clean_path = Vid_File.replace(' ', '_')
            os.rename(Vid_File, clean_path)
            Vid_File = clean_path

        await Music_Rmv(
            rmvmessage=message,
            rmvpath=Vid_File,
            streamdur=await Msg_Dur(message),
            mode=mode,
            ranges_str=ranges_str,
            replied=replied,
        )
        await replied.edit_text('تمت الإزالة بنجاح ✅')
    except Exception as err:
        await replied.edit_text(f"❌ حدث خطأ:\n`{err}`")
    finally:
        await Check_File(Vid_File)
        if os.path.isdir(user_dir):
            shutil.rmtree(user_dir, ignore_errors=True)

def main():
    if not os.path.exists(Music_Rmv_Path):
        os.makedirs(Music_Rmv_Path, exist_ok=True)
    try:
        bot.start()
        if Admin_Id != 0:
            try:
                bot.send_message(Admin_Id, 'Started ✅')
            except Exception:
                pass
        print("✅ Music Removal Bot is ONLINE!")
        idle()
    finally:
        if bot.is_connected:
            bot.stop()

if __name__ == '__main__':
    main()
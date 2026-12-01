import gc, json, nest_asyncio, os, sys, asyncio, shutil, subprocess, time, uuid
from types import SimpleNamespace
nest_asyncio.apply()

# ultralytics/MiVOLO القديمان يستدعيان torch.load بلا weights_only=False، وهذا يفشل مع PyTorch >= 2.6.
# الأوزان هنا من مصادر موثوقة (ultralytics والمستودع الرسمي لـ MiVOLO)، لذا نعيد السلوك القديم.
os.environ.setdefault('TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD', '1')

Bot_Token = os.getenv('TOKEN')

Api_Id = 15952578
Api_Hash = '3600ce5f8f9b9e18cba0f318fa0e3600'
from pyrogram import Client, filters, idle
from pyrogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.errors import FloodWait
import cv2, numpy as np
import torch
import torch.nn.functional as F
from ultralytics import YOLO

AUTO_SPLIT_THRESHOLD_SEC = float(os.getenv('AUTO_SPLIT_THRESHOLD_SEC', str(10 * 60)))  # 10 دقائق
AUTO_SPLIT_CHUNK_SEC = float(os.getenv('AUTO_SPLIT_CHUNK_SEC', str(10 * 60)))          # كل جزء 10 دقائق

YOLO_MODEL_PATH = os.getenv('YOLO_MODEL_PATH', 'yolov8m-seg.pt')
YOLO_DEVICE = os.getenv('YOLO_DEVICE', 'cuda:0' if torch.cuda.is_available() else 'cpu')
YOLO_HALF = (YOLO_DEVICE != 'cpu') and torch.cuda.is_available()
USE_GPU_IMG_OPS = (YOLO_DEVICE != 'cpu') and torch.cuda.is_available()
GPU_TORCH_DEVICE = torch.device(YOLO_DEVICE) if USE_GPU_IMG_OPS else torch.device('cpu')

def _detect_ffmpeg_nvenc() -> bool:
    if not USE_GPU_IMG_OPS:
        return False
    try:
        res = subprocess.run(
            ['ffmpeg', '-hide_banner', '-encoders'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5
        )
        if 'h264_nvenc' not in (res.stdout or ''):
            return False
        test_res = subprocess.run(
            [
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=64x64:d=0.1',
                '-c:v', 'h264_nvenc', '-f', 'null', '-'
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=8
        )
        return test_res.returncode == 0
    except Exception:
        return False

FFMPEG_USE_NVENC = _detect_ffmpeg_nvenc()
print(f"⚙️ GPU Image Ops: {USE_GPU_IMG_OPS} ({GPU_TORCH_DEVICE}) | FFmpeg NVENC: {FFMPEG_USE_NVENC}", flush=True)

model = None

def load_yolo_model(tag: str = ""):
    """تحميل نموذج YOLO جديد بالكامل ووضعه على الجهاز المحدد."""
    global model
    unload_yolo_model(silent=True)
    m = YOLO(YOLO_MODEL_PATH)
    try:
        m.to(YOLO_DEVICE)
    except Exception:
        pass
    model = m
    if tag:
        print(f"📦 YOLO model loaded ({tag}) on {YOLO_DEVICE}", flush=True)
    return model

def unload_yolo_model(tag: str = "", silent: bool = False):
    """تفريغ نموذج YOLO بشكل كامل من RAM و VRAM."""
    global model
    m = model
    model = None
    if m is not None:
        try:
            pred = getattr(m, "predictor", None)
            if pred is not None:
                trackers = getattr(pred, "trackers", None)
                if trackers:
                    for trk in trackers:
                        if hasattr(trk, "reset"):
                            trk.reset()
                try:
                    pred.trackers = None
                except Exception:
                    pass
                try:
                    pred.model = None
                except Exception:
                    pass
            try:
                m.predictor = None
            except Exception:
                pass
            try:
                if getattr(m, "model", None) is not None:
                    m.model.to("cpu")
            except Exception:
                pass
        except Exception:
            pass
        del m

    gc.collect()
    if torch.cuda.is_available():
        try:
            torch.cuda.empty_cache()
        except Exception:
            pass
        try:
            torch.cuda.ipc_collect()
        except Exception:
            pass
    if tag and not silent:
        print(f"🗑️ YOLO model completely unloaded ({tag})", flush=True)

# =====================================================================
# MiVOLO: نموذج واحد يفحص الوجه والجسد معاً
# =====================================================================
MIVOLO_DIR = os.getenv('MIVOLO_DIR', '/content/MiVOLO')
if os.path.isdir(MIVOLO_DIR) and MIVOLO_DIR not in sys.path:
    sys.path.insert(0, MIVOLO_DIR)

MIVOLO_DETECTOR_WEIGHTS = os.getenv(
    'MIVOLO_DETECTOR_WEIGHTS', os.path.join(MIVOLO_DIR, 'models', 'yolov8x_person_face.pt')
)
MIVOLO_CHECKPOINT = os.getenv(
    'MIVOLO_CHECKPOINT', os.path.join(MIVOLO_DIR, 'models', 'mivolo_imbd.pth.tar')
)
MIVOLO_DEVICE = os.getenv('MIVOLO_DEVICE', 'cuda:0' if torch.cuda.is_available() else 'cpu')

FACE_MIN_CONFIDENCE = float(os.getenv('FACE_MIN_CONFIDENCE', '0.68'))
FACE_HIGH_CONFIDENCE = float(os.getenv('FACE_HIGH_CONFIDENCE', '0.90'))
BODY_MIN_CONFIDENCE = float(os.getenv('BODY_MIN_CONFIDENCE', '0.78'))
BODY_ONLY_WEIGHT = float(os.getenv('BODY_ONLY_WEIGHT', '0.65'))

SAMPLE_INTERVAL_SEC = float(os.getenv('SAMPLE_INTERVAL_SEC', '0.80'))
MAX_SAMPLES_PER_TRACK = int(os.getenv('MAX_SAMPLES_PER_TRACK', '4'))
MIVOLO_MAX_PER_TRACK_STAGE2 = int(os.getenv('MIVOLO_MAX_PER_TRACK_STAGE2', '3'))
PROGRESS_EDIT_MIN_SEC = float(os.getenv('PROGRESS_EDIT_MIN_SEC', '4.0'))
PREVIEW_MIN_SIDE = int(os.getenv('PREVIEW_MIN_SIDE', '360'))
PREVIEW_CACHE_MAX_WIDTH = int(os.getenv('PREVIEW_CACHE_MAX_WIDTH', '960'))
FULL_BLUR_SAFETY_SEC = float(os.getenv('FULL_BLUR_SAFETY_SEC', '0.25'))
SCENE_CUT_THRESHOLD = float(os.getenv('SCENE_CUT_THRESHOLD', '0.55'))
YOLO_CONF_THRESHOLD = float(os.getenv('YOLO_CONF_THRESHOLD', '0.35'))
YOLO_IOU_THRESHOLD = float(os.getenv('YOLO_IOU_THRESHOLD', '0.60'))
YOLO_IMGSZ = int(os.getenv('YOLO_IMGSZ', '320'))
YOLO_MAX_DET = int(os.getenv('YOLO_MAX_DET', '25'))
TRACK_FRAME_STRIDE = max(1, int(os.getenv('TRACK_FRAME_STRIDE', '3')))
APPEARANCE_CHECK_INTERVAL = int(os.getenv('APPEARANCE_CHECK_INTERVAL', '5'))
RAW_CACHE_MAX_FRAMES = int(os.getenv('RAW_CACHE_MAX_FRAMES', '250'))

mivolo_predictor = None
mivolo_init_error = None

def _init_mivolo():
    global mivolo_predictor, mivolo_init_error
    prev_flag = os.environ.get('TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD')
    os.environ['TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD'] = '1'
    try:
        for p in (MIVOLO_DETECTOR_WEIGHTS, MIVOLO_CHECKPOINT):
            if not os.path.exists(p):
                raise FileNotFoundError(f"ملف الأوزان غير موجود: {p}")
        from mivolo.predictor import Predictor
        cfg = SimpleNamespace(
            detector_weights=MIVOLO_DETECTOR_WEIGHTS,
            checkpoint=MIVOLO_CHECKPOINT,
            device=MIVOLO_DEVICE,
            with_persons=True,
            disable_faces=False,
            draw=False,
        )
        mivolo_predictor = Predictor(cfg, verbose=False)
        print(f"✅ MiVOLO loaded on {MIVOLO_DEVICE}", flush=True)
    except Exception as e:
        import traceback
        mivolo_predictor = None
        mivolo_init_error = f"{type(e).__name__}: {e}"
        print(f"⚠️ MiVOLO init error: {mivolo_init_error}", flush=True)
        traceback.print_exc()
    finally:
        if prev_flag is None:
            os.environ.pop('TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD', None)
        else:
            os.environ['TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD'] = prev_flag

_init_mivolo()

Audio_Forms = (".mp3", ".ogg", ".m4a", ".aac", ".flac", ".wav", ".wma", ".opus", ".3gpp")

Settings_Dict = {}
PENDING_APPROVALS = {}  # req_id -> {"user_id": int, "future": asyncio.Future}
Base_Dl_Dir = './ProSeg_Work'

def release_memory(tag: str = "", unload_model: bool = False):
    """تنظيف ذاكرة بايثون وكرت الشاشة مع إمكانية تفريغ النموذج بالكامل."""
    if unload_model:
        unload_yolo_model(silent=True)
    gc.collect()
    if torch.cuda.is_available():
        try:
            torch.cuda.empty_cache()
        except Exception:
            pass
        try:
            torch.cuda.ipc_collect()
        except Exception:
            pass
    if tag:
        print(f"🧹 Memory cleaned ({tag})", flush=True)

def _safe_remove_file(path: str):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass

def _probe_media_info(file_path: str):
    """قراءة معلومات الفيديو الحقيقية (المدة، FPS، الأبعاد، وعدد الفريمات) عبر ffprobe مع fallback لـ OpenCV."""
    duration_sec = 0.0
    fps = 25.0
    width = 0
    height = 0
    nb_frames = 0

    try:
        cmd = [
            'ffprobe', '-v', 'quiet', '-print_format', 'json',
            '-show_format', '-show_streams', file_path
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            fmt_dur = float((data.get('format') or {}).get('duration') or 0.0)
            if fmt_dur > 0:
                duration_sec = fmt_dur
            for st in (data.get('streams') or []):
                if st.get('codec_type') == 'video':
                    width = int(st.get('width') or 0)
                    height = int(st.get('height') or 0)
                    st_dur = float(st.get('duration') or 0.0)
                    if st_dur > duration_sec:
                        duration_sec = st_dur
                    nf = int(st.get('nb_frames') or 0)
                    if nf > 0:
                        nb_frames = nf
                    r_fps = st.get('avg_frame_rate') or st.get('r_frame_rate') or ''
                    if '/' in r_fps:
                        num_s, den_s = r_fps.split('/', 1)
                        num_v, den_v = float(num_s), float(den_s)
                        if den_v > 0 and (num_v / den_v) > 1.0:
                            fps = num_v / den_v
                    break
    except Exception:
        pass

    cap = cv2.VideoCapture(file_path)
    if cap.isOpened():
        cv_fps = cap.get(cv2.CAP_PROP_FPS)
        cv_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        cv_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        cv_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if width <= 0 and cv_w > 0:
            width = cv_w
        if height <= 0 and cv_h > 0:
            height = cv_h
        if (fps <= 1.0 or fps > 120.0) and cv_fps and cv_fps > 1.0:
            fps = float(cv_fps)
        if nb_frames <= 0 and cv_frames > 0:
            nb_frames = cv_frames
        if duration_sec <= 0.0 and cv_frames > 0 and fps > 1.0:
            duration_sec = cv_frames / fps
        cap.release()

    if duration_sec <= 0.0 and nb_frames > 0 and fps > 1.0:
        duration_sec = nb_frames / fps

    return {
        "duration_sec": float(duration_sec),
        "fps": float(fps),
        "width": int(width),
        "height": int(height),
        "nb_frames": int(nb_frames),
    }

def _prepare_cache_frame(frame: np.ndarray, max_width: int = PREVIEW_CACHE_MAX_WIDTH) -> np.ndarray:
    """تجهيز نسخة خفيفة من الفريم للمعاينة."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    h, w = frame.shape[:2]
    if max_width > 0 and w > max_width:
        scale = float(max_width) / float(w)
        new_h = max(1, int(round(h * scale)))
        return cv2.resize(frame, (max_width, new_h), interpolation=cv2.INTER_AREA)
    return frame.copy()

def _get_frame_from_cache_or_cap(cap, raw_frames_cache: dict, frame_num: int, allow_seek: bool = True):
    """جلب الفريم من الكاش، وعند السماح قراءته من الفيديو كبديل آمن."""
    if frame_num is None or frame_num <= 0:
        return None
    cached = raw_frames_cache.get(frame_num)
    if cached is not None and getattr(cached, "size", 0) > 0:
        return cached
    if allow_seek and cap is not None and cap.isOpened():
        cur_pos = cap.get(cv2.CAP_PROP_POS_FRAMES)
        try:
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, frame_num - 1))
            ok, f = cap.read()
            if ok and f is not None and getattr(f, "size", 0) > 0:
                prepared = _prepare_cache_frame(f)
                if prepared is not None and len(raw_frames_cache) < RAW_CACHE_MAX_FRAMES:
                    raw_frames_cache[frame_num] = prepared
                return prepared
        finally:
            try:
                cap.set(cv2.CAP_PROP_POS_FRAMES, cur_pos)
            except Exception:
                pass
    return None

def _compute_hsv_hist(frame: np.ndarray) -> np.ndarray:
    """حساب هيستوجرام لوني مصغر وسريع لمقارنة تغير الكادر."""
    small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [30, 32], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=0.0, beta=1.0, norm_type=cv2.NORM_MINMAX)
    return hist

def _person_appearance_hist(frame: np.ndarray, xyxy, person_mask=None):
    """هيستوجرام HSV سريع ومصغّر للشخص داخل صندوقه."""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = [int(round(float(v))) for v in xyxy]
    x1, x2 = max(0, min(w - 1, x1)), max(1, min(w, x2))
    y1, y2 = max(0, min(h - 1, y1)), max(1, min(h, y2))
    if x2 <= x1 or y2 <= y1:
        return None

    crop = frame[y1:y2, x1:x2]
    if crop.size == 0:
        return None

    ch, cw = crop.shape[:2]
    target_w, target_h = min(cw, 48), min(ch, 96)
    if (cw, ch) != (target_w, target_h):
        crop_small = cv2.resize(crop, (target_w, target_h), interpolation=cv2.INTER_AREA)
    else:
        crop_small = crop
    hsv = cv2.cvtColor(crop_small, cv2.COLOR_BGR2HSV)

    hist_mask = None
    if person_mask is not None:
        try:
            mh, mw = person_mask.shape[:2]
            if (mh, mw) == (h, w):
                sub_mask = person_mask[y1:y2, x1:x2]
            else:
                my1 = max(0, min(mh - 1, int(round(y1 * mh / max(1, h)))))
                my2 = max(my1 + 1, min(mh, int(round(y2 * mh / max(1, h)))))
                mx1 = max(0, min(mw - 1, int(round(x1 * mw / max(1, w)))))
                mx2 = max(mx1 + 1, min(mw, int(round(x2 * mw / max(1, w)))))
                sub_mask = person_mask[my1:my2, mx1:mx2]
            if sub_mask.size > 0:
                sub_small = cv2.resize(
                    (sub_mask > 0).astype(np.uint8),
                    (target_w, target_h),
                    interpolation=cv2.INTER_NEAREST
                )
                hist_mask = sub_small * 255
                if int(np.count_nonzero(hist_mask)) < 25:
                    hist_mask = None
        except Exception:
            hist_mask = None

    hist = cv2.calcHist([hsv], [0, 1], hist_mask, [18, 12], [0, 180, 0, 256])
    if hist is None or float(hist.sum()) <= 0:
        return None
    cv2.normalize(hist, hist, alpha=1.0, norm_type=cv2.NORM_L1)
    return hist

def _appearance_distance(hist_a, hist_b) -> float:
    """مسافة Bhattacharyya بين مظهري شخصين."""
    if hist_a is None or hist_b is None:
        return 0.0
    try:
        return float(cv2.compareHist(hist_a, hist_b, cv2.HISTCMP_BHATTACHARYYA))
    except Exception:
        return 0.0

def is_scene_cut(prev_hist: np.ndarray, curr_frame: np.ndarray, threshold: float = SCENE_CUT_THRESHOLD):
    """إرجاع (True, curr_hist) إذا حصل انتقال مفاجئ في الكادر مقارنة بالفريم السابق."""
    curr_hist = _compute_hsv_hist(curr_frame)
    if prev_hist is None:
        return False, curr_hist
    score = cv2.compareHist(prev_hist, curr_hist, cv2.HISTCMP_CORREL)
    return (score < threshold), curr_hist

def reset_yolo_tracker(yolo_model: YOLO):
    """إعادة تهيئة حالة متتبع ByteTrack عند تغير المشهد/الكادر."""
    if yolo_model is None:
        return
    try:
        predictor = getattr(yolo_model, "predictor", None)
        trackers = getattr(predictor, "trackers", None)
        if trackers:
            for trk in trackers:
                if hasattr(trk, "reset"):
                    trk.reset()
                elif hasattr(trk, "tracked_stracks"):
                    trk.tracked_stracks = []
                    trk.lost_stracks = []
                    trk.removed_stracks = []
                    if hasattr(trk, "frame_id"):
                        trk.frame_id = 0
    except Exception:
        pass

async def safe_edit_text(replied, text: str, last_edit_ref: list, force: bool = False):
    """تحديث رسالة التقدم بحد أدنى زمني ومعالجة FloodWait."""
    if replied is None:
        return
    now = time.monotonic()
    if not force and (now - last_edit_ref[0]) < PROGRESS_EDIT_MIN_SEC:
        return
    try:
        await replied.edit_text(text)
        last_edit_ref[0] = time.monotonic()
    except FloodWait as fw:
        await asyncio.sleep(min(float(fw.value) + 0.5, 15.0))
        try:
            await replied.edit_text(text)
            last_edit_ref[0] = time.monotonic()
        except Exception:
            pass
    except Exception:
        pass

def odd_blur_size(val: int) -> int:
    val = max(3, int(val))
    return val if val % 2 == 1 else val + 1

def fmt_clock(seconds: float) -> str:
    sec = max(0, int(seconds))
    hrs = sec // 3600
    mins = (sec % 3600) // 60
    secs = sec % 60
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"

def format_elapsed_min_sec(elapsed_sec: float) -> str:
    total_sec = max(0.0, float(elapsed_sec))
    mins = int(total_sec // 60)
    rem_sec = total_sec - (mins * 60)
    if mins > 0:
        return f"{mins} دقيقة و {rem_sec:.2f} ثانية ({total_sec:.2f} ثانية)"
    return f"0 دقيقة و {rem_sec:.2f} ثانية ({total_sec:.2f} ثانية)"

async def get_seconds(clock_time):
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
    return (hours * 3600.0) + (minutes * 60.0) + seconds

async def parse_manual_ranges(ranges_str: str):
    """تحليل النطاقات الزمنية التي أدخلها المستخدم (نوافذ الفحص والبلور داخل الفيديو الكامل)."""
    parsed = []
    if not ranges_str:
        return parsed
    for rng in ranges_str.strip().split():
        if '-' in rng:
            s_str, e_str = rng.split('-', 1)
            start_s = await get_seconds(s_str)
            end_s = await get_seconds(e_str)
            if end_s > start_s:
                parsed.append((start_s, end_s))
    return parsed

async def build_effective_ranges(file_path: str, isfull: bool, ranges_str: str, media_info: dict = None):
    """
    1) إذا أدخل المستخدم نطاقات يدوية يُرجعها كنوافذ فحص وبلور داخل الفيديو الكامل (دون قص الفيديو).
    2) إذا زادت مدة المقطع عن 10 دقائق في وضع الفيديو الكامل يُقسَّم تلقائياً إلى أجزاء مدة كل منها 10 دقائق.
    """
    if not isfull and ranges_str:
        parsed = await parse_manual_ranges(ranges_str)
        if parsed:
            return parsed, False

    info = media_info or _probe_media_info(file_path)
    duration_sec = float(info.get("duration_sec") or 0.0)
    if duration_sec > AUTO_SPLIT_THRESHOLD_SEC:
        chunks = []
        cur = 0.0
        while cur < duration_sec - 0.05:
            nxt = min(duration_sec, cur + AUTO_SPLIT_CHUNK_SEC)
            if nxt > cur:
                chunks.append((cur, nxt))
            cur = nxt
        if chunks:
            return chunks, True

    return [], False

async def run_cmd(cmd: str):
    proc = await asyncio.create_subprocess_shell(
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg error: {stderr.decode(errors='ignore')[-400:]}")

async def Create_Dir(Dir):
    os.makedirs(Dir, exist_ok=True)

async def Check_Dir(Dir):
    if Dir and os.path.exists(Dir):
        if os.path.isdir(Dir):
            shutil.rmtree(Dir, ignore_errors=True)
        else:
            try:
                os.remove(Dir)
            except OSError:
                pass

def Cleanup_Work_Dir(work_dir: str = Base_Dl_Dir):
    """حذف مجلد العمل بالكامل لضمان عدم بقاء أي ملفات مؤقتة."""
    if work_dir and os.path.exists(work_dir):
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
        else:
            try:
                os.remove(work_dir)
            except OSError:
                pass

async def Mp3_Conv(File, start_sec: float = None, end_sec: float = None):
    base_no_ext, _ = os.path.splitext(File)
    suffix = f"_{start_sec:.2f}_{end_sec:.2f}" if (start_sec is not None and end_sec is not None) else ""
    Mp3_File = f"{base_no_ext}{suffix}_Conv.mp3"
    time_args = ""
    if start_sec is not None and end_sec is not None and end_sec > start_sec:
        dur_sec = end_sec - start_sec
        time_args = f"-ss {start_sec:.3f} -t {dur_sec:.3f} "
    await run_cmd(f'ffmpeg -y -i "{File}" {time_args}-vn -q:a 2 "{Mp3_File}"')
    return Mp3_File

async def Vid_Mk(Vid, Aud, out_path: str = None, fps: float = 25.0):
    base_no_ext, _ = os.path.splitext(Vid)
    Vid_Res = out_path or f"{base_no_ext}_Merged.mp4"
    has_aud = bool(Aud and os.path.exists(Aud) and os.path.getsize(Aud) > 0)
    fps_arg = f"-r {fps:.4f} " if (fps and fps > 1.0) else ""

    if FFMPEG_USE_NVENC:
        if has_aud:
            gpu_cmd = (
                f'ffmpeg -y -hwaccel cuda {fps_arg}-i "{Vid}" -i "{Aud}" '
                f'-c:v h264_nvenc -preset p4 -cq 23 -pix_fmt yuv420p '
                f'-c:a aac -b:a 128k -map 0:v:0 -map 1:a:0 "{Vid_Res}"'
            )
        else:
            gpu_cmd = (
                f'ffmpeg -y -hwaccel cuda {fps_arg}-i "{Vid}" '
                f'-c:v h264_nvenc -preset p4 -cq 23 -pix_fmt yuv420p "{Vid_Res}"'
            )
        try:
            await run_cmd(gpu_cmd)
            return Vid_Res
        except Exception as e:
            print(f"⚠️ FFmpeg NVENC fallback to CPU libx264: {e}", flush=True)

    if has_aud:
        Cmd = (
            f'ffmpeg -y {fps_arg}-i "{Vid}" -i "{Aud}" '
            f'-c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p '
            f'-c:a aac -b:a 128k -map 0:v:0 -map 1:a:0 "{Vid_Res}"'
        )
    else:
        Cmd = (
            f'ffmpeg -y {fps_arg}-i "{Vid}" '
            f'-c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p "{Vid_Res}"'
        )
    await run_cmd(Cmd)
    return Vid_Res

async def merge_parts_and_audio(part_mp4_paths: list, orig_video_path: str, work_dir: str) -> str:
    """دمج الأجزاء المبلورة بالترتيب وربطها بالصوت الأصلي الكامل للمقطع لإنتاج ملف نهائي واحد."""
    if not part_mp4_paths:
        raise ValueError("لا توجد أجزاء مبلورة لدمجها.")
    if len(part_mp4_paths) == 1:
        return part_mp4_paths[0]

    concat_list_path = os.path.join(work_dir, f"concat_{uuid.uuid4().hex[:8]}.txt")
    video_only_path = os.path.join(work_dir, f"merged_video_{uuid.uuid4().hex[:8]}.mp4")
    final_out_path = os.path.join(work_dir, f"final_merged_{uuid.uuid4().hex[:8]}.mp4")
    aud_full_path = None

    try:
        with open(concat_list_path, "w", encoding="utf-8") as f:
            for p in part_mp4_paths:
                abs_p = os.path.abspath(p).replace("'", "'\\''")
                f.write(f"file '{abs_p}'\n")

        try:
            await run_cmd(f'ffmpeg -y -f concat -safe 0 -i "{concat_list_path}" -c copy "{video_only_path}"')
        except Exception:
            await run_cmd(
                f'ffmpeg -y -f concat -safe 0 -i "{concat_list_path}" '
                f'-c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p "{video_only_path}"'
            )

        try:
            aud_full_path = await Mp3_Conv(orig_video_path)
        except Exception:
            aud_full_path = None

        if aud_full_path and os.path.exists(aud_full_path) and os.path.getsize(aud_full_path) > 0:
            await run_cmd(
                f'ffmpeg -y -i "{video_only_path}" -i "{aud_full_path}" '
                f'-c:v copy -c:a aac -b:a 128k -map 0:v:0 -map 1:a:0 "{final_out_path}"'
            )
        else:
            shutil.move(video_only_path, final_out_path)

        return final_out_path
    finally:
        _safe_remove_file(concat_list_path)
        _safe_remove_file(video_only_path)
        _safe_remove_file(aud_full_path)

def Pyrogram_Client(Bot_Token):
    if not Bot_Token or ':' not in Bot_Token:
        raise ValueError("متغير البيئة TOKEN غير مضبوط بشكل صحيح.")
    if not Api_Id or not Api_Hash:
        raise ValueError("متغيرا البيئة API_ID و API_HASH مطلوبان للتشغيل.")
    Bot_Identifier = Bot_Token.split(':')[0]
    return Client(
        Bot_Identifier + '_session_seg_bot',
        api_id=Api_Id,
        api_hash=Api_Hash,
        bot_token=Bot_Token
    ), Bot_Identifier

def refine_person_mask(combined_mask: np.ndarray) -> np.ndarray:
    """توسيع وتنعيم القناع على GPU (مع fallback لـ CPU)."""
    if USE_GPU_IMG_OPS:
        try:
            with torch.inference_mode():
                t = torch.from_numpy(np.ascontiguousarray(combined_mask, dtype=np.float32)).to(
                    GPU_TORCH_DEVICE, non_blocking=True
                )
                t = (t > 0.15).to(torch.float32).unsqueeze(0).unsqueeze(0)
                t = F.max_pool2d(t, kernel_size=11, stride=1, padding=5)
                t = -F.max_pool2d(-t, kernel_size=11, stride=1, padding=5)
                t = F.max_pool2d(t, kernel_size=31, stride=1, padding=15)
                t = F.avg_pool2d(t, kernel_size=15, stride=1, padding=7)
                soft = t.squeeze(0).squeeze(0).clamp_(0.0, 1.0).cpu().numpy()
                return soft
        except Exception:
            pass

    binary = (combined_mask > 0.15).astype(np.uint8) * 255
    close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    dilate_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (31, 31))
    closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, close_kernel)
    dilated = cv2.dilate(closed, dilate_kernel, iterations=1)
    soft = cv2.GaussianBlur(dilated, (15, 15), 0).astype(np.float32) / 255.0
    return np.clip(soft, 0.0, 1.0)

def _mask_iou_small(a, b) -> float:
    """تشابه (IoU) بين قناعين بعد تصغيرهما لحجم موحد."""
    try:
        a2 = np.asarray(a)
        b2 = np.asarray(b)
        if a2.ndim > 2:
            a2 = a2[..., 0]
        if b2.ndim > 2:
            b2 = b2[..., 0]
        sa = cv2.resize(a2.astype(np.float32), (96, 54), interpolation=cv2.INTER_AREA) > 0.15
        sb = cv2.resize(b2.astype(np.float32), (96, 54), interpolation=cv2.INTER_AREA) > 0.15
        union = float(np.logical_or(sa, sb).sum())
        return float(np.logical_and(sa, sb).sum()) / union if union > 0 else 0.0
    except Exception:
        return 0.0

def _prepare_filled_mask(mask_2d, fh: int, fw: int):
    """تحويل قناع ثنائي الأبعاد إلى قناع متوسع بحجم (fh, fw)."""
    if mask_2d is None or getattr(mask_2d, "size", 0) == 0:
        return None
    m2d = np.asarray(mask_2d)
    if m2d.ndim > 2:
        m2d = m2d[..., 0]
    if m2d.shape[:2] != (fh, fw):
        m2d = cv2.resize(m2d.astype(np.float32), (fw, fh), interpolation=cv2.INTER_NEAREST)
    obj_mask = (m2d > 0.15).astype(np.uint8) * 255
    if not np.any(obj_mask > 0):
        return None
    dilate_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    return cv2.dilate(obj_mask, dilate_k, iterations=1)

def _overlay_colored_region(
    canvas: np.ndarray,
    filled_mask: np.ndarray,
    bgr_color: tuple,
    alpha: float,
    border_thickness: int,
):
    """تظليل منطقة القناع بلون شفاف وتحديد حوافها باللون الأحمر."""
    if filled_mask is None or not np.any(filled_mask > 0):
        return
    color_layer = np.full_like(canvas, bgr_color, dtype=np.uint8)
    mask_bool = filled_mask > 0
    clamped_alpha = float(np.clip(alpha, 0.05, 0.85))
    blended = cv2.addWeighted(canvas, 1.0 - clamped_alpha, color_layer, clamped_alpha, 0.0)
    canvas[mask_bool] = blended[mask_bool]

    contours, _ = cv2.findContours(filled_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if contours:
        thick = max(2, int(border_thickness))
        cv2.drawContours(canvas, contours, -1, (0, 0, 255), thickness=thick)

def build_object_frame_preview(
    frame: np.ndarray,
    mask_2d: np.ndarray,
    other_masks: list = None,
    yellow_alpha: float = 0.35,
    green_alpha: float = 0.32,
    border_thickness: int = 3,
) -> np.ndarray:
    """إرجاع صورة الفريم كاملة مع تظليل العنصر الحالي بالأصفر والبقية بالأخضر وحواف حمراء."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return np.zeros((PREVIEW_MIN_SIDE, PREVIEW_MIN_SIDE, 3), dtype=np.uint8)

    out = np.ascontiguousarray(frame.copy())
    if out.ndim == 2:
        out = cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)
    elif out.ndim == 3 and out.shape[2] == 4:
        out = out[:, :, :3]

    fh, fw = out.shape[:2]

    if other_masks:
        for om in other_masks:
            o_filled = _prepare_filled_mask(om, fh, fw)
            _overlay_colored_region(
                out, o_filled, bgr_color=(0, 220, 0),
                alpha=green_alpha, border_thickness=border_thickness
            )

    cur_filled = _prepare_filled_mask(mask_2d, fh, fw)
    _overlay_colored_region(
        out, cur_filled, bgr_color=(0, 255, 255),
        alpha=yellow_alpha, border_thickness=border_thickness
    )

    return out

def extract_body_crop(frame: np.ndarray, mask_2d: np.ndarray, pad: int = 12):
    """قص الجسم الكامل للشخص اعتماداً على قناع YOLO للفحص/التصنيف."""
    h, w = mask_2d.shape
    ys, xs = np.where(mask_2d > 0.15)
    if len(xs) == 0 or len(ys) == 0:
        return None

    x1 = max(0, int(xs.min()) - pad)
    y1 = max(0, int(ys.min()) - pad)
    x2 = min(w, int(xs.max()) + pad)
    y2 = min(h, int(ys.max()) + pad)
    pw, ph = x2 - x1, y2 - y1
    if pw < 20 or ph < 20:
        return None

    cx = 0.5 * (x1 + x2) / max(1.0, float(w))
    cy = 0.5 * (y1 + y2) / max(1.0, float(h))

    body_crop = frame[y1:y2, x1:x2].copy()
    preview = build_object_frame_preview(frame, mask_2d)

    return {
        "body": body_crop,
        "preview": preview,
        "quality_score": float(pw * ph),
        "center": (cx, cy),
    }

def _upscale_preview_if_small(img: np.ndarray, min_side: int = PREVIEW_MIN_SIDE) -> np.ndarray:
    """تكبير أبعاد الصورة قبل الإرسال إذا كانت صغيرة."""
    if img is None or getattr(img, "size", 0) == 0:
        return np.zeros((min_side, min_side, 3), dtype=np.uint8)

    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return np.zeros((min_side, min_side, 3), dtype=np.uint8)

    smallest = min(h, w)
    if smallest < min_side:
        scale = float(min_side) / float(smallest)
        new_w = max(min_side, int(round(w * scale)))
        new_h = max(min_side, int(round(h * scale)))
        return cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_CUBIC)
    return img

def _box_iou(a, b) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / (area_a + area_b - inter + 1e-9)

def _predict_crop_mivolo(crop):
    """تشغيل MiVOLO على قصاصة شخص واحد."""
    if mivolo_predictor is None or crop is None or getattr(crop, "size", 0) == 0:
        return "unknown", 0.0, False
    try:
        detected, _ = mivolo_predictor.recognize(crop)
        n = detected.n_objects
        if n == 0:
            return "unknown", 0.0, False

        res = detected.yolo_results
        ch, cw = crop.shape[:2]
        crop_box = (0.0, 0.0, float(cw), float(ch))
        xyxy = res.boxes.xyxy.cpu().numpy()
        cls_ids = res.boxes.cls.cpu().numpy().astype(int)

        persons, faces = [], []
        for i in range(n):
            g = detected.genders[i]
            s = detected.gender_scores[i]
            if g not in ("male", "female"):
                continue
            if s is None or (isinstance(s, np.ndarray) and s.size == 0):
                continue
            s_val = float(np.asarray(s).reshape(-1)[0]) if isinstance(s, np.ndarray) else float(s)
            item = (tuple(float(v) for v in xyxy[i]), g, s_val)
            name = str(res.names[int(cls_ids[i])]).lower()
            if name == "person":
                persons.append(item)
            elif name == "face":
                faces.append(item)

        if persons:
            bb, g, s = max(persons, key=lambda it: _box_iou(it[0], crop_box))
            has_face = any(
                bb[0] <= (fb[0] + fb[2]) / 2.0 <= bb[2] and bb[1] <= (fb[1] + fb[3]) / 2.0 <= bb[3]
                for fb, _, _ in faces
            )
            return g, s, has_face

        if faces:
            _, g, s = max(faces, key=lambda it: (it[0][2] - it[0][0]) * (it[0][3] - it[0][1]))
            return g, s, True
    except Exception as e:
        print(f"⚠️ MiVOLO inference error: {e}", flush=True)
    return "unknown", 0.0, False

def classify_samples_mivolo(samples: list):
    """تصنيف عينات MiVOLO."""
    results = []
    for s in samples:
        lbl, conf, has_face = _predict_crop_mivolo(s.get("body"))
        if lbl not in ("female", "male"):
            results.append(("unknown", 0.0, False))
        elif has_face:
            if conf >= FACE_HIGH_CONFIDENCE:
                results.append((lbl, conf, True))
            elif conf >= FACE_MIN_CONFIDENCE:
                results.append((lbl, conf, False))
            else:
                results.append((lbl, conf, False))
        else:
            if conf >= BODY_MIN_CONFIDENCE:
                results.append((lbl, conf * BODY_ONLY_WEIGHT, False))
            else:
                results.append((lbl, conf, False))
    return results

def _gpu_box_blur_tensor(img_bchw: torch.Tensor, ksize: int) -> torch.Tensor:
    """تطبيق Box Blur عالي السرعة على GPU."""
    k = max(3, int(ksize))
    if k % 2 == 0:
        k += 1
    _, _, h, w = img_bchw.shape

    scale = 1
    if k >= 45:
        scale = min(8, max(2, k // 24))
    if scale > 1 and h >= scale * 8 and w >= scale * 8:
        sh, sw = max(4, h // scale), max(4, w // scale)
        sk = max(3, int(round(k / scale)))
        if sk % 2 == 0:
            sk += 1
        pad = sk // 2
        small = F.interpolate(img_bchw, size=(sh, sw), mode='bilinear', align_corners=False)
        padded = F.pad(small, (pad, pad, pad, pad), mode='replicate')
        blurred_small = F.avg_pool2d(padded, kernel_size=sk, stride=1)
        return F.interpolate(blurred_small, size=(h, w), mode='bilinear', align_corners=False)

    pad = k // 2
    padded = F.pad(img_bchw, (pad, pad, pad, pad), mode='replicate')
    return F.avg_pool2d(padded, kernel_size=k, stride=1)

def apply_full_frame_blur(frame: np.ndarray, ksize: int) -> np.ndarray:
    """تطبيق بلور كامل على الشاشة بأكملها."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return frame
    src = np.ascontiguousarray(frame)
    if src.ndim == 2:
        src = cv2.cvtColor(src, cv2.COLOR_GRAY2BGR)
    elif src.ndim == 3 and src.shape[2] == 4:
        src = src[:, :, :3]

    if USE_GPU_IMG_OPS:
        try:
            with torch.inference_mode():
                t = torch.from_numpy(src).to(GPU_TORCH_DEVICE, non_blocking=True)
                t = t.permute(2, 0, 1).unsqueeze(0).to(torch.float32)
                blurred = _gpu_box_blur_tensor(t, ksize)
                out = blurred.squeeze(0).permute(1, 2, 0).clamp_(0.0, 255.0).to(torch.uint8).cpu().numpy()
                return out
        except Exception:
            pass

    return cv2.blur(src, (ksize, ksize))

def apply_local_roi_blur(frame: np.ndarray, alpha: np.ndarray, ksize: int) -> np.ndarray:
    """تطبيق البلور والمزج بأمان كامل على المستطيل المحدد."""
    if frame is None or getattr(frame, "size", 0) == 0 or alpha is None or getattr(alpha, "size", 0) == 0:
        return frame

    src_frame = np.ascontiguousarray(frame)
    if src_frame.ndim == 2:
        src_frame = cv2.cvtColor(src_frame, cv2.COLOR_GRAY2BGR)
    elif src_frame.ndim == 3 and src_frame.shape[2] == 4:
        src_frame = src_frame[:, :, :3]

    h, w = src_frame.shape[:2]
    a2d = np.asarray(alpha, dtype=np.float32)
    if a2d.ndim > 2:
        a2d = a2d[..., 0]
    a2d = np.ascontiguousarray(a2d)
    if a2d.shape[:2] != (h, w):
        a2d = cv2.resize(a2d, (w, h), interpolation=cv2.INTER_LINEAR)
    a2d = np.clip(a2d, 0.0, 1.0)

    ys, xs = np.where(a2d > 0.01)
    if len(xs) == 0 or len(ys) == 0:
        return src_frame

    pad = max(16, ksize // 2)
    x1 = max(0, int(xs.min()) - pad)
    y1 = max(0, int(ys.min()) - pad)
    x2 = min(w, int(xs.max()) + pad + 1)
    y2 = min(h, int(ys.max()) + pad + 1)
    if x2 <= x1 or y2 <= y1:
        return src_frame

    out_frame = src_frame.copy()
    roi_orig_u8 = np.ascontiguousarray(out_frame[y1:y2, x1:x2])
    rh, rw = roi_orig_u8.shape[:2]
    roi_a = np.ascontiguousarray(a2d[y1:y2, x1:x2], dtype=np.float32)

    if USE_GPU_IMG_OPS:
        try:
            with torch.inference_mode():
                t_img = torch.from_numpy(roi_orig_u8).to(GPU_TORCH_DEVICE, non_blocking=True)
                t_img = t_img.permute(2, 0, 1).unsqueeze(0).to(torch.float32)
                t_blur = _gpu_box_blur_tensor(t_img, ksize)

                t_a = torch.from_numpy(roi_a).to(GPU_TORCH_DEVICE, non_blocking=True)
                if t_a.shape != (rh, rw):
                    t_a = F.interpolate(
                        t_a.unsqueeze(0).unsqueeze(0), size=(rh, rw), mode='bilinear', align_corners=False
                    ).squeeze(0).squeeze(0)
                t_a = t_a.clamp_(0.0, 1.0).unsqueeze(0).unsqueeze(0)

                t_out = t_blur * t_a + t_img * (1.0 - t_a)
                merged_roi = t_out.squeeze(0).permute(1, 2, 0).clamp_(0.0, 255.0).to(torch.uint8).cpu().numpy()
                out_frame[y1:y2, x1:x2] = merged_roi
                return out_frame
        except Exception:
            pass

    roi_orig = roi_orig_u8.astype(np.float32)
    roi_blur = cv2.blur(roi_orig, (ksize, ksize)).astype(np.float32)
    if roi_blur.shape[:2] != (rh, rw):
        roi_blur = cv2.resize(roi_blur, (rw, rh), interpolation=cv2.INTER_LINEAR)

    if roi_a.shape[:2] != (rh, rw):
        roi_a = cv2.resize(roi_a, (rw, rh), interpolation=cv2.INTER_LINEAR)

    roi_a_3d = roi_a[:, :, None]
    merged_cpu = roi_blur * roi_a_3d + roi_orig * (1.0 - roi_a_3d)
    out_frame[y1:y2, x1:x2] = np.clip(merged_cpu, 0.0, 255.0).astype(np.uint8)

    return out_frame

async def ask_user_object_approval(
    client: Client,
    chat_id: int,
    user_id: int,
    work_dir: str,
    preview_img: np.ndarray,
    question_text: str,
) -> str:
    """إرسال صورة الفريم الكامل المظللة للعنصر على تيليجرام مع أزرار (نعم / لا / بلور كامل)."""
    req_id = uuid.uuid4().hex[:10]
    img_path = os.path.join(work_dir, f"preview_{req_id}.jpg")
    final_preview = _upscale_preview_if_small(preview_img, PREVIEW_MIN_SIDE)
    cv2.imwrite(img_path, final_preview)

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    PENDING_APPROVALS[req_id] = {"user_id": user_id, "future": fut}

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ نعم", callback_data=f"blur_dec:{req_id}:yes"),
            InlineKeyboardButton("❌ لا", callback_data=f"blur_dec:{req_id}:no"),
        ],
        [
            InlineKeyboardButton("🌫️ بلور كامل", callback_data=f"blur_dec:{req_id}:full_blur"),
        ]
    ])

    sent_msg = None
    try:
        sent_msg = await client.send_photo(
            chat_id=chat_id,
            photo=img_path,
            caption=question_text[:1020],
            reply_markup=keyboard,
        )
        decision = await fut
        return str(decision)
    finally:
        PENDING_APPROVALS.pop(req_id, None)
        if sent_msg is not None:
            try:
                await sent_msg.delete()
            except Exception:
                pass
        _safe_remove_file(img_path)

def compute_occurrence_segment(
    frame_records: dict,
    track_key,
    anchor_frame: int,
    max_gap_frames: int,
    scene_cut_frames: set = None,
):
    """حساب المقطع الزمني المتصل الفعلي لظهور العنصر حول إطار العينة."""
    present_frames = sorted(
        f_num for f_num, recs in frame_records.items()
        if any(r[0] == track_key for r in recs)
    )
    if not present_frames:
        return anchor_frame, anchor_frame

    cut_set = scene_cut_frames or set()
    segments = []
    seg_start = present_frames[0]
    seg_end = present_frames[0]
    for f_num in present_frames[1:]:
        crossed_cut = any(cf > seg_end and cf <= f_num for cf in cut_set)
        if (f_num - seg_end) <= max_gap_frames and not crossed_cut:
            seg_end = f_num
        else:
            segments.append((seg_start, seg_end))
            seg_start = f_num
            seg_end = f_num
    segments.append((seg_start, seg_end))

    for s_f, e_f in segments:
        if s_f <= anchor_frame <= e_f:
            return s_f, e_f

    nearest_s, nearest_e = min(
        segments,
        key=lambda seg: min(abs(seg[0] - anchor_frame), abs(seg[1] - anchor_frame))
    )
    return nearest_s, nearest_e

def _collect_other_tracked_entries_for_frame(
    frame_records: dict,
    frame_num: int,
    current_key,
    known_keys: set,
):
    """إرجاع قائمة بالأزواج (track_key, bin_mask) للعناصر الأخرى المرصودة في نفس الفريم."""
    recs = frame_records.get(frame_num, [])
    other_entries = []
    seen_tids = set()
    for tid, _is_untracked, bin_mask in recs:
        if tid != current_key and tid in known_keys and tid not in seen_tids and bin_mask is not None:
            seen_tids.add(tid)
            other_entries.append((tid, bin_mask))
    return other_entries

def _ensure_all_tracked_in_preview(
    frame_records: dict,
    raw_frames_cache: dict,
    first_seen_preview: dict,
    width: int,
    height: int,
    fps: float,
):
    """ضمان وجود إدخال معاينة لكل track_key مسجل في frame_records."""
    for f_num in sorted(frame_records.keys()):
        recs = frame_records[f_num]
        base_f = raw_frames_cache.get(f_num)
        for tid, is_untr, bin_mask in recs:
            if tid in first_seen_preview:
                continue
            m_full = cv2.resize(
                bin_mask.astype(np.float32),
                (width, height),
                interpolation=cv2.INTER_NEAREST
            )
            prev_img = (
                build_object_frame_preview(base_f, m_full)
                if base_f is not None
                else np.zeros((max(PREVIEW_MIN_SIDE, height), max(PREVIEW_MIN_SIDE, width), 3), dtype=np.uint8)
            )
            first_seen_preview[tid] = {
                "body": None,
                "preview": prev_img,
                "quality_score": float(np.sum(bin_mask > 0)),
                "center": (0.5, 0.5),
                "frame_num": f_num,
                "sec": round(f_num / fps, 2),
                "is_untracked": is_untr,
                "mask_2d": m_full,
            }

async def inspect_single_part(
    file_path: str,
    start_sec: float,
    end_sec: float,
    gender_filter: str,
    replied,
    last_edit_ref: list,
    part_label: str = "",
    media_info: dict = None,
):
    """
    المرحلة 1/3 + فحص الجندر لجزء واحد فقط، ثم تفريغ النموذج بالكامل بعد الفحص
    وإرجاع بيانات الجزء جاهزة للفرز والبلور.
    """
    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        raise ValueError("تعذر فتح ملف الفيديو.")

    frame_records = {}
    raw_frames_cache = {}
    collected_samples = {}
    first_seen_preview = {}
    last_sample_frame = {}
    track_identity_state = {}
    untracked_buckets = []
    scene_cut_frames = set()
    candidates = []

    try:
        info = media_info or _probe_media_info(file_path)
        fps = float(info.get("fps") or cap.get(cv2.CAP_PROP_FPS) or 25.0)
        if fps <= 1.0:
            fps = 25.0
        progress_step = max(1, int(round(fps)))

        total_frames = int(info.get("nb_frames") or cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration_sec = float(info.get("duration_sec") or (total_frames / fps if total_frames > 0 else 0.0))
        width = int(info.get("width") or cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(info.get("height") or cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

        has_bounds = (start_sec is not None and end_sec is not None and end_sec > start_sec)
        start_f = max(1, int(round(start_sec * fps))) if has_bounds else 1
        end_f = int(round(end_sec * fps)) if has_bounds else None

        use_gender_filter = (gender_filter in ("male", "female")) and (mivolo_predictor is not None)
        ask_for_all_objects = (gender_filter == "all")
        prefix_part = f"[{part_label}] " if part_label else ""

        yolo_net = load_yolo_model(f"{prefix_part}inspect")
        TRACK_ID_REUSE_GAP_FRAMES = max(2, int(round(fps * 1.5)))
        next_untracked_id = -1000
        sample_interval_frames = max(1, int(round(fps * SAMPLE_INTERVAL_SEC)))
        max_pool_per_track = max(MAX_SAMPLES_PER_TRACK * 2, 8)

        prev_hist = None
        scene_epoch = 0

        if has_bounds and start_f > 1:
            cap.set(cv2.CAP_PROP_POS_FRAMES, start_f - 1)
            ret_num = start_f - 1
        else:
            ret_num = 0

        processed_frames_cnt = 0
        last_tracked_records = None

        while True:
            if has_bounds and end_f is not None and ret_num >= end_f:
                break
            ret, frame = cap.read()
            if not ret or frame is None or getattr(frame, "size", 0) == 0:
                break
            ret_num += 1
            if width <= 0 or height <= 0:
                height, width = frame.shape[:2]

            cut_now, prev_hist = is_scene_cut(prev_hist, frame)
            if cut_now:
                scene_cut_frames.add(ret_num)
                scene_epoch += 1
                reset_yolo_tracker(yolo_net)
                untracked_buckets.clear()
                last_tracked_records = None

            if ret_num % progress_step == 0 and duration_sec > 0:
                cur_sec = min(ret_num / fps, duration_sec)
                await safe_edit_text(
                    replied,
                    f"🔍 {prefix_part}فحص الجزء... `{fmt_clock(cur_sec)}-{fmt_clock(duration_sec)}`",
                    last_edit_ref,
                )

            should_run_yolo = cut_now or ((processed_frames_cnt % TRACK_FRAME_STRIDE) == 0) or (last_tracked_records is None)
            processed_frames_cnt += 1

            if not should_run_yolo:
                if last_tracked_records:
                    frame_records[ret_num] = last_tracked_records
                continue

            results = yolo_net.track(
                frame,
                persist=not cut_now,
                classes=[0],
                conf=YOLO_CONF_THRESHOLD,
                iou=YOLO_IOU_THRESHOLD,
                imgsz=YOLO_IMGSZ,
                max_det=YOLO_MAX_DET,
                agnostic_nms=True,
                device=YOLO_DEVICE,
                half=YOLO_HALF,
                retina_masks=False,
                tracker="bytetrack.yaml",
                verbose=False
            )

            if results and results[0].boxes is not None and len(results[0].boxes) > 0:
                boxes = results[0].boxes
                cls_list = boxes.cls.int().cpu().tolist() if boxes.cls is not None else []
                xyxy_list = boxes.xyxy.cpu().numpy()
                raw_ids = boxes.id.int().cpu().tolist() if boxes.id is not None else []
                seg_masks = results[0].masks.data.cpu().numpy() if results[0].masks is not None else None

                records_this_frame = []
                mh, mw = (
                    (seg_masks.shape[1], seg_masks.shape[2])
                    if seg_masks is not None and len(seg_masks) > 0
                    else (max(1, height // 2), max(1, width // 2))
                )

                for idx in range(len(xyxy_list)):
                    if cls_list and idx < len(cls_list) and cls_list[idx] != 0:
                        continue

                    raw_tid = raw_ids[idx] if idx < len(raw_ids) else -1
                    is_untracked = raw_tid < 0

                    if seg_masks is not None and idx < len(seg_masks):
                        bin_mask = (seg_masks[idx] > 0.20).astype(np.uint8)
                    else:
                        bin_mask = np.zeros((mh, mw), dtype=np.uint8)

                    if not np.any(bin_mask > 0):
                        x1, y1, x2, y2 = xyxy_list[idx]
                        bx1 = max(0, min(mw - 1, int(round((x1 / max(1.0, float(width))) * mw))))
                        by1 = max(0, min(mh - 1, int(round((y1 / max(1.0, float(height))) * mh))))
                        bx2 = max(bx1 + 1, min(mw, int(round((x2 / max(1.0, float(width))) * mw))))
                        by2 = max(by1 + 1, min(mh, int(round((y2 / max(1.0, float(height))) * mh))))
                        bin_mask[by1:by2, bx1:bx2] = 1

                    if is_untracked:
                        track_key = (scene_epoch, raw_tid)
                    else:
                        identity_base = (scene_epoch, raw_tid)
                        identity = track_identity_state.get(identity_base)
                        if identity is None:
                            current_app = _person_appearance_hist(frame, xyxy_list[idx], bin_mask)
                            identity = {
                                "last_frame": ret_num,
                                "last_app_frame": ret_num,
                                "generation": 0,
                                "appearance": current_app,
                            }
                            track_identity_state[identity_base] = identity
                        else:
                            gap = ret_num - identity["last_frame"]
                            need_app_check = (
                                gap > 2
                                or (ret_num - identity.get("last_app_frame", ret_num)) >= APPEARANCE_CHECK_INTERVAL
                            )
                            current_app = (
                                _person_appearance_hist(frame, xyxy_list[idx], bin_mask)
                                if need_app_check
                                else None
                            )
                            app_dist = (
                                _appearance_distance(identity.get("appearance"), current_app)
                                if current_app is not None
                                else 0.0
                            )
                            split_threshold = float(os.getenv("TRACK_APPEARANCE_SPLIT_THRESHOLD", "0.58"))
                            split_reasons = []
                            if gap > TRACK_ID_REUSE_GAP_FRAMES:
                                split_reasons.append(f"gap={gap}")
                            if current_app is not None and identity.get("appearance") is not None and app_dist >= split_threshold:
                                split_reasons.append(f"appearance={app_dist:.3f}")
                            if split_reasons:
                                identity["generation"] += 1
                            elif current_app is not None and identity.get("appearance") is not None:
                                cv2.addWeighted(
                                    identity["appearance"], 0.85,
                                    current_app, 0.15, 0.0,
                                    dst=identity["appearance"],
                                )
                            identity["last_frame"] = ret_num
                            if need_app_check:
                                identity["last_app_frame"] = ret_num
                            if current_app is not None and (split_reasons or identity.get("appearance") is None):
                                identity["appearance"] = current_app
                        track_key = (scene_epoch, raw_tid, identity["generation"])

                    need_sample_now = False
                    if is_untracked:
                        need_sample_now = True
                    elif ask_for_all_objects:
                        prev_best = first_seen_preview.get(track_key)
                        box_area_est = max(0.0, float(xyxy_list[idx][2] - xyxy_list[idx][0])) * max(0.0, float(xyxy_list[idx][3] - xyxy_list[idx][1]))
                        if prev_best is None or box_area_est > (prev_best["quality_score"] * 1.18):
                            need_sample_now = True
                    elif use_gender_filter:
                        last_f = last_sample_frame.get(track_key, -999999)
                        if (ret_num - last_f) >= sample_interval_frames:
                            need_sample_now = True

                    full_m = None
                    sample = None
                    if need_sample_now:
                        full_m = cv2.resize(
                            bin_mask.astype(np.float32),
                            (width, height),
                            interpolation=cv2.INTER_NEAREST
                        )
                        sample = extract_body_crop(frame, full_m)

                    if is_untracked:
                        cx, cy = sample["center"] if sample is not None else (0.5, 0.5)
                        matched_bucket = None
                        for b in untracked_buckets:
                            dist = ((b["cx"] - cx) ** 2 + (b["cy"] - cy) ** 2) ** 0.5
                            if (ret_num - b["last_frame"]) <= int(round(fps * 1.5)) and dist <= 0.18:
                                matched_bucket = b
                                break
                        if matched_bucket is None:
                            matched_bucket = {
                                "key": (scene_epoch, next_untracked_id),
                                "cx": cx,
                                "cy": cy,
                                "last_frame": ret_num,
                            }
                            next_untracked_id -= 1
                            untracked_buckets.append(matched_bucket)
                        else:
                            matched_bucket["cx"] = cx
                            matched_bucket["cy"] = cy
                            matched_bucket["last_frame"] = ret_num
                        track_key = matched_bucket["key"]

                    records_this_frame.append((track_key, is_untracked, bin_mask))

                    if sample is not None:
                        sample["frame_num"] = ret_num
                        sample["sec"] = round(ret_num / fps, 2)
                        sample["is_untracked"] = is_untracked
                        sample["mask_2d"] = full_m

                        if ask_for_all_objects:
                            prev_best = first_seen_preview.get(track_key)
                            if prev_best is None or sample["quality_score"] > prev_best["quality_score"]:
                                first_seen_preview[track_key] = sample

                        if use_gender_filter:
                            last_f = last_sample_frame.get(track_key, -999999)
                            if (ret_num - last_f) >= sample_interval_frames:
                                pool = collected_samples.setdefault(track_key, [])
                                pool.append(sample)
                                if len(pool) > max_pool_per_track:
                                    pool.sort(key=lambda x: x["quality_score"], reverse=True)
                                    del pool[max_pool_per_track:]
                                last_sample_frame[track_key] = ret_num

                if records_this_frame:
                    frame_records[ret_num] = records_this_frame
                    last_tracked_records = records_this_frame
                    if len(raw_frames_cache) < RAW_CACHE_MAX_FRAMES:
                        prepared_f = _prepare_cache_frame(frame)
                        if prepared_f is not None:
                            raw_frames_cache[ret_num] = prepared_f
                else:
                    last_tracked_records = None
            else:
                last_tracked_records = None

        del yolo_net
        unload_yolo_model(f"{prefix_part}after_inspect", silent=False)

        actual_inspected_frames = max(0, ret_num - (start_f - 1 if has_bounds and start_f > 1 else 0))
        print(
            f"📊 [INSPECT DONE] {prefix_part}inspected_frames={actual_inspected_frames}, "
            f"fps={fps:.3f}, est_sec={actual_inspected_frames/fps:.2f}s",
            flush=True,
        )

        max_gap_frames = max(2, int(round(fps * 1.0)))

        if use_gender_filter:
            total_tracks_cnt = len(collected_samples)
            for t_idx, (orig_tid, pool) in enumerate(collected_samples.items(), start=1):
                if t_idx % 5 == 0 or t_idx == 1 or t_idx == total_tracks_cnt:
                    await safe_edit_text(
                        replied,
                        f"🧠 {prefix_part}فحص الجندر ({t_idx}/{total_tracks_cnt})...",
                        last_edit_ref,
                    )
                ranked_pool = sorted(pool, key=lambda x: x["quality_score"], reverse=True)[:MIVOLO_MAX_PER_TRACK_STAGE2]
                chron_pool = sorted(ranked_pool, key=lambda x: x["frame_num"])
                preds = classify_samples_mivolo(chron_pool)

                matching_pairs = [
                    (s, pred) for s, pred in zip(chron_pool, preds)
                    if pred[0] == gender_filter
                ]
                if matching_pairs:
                    best_sample, (g_label, g_conf, _) = max(
                        matching_pairs, key=lambda pair: pair[0]["quality_score"]
                    )
                    s_f, e_f = compute_occurrence_segment(
                        frame_records, orig_tid, best_sample["frame_num"], max_gap_frames, scene_cut_frames
                    )
                    best_sample.pop("body", None)
                    candidates.append({
                        "track_key": orig_tid,
                        "sample": best_sample,
                        "conf": g_conf,
                        "start_frame": s_f,
                        "end_frame": e_f,
                    })
        elif ask_for_all_objects:
            _ensure_all_tracked_in_preview(
                frame_records=frame_records,
                raw_frames_cache=raw_frames_cache,
                first_seen_preview=first_seen_preview,
                width=width,
                height=height,
                fps=fps,
            )
            for obj_key, sample_obj in first_seen_preview.items():
                s_f, e_f = compute_occurrence_segment(
                    frame_records, obj_key, sample_obj["frame_num"], max_gap_frames, scene_cut_frames
                )
                sample_obj.pop("body", None)
                candidates.append({
                    "track_key": obj_key,
                    "sample": sample_obj,
                    "conf": None,
                    "start_frame": s_f,
                    "end_frame": e_f,
                })

        return {
            "part_label": part_label,
            "start_sec": start_sec if has_bounds else 0.0,
            "end_sec": end_sec if has_bounds else duration_sec,
            "start_f": start_f,
            "end_f": end_f,
            "has_bounds": has_bounds,
            "fps": fps,
            "width": width,
            "height": height,
            "duration_sec": duration_sec,
            "last_frame_num": ret_num,
            "frame_records": frame_records,
            "raw_frames_cache": raw_frames_cache,
            "scene_cut_frames": scene_cut_frames,
            "candidates": candidates,
        }
    finally:
        if cap is not None:
            cap.release()
        collected_samples.clear()
        first_seen_preview.clear()
        last_sample_frame.clear()
        track_identity_state.clear()
        untracked_buckets.clear()
        release_memory(f"{prefix_part}inspect_cleanup", unload_model=True)

async def sort_all_parts_results(
    client: Client,
    chat_id: int,
    user_id: int,
    work_dir: str,
    file_path: str,
    parts_data: list,
    gender_filter: str,
    replied,
    last_edit_ref: list,
):
    """فرز نتائج فحوصات جميع الأجزاء/النطاقات أمام المستخدم وإرجاع القرارات لكل جزء."""
    use_gender_filter = (gender_filter in ("male", "female")) and (mivolo_predictor is not None)
    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        raise ValueError("تعذر فتح ملف الفيديو أثناء مرحلة الفرز.")

    approved_by_part = [set() for _ in parts_data]
    full_blur_by_part = [set() for _ in parts_data]

    try:
        total_items_est = sum(len(p["candidates"]) for p in parts_data)
        await safe_edit_text(
            replied,
            f"🗂️ بدء فرز نتائج الفحوصات ({total_items_est} عنصر عبر {len(parts_data)} نطاق/جزء)...",
            last_edit_ref,
            force=True,
        )

        shown_counter = 0
        for p_idx, p_data in enumerate(parts_data):
            part_label = p_data.get("part_label") or f"جزء {p_idx + 1}/{len(parts_data)}"
            prefix_part = f"[{part_label}] " if len(parts_data) > 1 else ""
            fps = p_data["fps"]
            width = p_data["width"]
            height = p_data["height"]
            last_frame_num = p_data["last_frame_num"]
            frame_records = p_data["frame_records"]
            raw_frames_cache = p_data["raw_frames_cache"]
            scene_cut_frames = p_data["scene_cut_frames"]
            candidates = list(p_data["candidates"])

            max_gap_frames = max(2, int(round(fps * 1.0)))
            safety_margin_frames = max(1, int(round(fps * FULL_BLUR_SAFETY_SEC)))
            frame_records_all_keys = {r[0] for recs in frame_records.values() for r in recs}
            fallback_samples_by_key = {c["track_key"]: c["sample"] for c in candidates}

            idx_cursor = 0
            asked_decisions = {}
            asked_frames = set()
            asked_masks = {}
            part_full_blur_map = {}

            def _rebuild_part_full_blur():
                full_blur_by_part[p_idx].clear()
                for _fs in part_full_blur_map.values():
                    full_blur_by_part[p_idx].update(_fs)

            while idx_cursor < len(candidates):
                shown_counter += 1
                remaining_in_part = len(candidates) - idx_cursor
                cur_cand = candidates[idx_cursor]
                cur_key = cur_cand["track_key"]
                cur_sample = cur_cand["sample"]
                cur_start = cur_cand["start_frame"]
                cur_end = cur_cand["end_frame"]

                start_sec_str = fmt_clock(cur_start / fps)
                end_sec_str = fmt_clock(cur_end / fps)
                disp_id = cur_key[1] if isinstance(cur_key, tuple) else cur_key
                sample_f_num = cur_sample.get("frame_num")

                known_candidate_keys = ({c["track_key"] for c in candidates} | approved_by_part[p_idx] | frame_records_all_keys)
                other_entries = _collect_other_tracked_entries_for_frame(
                    frame_records, sample_f_num, cur_key, known_candidate_keys
                )
                other_masks = [m for _k, m in other_entries]
                green_keys_this_preview = [k for k, _m in other_entries]

                base_frame = _get_frame_from_cache_or_cap(cap, raw_frames_cache, sample_f_num, allow_seek=False)
                if base_frame is not None and cur_sample.get("mask_2d") is not None:
                    preview_to_send = build_object_frame_preview(
                        base_frame, cur_sample["mask_2d"], other_masks=other_masks
                    )
                elif cur_sample.get("preview") is not None and getattr(cur_sample.get("preview"), "size", 0) > 0:
                    preview_to_send = cur_sample.get("preview")
                else:
                    base_frame_seek = _get_frame_from_cache_or_cap(cap, raw_frames_cache, sample_f_num, allow_seek=True)
                    if base_frame_seek is not None and cur_sample.get("mask_2d") is not None:
                        preview_to_send = build_object_frame_preview(
                            base_frame_seek, cur_sample["mask_2d"], other_masks=other_masks
                        )
                    else:
                        preview_to_send = np.zeros((max(PREVIEW_MIN_SIDE, height), max(PREVIEW_MIN_SIDE, width), 3), dtype=np.uint8)

                existing_all_keys = {c["track_key"] for c in candidates} | approved_by_part[p_idx]
                for g_idx, (g_key, g_mask) in enumerate(other_entries):
                    if g_key in existing_all_keys or g_key in frame_records_all_keys:
                        continue
                    g_full_m = cv2.resize(
                        g_mask.astype(np.float32), (width, height), interpolation=cv2.INTER_NEAREST
                    )
                    g_prev = (
                        build_object_frame_preview(base_frame, g_full_m)
                        if base_frame is not None
                        else np.zeros((max(PREVIEW_MIN_SIDE, height), max(PREVIEW_MIN_SIDE, width), 3), dtype=np.uint8)
                    )
                    fallback_key = ("green_obj", sample_f_num, g_idx)
                    if fallback_key not in existing_all_keys:
                        ys_g, xs_g = np.where(g_full_m > 0.15)
                        if len(xs_g) > 0 and len(ys_g) > 0:
                            gcx = float(xs_g.mean()) / max(1.0, float(width))
                            gcy = float(ys_g.mean()) / max(1.0, float(height))
                            matched_frames = [sample_f_num]
                            for f_k in range(sample_f_num + 1, min(last_frame_num + 1, sample_f_num + int(round(fps * 8)))):
                                if f_k in scene_cut_frames:
                                    break
                                for _tid, _untr, f_mask in frame_records.get(f_k, []):
                                    f_m_full = cv2.resize(
                                        f_mask.astype(np.float32), (width, height), interpolation=cv2.INTER_NEAREST
                                    )
                                    fys, fxs = np.where(f_m_full > 0.15)
                                    if len(fxs) > 0 and len(fys) > 0:
                                        fcx = float(fxs.mean()) / max(1.0, float(width))
                                        fcy = float(fys.mean()) / max(1.0, float(height))
                                        if ((fcx - gcx) ** 2 + (fcy - gcy) ** 2) ** 0.5 <= 0.22:
                                            matched_frames.append(f_k)
                                            gcx, gcy = fcx, fcy
                                            frame_records[f_k].append((fallback_key, True, f_mask))
                                            break
                            if sample_f_num in frame_records:
                                frame_records[sample_f_num].append((fallback_key, True, g_mask))
                            s_f, e_f = matched_frames[0], matched_frames[-1]
                        else:
                            if sample_f_num in frame_records:
                                frame_records[sample_f_num].append((fallback_key, True, g_mask))
                            s_f, e_f = sample_f_num, sample_f_num

                        candidates.append({
                            "track_key": fallback_key,
                            "sample": {
                                "body": None,
                                "preview": g_prev,
                                "quality_score": float(np.sum(g_full_m > 0.15)),
                                "center": (0.5, 0.5),
                                "frame_num": sample_f_num,
                                "sec": round(sample_f_num / fps, 2),
                                "is_untracked": True,
                                "mask_2d": g_full_m,
                            },
                            "conf": None,
                            "start_frame": s_f,
                            "end_frame": e_f,
                        })
                        existing_all_keys.add(fallback_key)
                        green_keys_this_preview.append(fallback_key)

                pending_green = []
                status_bits = []
                _gm_lookup = {k: m for k, m in other_entries}
                for g_key in green_keys_this_preview:
                    _same_frame_was_asked = (g_key, sample_f_num) in asked_frames
                    _best_previous_iou = max(
                        (
                            _mask_iou_small(_gm_lookup.get(g_key), pm)
                            for pm in asked_masks.get(g_key, [])
                            if _gm_lookup.get(g_key) is not None and pm is not None
                        ),
                        default=0.0,
                    )
                    _seen_same = _same_frame_was_asked or (_best_previous_iou >= 0.30)
                    if _seen_same:
                        g_n, g_dec = asked_decisions.get(g_key, ("?", ""))
                        g_label = {"yes": "✅ نعم", "no": "❌ لا", "full_blur": "🌫️ بلور كامل"}.get(g_dec, str(g_dec))
                        status_bits.append(f"   ↳ الأخضر سبق عرضه بالأصفر (#{g_n}) وقرارك: {g_label}")
                    else:
                        pending_green.append(g_key)
                        status_bits.append("   ↳ الأخضر سيظهر لك بعد هذا مباشرة كعنصر أصفر في نفس الفريم لتفرزه.")

                other_note = (
                    "\n🟢 ملاحظة: توجد عناصر أخرى مرصودة في نفس الفريم مظللة بـ **الأخضر** مع حواف حمراء."
                    + ("\n" + "\n".join(status_bits) if status_bits else "")
                    if other_masks else ""
                )
                if cur_key in asked_decisions and asked_decisions[cur_key][1] in ("yes", "no", "full_blur"):
                    _pl = {"yes": "✅ نعم (بلور موضعي)", "no": "❌ لا", "full_blur": "🌫️ بلور كامل"}[asked_decisions[cur_key][1]]
                    other_note = f"\n↩️ سبق أن اخترت لهذا العنصر: {_pl} — اختيارك الآن يستبدله." + other_note

                if use_gender_filter:
                    question = (
                        f"{prefix_part}📊 الفرز: `( #{shown_counter} | متبقي في النطاق: {remaining_in_part} )`\n"
                        f"🟡 **العنصر الحالي هو المظلل بالأصفر** (مع حواف حمراء).\n"
                        f"🔎 ظهر عنصر بنتيجة **{gender_filter}** (ثقة `{cur_cand['conf']:.2f}` عند `{cur_sample['sec']}s`).\n"
                        f"⏱️ مدة وجوده: `{start_sec_str} - {end_sec_str}`{other_note}\n"
                        f"اختر الإجراء المناسب لهذا العنصر:"
                    )
                else:
                    question = (
                        f"{prefix_part}📊 الفرز: `( #{shown_counter} | متبقي في النطاق: {remaining_in_part} )`\n"
                        f"🟡 **العنصر الحالي هو المظلل بالأصفر** (مع حواف حمراء).\n"
                        f"🎯 عنصر مكتشف (`ID: {disp_id}`) عند الثانية `{cur_sample['sec']}s`.\n"
                        f"⏱️ مدة وجوده: `{start_sec_str} - {end_sec_str}`{other_note}\n"
                        f"اختر الإجراء المناسب لهذا العنصر:"
                    )

                green_mask_by_key = {k: m for k, m in other_entries}
                decision = await ask_user_object_approval(
                    client=client,
                    chat_id=chat_id,
                    user_id=user_id,
                    work_dir=work_dir,
                    preview_img=preview_to_send,
                    question_text=question,
                )

                asked_decisions[cur_key] = (shown_counter, decision)
                asked_frames.add((cur_key, sample_f_num))
                if cur_sample.get("mask_2d") is not None:
                    asked_masks.setdefault(cur_key, []).append(cur_sample["mask_2d"])

                if decision == "yes":
                    approved_by_part[p_idx].add(cur_key)
                    part_full_blur_map.pop(cur_key, None)
                    _rebuild_part_full_blur()
                    idx_cursor += 1
                elif decision == "full_blur":
                    present = sorted(
                        f for f in range(cur_start, cur_end + 1)
                        if any(r[0] == cur_key for r in frame_records.get(f, []))
                    )
                    if not present:
                        present = [sample_f_num if sample_f_num is not None else cur_start]
                    covered = set()
                    for f in present:
                        lo = max(cur_start, f - safety_margin_frames)
                        hi = min(cur_end, f + safety_margin_frames)
                        covered.update(range(lo, hi + 1))
                    part_full_blur_map[cur_key] = covered
                    approved_by_part[p_idx].discard(cur_key)
                    _rebuild_part_full_blur()

                    new_remaining = []
                    for other in candidates[idx_cursor + 1:]:
                        o_key = other["track_key"]
                        o_frames = [
                            f for f, recs in frame_records.items()
                            if any(r[0] == o_key for r in recs)
                        ]
                        fully_covered = bool(o_frames) and all(f in full_blur_by_part[p_idx] for f in o_frames)
                        if fully_covered and o_key not in green_keys_this_preview:
                            approved_by_part[p_idx].discard(o_key)
                            asked_decisions[o_key] = (None, "covered_by_full_blur")
                        else:
                            new_remaining.append(other)

                    candidates[idx_cursor + 1:] = new_remaining
                    idx_cursor += 1
                else:
                    approved_by_part[p_idx].discard(cur_key)
                    part_full_blur_map.pop(cur_key, None)
                    _rebuild_part_full_blur()
                    idx_cursor += 1

                promoted = []
                for g_key in pending_green:
                    g_mask = green_mask_by_key.get(g_key)
                    if g_mask is None or sample_f_num is None:
                        continue
                    if g_key not in asked_decisions:
                        for j in range(idx_cursor, len(candidates)):
                            if candidates[j]["track_key"] == g_key:
                                candidates.pop(j)
                                break
                    g_full_m = cv2.resize(
                        g_mask.astype(np.float32), (width, height), interpolation=cv2.INTER_NEAREST
                    )
                    gs_f, ge_f = compute_occurrence_segment(
                        frame_records, g_key, sample_f_num, max_gap_frames, scene_cut_frames
                    )
                    promoted.append({
                        "track_key": g_key,
                        "sample": {
                            "preview": None,
                            "quality_score": float(np.sum(g_full_m > 0.15)),
                            "center": (0.5, 0.5),
                            "frame_num": sample_f_num,
                            "sec": round(sample_f_num / fps, 2),
                            "is_untracked": False,
                            "mask_2d": g_full_m,
                        },
                        "conf": None,
                        "start_frame": gs_f,
                        "end_frame": ge_f,
                    })
                if promoted:
                    candidates[idx_cursor:idx_cursor] = promoted

                existing_keys_after = {c["track_key"] for c in candidates} | approved_by_part[p_idx]
                for g_key in green_keys_this_preview:
                    if g_key not in existing_keys_after and g_key in frame_records_all_keys:
                        g_sample = fallback_samples_by_key.get(g_key)
                        if g_sample is not None:
                            gs_f, ge_f = compute_occurrence_segment(
                                frame_records, g_key, g_sample["frame_num"], max_gap_frames, scene_cut_frames
                            )
                            candidates.append({
                                "track_key": g_key,
                                "sample": g_sample,
                                "conf": None,
                                "start_frame": gs_f,
                                "end_frame": ge_f,
                            })
                            existing_keys_after.add(g_key)

            p_data["candidates"].clear()
            p_data["raw_frames_cache"].clear()
            raw_frames_cache.clear()
            candidates.clear()
            fallback_samples_by_key.clear()
            asked_decisions.clear()
            asked_frames.clear()
            asked_masks.clear()
            part_full_blur_map.clear()
            release_memory(f"{prefix_part}sort_part_done", unload_model=False)

        return approved_by_part, full_blur_by_part
    finally:
        if cap is not None:
            cap.release()
        release_memory("sorting_all_parts_done", unload_model=False)

async def blur_full_video_with_ranges(
    file_path: str,
    media_info: dict,
    parts_data: list,
    approved_by_part: list,
    full_blur_by_part: list,
    ksize: int,
    replied,
    last_edit_ref: list,
    out_mp4_path: str,
):
    """
    يمر على الفيديو الكامل من أوله لآخره دون قص:
    - داخل الرينجات المحددة: يطبق البلور الموضعي أو الكامل حسب قرارات الفرز.
    - خارج الرينجات المحددة: يبقي الفريم كما هو من الفيديو الأصلي.
    - يركّب الصوت الكامل الأصلي للفيديو.
    """
    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        raise ValueError("تعذر فتح ملف الفيديو أثناء مرحلة البلور.")

    base_no_ext, _ = os.path.splitext(out_mp4_path)
    raw_out_path = f"{base_no_ext}_RawBlur.avi"
    aud_path = None
    out = None
    buffer = []

    try:
        fps = float(media_info.get("fps") or cap.get(cv2.CAP_PROP_FPS) or 25.0)
        if fps <= 1.0:
            fps = 25.0
        width = int(media_info.get("width") or cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(media_info.get("height") or cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        duration_sec = float(media_info.get("duration_sec") or 0.0)
        if duration_sec <= 0.0:
            raw_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration_sec = (raw_total / fps) if raw_total > 0 else 0.0

        # تجميع بيانات كل نطاق (start_f, end_f, frame_records, approved_tids, full_blur_frames)
        range_entries = []
        for idx, p_data in enumerate(parts_data):
            s_f = int(p_data.get("start_f") or 1)
            e_f = p_data.get("end_f")
            range_entries.append({
                "start_f": s_f,
                "end_f": int(e_f) if e_f is not None else 10**12,
                "frame_records": p_data.get("frame_records") or {},
                "approved_tids": approved_by_part[idx] if idx < len(approved_by_part) else set(),
                "full_blur_frames": full_blur_by_part[idx] if idx < len(full_blur_by_part) else set(),
            })

        def _find_active_range(f_num: int):
            for r in range_entries:
                if r["start_f"] <= f_num <= r["end_f"]:
                    return r
            return None

        fourcc = cv2.VideoWriter_fourcc(*'MJPG')
        out = cv2.VideoWriter(raw_out_path, fourcc, fps, (width, height))
        if not out.isOpened():
            raise RuntimeError("تعذر فتح VideoWriter لكتابة الفيديو المؤقت.")

        progress_step = max(1, int(round(fps)))
        pre_roll_frames = max(4, int(round(fps * 0.25)))
        max_hold_frames = max(4, int(round(fps * 0.25)))
        last_alpha = np.zeros((height, width), dtype=np.float32)
        hold_counter = 0
        written_frames_cnt = 0
        ret_num = 0

        def write_buffered_item(item):
            nonlocal written_frames_cnt
            buf_f_num, buf_frame, buf_alpha, buf_full_blur = item
            if buf_frame.shape[1] != width or buf_frame.shape[0] != height:
                buf_frame = cv2.resize(buf_frame, (width, height), interpolation=cv2.INTER_LINEAR)

            if buf_full_blur:
                blurred_full = apply_full_frame_blur(buf_frame, ksize)
                if blurred_full.shape[1] != width or blurred_full.shape[0] != height:
                    blurred_full = cv2.resize(blurred_full, (width, height), interpolation=cv2.INTER_LINEAR)
                out.write(blurred_full)
                written_frames_cnt += 1
                return

            if buf_alpha.shape[1] != width or buf_alpha.shape[0] != height:
                buf_alpha = cv2.resize(buf_alpha, (width, height), interpolation=cv2.INTER_LINEAR)

            if np.any(buf_alpha > 0.01):
                merged = apply_local_roi_blur(buf_frame, buf_alpha, ksize)
                if merged.shape[1] != width or merged.shape[0] != height:
                    merged = cv2.resize(merged, (width, height), interpolation=cv2.INTER_LINEAR)
                out.write(merged)
            else:
                out.write(buf_frame)
            written_frames_cnt += 1

        while True:
            ret, frame = cap.read()
            if not ret or frame is None or getattr(frame, "size", 0) == 0:
                break
            ret_num += 1

            if width <= 0 or height <= 0:
                height, width = frame.shape[:2]
            if frame.shape[1] != width or frame.shape[0] != height:
                frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)

            if ret_num % progress_step == 0 and duration_sec > 0:
                cur_sec = min(ret_num / fps, duration_sec)
                await safe_edit_text(
                    replied,
                    f"🎬 تطبيق البلور على النطاقات المحددة وحفظ الفيديو كاملاً... `{fmt_clock(cur_sec)}-{fmt_clock(duration_sec)}`",
                    last_edit_ref,
                )

            active_rng = _find_active_range(ret_num)
            is_full_blur_here = False
            alpha = np.zeros((height, width), dtype=np.float32)

            if active_rng is not None:
                is_full_blur_here = ret_num in active_rng["full_blur_frames"]
                records = active_rng["frame_records"].get(ret_num)
                approved_tids = active_rng["approved_tids"]

                if records:
                    combined_small = None
                    for tid, _is_untracked, bin_mask in records:
                        if tid in approved_tids:
                            if bin_mask.ndim > 2:
                                bin_mask = bin_mask[..., 0]
                            if combined_small is None:
                                combined_small = bin_mask.astype(np.uint8).copy()
                            else:
                                if bin_mask.shape != combined_small.shape:
                                    bin_mask_resized = cv2.resize(
                                        bin_mask.astype(np.uint8),
                                        (combined_small.shape[1], combined_small.shape[0]),
                                        interpolation=cv2.INTER_NEAREST
                                    )
                                else:
                                    bin_mask_resized = bin_mask.astype(np.uint8)
                                combined_small = np.maximum(combined_small, bin_mask_resized)

                    if combined_small is not None and np.any(combined_small > 0):
                        current_mask = cv2.resize(
                            combined_small.astype(np.float32),
                            (width, height),
                            interpolation=cv2.INTER_LINEAR
                        )
                        hold_counter = max_hold_frames
                        alpha = refine_person_mask(current_mask)
                        if last_alpha.shape != alpha.shape:
                            last_alpha = cv2.resize(last_alpha, (width, height), interpolation=cv2.INTER_LINEAR)
                        alpha = np.maximum(alpha, last_alpha * 0.7)
                        last_alpha = alpha

                        buf_len = len(buffer)
                        lookback = min(pre_roll_frames, buf_len)
                        for i in range(1, lookback + 1):
                            idx = buf_len - i
                            back_weight = max(0.35, 1.0 - (i / (pre_roll_frames + 1)) * 0.65)
                            prev_f_num, prev_f, prev_a, prev_fb = buffer[idx]
                            if prev_a.shape != alpha.shape:
                                prev_a = cv2.resize(prev_a, (width, height), interpolation=cv2.INTER_LINEAR)
                            updated_a = np.maximum(prev_a, alpha * back_weight)
                            buffer[idx] = (prev_f_num, prev_f, updated_a, prev_fb)
                    elif hold_counter > 0:
                        hold_counter -= 1
                        decay = (hold_counter + 1) / (max_hold_frames + 1)
                        if last_alpha.shape != (height, width):
                            last_alpha = cv2.resize(last_alpha, (width, height), interpolation=cv2.INTER_LINEAR)
                        alpha = last_alpha * decay
                        last_alpha = alpha
                    else:
                        last_alpha = alpha
                elif hold_counter > 0:
                    hold_counter -= 1
                    decay = (hold_counter + 1) / (max_hold_frames + 1)
                    if last_alpha.shape != (height, width):
                        last_alpha = cv2.resize(last_alpha, (width, height), interpolation=cv2.INTER_LINEAR)
                    alpha = last_alpha * decay
                    last_alpha = alpha
                else:
                    last_alpha = alpha
            else:
                hold_counter = 0
                last_alpha = alpha

            buffer.append((ret_num, frame, alpha, is_full_blur_here))
            while len(buffer) > pre_roll_frames + 1:
                write_buffered_item(buffer.pop(0))

        while buffer:
            write_buffered_item(buffer.pop(0))

        out.release()
        out = None

        print(
            f"🎬 [FULL-VIDEO RANGES BLUR DONE] written_frames={written_frames_cnt}, "
            f"fps={fps:.3f}, out_sec={written_frames_cnt/fps:.2f}s",
            flush=True,
        )

        if not os.path.exists(raw_out_path) or os.path.getsize(raw_out_path) == 0 or written_frames_cnt == 0:
            raise RuntimeError("فشل إنشاء ملف الفيديو المؤقت أو أنه فارغ.")

        try:
            aud_path = await Mp3_Conv(file_path)
        except Exception:
            aud_path = None

        await Vid_Mk(raw_out_path, aud_path, out_path=out_mp4_path, fps=fps)
        return out_mp4_path
    finally:
        if cap is not None:
            cap.release()
        if out is not None:
            out.release()
        buffer.clear()
        _safe_remove_file(raw_out_path)
        _safe_remove_file(aud_path)
        for p_data in parts_data:
            p_data.get("frame_records", {}).clear()
            p_data.get("scene_cut_frames", set()).clear()
        release_memory("ranges_full_blur_done", unload_model=False)

async def blur_single_part(
    file_path: str,
    part_data: dict,
    approved_tids: set,
    full_blur_frames: set,
    ksize: int,
    replied,
    last_edit_ref: list,
):
    """بلور جزء واحد (يُستخدم عند تقسيم الفيديو الكامل لأجزاء > 10 دقائق) وإرجاع مسار ملف الجزء المبلور (.mp4)."""
    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        raise ValueError("تعذر فتح ملف الفيديو أثناء مرحلة البلور.")

    base_no_ext, _ = os.path.splitext(file_path)
    tag = (part_data.get("part_label") or "part").replace("/", "_").replace(" ", "_")
    raw_out_path = f"{base_no_ext}_{tag}_RawBlur.avi"
    part_mp4_path = f"{base_no_ext}_{tag}_Blurred.mp4"
    aud_path = None
    out = None
    buffer = []

    try:
        fps = float(part_data["fps"] or 25.0)
        width = int(part_data["width"])
        height = int(part_data["height"])
        has_bounds = bool(part_data["has_bounds"])
        start_f = int(part_data["start_f"])
        end_f = part_data["end_f"]
        frame_records = part_data["frame_records"]
        part_label = part_data.get("part_label") or ""
        prefix_part = f"[{part_label}] " if part_label else ""

        progress_step = max(1, int(round(fps)))
        duration_sec = float(part_data.get("duration_sec") or 0.0)
        if duration_sec <= 0.0:
            raw_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration_sec = (raw_total / fps) if raw_total > 0 else 0.0

        if has_bounds and start_f > 1:
            cap.set(cv2.CAP_PROP_POS_FRAMES, start_f - 1)
            ret_num = start_f - 1
        else:
            ret_num = 0

        fourcc = cv2.VideoWriter_fourcc(*'MJPG')
        out = cv2.VideoWriter(raw_out_path, fourcc, fps, (width, height))
        if not out.isOpened():
            raise RuntimeError("تعذر فتح VideoWriter لكتابة الفيديو المؤقت.")

        pre_roll_frames = max(4, int(round(fps * 0.25)))
        max_hold_frames = max(4, int(round(fps * 0.25)))
        last_alpha = np.zeros((height, width), dtype=np.float32)
        hold_counter = 0
        written_frames_cnt = 0

        def write_buffered_item(item):
            nonlocal written_frames_cnt
            buf_f_num, buf_frame, buf_alpha = item
            if buf_frame.shape[1] != width or buf_frame.shape[0] != height:
                buf_frame = cv2.resize(buf_frame, (width, height), interpolation=cv2.INTER_LINEAR)

            if buf_f_num in full_blur_frames:
                blurred_full = apply_full_frame_blur(buf_frame, ksize)
                if blurred_full.shape[1] != width or blurred_full.shape[0] != height:
                    blurred_full = cv2.resize(blurred_full, (width, height), interpolation=cv2.INTER_LINEAR)
                out.write(blurred_full)
                written_frames_cnt += 1
                return

            if buf_alpha.shape[1] != width or buf_alpha.shape[0] != height:
                buf_alpha = cv2.resize(buf_alpha, (width, height), interpolation=cv2.INTER_LINEAR)

            if np.any(buf_alpha > 0.01):
                merged = apply_local_roi_blur(buf_frame, buf_alpha, ksize)
                if merged.shape[1] != width or merged.shape[0] != height:
                    merged = cv2.resize(merged, (width, height), interpolation=cv2.INTER_LINEAR)
                out.write(merged)
            else:
                out.write(buf_frame)
            written_frames_cnt += 1

        while True:
            if has_bounds and end_f is not None and ret_num >= end_f:
                break
            ret, frame = cap.read()
            if not ret or frame is None or getattr(frame, "size", 0) == 0:
                break
            ret_num += 1

            if frame.shape[1] != width or frame.shape[0] != height:
                frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)

            if ret_num % progress_step == 0 and duration_sec > 0:
                cur_sec = min(ret_num / fps, duration_sec)
                await safe_edit_text(
                    replied,
                    f"🎬 {prefix_part}بلور الجزء... `{fmt_clock(cur_sec)}-{fmt_clock(duration_sec)}`",
                    last_edit_ref,
                )

            records = frame_records.get(ret_num)
            if records:
                combined_small = None
                for tid, _is_untracked, bin_mask in records:
                    if tid in approved_tids:
                        if bin_mask.ndim > 2:
                            bin_mask = bin_mask[..., 0]
                        if combined_small is None:
                            combined_small = bin_mask.astype(np.uint8).copy()
                        else:
                            if bin_mask.shape != combined_small.shape:
                                bin_mask_resized = cv2.resize(
                                    bin_mask.astype(np.uint8),
                                    (combined_small.shape[1], combined_small.shape[0]),
                                    interpolation=cv2.INTER_NEAREST
                                )
                            else:
                                bin_mask_resized = bin_mask.astype(np.uint8)
                            combined_small = np.maximum(combined_small, bin_mask_resized)

                if combined_small is not None and np.any(combined_small > 0):
                    current_mask = cv2.resize(
                        combined_small.astype(np.float32),
                        (width, height),
                        interpolation=cv2.INTER_LINEAR
                    )
                    hold_counter = max_hold_frames
                    alpha = refine_person_mask(current_mask)
                    if last_alpha.shape != alpha.shape:
                        last_alpha = cv2.resize(last_alpha, (width, height), interpolation=cv2.INTER_LINEAR)
                    alpha = np.maximum(alpha, last_alpha * 0.7)
                    last_alpha = alpha

                    buf_len = len(buffer)
                    lookback = min(pre_roll_frames, buf_len)
                    for i in range(1, lookback + 1):
                        idx = buf_len - i
                        back_weight = max(0.35, 1.0 - (i / (pre_roll_frames + 1)) * 0.65)
                        prev_f_num, prev_f, prev_a = buffer[idx]
                        if prev_a.shape != alpha.shape:
                            prev_a = cv2.resize(prev_a, (width, height), interpolation=cv2.INTER_LINEAR)
                        updated_a = np.maximum(prev_a, alpha * back_weight)
                        buffer[idx] = (prev_f_num, prev_f, updated_a)
                elif hold_counter > 0:
                    hold_counter -= 1
                    decay = (hold_counter + 1) / (max_hold_frames + 1)
                    if last_alpha.shape != (height, width):
                        last_alpha = cv2.resize(last_alpha, (width, height), interpolation=cv2.INTER_LINEAR)
                    alpha = last_alpha * decay
                    last_alpha = alpha
                else:
                    alpha = np.zeros((height, width), dtype=np.float32)
                    last_alpha = alpha
            elif hold_counter > 0:
                hold_counter -= 1
                decay = (hold_counter + 1) / (max_hold_frames + 1)
                if last_alpha.shape != (height, width):
                    last_alpha = cv2.resize(last_alpha, (width, height), interpolation=cv2.INTER_LINEAR)
                alpha = last_alpha * decay
                last_alpha = alpha
            else:
                alpha = np.zeros((height, width), dtype=np.float32)
                last_alpha = alpha

            buffer.append((ret_num, frame, alpha))
            while len(buffer) > pre_roll_frames + 1:
                write_buffered_item(buffer.pop(0))

        while buffer:
            write_buffered_item(buffer.pop(0))

        out.release()
        out = None

        actual_sec = written_frames_cnt / fps
        print(
            f"🎬 [BLUR DONE] {prefix_part}written_frames={written_frames_cnt}, "
            f"fps={fps:.3f}, out_sec={actual_sec:.2f}s",
            flush=True,
        )

        if not os.path.exists(raw_out_path) or os.path.getsize(raw_out_path) == 0 or written_frames_cnt == 0:
            raise RuntimeError("فشل إنشاء ملف الفيديو المؤقت أو أنه فارغ.")

        try:
            if has_bounds:
                part_start_s = float(part_data["start_sec"])
                part_end_s = part_start_s + actual_sec
                aud_path = await Mp3_Conv(file_path, start_sec=part_start_s, end_sec=part_end_s)
            else:
                aud_path = await Mp3_Conv(file_path)
        except Exception:
            aud_path = None

        await Vid_Mk(raw_out_path, aud_path, out_path=part_mp4_path, fps=fps)
        return part_mp4_path
    finally:
        if cap is not None:
            cap.release()
        if out is not None:
            out.release()
        buffer.clear()
        _safe_remove_file(raw_out_path)
        _safe_remove_file(aud_path)
        part_data["frame_records"].clear()
        part_data["scene_cut_frames"].clear()
        release_memory(f"{prefix_part}blur_done", unload_model=False)

async def Process_Full_Pipeline(
    client: Client,
    chat_id: int,
    user_id: int,
    work_dir: str,
    file_path: str,
    replied,
    BlurRate,
    isfull,
    Ranges,
    gender_filter="all",
):
    """
    - إذا تم تحديد Ranges: يفحص ويفرز داخل تلك النطاقات فقط، ثم يطبّق البلور على تلك النطاقات فقط مع بقاء باقي الفيديو كاملاً كما هو وصوته الأصلي كاملاً.
    - إذا كان Full Vid: يقسّم تلقائياً كل 10 دقائق إن زاد عن 10 دقائق، ثم يفحص ويفرز ويبْلر ويدمج.
    """
    ksize = odd_blur_size(BlurRate)
    last_edit_ref = [0.0]
    pipeline_start = time.perf_counter()

    media_info = _probe_media_info(file_path)
    print(
        f"🎥 [INPUT MEDIA] dur={media_info['duration_sec']:.2f}s ({fmt_clock(media_info['duration_sec'])}) | "
        f"fps={media_info['fps']:.3f} | size={media_info['width']}x{media_info['height']} | "
        f"nb_frames={media_info['nb_frames']}",
        flush=True,
    )

    is_ranges_mode = (not isfull) and bool(Ranges and Ranges.strip())
    effective_ranges, auto_split = await build_effective_ranges(file_path, isfull, Ranges, media_info=media_info)

    if effective_ranges:
        label_prefix = "نطاق" if is_ranges_mode else "جزء"
        part_specs = [(s_sec, e_sec, f"{label_prefix} {i}/{len(effective_ranges)}") for i, (s_sec, e_sec) in enumerate(effective_ranges, start=1)]
    else:
        part_specs = [(None, None, "")]

    if is_ranges_mode and len(part_specs) > 1:
        await safe_edit_text(
            replied,
            f"🎯 تم تحديد {len(part_specs)} نطاق للفحص والبلور؛ باقي الفيديو سيبقى كما هو. جاري فحص النطاقات...",
            last_edit_ref,
            force=True,
        )
    elif auto_split and len(part_specs) > 1:
        await safe_edit_text(
            replied,
            f"✂️ المقطع أطول من 10 دقائق؛ تم تقسيمه تلقائياً إلى {len(part_specs)} أجزاء (كل جزء 10 دقائق). جاري الفحص...",
            last_edit_ref,
            force=True,
        )

    parts_data = []
    blurred_part_files = []
    final_merged_path = None
    try:
        # 1) فحص الأجزاء / النطاقات
        for s_sec, e_sec, p_label in part_specs:
            p_info = await inspect_single_part(
                file_path=file_path,
                start_sec=s_sec,
                end_sec=e_sec,
                gender_filter=gender_filter,
                replied=replied,
                last_edit_ref=last_edit_ref,
                part_label=p_label,
                media_info=media_info,
            )
            parts_data.append(p_info)

        # 2) فرز نتائج الفحوصات
        approved_by_part, full_blur_by_part = await sort_all_parts_results(
            client=client,
            chat_id=chat_id,
            user_id=user_id,
            work_dir=work_dir,
            file_path=file_path,
            parts_data=parts_data,
            gender_filter=gender_filter,
            replied=replied,
            last_edit_ref=last_edit_ref,
        )

        # 3) البلور والدمج
        if is_ranges_mode:
            final_merged_path = os.path.join(work_dir, f"ranges_full_video_{uuid.uuid4().hex[:8]}.mp4")
            await blur_full_video_with_ranges(
                file_path=file_path,
                media_info=media_info,
                parts_data=parts_data,
                approved_by_part=approved_by_part,
                full_blur_by_part=full_blur_by_part,
                ksize=ksize,
                replied=replied,
                last_edit_ref=last_edit_ref,
                out_mp4_path=final_merged_path,
            )
        else:
            for p_idx, p_info in enumerate(parts_data):
                p_label = p_info.get("part_label") or ""
                prefix_part = f"[{p_label}] " if p_label else ""
                await safe_edit_text(
                    replied,
                    f"🌫️ {prefix_part}بدء بلور الجزء ({p_idx + 1}/{len(parts_data)})...",
                    last_edit_ref,
                    force=True,
                )
                part_blurred_path = await blur_single_part(
                    file_path=file_path,
                    part_data=p_info,
                    approved_tids=approved_by_part[p_idx],
                    full_blur_frames=full_blur_by_part[p_idx],
                    ksize=ksize,
                    replied=replied,
                    last_edit_ref=last_edit_ref,
                )
                blurred_part_files.append(part_blurred_path)

            await safe_edit_text(
                replied,
                f"🔗 جاري دمج {len(blurred_part_files)} جزء وتجهيز النتيجة النهائية...",
                last_edit_ref,
                force=True,
            )
            final_merged_path = await merge_parts_and_audio(blurred_part_files, file_path, work_dir)

        out_info = _probe_media_info(final_merged_path)
        print(
            f"✅ [OUTPUT MEDIA] dur={out_info['duration_sec']:.2f}s ({fmt_clock(out_info['duration_sec'])}) | "
            f"fps={out_info['fps']:.3f} | size={out_info['width']}x{out_info['height']}",
            flush=True,
        )
        total_elapsed = time.perf_counter() - pipeline_start
        return final_merged_path, total_elapsed
    finally:
        for p in blurred_part_files:
            if p != final_merged_path:
                _safe_remove_file(p)
        for p_info in parts_data:
            p_info.get("frame_records", {}).clear()
            p_info.get("raw_frames_cache", {}).clear()
            p_info.get("scene_cut_frames", set()).clear()
            p_info.get("candidates", []).clear()
        parts_data.clear()
        release_memory("pipeline_finished", unload_model=True)

bot, Bot_Identifier = Pyrogram_Client(Bot_Token)

def get_user_cfg(user_id: int) -> dict:
    if user_id not in Settings_Dict:
        Settings_Dict[user_id] = {'BlurRate': '', 'isfull': True, 'Ranges': '', 'Gender': 'all'}
    return Settings_Dict[user_id]

@bot.on_callback_query(filters.regex(r"^blur_dec:([^:]+):(yes|no|full_blur)$"))
async def _blur_decision_callback(client, callback_query):
    req_id, choice = callback_query.matches[0].group(1), callback_query.matches[0].group(2)
    entry = PENDING_APPROVALS.get(req_id)
    if entry is None:
        await callback_query.answer("⚠️ انتهت صلاحية هذا الطلب.", show_alert=True)
        return

    if callback_query.from_user.id != entry["user_id"]:
        await callback_query.answer("⚠️ هذا السؤال خاص بمستخدم آخر.", show_alert=True)
        return

    fut = entry["future"]
    if not fut.done():
        fut.set_result(choice)

    labels = {
        "yes": "تم تسجيل اختيارك: نعم",
        "no": "تم تسجيل اختيارك: لا",
        "full_blur": "تم تسجيل اختيارك: بلور كامل",
    }
    await callback_query.answer(labels.get(choice, "تم التسجيل"))

@bot.on_message(filters.command('start') & filters.private)
async def command_start(client, message):
    user_id = message.from_user.id
    Settings_Dict[user_id] = {'BlurRate': '', 'isfull': True, 'Ranges': '', 'Gender': 'all'}
    await message.reply_text(
        "👋 أهلاً بك في بوت العزل الاحترافي.\nاختر درجة البلور المطلوبة:",
        reply_markup=ReplyKeyboardMarkup([
            [KeyboardButton("11"), KeyboardButton("31")],
            [KeyboardButton("109"), KeyboardButton("185")],
            [KeyboardButton("261"), KeyboardButton("491")]
        ], resize_keyboard=True)
    )

@bot.on_message(filters.private & filters.incoming & filters.text)
async def _text_handler(client, message):
    user_id = message.from_user.id
    cfg = get_user_cfg(user_id)
    text = message.text.strip()

    if text == "إلغاء":
        cfg['isfull'] = True
        cfg['Ranges'] = ''
        await message.reply_text(
            "تم الإلغاء والعودة إلى وضع الفيديو الكامل (يُقسَّم تلقائياً كل 10 دقائق إذا زاد عنها).",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Full Vid"), KeyboardButton("Ranges")]
            ], resize_keyboard=True)
        )
        return

    if text in ['11', '31', '109', '185', '261', '491']:
        cfg['BlurRate'] = text
        await message.reply_text(
            "اختر الجندر المستهدف للبلور:",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("الكل"), KeyboardButton("إناث فقط"), KeyboardButton("ذكور فقط")]
            ], resize_keyboard=True)
        )
    elif text in ['الكل', 'إناث فقط', 'ذكور فقط']:
        if text == 'الكل':
            cfg['Gender'] = 'all'
        elif text == 'إناث فقط':
            cfg['Gender'] = 'female'
        else:
            cfg['Gender'] = 'male'

        if cfg['Gender'] != 'all' and mivolo_predictor is None:
            await message.reply_text(
                "⚠️ تنبيه: تعذر تهيئة نموذج MiVOLO؛ سيتم عرض العناصر للتأكيد اليدوي."
            )

        await message.reply_text(
            "اختر نمط المعالجة:",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Full Vid"), KeyboardButton("Ranges")]
            ], resize_keyboard=True)
        )
    elif text == 'Full Vid':
        cfg['isfull'] = True
        await message.reply_text("✅ تم الحفظ (إذا زاد المقطع عن 10 دقائق سيُقسَّم تلقائياً). أرسل الفيديو الآن!")
    elif text == 'Ranges':
        cfg['isfull'] = False
        await message.reply_text(
            "أرسل الآن النطاقات الزمنية في رسالة واحدة مباشرة (سيتم الفحص والبلور داخلها فقط مع بقاء باقي الفيديو كما هو):\nمثال:\n`00:00-00:25 4:15-4:32 6:07-6:24 7:45-7:54 8:04-8:20`",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("إلغاء")]], resize_keyboard=True)
        )
    elif not cfg['isfull'] and '-' in text:
        cfg['Ranges'] = text
        await message.reply_text(
            "✅ تم حفظ النطاقات بنجاح؛ سيتم الفحص والفرز والبلور داخلها فقط بينما يبقى باقي الفيديو كما هو. أرسل الفيديو الآن!",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Full Vid"), KeyboardButton("Ranges")]
            ], resize_keyboard=True)
        )
    else:
        await message.reply_text("⚠️ يرجى اختيار درجة البلور أو الجندر أو نمط المعالجة الصحيح من الأزرار.")

@bot.on_message(filters.private & filters.incoming & filters.video)
async def _video_handler(client, message):
    user_id = message.from_user.id
    cfg = get_user_cfg(user_id)
    if not cfg['BlurRate']:
        await message.reply_text('⚠️ يرجى إعادة ضبط الإعدادات بالضغط على: /start')
        return

    user_dir = os.path.join(Base_Dl_Dir, f"{Bot_Identifier}_{user_id}")
    await Create_Dir(user_dir)
    replied = await message.reply_text('🚀 جاري تحميل الفيديو وبدء مسار الفحص والفرز والبلور...')

    vid_path = None
    final_result_path = None
    succeeded = False
    try:
        vid_path = await message.download(file_name=os.path.join(user_dir, ""))
        final_result_path, elapsed_sec = await Process_Full_Pipeline(
            client=client,
            chat_id=message.chat.id,
            user_id=user_id,
            work_dir=user_dir,
            file_path=vid_path,
            replied=replied,
            BlurRate=cfg['BlurRate'],
            isfull=cfg['isfull'],
            Ranges=cfg['Ranges'],
            gender_filter=cfg.get('Gender', 'all'),
        )
        time_str = format_elapsed_min_sec(elapsed_sec)
        await replied.edit_text(
            f"✅ تمت العملية الكاملة بنجاح!\n⏱️ الوقت الكلي: `{time_str}`"
        )
        await message.reply_video(final_result_path)
        succeeded = True
    except Exception as err:
        import traceback
        traceback.print_exc()
        await replied.edit_text(f'❌ حدث خطأ: {str(err)}')
    finally:
        _safe_remove_file(final_result_path)
        _safe_remove_file(vid_path)
        release_memory("video_handler_cleanup", unload_model=True)
        if succeeded:
            await Check_Dir(user_dir)
            if os.path.isdir(Base_Dl_Dir) and not os.listdir(Base_Dl_Dir):
                Cleanup_Work_Dir(Base_Dl_Dir)

def main():
    Cleanup_Work_Dir(Base_Dl_Dir)
    bot.start()
    print("✅ Pro Segmentation Bot is ONLINE!", flush=True)
    try:
        idle()
    finally:
        unload_yolo_model("shutdown", silent=True)
        bot.stop()
        Cleanup_Work_Dir(Base_Dl_Dir)

if __name__ == '__main__':
    main()
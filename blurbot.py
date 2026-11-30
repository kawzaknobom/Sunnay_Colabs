import nest_asyncio, os, sys, asyncio, shutil, time, uuid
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
from ultralytics import YOLO

# تحميل نموذج الـ Segmentation الأساسي
model = YOLO('yolov8m-seg.pt')

# =====================================================================
# MiVOLO: نموذج واحد يفحص الوجه والجسد معاً (يحل محل نموذجي الوجه والجسد + YuNet)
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

# عتبات ثقة صارمة لتجنب الإيجابيات الكاذبة (False Positives)
FACE_MIN_CONFIDENCE = float(os.getenv('FACE_MIN_CONFIDENCE', '0.68'))    # عينة فيها وجه + جسد
FACE_HIGH_CONFIDENCE = float(os.getenv('FACE_HIGH_CONFIDENCE', '0.90'))  # وجه حاسم الثقة
BODY_MIN_CONFIDENCE = float(os.getenv('BODY_MIN_CONFIDENCE', '0.78'))    # جسد فقط (بدون وجه)
BODY_ONLY_WEIGHT = float(os.getenv('BODY_ONLY_WEIGHT', '0.65'))          # تخفيف وزن عينة الجسد فقط

SAMPLE_INTERVAL_SEC = float(os.getenv('SAMPLE_INTERVAL_SEC', '0.35'))
MAX_SAMPLES_PER_TRACK = int(os.getenv('MAX_SAMPLES_PER_TRACK', '12'))
PROGRESS_EDIT_MIN_SEC = float(os.getenv('PROGRESS_EDIT_MIN_SEC', '4.0'))
PREVIEW_MIN_SIDE = int(os.getenv('PREVIEW_MIN_SIDE', '360'))
FULL_BLUR_SAFETY_SEC = float(os.getenv('FULL_BLUR_SAFETY_SEC', '0.25'))
SCENE_CUT_THRESHOLD = float(os.getenv('SCENE_CUT_THRESHOLD', '0.55'))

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
        print(f"✅ MiVOLO loaded on {MIVOLO_DEVICE}")
    except Exception as e:
        import traceback
        mivolo_predictor = None
        mivolo_init_error = f"{type(e).__name__}: {e}"
        print(f"⚠️ MiVOLO init error: {mivolo_init_error}")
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

def _compute_hsv_hist(frame: np.ndarray) -> np.ndarray:
    """حساب هيستوجرام لوني مصغر وسريع لمقارنة تغير الكادر."""
    small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [30, 32], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=0.0, beta=1.0, norm_type=cv2.NORM_MINMAX)
    return hist

def is_scene_cut(prev_hist: np.ndarray, curr_frame: np.ndarray, threshold: float = SCENE_CUT_THRESHOLD):
    """إرجاع (True, curr_hist) إذا حصل انتقال مفاجئ في الكادر مقارنة بالفريم السابق."""
    curr_hist = _compute_hsv_hist(curr_frame)
    if prev_hist is None:
        return False, curr_hist
    score = cv2.compareHist(prev_hist, curr_hist, cv2.HISTCMP_CORREL)
    return (score < threshold), curr_hist

def reset_yolo_tracker(yolo_model: YOLO):
    """إعادة تهيئة حالة متتبع ByteTrack عند تغير المشهد/الكادر لمنع دمج أشخاص مختلفين."""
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
    """تحديث رسالة التقدم بحد أدنى زمني ومعالجة FloodWait لتجنب حظر أو تأخير تيليجرام."""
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

async def Mp3_Conv(File):
    base_no_ext, _ = os.path.splitext(File)
    Mp3_File = f"{base_no_ext}_Conv.mp3"
    await run_cmd(f'ffmpeg -y -i "{File}" -vn -q:a 2 "{Mp3_File}"')
    return Mp3_File

async def Vid_Mk(Vid, Aud):
    base_no_ext, _ = os.path.splitext(Vid)
    Vid_Res = f"{base_no_ext}_Merged.mp4"
    if Aud and os.path.exists(Aud) and os.path.getsize(Aud) > 0:
        Cmd = (
            f'ffmpeg -y -i "{Vid}" -i "{Aud}" '
            f'-c:v libx264 -preset fast -crf 23 -pix_fmt yuv420p '
            f'-c:a aac -b:a 128k -map 0:v:0 -map 1:a:0 -shortest "{Vid_Res}"'
        )
    else:
        Cmd = (
            f'ffmpeg -y -i "{Vid}" '
            f'-c:v libx264 -preset fast -crf 23 -pix_fmt yuv420p "{Vid_Res}"'
        )
    await run_cmd(Cmd)
    return Vid_Res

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

def refine_person_mask(combined_mask: np.ndarray) -> np.ndarray:
    """توسيع وتنعيم القناع لتقليل الفلتات على الحواف والحركة السريعة."""
    binary = (combined_mask > 0.15).astype(np.uint8) * 255
    close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    dilate_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (31, 31))
    closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, close_kernel)
    dilated = cv2.dilate(closed, dilate_kernel, iterations=1)
    soft = cv2.GaussianBlur(dilated, (15, 15), 0).astype(np.float32) / 255.0
    return np.clip(soft, 0.0, 1.0)

def _prepare_filled_mask(mask_2d, fh: int, fw: int):
    """تحويل قناع ثنائي الأبعاد إلى قناع متوسع بحجم (fh, fw) أو إرجاع None إذا كان فارغاً."""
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
    """
    إرجاع صورة الفريم كاملة مع:
    - تظليل الـ Object الحالي باللون الأصفر الشفاف وحواف حمراء.
    - تظليل أي Objects أخرى مرصودة في نفس الفريم باللون الأخضر الشفاف وحواف حمراء.
    """
    if frame is None or getattr(frame, "size", 0) == 0:
        return np.zeros((PREVIEW_MIN_SIDE, PREVIEW_MIN_SIDE, 3), dtype=np.uint8)

    out = np.ascontiguousarray(frame.copy())
    if out.ndim == 2:
        out = cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)
    elif out.ndim == 3 and out.shape[2] == 4:
        out = out[:, :, :3]

    fh, fw = out.shape[:2]

    # أولاً: تظليل العناصر الأخرى في نفس الفريم باللون الأخضر مع حواف حمراء
    if other_masks:
        for om in other_masks:
            o_filled = _prepare_filled_mask(om, fh, fw)
            _overlay_colored_region(
                out, o_filled, bgr_color=(0, 220, 0),
                alpha=green_alpha, border_thickness=border_thickness
            )

    # ثانياً: تظليل العنصر الحالي باللون الأصفر مع حواف حمراء ليكون الأوضح
    cur_filled = _prepare_filled_mask(mask_2d, fh, fw)
    _overlay_colored_region(
        out, cur_filled, bgr_color=(0, 255, 255),
        alpha=yellow_alpha, border_thickness=border_thickness
    )

    return out

def extract_body_crop(frame: np.ndarray, mask_2d: np.ndarray, pad: int = 12):
    """
    قص الجسم الكامل للشخص اعتماداً على قناع YOLO للفحص/التصنيف،
    مع تجهيز صورة معاينة للفريم الكامل مظللة بالأصفر الشفاف وحواف حمراء.
    """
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
    """تكبير أبعاد الصورة قبل الإرسال إذا كانت صغيرة مع الحفاظ على نسبة العرض إلى الارتفاع."""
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
    """تشغيل MiVOLO على قصاصة شخص واحد. يرجع (label, confidence, has_face)."""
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
        print(f"⚠️ MiVOLO inference error: {e}")
    return "unknown", 0.0, False

def classify_samples_mivolo(samples: list):
    """تصنيف عينات MiVOLO بحيث أي نتيجة female أو male صالحة تُقبل ولو لمرة واحدة."""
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

def apply_full_frame_blur(frame: np.ndarray, ksize: int) -> np.ndarray:
    """تطبيق بلور كامل على الشاشة بأكملها خلال مدة الـ Object المحددة."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return frame
    src = np.ascontiguousarray(frame)
    if src.ndim == 2:
        src = cv2.cvtColor(src, cv2.COLOR_GRAY2BGR)
    elif src.ndim == 3 and src.shape[2] == 4:
        src = src[:, :, :3]
    return cv2.blur(src, (ksize, ksize))

def apply_local_roi_blur(frame: np.ndarray, alpha: np.ndarray, ksize: int) -> np.ndarray:
    """تطبيق البلور والمزج بأمان كامل على كامل الإطار أو المستطيل المحدد."""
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
    roi_orig = np.ascontiguousarray(out_frame[y1:y2, x1:x2], dtype=np.float32)
    rh, rw = roi_orig.shape[:2]

    roi_blur = cv2.blur(roi_orig, (ksize, ksize)).astype(np.float32)
    if roi_blur.shape[:2] != (rh, rw):
        roi_blur = cv2.resize(roi_blur, (rw, rh), interpolation=cv2.INTER_LINEAR)

    roi_a = np.ascontiguousarray(a2d[y1:y2, x1:x2], dtype=np.float32)
    if roi_a.shape[:2] != (rh, rw):
        roi_a = cv2.resize(roi_a, (rw, rh), interpolation=cv2.INTER_LINEAR)

    for c in range(3):
        ch_orig = roi_orig[:, :, c]
        ch_blur = roi_blur[:, :, c]
        ch_out = ch_blur * roi_a + ch_orig * (1.0 - roi_a)
        out_frame[y1:y2, x1:x2, c] = np.clip(ch_out, 0.0, 255.0).astype(np.uint8)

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
            caption=question_text,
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
        if os.path.exists(img_path):
            try:
                os.remove(img_path)
            except OSError:
                pass

def compute_track_spans(frame_records: dict) -> dict:
    """إرجاع قاموس {track_key: (start_frame, end_frame)} لجميع العناصر المسجلة."""
    spans = {}
    for f_num, records in frame_records.items():
        for tid, _is_untracked, _bin_mask in records:
            if tid not in spans:
                spans[tid] = [f_num, f_num]
            else:
                if f_num < spans[tid][0]:
                    spans[tid][0] = f_num
                if f_num > spans[tid][1]:
                    spans[tid][1] = f_num
    return {k: (v[0], v[1]) for k, v in spans.items()}

def compute_occurrence_segment(
    frame_records: dict,
    track_key,
    anchor_frame: int,
    max_gap_frames: int,
    scene_cut_frames: set = None,
):
    """
    حساب المقطع الزمني المتصل الفعلي لظهور العنصر حول إطار العينة (anchor_frame)
    مع فصل المقاطع عند وجود فجوة زمنية أو تغير مفاجئ في الكادر (scene cut).
    """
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

def _collect_other_tracked_masks_for_frame(
    frame_records: dict,
    frame_num: int,
    current_key,
    known_keys: set,
):
    """جمع أقنعة العناصر الأخرى المرصودة في القائمة ضمن نفس الفريم لاستثنائها/تظليلها بالأخضر."""
    recs = frame_records.get(frame_num, [])
    other_masks = []
    for tid, _is_untracked, bin_mask in recs:
        if tid != current_key and tid in known_keys and bin_mask is not None:
            other_masks.append(bin_mask)
    return other_masks

async def Process_Video_Pro_Segmentation(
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
    ksize = odd_blur_size(BlurRate)
    base_no_ext, _ = os.path.splitext(file_path)
    raw_out_path = f"{base_no_ext}_RawBlur.avi"

    Aud = None
    try:
        Aud = await Mp3_Conv(file_path)
    except Exception:
        Aud = None

    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        raise ValueError("تعذر فتح ملف الفيديو.")

    out = None
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 1:
            fps = 25.0
        progress_step = max(1, int(round(fps)))

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration_sec = total_frames / fps if total_frames > 0 else 0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

        ranges = []
        if not isfull and Ranges:
            for rng in Ranges.strip().split():
                if '-' in rng:
                    s_str, e_str = rng.split('-', 1)
                    start_f = int(await get_seconds(s_str) * fps)
                    end_f = int(await get_seconds(e_str) * fps)
                    if end_f >= start_f:
                        ranges.append((start_f, end_f))

        use_gender_filter = (gender_filter in ("male", "female")) and (mivolo_predictor is not None)
        ask_for_all_objects = (gender_filter == "all")

        # =====================================================================
        # المرحلة 1/3: استخراج جميع الـ Objects وتتبّعها وحفظ الأقنعة + القصاصات
        # =====================================================================
        frame_records = {}
        raw_frames_cache = {}        # frame_num -> raw frame for rich multi-object preview
        collected_samples = {}       # track_key -> list of sample dicts
        first_seen_preview = {}      # track_key -> best preview dict for "all" mode
        last_sample_frame = {}       # track_key -> last frame index sampled
        untracked_buckets = []
        next_untracked_id = -1000
        sample_interval_frames = max(1, int(round(fps * SAMPLE_INTERVAL_SEC)))
        max_pool_per_track = max(MAX_SAMPLES_PER_TRACK * 3, 24)
        last_edit_ref = [0.0]

        prev_hist = None
        scene_cut_frames = set()
        scene_epoch = 0

        t_stage1_track = 0.0
        t_stage2_gender = 0.0
        t_stage3_blur = 0.0
        processed_frames_cnt = 0

        ret_num = 0
        pipeline_start = time.perf_counter()

        while True:
            ret, frame = cap.read()
            if not ret:
                break
            ret_num += 1

            cut_now, prev_hist = is_scene_cut(prev_hist, frame)
            if cut_now:
                scene_cut_frames.add(ret_num)
                scene_epoch += 1
                reset_yolo_tracker(model)
                untracked_buckets.clear()

            ispermit = True
            if not isfull:
                ispermit = any(start_f <= ret_num <= end_f for start_f, end_f in ranges)

            if ret_num % progress_step == 0 and duration_sec > 0:
                cur_sec = min(ret_num / fps, duration_sec)
                await safe_edit_text(
                    replied,
                    f"🔍 المرحلة 1/3 (استخراج وتتبع الـ Objects)... `{fmt_clock(cur_sec)}-{fmt_clock(duration_sec)}`",
                    last_edit_ref,
                )

            if not ispermit:
                continue

            processed_frames_cnt += 1
            t0_track = time.perf_counter()
            results = model.track(
                frame,
                persist=not cut_now,
                classes=[0],
                conf=0.25,
                iou=0.45,
                imgsz=512,
                retina_masks=False,
                tracker="bytetrack.yaml",
                verbose=False
            )
            t_stage1_track += time.perf_counter() - t0_track

            if results and results[0].masks is not None:
                masks = results[0].masks.data.cpu().numpy()
                boxes = results[0].boxes
                raw_ids = boxes.id.int().cpu().tolist() if (boxes is not None and boxes.id is not None) else []

                records_this_frame = []
                for idx, m in enumerate(masks):
                    raw_tid = raw_ids[idx] if idx < len(raw_ids) else -1
                    bin_mask = (m > 0.30).astype(np.uint8)
                    is_untracked = raw_tid < 0
                    # ربط المعرف بحقبة المشهد الحالية لتجنب دمج أشخاص من مشاهد مختلفة
                    track_key = (scene_epoch, raw_tid)

                    full_m = None
                    sample = None
                    if use_gender_filter or ask_for_all_objects or is_untracked:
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

                frame_records[ret_num] = records_this_frame
                if len(raw_frames_cache) < 2500:
                    raw_frames_cache[ret_num] = frame.copy()

        # =====================================================================
        # المرحلة 2/3: الفحص وأخذ تأكيد المستخدم لكل Object + إدارة full_blur
        # =====================================================================
        approved_tids = set()
        full_blur_frames = set()
        safety_margin_frames = max(1, int(round(fps * FULL_BLUR_SAFETY_SEC)))
        max_gap_frames = max(2, int(round(fps * 1.0)))

        candidates = []

        if use_gender_filter:
            await safe_edit_text(
                replied,
                f"🧠 المرحلة 2/3 (فحص الجندر لـ {len(collected_samples)} شخص/مسار)...",
                last_edit_ref,
                force=True,
            )
            t0_gender = time.perf_counter()

            for orig_tid, pool in collected_samples.items():
                chron_pool = sorted(pool, key=lambda x: x["frame_num"])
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
                    candidates.append({
                        "track_key": orig_tid,
                        "sample": best_sample,
                        "conf": g_conf,
                        "start_frame": s_f,
                        "end_frame": e_f,
                    })

            collected_samples.clear()

        elif ask_for_all_objects:
            await safe_edit_text(
                replied,
                f"🧠 المرحلة 2/3 (عرض {len(first_seen_preview)} عنصر لتأكيد البلور واحداً تلو الآخر)...",
                last_edit_ref,
                force=True,
            )
            t0_gender = time.perf_counter()

            for obj_key, sample_obj in first_seen_preview.items():
                s_f, e_f = compute_occurrence_segment(
                    frame_records, obj_key, sample_obj["frame_num"], max_gap_frames, scene_cut_frames
                )
                candidates.append({
                    "track_key": obj_key,
                    "sample": sample_obj,
                    "conf": None,
                    "start_frame": s_f,
                    "end_frame": e_f,
                })

            first_seen_preview.clear()
        else:
            t0_gender = time.perf_counter()

        # الفرز التفاعلي مع بلور كامل للشاشة على كامل مدى ظهور العنصر المحدد [cur_start..cur_end]
        idx_cursor = 0
        total_shown = 0
        while idx_cursor < len(candidates):
            total_shown += 1
            remaining_count = len(candidates) - idx_cursor
            cur_cand = candidates[idx_cursor]
            cur_key = cur_cand["track_key"]
            cur_sample = cur_cand["sample"]
            cur_start = cur_cand["start_frame"]
            cur_end = cur_cand["end_frame"]

            start_sec_str = fmt_clock(cur_start / fps)
            end_sec_str = fmt_clock(cur_end / fps)
            disp_id = cur_key[1] if isinstance(cur_key, tuple) else cur_key

            # التحقق من وجود عناصر أخرى مرصودة في القائمة ضمن نفس الفريم لتظليلها بالأخضر
            sample_f_num = cur_sample.get("frame_num")
            known_candidate_keys = {c["track_key"] for c in candidates}
            other_masks = _collect_other_tracked_masks_for_frame(
                frame_records, sample_f_num, cur_key, known_candidate_keys
            )

            base_frame = raw_frames_cache.get(sample_f_num)
            if base_frame is not None and cur_sample.get("mask_2d") is not None:
                preview_to_send = build_object_frame_preview(
                    base_frame,
                    cur_sample["mask_2d"],
                    other_masks=other_masks,
                )
            else:
                preview_to_send = cur_sample.get("preview")

            other_note = (
                f"\n🟢 ملاحظة: توجد عناصر أخرى مرصودة في نفس الفريم مظللة بـ **الأخضر** مع حواف حمراء."
                if other_masks else ""
            )

            if use_gender_filter:
                question = (
                    f"📊 العنصر: `( #{total_shown} | متبقي: {remaining_count} )`\n"
                    f"🟡 **العنصر الحالي هو المظلل بالأصفر** (مع حواف حمراء).\n"
                    f"🔎 ظهر عنصر بنتيجة **{gender_filter}** (ثقة `{cur_cand['conf']:.2f}` عند `{cur_sample['sec']}s`).\n"
                    f"⏱️ مدة وجوده: `{start_sec_str} - {end_sec_str}`{other_note}\n"
                    f"اختر الإجراء المناسب لهذا العنصر:"
                )
            else:
                question = (
                    f"📊 العنصر: `( #{total_shown} | متبقي: {remaining_count} )`\n"
                    f"🟡 **العنصر الحالي هو المظلل بالأصفر** (مع حواف حمراء).\n"
                    f"🎯 عنصر مكتشف (`ID: {disp_id}`) عند الثانية `{cur_sample['sec']}s`.\n"
                    f"⏱️ مدة وجوده: `{start_sec_str} - {end_sec_str}`{other_note}\n"
                    f"اختر الإجراء المناسب لهذا العنصر:"
                )

            decision = await ask_user_object_approval(
                client=client,
                chat_id=chat_id,
                user_id=user_id,
                work_dir=work_dir,
                preview_img=preview_to_send,
                question_text=question,
            )

            if decision == "yes":
                approved_tids.add(cur_key)
                idx_cursor += 1

            elif decision == "full_blur":
                # تغطية كامل مدى ظهور العنصر المحدد من cur_start إلى cur_end بدون تقطّع
                active_start = cur_start
                active_end = cur_end
                full_blur_frames.update(range(active_start, active_end + 1))

                # مراجعة الـ Objects الأخرى التي قد تزامنه في نفس المدة
                new_remaining = []
                for other in candidates[idx_cursor + 1:]:
                    o_key = other["track_key"]
                    o_start = other["start_frame"]
                    o_end = other["end_frame"]

                    overlaps = (o_start <= active_end) and (o_end >= active_start)
                    if not overlaps:
                        new_remaining.append(other)
                        continue

                    if o_end <= active_end:
                        approved_tids.discard(o_key)
                        for f_num, recs in frame_records.items():
                            if active_start <= f_num <= active_end:
                                frame_records[f_num] = [r for r in recs if r[0] != o_key]
                    else:
                        new_start = max(o_start, (active_end + 1) - safety_margin_frames)
                        new_start = min(new_start, o_end)
                        other["start_frame"] = new_start

                        for f_num in list(frame_records.keys()):
                            if active_start <= f_num < new_start:
                                frame_records[f_num] = [
                                    r for r in frame_records[f_num] if r[0] != o_key
                                ]

                        if other["sample"].get("frame_num", 0) < new_start:
                            other["sample"]["frame_num"] = new_start
                            other["sample"]["sec"] = round(new_start / fps, 2)

                        new_remaining.append(other)

                candidates[idx_cursor + 1:] = new_remaining
                idx_cursor += 1

            else:
                idx_cursor += 1

        raw_frames_cache.clear()
        t_stage2_gender = time.perf_counter() - t0_gender

        # =====================================================================
        # المرحلة 3/3: تطبيق البلور الكامل في مدة الـ Object فقط أو البلور الموضعي
        # =====================================================================
        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        fourcc = cv2.VideoWriter_fourcc(*'MJPG')
        out = cv2.VideoWriter(raw_out_path, fourcc, fps, (width, height))
        if not out.isOpened():
            raise RuntimeError("تعذر فتح VideoWriter لكتابة الفيديو المؤقت.")

        pre_roll_frames = max(4, int(round(fps * 0.25)))
        max_hold_frames = max(4, int(round(fps * 0.25)))

        last_alpha = np.zeros((height, width), dtype=np.float32)
        hold_counter = 0
        buffer = []

        def write_buffered_item(item):
            nonlocal t_stage3_blur
            t0 = time.perf_counter()
            buf_f_num, buf_frame, buf_alpha = item
            if buf_frame.shape[1] != width or buf_frame.shape[0] != height:
                buf_frame = cv2.resize(buf_frame, (width, height), interpolation=cv2.INTER_LINEAR)

            if buf_f_num in full_blur_frames:
                blurred_full = apply_full_frame_blur(buf_frame, ksize)
                if blurred_full.shape[1] != width or blurred_full.shape[0] != height:
                    blurred_full = cv2.resize(blurred_full, (width, height), interpolation=cv2.INTER_LINEAR)
                out.write(blurred_full)
                t_stage3_blur += time.perf_counter() - t0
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
            t_stage3_blur += time.perf_counter() - t0

        ret_num = 0
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            ret_num += 1
            if frame.shape[1] != width or frame.shape[0] != height:
                frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)

            if ret_num % progress_step == 0 and duration_sec > 0:
                cur_sec = min(ret_num / fps, duration_sec)
                await safe_edit_text(
                    replied,
                    f"🎬 المرحلة 3/3 (تطبيق البلور)... `{fmt_clock(cur_sec)}-{fmt_clock(duration_sec)}`",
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

        if not os.path.exists(raw_out_path) or os.path.getsize(raw_out_path) == 0:
            raise RuntimeError("فشل إنشاء ملف الفيديو المؤقت أو أنه فارغ.")

        total_pipeline_elapsed = time.perf_counter() - pipeline_start

        if processed_frames_cnt > 0:
            print(
                f"📊 3-Stage Timing over {processed_frames_cnt} frames | "
                f"Stage1(YOLO): {t_stage1_track:.2f}s ({(t_stage1_track/processed_frames_cnt)*1000:.1f}ms/f) | "
                f"Stage2(Approval): {t_stage2_gender:.2f}s | "
                f"Stage3(Blur): {t_stage3_blur:.2f}s ({(t_stage3_blur/processed_frames_cnt)*1000:.1f}ms/f)"
            )

        final_vid = await Vid_Mk(raw_out_path, Aud)
        return final_vid, total_pipeline_elapsed
    finally:
        if cap is not None:
            cap.release()
        if out is not None:
            out.release()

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
        "👋 أهلاً بك في بوت العزل الاحترافي (نظام 3 مراحل).\nاختر درجة البلور المطلوبة:",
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
            "تم الإلغاء والعودة إلى وضع الفيديو الكامل.",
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
        await message.reply_text("✅ تم الحفظ. أرسل الفيديو الآن للمعالجة!")
    elif text == 'Ranges':
        cfg['isfull'] = False
        await message.reply_text(
            "أرسل الآن النطاقات الزمنية في رسالة واحدة مباشرة:\nمثال:\n`00:00-00:49 1:20-1:31`",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("إلغاء")]], resize_keyboard=True)
        )
    elif not cfg['isfull'] and '-' in text:
        cfg['Ranges'] = text
        await message.reply_text(
            "✅ تم حفظ جميع النطاقات بنجاح. أرسل الفيديو الآن!",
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
    replied = await message.reply_text('🚀 جاري تحميل الفيديو ومعالجة النطاقات المحددة بدقة...')

    upload_succeeded = False
    try:
        vid_path = await message.download(file_name=os.path.join(user_dir, ""))
        blurred_vid, blur_inspect_elapsed = await Process_Video_Pro_Segmentation(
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
        time_str = format_elapsed_min_sec(blur_inspect_elapsed)
        await replied.edit_text(
            f"✅ تمت العملية باحترافية تامة!\n⏱️ وقت الفحص والبلور: `{time_str}`"
        )
        await message.reply_video(blurred_vid)
        upload_succeeded = True
    except Exception as e:
        import traceback
        traceback.print_exc()
        await replied.edit_text(f'❌ حدث خطأ: {str(e)}')
    finally:
        if upload_succeeded or not os.path.exists(user_dir):
            await Check_Dir(user_dir)
            if os.path.isdir(Base_Dl_Dir) and not os.listdir(Base_Dl_Dir):
                Cleanup_Work_Dir(Base_Dl_Dir)

def main():
    Cleanup_Work_Dir(Base_Dl_Dir)
    bot.start()
    print("✅ Pro Segmentation Bot (3-Stage Pipeline + Interactive User Approval) is ONLINE!")
    try:
        idle()
    finally:
        bot.stop()
        Cleanup_Work_Dir(Base_Dl_Dir)

if __name__ == '__main__':
    main()
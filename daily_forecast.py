import io
import os
import re
import datetime
import time
import random
import requests

from PIL import Image, ImageFile

from google import genai
from google.genai import types

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload


# ============================================================
# CONFIG
# ============================================================

# Google Drive folder ID: บน GitHub Actions มาจาก Secret ชื่อ DRIVE_FOLDER_ID
# (ถ้ารันบนเครื่องตัวเอง ให้ตั้ง Environment Variable ชื่อเดียวกัน)
FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "").strip()

# บน GitHub Actions ค่าเหล่านี้มาจาก Repository Secrets
# (ดู .github/workflows/daily_forecast.yml) ถ้ารันบนเครื่องตัวเอง
# ให้ตั้ง Environment Variable ชื่อเดียวกัน อย่าเขียน key ลงในไฟล์นี้โดยตรง
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

# รองรับทั้งการรันบน Raspberry Pi และบน Windows อัตโนมัติ
if os.path.exists("/home/pi/token.json"):
    TOKEN_FILE = "/home/pi/token.json"
else:
    TOKEN_FILE = "token.json"

MODEL_NAME = "gemini-3.8-flash"

THAILAND_TZ = datetime.timezone(datetime.timedelta(hours=7))

# โหมดการทำงาน ตัดสินจากเวลาไทยตอนที่โปรแกรมรัน
#   morning = รันช่วงเช้า (เช่น 06:00) -> พยากรณ์สภาพอากาศทั้งวัน
#   evening = รันช่วงเย็น (เช่น 18:00) -> พยากรณ์สภาพอากาศช่วงเช้าของวันพรุ่งนี้
# เวลา 00:00-11:59 = morning, 12:00-23:59 = evening
# (ใช้ช่วงเวลาแทนการเทียบเวลาเป๊ะ เพราะ GitHub Actions อาจเริ่มช้ากว่ากำหนด)
EVENING_START_HOUR = 12

# บังคับโหมดด้วย Environment Variable FORECAST_MODE=morning หรือ evening
# (ค่าอื่น ๆ หรือไม่ตั้ง = auto ตามเวลา)
FORCED_MODE = os.environ.get("FORECAST_MODE", "auto").strip().lower()

# ช่วงเวลาของภาพที่ใช้วิเคราะห์ (เวลาไทย)
#   รอบ 06:00 (morning) -> ภาพ 18:01 ของเมื่อวาน ถึง 05:59:59 ของเช้านี้
#   รอบ 18:00 (evening) -> ภาพ 06:01 ถึง 17:59:59 ของวันนี้
MORNING_WINDOW_START = datetime.time(18, 1, 0)    # ของเมื่อวาน
MORNING_WINDOW_END = datetime.time(5, 59, 59)     # ของวันนี้
EVENING_WINDOW_START = datetime.time(6, 1, 0)     # ของวันนี้
EVENING_WINDOW_END = datetime.time(17, 59, 59)    # ของวันนี้

# ใช้ภาพชั่วโมงละ 1 ชุด (เช่น 01:00, 02:00, 03:00, ...)
# เลือกชุดที่ใกล้เวลาตรงชั่วโมงที่สุด (เช่น 01:00 พอดี) ถ้าไม่มีภาพตรงชั่วโมงจะใช้ภาพที่ใกล้ที่สุด
# แต่ต้องห่างจากเวลาตรงชั่วโมงไม่เกิน HOURLY_TOLERANCE_MINUTES นาที
# ไม่ต้องการใช้ ให้ตั้ง HOURLY_ONLY = False (จะใช้ทุกภาพที่มีในช่วงเวลา)
HOURLY_ONLY = True
HOURLY_TOLERANCE_MINUTES = 30

# จำกัดจำนวนชุดภาพสูงสุดที่ส่งให้ Gemini ต่อครั้ง
# (ถ้าเกินจะเลือกกระจายเท่า ๆ กันตลอดช่วงเวลา)
MAX_TIMESTAMPS = 24

# ไม่เอาภาพที่ timestamp อยู่อนาคต
IGNORE_FUTURE_IMAGES = True

# ขนาดสูงสุดของภาพ Montage (2x2) เพื่อควบคุมขนาด Payload เมื่อส่งแบบ Batch
MAX_MONTAGE_DIMENSION = 1280

# Gemini retry
# None = retry ไม่จำกัด
# 8    = retry สูงสุด 8 ครั้งหลังจากครั้งแรก
MAX_GEMINI_RETRIES = 8
MIN_RETRY_DELAY = 20
MAX_RETRY_DELAY = 300

# Google Drive retry
DRIVE_RETRIES = 3


# ============================================================
# GEMINI CLIENT
# ============================================================

if not GEMINI_API_KEY or GEMINI_API_KEY == "-":
    raise RuntimeError(
        "ยังไม่ได้ตั้ง GEMINI_API_KEY\n"
        "กรุณาใส่ API key ในตัวแปร GEMINI_API_KEY หรือ Environment Variable"
    )

client = genai.Client(api_key=GEMINI_API_KEY)


# ============================================================
# IMAGE SETTINGS
# ============================================================

ImageFile.LOAD_TRUNCATED_IMAGES = False


# ============================================================
# GOOGLE DRIVE AUTHENTICATION
# ============================================================

def authenticate_gdrive():
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError(
            f"ไม่พบไฟล์ {TOKEN_FILE} ในโฟลเดอร์ที่รันโปรแกรม"
        )

    try:
        creds = Credentials.from_authorized_user_file(TOKEN_FILE)
    except Exception as e:
        raise RuntimeError(f"อ่าน {TOKEN_FILE} ไม่สำเร็จ: {e}") from e

    try:
        if creds.expired:
            if not creds.refresh_token:
                raise RuntimeError(
                    "Google token หมดอายุ และไม่มี refresh_token"
                )

            print("Google token หมดอายุ กำลัง refresh...")
            creds.refresh(Request())

            with open(TOKEN_FILE, "w", encoding="utf-8") as token:
                token.write(creds.to_json())
            print("บันทึก Google token ใหม่เรียบร้อยแล้ว")

    except Exception as e:
        raise RuntimeError(
            "Refresh Google token ไม่สำเร็จ\n"
            "ตรวจสอบ token.json หรือทำ OAuth ใหม่\n"
            f"รายละเอียด: {e}"
        ) from e

    try:
        service = build(
            "drive",
            "v3",
            credentials=creds,
            cache_discovery=False,
        )
    except Exception as e:
        raise RuntimeError(
            f"สร้าง Google Drive service ไม่สำเร็จ: {e}"
        ) from e

    return service


# ============================================================
# GEMINI ERROR / RETRY
# ============================================================

def is_retryable_gemini_error(error_text):
    text = error_text.upper()
    retryable_markers = [
        "429",
        "500",
        "502",
        "503",
        "504",
        "UNAVAILABLE",
        "RESOURCE_EXHAUSTED",
        "DEADLINE_EXCEEDED",
        "INTERNAL",
        "TIMEOUT",
        "TIMED OUT",
        "CONNECTION RESET",
        "TEMPORARILY UNAVAILABLE",
    ]
    return any(marker in text for marker in retryable_markers)


def is_daily_quota_exceeded(error_text):
    """
    ตรวจสอบว่าเป็นข้อผิดพลาดโควต้ารายวันเต็มหรือไม่
    หากเต็มจะได้หยุดทันทีโดยไม่เสียเวลารอ Retry
    """
    text_lower = error_text.lower()
    return ("429" in text_lower or "resource_exhausted" in text_lower) and (
        "perday" in text_lower
        or "per day" in text_lower
        or "free_tier_requests" in text_lower
    )


def generate_with_retry(
    contents,
    label="Batch Analysis",
    max_output_tokens=6000,
):
    retry_count = 0

    while True:
        try:
            print(f"\nกำลังส่งคำขอไปยัง Gemini ({MODEL_NAME}): {label}")

            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=contents,
                config=types.GenerateContentConfig(
                    media_resolution=(
                        types.MediaResolution.MEDIA_RESOLUTION_MEDIUM
                    ),
                    thinking_config=types.ThinkingConfig(
                        thinking_level="low"
                    ),
                    max_output_tokens=max_output_tokens,
                ),
            )

            text = getattr(response, "text", None)

            if not text or not text.strip():
                raise RuntimeError(
                    f"Gemini ตอบกลับมาแต่ไม่มีข้อความ สำหรับ {label}"
                )

            print(f"Gemini วิเคราะห์ {label} สำเร็จ")
            return text.strip()

        except Exception as e:
            error_text = str(e)

            # หากโควต้ารายวันเต็ม ให้หยุดทันทีโดยไม่ต้องรอ Retry
            if is_daily_quota_exceeded(error_text):
                raise RuntimeError(
                    f"โควต้าการใช้งานรายวัน (Per Day) ของ {MODEL_NAME} เต็มแล้ว "
                    f"กรุณารอรีเซ็ตโควต้าในวันถัดไป\nรายละเอียด: {error_text}"
                ) from e

            temporary_error = is_retryable_gemini_error(error_text)

            if not temporary_error:
                print("\nGemini พบข้อผิดพลาดที่ไม่ควร retry:")
                print(error_text)
                raise

            retry_count += 1

            if (
                MAX_GEMINI_RETRIES is not None
                and retry_count > MAX_GEMINI_RETRIES
            ):
                raise RuntimeError(
                    f"Gemini ล้มเหลวเกินจำนวน retry ที่กำหนด "
                    f"({MAX_GEMINI_RETRIES} ครั้ง) สำหรับ {label}\n"
                    f"ข้อผิดพลาดล่าสุด: {error_text}"
                ) from e

            # Exponential Backoff + Jitter
            delay = min(
                MIN_RETRY_DELAY * (2 ** (retry_count - 1)),
                MAX_RETRY_DELAY,
            )
            jitter = random.uniform(0, delay * 0.2)
            wait_time = int(delay + jitter)

            print(
                f"\nGemini ยังไม่พร้อมใช้งาน (retry ครั้งที่ {retry_count})"
            )
            print(f"สาเหตุ: {error_text[:500]}")
            print(f"รอ {wait_time} วินาที แล้วจะลองใหม่...")
            time.sleep(wait_time)


# ============================================================
# DRIVE: GET ALL PNG FILES
# ============================================================

def get_drive_images(service):
    query = (
        f"'{FOLDER_ID}' in parents "
        f"and mimeType='image/png' "
        f"and trashed=false"
    )

    results = []
    page_token = None

    try:
        while True:
            response = (
                service.files()
                .list(
                    q=query,
                    fields=(
                        "nextPageToken,"
                        "files(id,name,mimeType,size,modifiedTime)"
                    ),
                    pageToken=page_token,
                    pageSize=1000,
                    orderBy="name",
                )
                .execute(num_retries=DRIVE_RETRIES)
            )

            results.extend(response.get("files", []))
            page_token = response.get("nextPageToken")

            if not page_token:
                break

    except Exception as e:
        raise RuntimeError(
            f"ค้นหาไฟล์ใน Google Drive ไม่สำเร็จ:\n{e}"
        ) from e

    return results


# ============================================================
# PARSE HIMAWARI FILENAME
# ============================================================

def parse_filename(filename):
    pattern = (
        r"^Himawari9_SEA1_"
        r"(\d{8})_(\d{4})_"
        r"(B13|B08|B03|DNC)\.png$"
    )

    match = re.fullmatch(pattern, filename)
    if not match:
        return None

    date_str = match.group(1)
    time_str = match.group(2)
    band = match.group(3)

    try:
        dt_utc = datetime.datetime.strptime(
            date_str + time_str,
            "%Y%m%d%H%M",
        ).replace(tzinfo=datetime.timezone.utc)

        dt_thailand = dt_utc.astimezone(THAILAND_TZ)

        return {
            "datetime_utc": dt_utc,
            "datetime_thailand": dt_thailand,
            "band": band,
            "filename": filename,
        }
    except ValueError:
        return None


# ============================================================
# GROUP COMPLETE TIMESTAMPS
# ============================================================

def get_analysis_window(mode, now_thailand):
    """
    ช่วงเวลา (เวลาไทย) ของภาพที่ใช้วิเคราะห์ในแต่ละโหมด
      - morning (รัน 06:00): 18:01 เมื่อวาน -> 05:59:59 เช้านี้
      - evening (รัน 18:00): 06:01 -> 17:59:59 ของวันนี้
    """
    today = now_thailand.date()

    if mode == "morning":
        start_dt = datetime.datetime.combine(
            today - datetime.timedelta(days=1),
            MORNING_WINDOW_START,
            tzinfo=THAILAND_TZ,
        )
        end_dt = datetime.datetime.combine(
            today,
            MORNING_WINDOW_END,
            tzinfo=THAILAND_TZ,
        )
    else:
        start_dt = datetime.datetime.combine(
            today,
            EVENING_WINDOW_START,
            tzinfo=THAILAND_TZ,
        )
        end_dt = datetime.datetime.combine(
            today,
            EVENING_WINDOW_END,
            tzinfo=THAILAND_TZ,
        )

    # ไม่เอาภาพที่อยู่ในอนาคต
    return start_dt, min(end_dt, now_thailand)


def get_complete_timestamps(files, now_thailand=None, mode=None):
    # B13 (Infrared) และ B08 (Water Vapor) ต้องมีเสมอ
    # B03 / DNC เป็นภาพแสงอาทิตย์ ตอนกลางคืนอาจไม่มี จึงไม่บังคับ
    # (ถ้าไม่มีจะใส่ช่องสีดำแทนตอนสร้าง Montage)
    required_bands = {"B13", "B08"}

    if now_thailand is None:
        now_thailand = datetime.datetime.now(THAILAND_TZ)

    if mode is None:
        mode = detect_mode(now_thailand)

    # หน้าต่างเวลาตามโหมด (รอบเช้าข้ามเที่ยงคืนไปใช้ภาพของเมื่อคืน)
    start_dt, effective_end_dt = get_analysis_window(mode, now_thailand)
    grouped = {}

    for file in files:
        parsed = parse_filename(file.get("name", ""))
        if not parsed:
            continue

        dt_thailand = parsed["datetime_thailand"]

        if not (start_dt <= dt_thailand <= effective_end_dt):
            continue

        if IGNORE_FUTURE_IMAGES and dt_thailand > now_thailand:
            continue

        dt_utc = parsed["datetime_utc"]

        if dt_utc not in grouped:
            grouped[dt_utc] = {}

        grouped[dt_utc][parsed["band"]] = file

    complete = []

    for dt_utc, bands in grouped.items():
        if required_bands.issubset(bands.keys()):
            complete.append(
                {
                    "datetime_utc": dt_utc,
                    "datetime_thailand": dt_utc.astimezone(THAILAND_TZ),
                    "files": bands,
                }
            )

    complete.sort(key=lambda x: x["datetime_utc"])
    return complete


# ============================================================
# PICK ONE IMAGE SET PER HOUR
# ============================================================

def select_hourly_timestamps(timestamps, window_start, window_end):
    """
    เลือกภาพชั่วโมงละ 1 ชุด: สำหรับแต่ละเวลาตรงชั่วโมง (01:00, 02:00, ...)
    ที่อยู่ในช่วงเวลาวิเคราะห์ ให้เลือกชุดภาพที่ใกล้เวลานั้นที่สุด
    ถ้าไม่มีชุดภาพห่างไม่เกิน HOURLY_TOLERANCE_MINUTES นาที จะข้ามชั่วโมงนั้น
    """
    if not timestamps:
        return []

    tolerance = datetime.timedelta(minutes=HOURLY_TOLERANCE_MINUTES)

    mark = window_start.replace(minute=0, second=0, microsecond=0)
    if mark < window_start:
        mark += datetime.timedelta(hours=1)

    selected = {}
    skipped_hours = []

    while mark <= window_end:
        best = min(
            timestamps,
            key=lambda item: (
                abs(item["datetime_thailand"] - mark),
                item["datetime_thailand"],
            ),
        )

        if abs(best["datetime_thailand"] - mark) <= tolerance:
            selected[best["datetime_utc"]] = best
        else:
            skipped_hours.append(mark.strftime("%H:%M"))

        mark += datetime.timedelta(hours=1)

    if skipped_hours:
        print(
            "ไม่มีภาพใกล้เวลาตรงชั่วโมงเหล่านี้ (ข้าม): "
            + ", ".join(skipped_hours)
        )

    return sorted(selected.values(), key=lambda item: item["datetime_utc"])


# ============================================================
# DOWNLOAD IMAGE
# ============================================================

def download_image(service, file_id, file_name=""):
    if not file_id:
        raise ValueError(f"ไม่มี file ID สำหรับ {file_name}")

    try:
        request = service.files().get_media(fileId=file_id)
        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, request)

        done = False
        while not done:
            status, done = downloader.next_chunk(num_retries=DRIVE_RETRIES)
            if status:
                progress = int(status.progress() * 100)
                print(
                    f"\rดาวน์โหลด {file_name}: {progress}%",
                    end="",
                )

        print()
        buffer.seek(0)

        try:
            with Image.open(buffer) as image:
                image.load()
                return image.convert("RGB")
        except Exception as e:
            raise RuntimeError(
                f"ไฟล์ภาพ {file_name} เสีย หรือ PIL อ่านไม่ได้: {e}"
            ) from e

    except Exception as e:
        raise RuntimeError(
            f"ดาวน์โหลดไฟล์ {file_name} จาก Drive ไม่สำเร็จ: {e}"
        ) from e


# ============================================================
# CREATE 2x2 MONTAGE
# ============================================================

def create_montage(service, timestamp_data):
    bands = timestamp_data["files"]
    images = {}

    for band in ["B13", "B08", "B03", "DNC"]:
        if band not in bands:
            # ไม่มีภาพช่องนี้ในเวลานี้ (เช่น B03/DNC ตอนกลางคืน)
            print(f"ไม่มีภาพ {band} ในเวลานี้ ใช้ช่องสีดำแทน")
            continue

        file_id = bands[band]["id"]
        file_name = bands[band]["name"]

        print(f"ดาวน์โหลด {band}: {file_name}")
        images[band] = download_image(service, file_id, file_name)

    width, height = images["B13"].size

    if width <= 0 or height <= 0:
        raise RuntimeError("ขนาดภาพ B13 ไม่ถูกต้อง")

    for band in ["B13", "B08", "B03", "DNC"]:
        if band not in images:
            images[band] = Image.new("RGB", (width, height), "black")
        elif images[band].size != (width, height):
            images[band] = images[band].resize(
                (width, height),
                Image.Resampling.LANCZOS,
            )

    montage = Image.new("RGB", (width * 2, height * 2), "black")

    # B13 | B08
    montage.paste(images["B13"], (0, 0))
    montage.paste(images["B08"], (width, 0))

    # B03 | DNC
    montage.paste(images["B03"], (0, height))
    montage.paste(images["DNC"], (width, height))

    # ย่อขนาดภาพรวมไม่ให้ใหญ่เกินไปเมื่อส่งหลายรูปใน Batch เดียว
    if max(montage.size) > MAX_MONTAGE_DIMENSION:
        montage.thumbnail(
            (MAX_MONTAGE_DIMENSION, MAX_MONTAGE_DIMENSION),
            Image.Resampling.LANCZOS,
        )

    output = io.BytesIO()
    montage.save(
        output,
        format="JPEG",
        quality=85,
        optimize=True,
    )
    output.seek(0)
    return output.getvalue()


# ============================================================
# CREATE GEMINI CONTENT
# ============================================================

def make_image_content(montage_bytes, timestamp_data):
    dt = timestamp_data["datetime_thailand"]
    timestamp_text = dt.strftime("%d/%m/%Y %H:%M")

    return (
        types.Part.from_bytes(
            data=montage_bytes,
            mime_type="image/jpeg",
        ),
        timestamp_text,
    )


# ============================================================
# MODE (MORNING / EVENING) - DECIDED BY THAILAND TIME AT RUN
# ============================================================

MODE_TITLES = {
    "morning": "รอบเช้า: พยากรณ์สภาพอากาศตลอดทั้งวัน",
    "evening": "รอบเย็น: พยากรณ์สภาพอากาศช่วงเช้าของวันพรุ่งนี้",
}


def detect_mode(now_thailand):
    """
    ตรวจเวลาไทยตอนที่โปรแกรมรัน เพื่อเลือกว่าจะพยากรณ์อะไร
      - 00:00-11:59 -> "morning" (เช่นรอบ 06:00): พยากรณ์ทั้งวัน
      - 12:00-23:59 -> "evening" (เช่นรอบ 18:00): พยากรณ์ช่วงเช้าวันพรุ่งนี้
    ถ้าตั้ง FORECAST_MODE=morning/evening จะใช้ค่านั้นแทน (ไว้ทดสอบ)
    """
    if FORCED_MODE in ("morning", "evening"):
        return FORCED_MODE

    if now_thailand.hour < EVENING_START_HOUR:
        return "morning"

    return "evening"


def period_label(hour):
    if 6 <= hour < 12:
        return "ช่วงเช้า"
    if 12 <= hour < 18:
        return "ช่วงบ่าย"
    if 18 <= hour < 24:
        return "ช่วงค่ำ"
    return "ช่วงดึกถึงรุ่งเช้า"


def limit_timestamps(timestamps, max_count=MAX_TIMESTAMPS):
    """
    ถ้ามีชุดภาพมากกว่า max_count ให้เลือกกระจายเท่า ๆ กัน
    โดยคงภาพแรกและภาพล่าสุดไว้เสมอ
    """
    if len(timestamps) <= max_count:
        return timestamps

    step = (len(timestamps) - 1) / (max_count - 1)
    indexes = sorted({round(i * step) for i in range(max_count)})
    return [timestamps[i] for i in indexes]


# ============================================================
# PROMPTS (THAI)
# ============================================================

COMMON_RULES = """
ข้อกำหนดสำคัญ:
- ใช้ข้อมูลจากภาพดาวเทียมที่ส่งให้เท่านั้นเป็นหลัก
- อย่าอ้างว่าภาพดาวเทียมสามารถวัดความเร็วลมที่พื้นดินได้โดยตรง (หากกล่าวถึงลม ให้กล่าวเฉพาะทิศทางการเคลื่อนที่ของกลุ่มเมฆ)
- ห้ามสรุปว่าฝนจะตกแน่นอนจากภาพดาวเทียมเพียงอย่างเดียว ให้ใช้คำว่า "มีแนวโน้ม", "มีโอกาส", หรือ "ประเมินได้ว่า"
- อย่าสมมติว่ากรุงเทพมหานครอยู่ด้านซ้ายหรือขวาของภาพ ให้พิจารณาจากพิกัดภูมิศาสตร์จริงของประเทศไทยและอ่าวไทย
- แยกสิ่งที่ "เห็นจากภาพ" ออกจาก "การคาดการณ์" อย่างชัดเจน หากหลักฐานไม่ชัดให้ระบุว่าไม่สามารถยืนยันได้
- การพยากรณ์เป็นการประเมินจากแนวโน้มในภาพดาวเทียมเท่านั้น ไม่ใช่ผลจากแบบจำลองอุตุนิยมวิทยา
- ตอบเป็นภาษาไทยที่อ่านเข้าใจง่ายสำหรับรายงานประจำวัน และไม่ต้องใช้สัญลักษณ์ Markdown เช่น # หรือ *
"""


def build_intro_prompt(mode, now, total_count, first_dt, last_dt):
    now_text = now.strftime("%d/%m/%Y %H:%M")
    range_text = (
        f"{first_dt.strftime('%d/%m/%Y %H:%M')} ถึง "
        f"{last_dt.strftime('%d/%m/%Y %H:%M')}"
    )

    cadence_text = " ชั่วโมงละ 1 ชุด" if HOURLY_ONLY else ""

    if mode == "morning":
        task_text = (
            "งานของคุณในรอบนี้คือ \"พยากรณ์สภาพอากาศตลอดทั้งวันนี้\" "
            "ตั้งแต่เช้า บ่าย เย็น จนถึงค่ำ "
            "โดยใช้ภาพดาวเทียมช่วง 18:01 ของเมื่อวานถึง 05:59 ของเช้านี้ (เวลาประเทศไทย) เป็นหลักฐาน"
        )
    else:
        task_text = (
            "งานของคุณในรอบนี้คือ \"พยากรณ์สภาพอากาศช่วงเช้าของวันพรุ่งนี้\" "
            "โดยใช้ภาพดาวเทียมของวันนี้ช่วง 06:01 ถึง 17:59 (เวลาประเทศไทย) เป็นหลักฐาน "
            "เพื่อประเมินว่าระบบเมฆจะเปลี่ยนแปลงไปอย่างไรในเช้าวันถัดไป"
        )

    return f"""
คุณเป็นผู้เชี่ยวชาญด้านการวิเคราะห์ภาพดาวเทียมและนักวิเคราะห์สภาพอากาศของประเทศไทย
กำลังวิเคราะห์ภาพดาวเทียม Himawari-9 บริเวณ Southeast Asia (จำนวนรวม {total_count} ชุดเวลา)

เวลาปัจจุบันของประเทศไทยตอนที่รันรายงานนี้: {now_text} น.
ภาพที่ส่งให้ครอบคลุมช่วงเวลาไทย: {range_text}
{task_text}

ภาพแต่ละชุดเป็นภาพ Montage 2x2 ประกอบด้วย 4 ช่องสัญญาณ:
- บนซ้าย: B13 = Infrared (ดูความสูงและอุณหภูมิยอดเมฆ)
- บนขวา: B08 = Water Vapor (ดูความชื้นในชั้นบรรยากาศ)
- ล่างซ้าย: B03 = Visible (ดูความหนาแน่นและการสะท้อนแสงของเมฆ)
- ล่างขวา: DNC = Day Natural Color (สีผสมธรรมชาติ)
หมายเหตุ: ภาพที่ถ่ายช่วงกลางคืน ช่อง B03 และ DNC จะมืดหรือใช้วิเคราะห์ไม่ได้ ให้ใช้ B13 และ B08 เป็นหลัก
หากช่องใดเป็นสีดำล้วน แปลว่าไม่มีข้อมูลของช่องนั้นในเวลานั้น ห้ามตีความว่าเป็นท้องฟ้าโปร่งหรือไม่มีเมฆ

ด้านล่างนี้คือชุดภาพเรียงตามลำดับเวลา{cadence_text} (เวลาประเทศไทย):
"""


def build_instruction_prompt(mode, now, total_count):
    today_text = now.strftime("%d/%m/%Y")
    tomorrow_text = (now + datetime.timedelta(days=1)).strftime("%d/%m/%Y")

    if mode == "morning":
        body = f"""
จากภาพถ่ายดาวเทียมทั้งหมดข้างต้น ({total_count} ชุดเวลา) โปรดวิเคราะห์เปรียบเทียบตามลำดับเวลา แล้วจัดทำรายงานพยากรณ์สภาพอากาศตลอดทั้งวันของวันที่ {today_text} โดยแบ่งเนื้อหาออกเป็น 3 ส่วนดังนี้:

ส่วนที่ 1: สิ่งที่เห็นจากภาพดาวเทียม (ภาพตั้งแต่ 18:01 เมื่อวาน ถึง 05:59 เช้านี้)
- การกระจายตัวของเมฆโดยรวมในประเทศไทยและอ่าวไทย
- ทิศทางการเคลื่อนที่ของกลุ่มเมฆ การก่อตัวหรือสลายตัวตามลำดับเวลา
- ระบบเมฆสำคัญที่อาจส่งผลต่อประเทศไทยในวันนี้

ส่วนที่ 2: พยากรณ์สภาพอากาศตลอดทั้งวันนี้ แบ่งตามช่วงเวลา
1. ช่วงเช้า (06:00-11:59)
2. ช่วงบ่าย (12:00-17:59)
3. ช่วงเย็นถึงค่ำ (18:00-23:59)
ในแต่ละช่วงให้ระบุ ปริมาณเมฆและแนวโน้มโอกาสเกิดฝนโดยรวมของประเทศไทย รวมถึงสภาพเมฆและแนวโน้มโอกาสเกิดฝนในพื้นที่กรุงเทพมหานคร

ส่วนที่ 3: สรุปและข้อควรระวัง
1. สภาพอากาศโดยรวมของประเทศไทยวันนี้ (สรุปสั้น ๆ พร้อมจำนวนภาพที่วิเคราะห์ทั้งหมด {total_count} ชุดเวลา)
2. กรุงเทพมหานคร: ช่วงเวลาที่ควรเฝ้าระวังฝน หากมีหลักฐานจากภาพ
3. ระดับความมั่นใจของการวิเคราะห์
"""
    else:
        body = f"""
จากภาพถ่ายดาวเทียมทั้งหมดข้างต้น ({total_count} ชุดเวลา) โปรดวิเคราะห์เปรียบเทียบตามลำดับเวลา แล้วจัดทำรายงานพยากรณ์สภาพอากาศช่วงเช้าของวันพรุ่งนี้ (วันที่ {tomorrow_text} ประมาณ 06:00-11:59) โดยแบ่งเนื้อหาออกเป็น 3 ส่วนดังนี้:

ส่วนที่ 1: สิ่งที่เห็นจากภาพดาวเทียมของวันนี้ (ภาพ 06:01-17:59)
- ช่วงเช้า: สภาพและการกระจายตัวของเมฆในประเทศไทย
- ช่วงบ่าย ถึงเย็น: การเปลี่ยนแปลงของกลุ่มเมฆเทียบกับช่วงเช้า และการก่อตัวของเมฆในแนวดิ่ง
- ทิศทางการเคลื่อนที่ของกลุ่มเมฆและระบบเมฆที่สำคัญ

ส่วนที่ 2: พยากรณ์สภาพอากาศช่วงเช้าของวันพรุ่งนี้ ({tomorrow_text})
- ภาพรวมของประเทศไทย: ปริมาณเมฆและแนวโน้มโอกาสเกิดฝนช่วงเช้า
- กรุงเทพมหานคร: สภาพเมฆ แนวโน้มโอกาสเกิดฝน และช่วงเวลาที่ควรเฝ้าระวัง หากมีหลักฐานจากภาพ
- อธิบายว่าประเมินจากแนวโน้มใดในภาพ โดยสมมติว่าแนวโน้มนั้นยังคงต่อเนื่องข้ามคืน

ส่วนที่ 3: สรุปและข้อควรระวัง
1. สรุปแนวโน้มช่วงเช้าวันพรุ่งนี้สั้น ๆ (พร้อมจำนวนภาพที่วิเคราะห์ทั้งหมด {total_count} ชุดเวลา)
2. ระดับความมั่นใจของการวิเคราะห์
"""

    return body + COMMON_RULES


# ============================================================
# SINGLE BATCH ANALYSIS (ALL IMAGES + FINAL REPORT)
# ============================================================

def analyze_images_batched(service, timestamps, mode, now):
    """
    ส่งภาพทั้งหมดให้ Gemini วิเคราะห์และสรุปรายงานในการเรียก API เพียง 1 ครั้ง
    เพื่อประหยัดโควต้า โดยคำสั่ง (prompt) จะเปลี่ยนตามโหมดที่ตรวจจากเวลารัน
    """
    total_count = len(timestamps)

    contents = [
        build_intro_prompt(
            mode=mode,
            now=now,
            total_count=total_count,
            first_dt=timestamps[0]["datetime_thailand"],
            last_dt=timestamps[-1]["datetime_thailand"],
        )
    ]

    for idx, item in enumerate(timestamps, start=1):
        dt = item["datetime_thailand"]
        print(
            f"เตรียม montage {idx}/{total_count} "
            f"({dt.strftime('%d/%m %H:%M')})"
        )

        montage_bytes = create_montage(service, item)
        part, timestamp_text = make_image_content(montage_bytes, item)

        contents.append(
            f"\n[{period_label(dt.hour)}] ภาพวันที่/เวลาไทย: {timestamp_text}"
        )
        contents.append(part)

    contents.append(
        build_instruction_prompt(
            mode=mode,
            now=now,
            total_count=total_count,
        )
    )

    return generate_with_retry(
        contents=contents,
        label=f"{MODE_TITLES[mode]} (Single Batch)",
        max_output_tokens=6000,
    )


# ============================================================
# SEND REPORT TO DISCORD
# ============================================================

def send_to_discord(full_text, mode, now):
    if not DISCORD_WEBHOOK_URL or DISCORD_WEBHOOK_URL == "-":
        raise RuntimeError("ยังไม่ได้ตั้ง DISCORD_WEBHOOK_URL")

    if not full_text or not full_text.strip():
        raise ValueError("รายงานว่าง ไม่ส่ง Discord")

    today_str = now.strftime("%Y-%m-%d")
    date_text = now.strftime("%d/%m/%Y")
    filename = f"forecast_{today_str}_{mode}.txt"

    if mode == "morning":
        headline = (
            f"🌅 **พยากรณ์อากาศตลอดทั้งวันที่ {date_text}** "
            f"(วิเคราะห์จากภาพดาวเทียม Himawari-9 รอบเช้า)"
        )
    else:
        tomorrow_text = (now + datetime.timedelta(days=1)).strftime("%d/%m/%Y")
        headline = (
            f"🌇 **พยากรณ์อากาศช่วงเช้าวันที่ {tomorrow_text}** "
            f"(วิเคราะห์จากภาพดาวเทียม Himawari-9 รอบเย็นของวันที่ {date_text})"
        )

    payload = {
        "content": (
            f"{headline}\n"
            f"(ดูรายละเอียดการวิเคราะห์ฉบับเต็มได้ในไฟล์แนบด้านล่างครับ)"
        )
    }

    text_bytes = io.BytesIO(full_text.encode("utf-8"))

    files = {
        "file": (
            filename,
            text_bytes,
            "text/plain; charset=utf-8",
        )
    }

    try:
        response = requests.post(
            DISCORD_WEBHOOK_URL,
            data=payload,
            files=files,
            timeout=60,
        )
    except requests.RequestException as e:
        raise RuntimeError(f"เชื่อมต่อ Discord ไม่สำเร็จ: {e}") from e

    if response.status_code not in (200, 204):
        raise RuntimeError(
            f"Discord error: {response.status_code}\n{response.text[:1000]}"
        )

    print("\nส่งรายงานไป Discord สำเร็จ")
    print(f"ไฟล์: {filename}")


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 60)
    print("Himawari-9 AI Weather Analysis (Single-Batch Mode)")
    print("=" * 60)

    now = datetime.datetime.now(THAILAND_TZ)
    print(
        "เวลาปัจจุบันประเทศไทย:",
        now.strftime("%d/%m/%Y %H:%M:%S"),
    )

    # --------------------------------------------------------
    # Check the time -> choose mode
    # --------------------------------------------------------
    mode = detect_mode(now)
    print(f"โหมดการทำงาน: {MODE_TITLES[mode]}")

    if not FOLDER_ID:
        raise RuntimeError(
            "ยังไม่ได้ตั้ง DRIVE_FOLDER_ID (เพิ่มเป็น GitHub Secret)"
        )

    # --------------------------------------------------------
    # Google Drive
    # --------------------------------------------------------
    print("\nกำลังเชื่อมต่อ Google Drive...")
    service = authenticate_gdrive()
    print("เชื่อมต่อ Google Drive สำเร็จ")

    # --------------------------------------------------------
    # Get images
    # --------------------------------------------------------
    print("\nกำลังค้นหาภาพ PNG ใน Google Drive...")
    files = get_drive_images(service)
    print(f"พบไฟล์ PNG ทั้งหมด: {len(files)}")

    if not files:
        # ให้ล้มเหลวชัดเจน เพื่อให้ GitHub Actions แจ้งเตือน
        raise RuntimeError("ไม่พบ PNG ในโฟลเดอร์ที่กำหนด")

    # --------------------------------------------------------
    # Complete timestamps in the analysis window
    # --------------------------------------------------------
    timestamps = get_complete_timestamps(files, now_thailand=now, mode=mode)

    if not timestamps:
        window_start, window_end = get_analysis_window(mode, now)
        raise RuntimeError(
            "ไม่พบชุดภาพที่ใช้วิเคราะห์ได้ (ต้องมีอย่างน้อย B13 และ B08) "
            f"ในช่วง {window_start.strftime('%d/%m/%Y %H:%M')} - "
            f"{window_end.strftime('%d/%m/%Y %H:%M')} (เวลาไทย)"
        )

    print(f"\nพบชุดภาพสมบูรณ์: {len(timestamps)} timestamps")

    # ใช้ภาพชั่วโมงละ 1 ชุด (01:00, 02:00, ...)
    if HOURLY_ONLY:
        window_start, window_end = get_analysis_window(mode, now)
        timestamps = select_hourly_timestamps(
            timestamps, window_start, window_end
        )
        print(f"เลือกชั่วโมงละ 1 ชุด: เหลือ {len(timestamps)} timestamps")

        if not timestamps:
            raise RuntimeError(
                "ไม่มีชุดภาพที่ใกล้เวลาตรงชั่วโมงเลย "
                f"(ยอมรับห่างไม่เกิน {HOURLY_TOLERANCE_MINUTES} นาที) "
                f"ในช่วง {window_start.strftime('%d/%m/%Y %H:%M')} - "
                f"{window_end.strftime('%d/%m/%Y %H:%M')} (เวลาไทย)"
            )

    timestamps = limit_timestamps(timestamps)
    print(f"ใช้วิเคราะห์: {len(timestamps)} timestamps")
    for item in timestamps:
        print(item["datetime_thailand"].strftime("%d/%m/%Y %H:%M"))

    # --------------------------------------------------------
    # Single-Batch Analyze & Generate Final Report
    # --------------------------------------------------------
    print("\n==========================================")
    print("กำลังเตรียมภาพทั้งหมดและส่งให้ Gemini วิเคราะห์ในคำสั่งเดียว (Batch)...")

    final_report = analyze_images_batched(
        service=service,
        timestamps=timestamps,
        mode=mode,
        now=now,
    )

    # --------------------------------------------------------
    # Send Discord
    # --------------------------------------------------------
    print("\nกำลังส่งรายงานไป Discord...")
    send_to_discord(final_report, mode=mode, now=now)

    print("\n==========================================")
    print("เสร็จสิ้น")
    print("โปรแกรมจะจบการทำงาน")
    print("ไฟล์ PNG ยังคงอยู่ใน Google Drive")
    print("รายงาน TXT ถูกส่งไป Discord แล้ว")
    print("=" * 60)


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nผู้ใช้หยุดโปรแกรม")
    except Exception as e:
        print("\nเกิดข้อผิดพลาด:")
        print(str(e))
        raise

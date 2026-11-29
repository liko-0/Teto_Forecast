import os
import re
import sys
import requests
from io import BytesIO
from datetime import datetime, timezone, timedelta

from PIL import Image

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


# ============================================================
# CONFIGURATION
# ============================================================

TOKEN_FILE = "token.json"

# Google Drive folder
FOLDER_ID = "1MfEQ8_b-a1hm-BfocFytSekw-kES5n_Z"

# JMA Southeast Asia 1
JMA_INDEX_URL = (
    "https://www.data.jma.go.jp/mscweb/data/himawari/list_se1.html"
)

JMA_IMAGE_BASE = (
    "https://www.data.jma.go.jp/mscweb/data/himawari/img/se1/"
)

# ภาพที่ต้องการ
IMAGE_TYPES = [
    "B13",
    "B08",
    "B03",
    "DNC"
]

# ไม่จำกัดช่วงเวลาอีกต่อไป: GitHub Actions เรียกสคริปต์นี้ทุก 30 นาที
# ตลอด 24 ชั่วโมง (ดู .github/workflows/himawari.yml)

# ภาพที่ต้องมีเสมอ (Infrared / Water Vapor ใช้ได้ทั้งกลางวันและกลางคืน)
REQUIRED_TYPES = ["B13", "B08"]

# ภาพที่ใช้แสงอาทิตย์ (Visible / Natural Color) ตอนกลางคืนอาจไม่มีหรือมืดสนิท
# ถ้าเวลานั้นผ่านไปเกินกี่นาทีแล้ว JMA ยังไม่มีภาพเหล่านี้ จะถือว่าไม่มี
# และอัปโหลดเท่าที่มี (B13 + B08) แทนการรอให้ครบ 4 ภาพไปเรื่อย ๆ
OPTIONAL_TYPES = ["B03", "DNC"]
OPTIONAL_GRACE_MINUTES = 20

# เวลารอความปลอดภัยให้ JMA มีไฟล์
SAFETY_DELAY_MINUTES = 2

# โฟลเดอร์ชั่วคราว
TEMP_DIR = "temp_himawari"

os.makedirs(TEMP_DIR, exist_ok=True)


# ============================================================
# TIMEZONE - THAILAND UTC+7
# ============================================================

THAILAND_TZ = timezone(timedelta(hours=7))


# ============================================================
# GOOGLE DRIVE
# ============================================================

SCOPES = [
    "https://www.googleapis.com/auth/drive"
]

TOKEN_FILE = "token.json"
CREDENTIALS_FILE = "credentials.json"


def connect_drive():
    creds = None

    try:
        # โหลด token เดิมโดยไม่ส่ง SCOPES ซ้ำ เพื่อป้องกัน invalid_scope ตอน refresh
        if os.path.exists(TOKEN_FILE):
            creds = Credentials.from_authorized_user_file(
                TOKEN_FILE,
            )
        else:
            raise FileNotFoundError(
                f"Token file not found: {TOKEN_FILE} (Run login_helper.py first)"
            )

        # รีเฟรช token อัตโนมัติเมื่อหมดอายุ
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())

            with open(TOKEN_FILE, "w", encoding="utf-8") as token:
                token.write(creds.to_json())

            print("Google OAuth token refreshed automatically.")

        if not creds.valid:
            raise RuntimeError(
                "Token is invalid. Please run login_helper.py to sign in again."
            )

        return build(
            "drive",
            "v3",
            credentials=creds,
            cache_discovery=False,
        )

    except Exception as e:
        raise RuntimeError(
            f"Could not load or refresh Google OAuth token: {e}"
        ) from e


drive = None
# ============================================================
# GET JMA IMAGE LIST
# ============================================================

def get_jma_available_images():

    headers = {
        "User-Agent": "Mozilla/5.0",
        "Cache-Control": "no-cache"
    }

    response = requests.get(
        JMA_INDEX_URL,
        headers=headers,
        timeout=30
    )

    response.raise_for_status()

    html = response.text

    available = {
        "B13": set(),
        "B08": set(),
        "B03": set(),
        "DNC": set()
    }

    pattern = r"se1_(b13|b08|b03|dnc)_(\d{4})\.jpg"

    matches = re.findall(
        pattern,
        html,
        re.IGNORECASE
    )

    for image_type, hhmm in matches:

        image_type = image_type.upper()

        if image_type in available:
            available[image_type].add(hhmm)

    return available


# ============================================================
# FIND LATEST COMPLETE TIME
# ============================================================

def find_latest_complete_time(available):
    """
    หาเวลาล่าสุดที่ "พร้อมอัปโหลด"
      - ต้องมี B13 และ B08 เสมอ
      - ถ้ามี B03 และ DNC ครบด้วย -> พร้อมทันที (ช่วงกลางวัน)
      - ถ้าไม่มี B03/DNC (เช่นกลางคืน) -> รอให้เวลานั้นผ่านไปเกิน
        OPTIONAL_GRACE_MINUTES ก่อน แล้วจึงถือว่า JMA ไม่มีภาพเหล่านี้จริง ๆ
        และอัปโหลดเท่าที่มี
    วิธีนี้ใช้ได้ทั้งกรณีที่ JMA ออกภาพ B03/DNC ตอนกลางคืนและไม่ออก
    """

    required_times = set.intersection(
        *(available[t] for t in REQUIRED_TYPES)
    )

    if not required_times:
        return None

    now_utc = datetime.now(timezone.utc)

    safe_time = now_utc - timedelta(
        minutes=SAFETY_DELAY_MINUTES
    )

    ready_times = []

    for hhmm in required_times:

        hour = int(hhmm[:2])
        minute = int(hhmm[2:])

        image_time = safe_time.replace(
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0
        )

        if image_time > safe_time:
            continue

        has_optional = all(
            hhmm in available[t] for t in OPTIONAL_TYPES
        )

        age_minutes = (
            safe_time - image_time
        ).total_seconds() / 60

        if has_optional or age_minutes >= OPTIONAL_GRACE_MINUTES:
            ready_times.append(hhmm)

    if not ready_times:
        return None

    return max(ready_times)


# ============================================================
# CHECK FILE ON GOOGLE DRIVE
# ============================================================

def file_exists_on_drive(filename):

    query = (
        f"name = '{filename}' "
        f"and '{FOLDER_ID}' in parents "
        f"and trashed = false"
    )

    result = drive.files().list(
        q=query,
        spaces="drive",
        fields="files(id,name)",
        pageSize=10
    ).execute()

    return len(result.get("files", [])) > 0


# ============================================================
# DOWNLOAD JMA IMAGE AND CONVERT TO PNG
# ============================================================

def download_and_convert_to_png(
    image_type,
    hhmm,
    date_string
):

    image_code = image_type.lower()

    filename_jpg = (
        f"se1_{image_code}_{hhmm}.jpg"
    )

    url = JMA_IMAGE_BASE + filename_jpg

    print(f"Downloading: {url}")

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    response = requests.get(
        url,
        headers=headers,
        timeout=60
    )

    response.raise_for_status()

    image = Image.open(
        BytesIO(response.content)
    )

    image = image.convert("RGB")

    filename_png = (
        f"Himawari9_SEA1_"
        f"{date_string}_"
        f"{hhmm}_"
        f"{image_type}.png"
    )

    local_path = os.path.join(
        TEMP_DIR,
        filename_png
    )

    image.save(
        local_path,
        format="PNG",
        optimize=True
    )

    return local_path, filename_png


# ============================================================
# UPLOAD TO GOOGLE DRIVE
# ============================================================

def upload_to_drive(local_path, filename):

    if file_exists_on_drive(filename):

        print(
            f"Already exists on Drive: {filename}"
        )

        return

    metadata = {
        "name": filename,
        "parents": [FOLDER_ID]
    }

    media = MediaFileUpload(
        local_path,
        mimetype="image/png",
        resumable=True
    )

    uploaded = drive.files().create(
        body=metadata,
        media_body=media,
        fields="id,name"
    ).execute()

    print(
        f"Uploaded: {uploaded['name']}"
    )


# ============================================================
# PROCESS IMAGES
# ============================================================

def process_latest_images():

    print("\n======================================")
    print("Checking JMA Himawari-9 images...")
    print("======================================")

    available = get_jma_available_images()

    latest_time = find_latest_complete_time(
        available
    )

    if latest_time is None:

        print(
            "No complete image set available."
        )

        # ยังไม่มีชุดภาพใหม่จาก JMA ไม่ถือว่าเป็นข้อผิดพลาด
        return True

    now_utc = datetime.now(timezone.utc)

    date_string = now_utc.strftime(
        "%Y%m%d"
    )

    print(
        f"Latest complete time: "
        f"{date_string} {latest_time} UTC"
    )

    all_ok = True

    for image_type in IMAGE_TYPES:

        # JMA ไม่มีภาพนี้ของเวลานี้ (เช่น B03/DNC ตอนกลางคืน) -> ข้าม
        if latest_time not in available[image_type]:

            print(
                f"Not published by JMA for {latest_time} UTC, "
                f"skipped: {image_type}"
            )

            continue

        filename = (
            f"Himawari9_SEA1_"
            f"{date_string}_"
            f"{latest_time}_"
            f"{image_type}.png"
        )

        if file_exists_on_drive(filename):

            print(
                f"Already uploaded: {filename}"
            )

            continue

        try:

            local_path, filename = (
                download_and_convert_to_png(
                    image_type,
                    latest_time,
                    date_string
                )
            )

            upload_to_drive(
                local_path,
                filename
            )

            # ลบไฟล์ชั่วคราว
            if os.path.exists(local_path):
                os.remove(local_path)

        except Exception as e:

            all_ok = False

            print(
                f"ERROR {image_type}: {e}"
            )

    print("\nFinished.")

    return all_ok


# ============================================================
# RUN ONCE
# ============================================================

if __name__ == "__main__":
    now_th = datetime.now(THAILAND_TZ)

    print("==========================================")
    print(" Himawari-9 Image Downloader")
    print(" JMA Southeast Asia 1")
    print(" One-shot mode (GitHub Actions, every 30 minutes)")
    print("==========================================")

    print(
        f"Current Thailand time: "
        f"{now_th.strftime('%Y-%m-%d %H:%M:%S')}"
    )

    try:
        drive = connect_drive()
        success = process_latest_images()
    except Exception as e:
        print(f"ERROR: {e}")
        success = False

    print("\nProgram finished.")

    # exit code 1 ทำให้ GitHub Actions แสดงว่า run นี้ล้มเหลว (และแจ้งเตือนทางอีเมล)
    # แทนที่จะขึ้นสีเขียวทั้งที่อัปโหลดไม่สำเร็จ
    sys.exit(0 if success else 1)

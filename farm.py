import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

GAME_URL = "https://onemorefloorplay.com/"


def _parse_int_env(name: str, default: str) -> int:
    raw = os.environ.get(name, default).strip(" \t\r\n`'\"")
    return max(0, int(raw or default))


# ตั้งเวลาเปิดเกมทิ้งไว้ต่อรอบ (วินาที) ค่าเริ่มต้น 300 = 5 นาที
STAY_SECONDS = _parse_int_env("STAY_SECONDS", "300")
# แคปหน้าจอส่งเข้า Telegram ทุกๆ กี่วินาที (3600 = 1 ชั่วโมง, 0 = เฉพาะตอนเริ่มและตอนจบ)
SCREENSHOT_INTERVAL = _parse_int_env("SCREENSHOT_INTERVAL", "3600")
ACCOUNT_NAME = os.environ.get("ACCOUNT_NAME", "acc")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_ENABLED = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)

HELP_TEXT = (
    f"[{ACCOUNT_NAME}] คำสั่งที่ใช้ได้ระหว่างฟาร์ม:\n"
    "/ss - ขอภาพหน้าจอล่าสุดทันที\n"
    "/status - ดูเวลาที่เปิดไปแล้ว / เวลาที่เหลือ\n"
    "/stop - จบรอบนี้ก่อนกำหนด (รอ auto-save แล้วส่งรูปจบ)\n"
    "/help - แสดงคำสั่งทั้งหมด"
)


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} ชม. {minutes} นาที"
    if minutes:
        return f"{minutes} นาที" if secs == 0 else f"{minutes} นาที {secs} วินาที"
    return f"{secs} วินาที"


def _log_telegram_error(prefix: str, exc: Exception) -> None:
    # ไม่พิมพ์ URL เพื่อป้องกัน Token หลุดลง Log สาธารณะ
    if isinstance(exc, urllib.error.HTTPError):
        print(f"{prefix}: HTTP {exc.code}")
    else:
        print(f"{prefix}: {type(exc).__name__}")


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_ENABLED:
        print("ข้ามการส่งข้อความ Telegram (ไม่ได้ตั้งค่า TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status == 200
    except Exception as exc:
        _log_telegram_error("ส่งข้อความ Telegram ไม่สำเร็จ", exc)
        return False


def send_telegram_photo(photo_path: str, caption: str = "") -> bool:
    if not TELEGRAM_ENABLED:
        print("ข้ามการส่งรูป Telegram (ไม่ได้ตั้งค่า TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        return False

    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("chat_id", TELEGRAM_CHAT_ID)
    if caption:
        add_field("caption", caption[:1024])

    with open(photo_path, "rb") as f:
        image_bytes = f.read()

    filename = os.path.basename(photo_path)
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
        f"Content-Type: image/png\r\n\r\n".encode("utf-8")
    )
    parts.append(image_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status == 200
    except Exception as exc:
        _log_telegram_error("ส่งรูป Telegram ไม่สำเร็จ", exc)
        return False


def get_telegram_updates(offset: int | None = None, timeout: int = 0) -> list[dict]:
    if not TELEGRAM_ENABLED:
        return []

    params: dict[str, int] = {"timeout": max(0, int(timeout))}
    if offset is not None:
        params["offset"] = int(offset)

    query = urllib.parse.urlencode(params)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?{query}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=max(10, timeout + 10)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok") and isinstance(data.get("result"), list):
                return data["result"]
            return []
    except urllib.error.HTTPError as exc:
        _log_telegram_error("ดึงคำสั่ง Telegram ไม่สำเร็จ", exc)
        if exc.code == 409:
            time.sleep(5)
        return []
    except Exception as exc:
        _log_telegram_error("ดึงคำสั่ง Telegram ไม่สำเร็จ", exc)
        return []


def init_telegram_offset() -> int | None:
    if not TELEGRAM_ENABLED:
        return None
    # ข้ามข้อความเก่าที่ค้างอยู่ก่อนเริ่มรอบนี้
    updates = get_telegram_updates(offset=-1, timeout=0)
    if updates:
        return int(updates[-1]["update_id"]) + 1
    return None


def parse_command(text: str) -> str:
    cleaned = text.strip().lower()
    if not cleaned:
        return ""
    first_token = cleaned.split()[0]
    if first_token.startswith("/"):
        first_token = first_token.split("@", 1)[0]
    return first_token


def handle_telegram_command(page, text: str, elapsed: int, remaining: int) -> bool:
    """คืนค่า True หากผู้ใช้สั่ง /stop เพื่อจบรอบก่อนกำหนด"""
    cmd = parse_command(text)
    if cmd in ("/ss", "/shot", "/screenshot", "ss", "ขอรูป"):
        print(f"[{ACCOUNT_NAME}] ได้รับคำสั่ง {cmd} -> กำลังแคปหน้าจอส่ง Telegram")
        page.screenshot(path="live.png")
        send_telegram_photo(
            "live.png",
            caption=(
                f"[{ACCOUNT_NAME}] ภาพหน้าจอล่าสุด\n"
                f"ผ่านไป: {format_duration(elapsed)} | เหลือ: {format_duration(remaining)}"
            ),
        )
    elif cmd in ("/status", "status"):
        send_telegram_message(
            f"[{ACCOUNT_NAME}] กำลังฟาร์มอยู่\n"
            f"ผ่านไป: {format_duration(elapsed)} | เหลือ: {format_duration(remaining)}"
        )
    elif cmd in ("/help", "/start", "help"):
        send_telegram_message(HELP_TEXT)
    elif cmd == "/stop":
        send_telegram_message(
            f"[{ACCOUNT_NAME}] รับคำสั่ง /stop แล้ว กำลังรอ Auto-save 5 วินาทีและส่งภาพจบ..."
        )
        return True
    return False


def run():
    storage_state_env = os.environ.get("GAME_STORAGE_STATE")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = None
        page = None
        try:
            if storage_state_env:
                state_dict = json.loads(storage_state_env)
                context = browser.new_context(
                    storage_state=state_dict,
                    viewport={"width": 1280, "height": 720},
                )
            else:
                context = browser.new_context(viewport={"width": 1280, "height": 720})

            page = context.new_page()
            print(f"[{ACCOUNT_NAME}] กำลังเปิดเกม: {GAME_URL}")
            try:
                page.goto(GAME_URL, wait_until="networkidle", timeout=60000)
            except PlaywrightTimeoutError:
                print(f"[{ACCOUNT_NAME}] คำเตือน: โหลด networkidle เกิน 60 วินาที แต่จะดำเนินการต่อ")

            update_offset = init_telegram_offset()

            # รอให้เกมโหลดเสร็จ 5 วินาที แล้วถ่ายรูปตอนเข้าส่ง Telegram
            time.sleep(5)
            page.screenshot(path="start.png")
            send_telegram_photo(
                "start.png",
                caption=(
                    f"[{ACCOUNT_NAME}] เริ่มเปิดเกมแล้ว (จะเปิดทิ้งไว้ {format_duration(STAY_SECONDS)})\n"
                    f"พิมพ์ /ss เพื่อขอรูปทันที หรือ /help ดูคำสั่งทั้งหมด"
                ),
            )

            # ปล่อยให้เกมรันตามเวลาที่ตั้งไว้ พร้อมส่งรูปเป็นระยะและรอคำสั่งจาก Telegram
            print(f"[{ACCOUNT_NAME}] เปิดเกมทิ้งไว้ {STAY_SECONDS} วินาที (ส่งรูปทุก {SCREENSHOT_INTERVAL} วินาที)...")
            start_time = time.monotonic()
            end_time = start_time + STAY_SECONDS
            next_shot_time = start_time + SCREENSHOT_INTERVAL if SCREENSHOT_INTERVAL > 0 else end_time + 1
            stopped_early = False

            while not stopped_early:
                now = time.monotonic()
                remaining = end_time - now
                if remaining <= 0:
                    break

                if SCREENSHOT_INTERVAL > 0 and now >= next_shot_time and remaining > 10:
                    elapsed = int(now - start_time)
                    page.screenshot(path="mid.png")
                    send_telegram_photo(
                        "mid.png",
                        caption=(
                            f"[{ACCOUNT_NAME}] อัปเดตระหว่างฟาร์ม\n"
                            f"ผ่านไป: {format_duration(elapsed)} | เหลือ: {format_duration(int(remaining))}"
                        ),
                    )
                    while next_shot_time <= now:
                        next_shot_time += SCREENSHOT_INTERVAL

                sleep_target = min(end_time, next_shot_time)
                wait_seconds = max(0.0, sleep_target - time.monotonic())
                if wait_seconds <= 0:
                    continue

                if TELEGRAM_ENABLED:
                    poll_timeout = min(10, int(wait_seconds))
                    if poll_timeout >= 1:
                        updates = get_telegram_updates(offset=update_offset, timeout=poll_timeout)
                    else:
                        time.sleep(wait_seconds)
                        updates = []

                    for upd in updates:
                        update_offset = int(upd["update_id"]) + 1
                        msg = upd.get("message") or {}
                        chat_id = str((msg.get("chat") or {}).get("id", ""))
                        if chat_id != TELEGRAM_CHAT_ID:
                            continue
                        text = msg.get("text")
                        if not isinstance(text, str):
                            continue
                        cur_now = time.monotonic()
                        cur_elapsed = int(cur_now - start_time)
                        cur_remaining = max(0, int(end_time - cur_now))
                        try:
                            if handle_telegram_command(page, text, cur_elapsed, cur_remaining):
                                stopped_early = True
                                break
                        except Exception as exc:
                            print(f"[{ACCOUNT_NAME}] จัดการคำสั่ง Telegram ไม่สำเร็จ: {type(exc).__name__}")
                else:
                    time.sleep(wait_seconds)

            # รอเพิ่มอีก 5 วินาที เผื่อเกมทำ Auto-save รอบสุดท้าย
            time.sleep(5)
            total_elapsed = int(time.monotonic() - start_time)
            page.screenshot(path="end.png")
            end_label = "จบรอบก่อนกำหนด (/stop)" if stopped_early else "จบรอบการฟาร์มแล้ว"
            send_telegram_photo(
                "end.png",
                caption=f"[{ACCOUNT_NAME}] {end_label} (เปิดรวม {format_duration(total_elapsed)})",
            )
            print(f"[{ACCOUNT_NAME}] จบการทำงานรอบนี้เรียบร้อย")

        except Exception as exc:
            print(f"[{ACCOUNT_NAME}] เกิดข้อผิดพลาด: {type(exc).__name__}: {exc}")
            if page is not None:
                try:
                    page.screenshot(path="error.png")
                    send_telegram_photo(
                        "error.png",
                        caption=f"[{ACCOUNT_NAME}] เกิดข้อผิดพลาด: {type(exc).__name__}",
                    )
                except Exception:
                    send_telegram_message(f"[{ACCOUNT_NAME}] เกิดข้อผิดพลาด: {type(exc).__name__}")
            else:
                send_telegram_message(f"[{ACCOUNT_NAME}] เกิดข้อผิดพลาด: {type(exc).__name__}")
            raise
        finally:
            if context:
                context.close()
            browser.close()


if __name__ == "__main__":
    run()

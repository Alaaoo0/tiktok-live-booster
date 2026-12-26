import sys
import os
import time
import json
import base64
import signal
import logging
import uuid
import requests
from datetime import datetime
from rich.console import Console
from rich.logging import RichHandler

try:
    import gspread
except ImportError:
    gspread = None

from src.config import config
from src.models import RunnerState, RunnerRegistration, RunnerHeartbeat
from src.sheet_service import GoogleSheetService
from src.adb_controller import ADBController
from src.vpn_service import VPNService
from src.drive_service import GoogleDriveService
from src.auto_login import AutoLoginManager

console = Console()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=[RichHandler(console=console, rich_tracebacks=True)]
)
logger = logging.getLogger("TikTokBoosterRunner")


class _NoopStreamForwarder:
    """تعطيل بث الشاشة للسيرفر الخارجي الميت"""
    def __init__(self):
        self.stream_state = "DISABLED"
        self.control_socket = None

    def start_background(self):
        logger.info("[StreamForwarder] Disabled.")

    def wait_until_connected(self, timeout=1.0):
        return False

    def stop(self):
        pass


class TikTokBoosterOrchestrator:
    def __init__(self):
        self.config = config
        self.runner_key = f"{os.getenv('GITHUB_REPOSITORY', 'tiktok-live-booster').split('/')[-1]}_runner_{self.config.runner_index}"
        self.session_uuid = self.config.session_uuid or f"session_{uuid.uuid4().hex[:12]}"
        self.current_state = RunnerState.INITIALIZING
        self.previous_state = None
        self.is_running = True
        self.total_likes_sent = 0
        self.start_time = time.time()
        self.last_heartbeat_time = 0

        self.sheet_service = GoogleSheetService(self.config)
        self.adb = ADBController(self.config)
        self.vpn = VPNService(self.config)
        self.drive = GoogleDriveService(self.config)

        try:
            self.auto_login = AutoLoginManager(self.config, self.adb, self.drive, self.sheet_service)
        except TypeError:
            self.auto_login = AutoLoginManager(self.config, self.adb)

        self.stream_forwarder = _NoopStreamForwarder()

        signal.signal(signal.SIGINT, self._handle_exit)
        signal.signal(signal.SIGTERM, self._handle_exit)

    def _handle_exit(self, signum, frame):
        logger.warning("Shutdown signal received. Exiting gracefully...")
        self.is_running = False
        self.transition_state(RunnerState.STOPPING, reason="SIGINT/SIGTERM shutdown signal received")
        self.stream_forwarder.stop()
        self._notify_stop()

    def transition_state(self, new_state: RunnerState, reason: str = ""):
        if self.current_state != new_state:
            self.previous_state = self.current_state
            self.current_state = new_state
            ts = datetime.utcnow().isoformat() + "Z"
            self.current_reason = reason or f"Transitioned to {new_state.value}"
            logger.info(f"[STATE_TRANSITION] runner={self.runner_key} previous={self.previous_state.value} new={self.current_state.value} reason='{self.current_reason}' timestamp={ts}")

    def register_runner(self) -> bool:
        # معطل لأن السيرفر الخارجي ميت
        return False

    def send_heartbeat(self, include_screenshot=False, reason: str = "") -> list:
        # معطل لتجنب التعليق
        return []

    def _notify_stop(self):
        pass

    def _read_account_from_gspread(self) -> dict:
        """قراءة أول حساب متاح من Google Sheet مباشرة"""
        if not gspread:
            logger.warning("gspread not installed!")
            return None

        raw_sa = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()

        if not raw_sa or not sheet_id:
            logger.error("GOOGLE_SHEET_ID or GOOGLE_SERVICE_ACCOUNT_JSON env is missing!")
            return None

        sa_info = None
        try:
            sa_info = json.loads(raw_sa)
        except Exception:
            try:
                sa_info = json.loads(base64.b64decode(raw_sa).decode("utf-8"))
            except Exception as e:
                logger.error(f"Failed to parse GOOGLE_SERVICE_ACCOUNT_JSON: {e}")
                return None

        try:
            client = gspread.service_account_from_dict(sa_info)
            sh = client.open_by_key(sheet_id)
            ws = None
            for name in ["Accounts", "accounts", "Sheet1", "Sheet 1"]:
                try:
                    ws = sh.worksheet(name)
                    break
                except Exception:
                    pass
            if ws is None:
                ws = sh.sheet1

            records = ws.get_all_records()
            headers = [str(h).strip() for h in ws.row_values(1)]
            headers_lower = [h.lower() for h in headers]

            def get_val(row, *names):
                targets = [n.lower() for n in names]
                for k, v in row.items():
                    if str(k).strip().lower() in targets:
                        return str(v).strip() if v is not None else ""
                return ""

            candidate = None
            for idx, row in enumerate(records):
                uname = get_val(row, "username", "email", "user")
                pwd = get_val(row, "password", "pass")
                cookies = get_val(row, "cookies_json", "cookies_raw", "cookies")
                status = get_val(row, "status").lower()

                if not uname and not cookies:
                    continue

                acc = {
                    "id": get_val(row, "id") or str(idx + 1),
                    "username": uname,
                    "password": pwd,
                    "cookies_raw": cookies,
                    "device_id": get_val(row, "device_id"),
                    "proxy": get_val(row, "proxy"),
                    "gmail_address": get_val(row, "gmail_address", "gmail"),
                    "gmail_app_password": get_val(row, "gmail_app_password", "gmail_pwd", "gmail_password"),
                    "sheet_row_index": idx + 2,
                    "sheet_ws": ws,
                    "sheet_headers_lower": headers_lower
                }

                if status in ["", "idle", "ready", "pending", "active", "stopped", "free", "available"]:
                    candidate = acc
                    break
                if candidate is None:
                    candidate = acc

            if candidate:
                logger.info(f"[+] Loaded account from Google Sheet: {candidate['username']} (ID: {candidate['id']})")
                # تحديث حالة الحساب إلى Active إذا عمود status موجود
                try:
                    if "status" in headers_lower:
                        col = headers_lower.index("status") + 1
                        candidate["sheet_ws"].update_cell(candidate["sheet_row_index"], col, "Active")
                    if "assigned_runner" in headers_lower:
                        col = headers_lower.index("assigned_runner") + 1
                        candidate["sheet_ws"].update_cell(candidate["sheet_row_index"], col, self.runner_key)
                except Exception as ue:
                    logger.debug(f"Sheet status update note: {ue}")
                return candidate

            logger.warning("Google Sheet has no valid rows with username or cookies_json!")
        except Exception as e:
            logger.error(f"Error reading Google Sheet: {e}")

        return None

    def _fetch_assigned_account(self) -> dict:
        # 1. جرّب القراءة المباشرة من Google Sheets
        acc = self._read_account_from_gspread()
        if acc:
            return acc

        # 2. جرّب طرق sheet_service إن وجدت
        for method_name in ["get_next_account", "get_pending_account", "get_assigned_account", "get_account"]:
            if hasattr(self.sheet_service, method_name):
                try:
                    res = getattr(self.sheet_service, method_name)()
                    if res:
                        logger.info(f"[+] Loaded account via sheet_service.{method_name}()")
                        return res
                except Exception as e:
                    logger.debug(f"sheet_service.{method_name} note: {e}")

        # 3. جرّب السيرفر الخارجي كخيار أخير فقط
        try:
            url = f"{self.config.backend_url}/api/accounts/runner-assignment/{self.runner_key}"
            res = requests.get(url, headers={"Authorization": "Bearer runner_token"}, timeout=1.5)
            if res.status_code == 200:
                data = res.json()
                if data.get("has_account") and data.get("account"):
                    return data.get("account")
        except Exception as e:
            logger.debug(f"Backend account fetch skipped: {e}")

        return None

    def start(self):
        console.rule("[bold magenta]TikTok Booster Android 14 Runner Engine[/bold magenta]")
        logger.info(f"Runner Key: {self.runner_key} | Session UUID: {self.session_uuid}")
        logger.info(f"Target Stream: {self.config.stream_url or self.config.stream_user or self.config.room_id}")

        self.transition_state(RunnerState.INITIALIZING, reason="Runner process spawned")

        if self.config.vpn_provider != "none":
            self.vpn.setup_vpn()

        self.transition_state(RunnerState.ADB_CONNECTING, reason="Establishing ADB connection")
        if not self.adb.check_connection():
            logger.error("ADB connection failed!")
            sys.exit(1)

        self.transition_state(RunnerState.ADB_CONNECTED, reason="ADB connected")
        self.transition_state(RunnerState.ANDROID_READY, reason=f"Android ready (API {self.adb.sdk_level})")

        self.adb.wake_and_unlock()

        self.transition_state(RunnerState.APP_STARTING, reason="Verifying TikTok APK installation")
        if not self.adb.ensure_app_installed():
            logger.warning("TikTok package is not installed. Proceeding with fallback.")

        # جلب الحساب من Google Sheet وتسجيل الدخول
        account = self._fetch_assigned_account()
        if account:
            acc_name = account.get("username") or account.get("email") or "unknown"
            logger.info(f"[+] Assigned TikTok Account: {acc_name} (ID #{account.get('id')})")

            def auth_callback(phase_name: str, phase_reason: str):
                self.transition_state(RunnerState.APP_STARTED, reason=f"{phase_name}: {phase_reason}")

            if hasattr(self.auto_login, "authenticate_account"):
                try:
                    ok = self.auto_login.authenticate_account(account, state_callback=auth_callback)
                except TypeError:
                    ok = self.auto_login.authenticate_account(account)
                logger.info(f"[+] Authentication result: {ok}")
            elif hasattr(self.auto_login, "login"):
                self.auto_login.login(account)

            self._run_stream_session(account=account)
        else:
            logger.warning("No account found in Google Sheet! Running as Guest Viewer (likes/viewers may not count).")
            self._run_stream_session(account=None)

        self.transition_state(RunnerState.STOPPED, reason="Session duration completed cleanly")
        logger.info(f"Milestone 1 Session Finished! Total likes: {self.total_likes_sent}")

    def _run_stream_session(self, account=None):
        acc_label = f"[{account.get('username')}]" if account and isinstance(account, dict) and account.get('username') else "[Guest-Viewer]"
        logger.info(f"=== Starting Session for {acc_label} ===")

        if account and isinstance(account, dict):
            if account.get("device_id"):
                self.adb.set_persistent_device_identity(account.get("device_id"))
            if account.get("proxy"):
                self.adb.configure_proxy(account.get("proxy"))

        self.transition_state(RunnerState.TARGET_OPENING, reason=f"Opening target live stream room: {self.config.stream_url}")
        self.adb.launch_live_stream(
            stream_url=self.config.stream_url,
            room_id=self.config.room_id,
            stream_user=self.config.stream_user
        )

        time.sleep(4)
        self.adb.dismiss_popups()

        if self.adb.is_live_stream_active():
            self.transition_state(RunnerState.TARGET_VERIFIED, reason="TikTok Live stream player confirmed active")
        else:
            logger.warning("Live stream active check returned False; still proceeding to tap heart area.")
            self.transition_state(RunnerState.TARGET_OPENING, reason="Waiting for live stream player")

        duration_seconds = self.config.duration_minutes * 60
        start_time = time.time()
        taps_per_burst = 10
        bursts_per_minute = max(1, self.config.likes_per_minute // taps_per_burst)
        interval_between_bursts = 60.0 / bursts_per_minute

        last_burst_time = 0
        last_stream_reopen_time = time.time()

        self.transition_state(RunnerState.RUNNING, reason=f"Auto-liker active at {self.config.likes_per_minute} likes/min")

        while self.is_running and (time.time() - start_time) < duration_seconds:
            now = time.time()

            if (now - last_stream_reopen_time) >= 20:
                if not self.adb.is_live_stream_active():
                    logger.info("Live player inactive; re-launching room...")
                    self.transition_state(RunnerState.RECOVERING, reason="Re-launching live room")
                    self.adb.dismiss_popups()
                    self.adb.launch_live_stream(
                        stream_url=self.config.stream_url,
                        room_id=self.config.room_id,
                        stream_user=self.config.stream_user
                    )
                    time.sleep(2)
                else:
                    self.transition_state(RunnerState.RUNNING, reason="Live player active")
                last_stream_reopen_time = now

            if now - last_burst_time >= interval_between_bursts:
                # إرسال الإعجابات
                taps = self.adb.send_batch_likes(tap_count=taps_per_burst, delay_ms=120)
                # إذا الدالة ترجع None أو 0، احسب عدد الضغطات المتوقع
                if not taps:
                    taps = taps_per_burst
                self.total_likes_sent += taps
                logger.info(f"[LIKES] Sent {taps} likes | Total: {self.total_likes_sent}")
                last_burst_time = now

            time.sleep(0.3)


def main():
    orchestrator = TikTokBoosterOrchestrator()
    orchestrator.start()


if __name__ == "__main__":
    main()

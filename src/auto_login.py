import os
import time
import json
import base64
import hashlib
import logging
import subprocess
import requests
from typing import Optional, Callable
from src.config import AppConfig
from src.adb_controller import ADBController
from src.email_service import GmailVerificationService

logger = logging.getLogger("AutoLoginManager")


class AutoLoginManager:
    def __init__(self, config: AppConfig, adb: ADBController, drive=None, sheet_service=None):
        self.config = config
        self.adb = adb
        self.drive = drive
        self.sheet_service = sheet_service

    def _generate_device_id(self, account_identifier: str) -> str:
        return hashlib.sha256(account_identifier.encode("utf-8")).hexdigest()[:16]

    def _extract_cookie_values(self, cookies_raw: str) -> dict:
        vals = {}
        if not cookies_raw:
            return vals
        try:
            data = json.loads(cookies_raw)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("name"):
                        vals[str(item["name"])] = str(item.get("value", ""))
            elif isinstance(data, dict):
                if "name" in data and "value" in data:
                    vals[str(data["name"])] = str(data["value"])
                else:
                    for k, v in data.items():
                        vals[str(k)] = str(v)
        except Exception:
            for part in cookies_raw.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    vals[k.strip()] = v.strip()
        return vals

    def _inject_session_cookies(self, cookies_raw: str) -> None:
        if not cookies_raw or len(cookies_raw.strip()) < 10:
            return
        vals = self._extract_cookie_values(cookies_raw)
        session_id = vals.get("sessionid") or vals.get("sessionid_ss") or vals.get("sid_tt") or cookies_raw.strip()

        # محاولة تفعيل صلاحيات root على محاكي google_apis
        try:
            subprocess.run(["adb", "root"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            time.sleep(1)
        except Exception:
            pass

        escaped = session_id.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        xml_content = f'''<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <string name="session_key">{escaped}</string>
    <string name="sessionid">{escaped}</string>
    <string name="sessionid_ss">{escaped}</string>
</map>'''
        b64 = base64.b64encode(xml_content.encode("utf-8")).decode("ascii")
        pkg = self.adb.package_name
        self.adb.shell(f"echo '{b64}' | base64 -d > /data/local/tmp/aweme_user.xml")
        self.adb.shell(f"mkdir -p /data/data/{pkg}/shared_prefs")
        self.adb.shell(f"cp /data/local/tmp/aweme_user.xml /data/data/{pkg}/shared_prefs/aweme_user.xml 2>/dev/null || true")
        self.adb.shell(f"chmod 660 /data/data/{pkg}/shared_prefs/aweme_user.xml 2>/dev/null || true")
        self.adb.shell(f"chown $(stat -c %u:%g /data/data/{pkg} 2>/dev/null) /data/data/{pkg}/shared_prefs/aweme_user.xml 2>/dev/null || true")
        logger.info("[CookieInject] Injected session cookie into TikTok shared_prefs.")

    def _check_logged_in_via_profile(self) -> bool:
        width = self.adb.screen_width or 1080
        height = self.adb.screen_height or 2400
        # الذهاب لتبويب البروفايل (أسفل يمين)
        self.adb.shell(f"input tap {int(width * 0.90)} {int(height * 0.96)}")
        time.sleep(3)
        self.adb.dismiss_popups()
        ui = (self.adb.dump_ui_hierarchy() or "").lower()
        act = self.adb.get_foreground_activity().lower()

        if any(x in act for x in ["signup", "loginactivity", "authorize", "account.login"]):
            return False
        if "edit profile" in ui or "add bio" in ui or ("following" in ui and "followers" in ui):
            logger.info("[ProfileCheck] Logged in detected (Edit profile / Following & Followers found).")
            return True
        if "log in" in ui or "sign up" in ui or "login" in ui:
            logger.info("[ProfileCheck] Not logged in (Log in / Sign up button visible).")
            return False
        return False

    def _tap_profile_and_click_login(self) -> bool:
        width = self.adb.screen_width or 1080
        height = self.adb.screen_height or 2400
        self.adb.shell(f"input tap {int(width * 0.90)} {int(height * 0.96)}")
        time.sleep(2.5)
        if self.adb.click_element(text="Log in") or self.adb.click_element(text="Sign up"):
            logger.info("Clicked Log in / Sign up on profile page.")
            time.sleep(2.5)
            return True
        # fallback: tap middle bottom
        self.adb.shell(f"input tap {width // 2} {int(height * 0.85)}")
        time.sleep(2.5)
        return True

    def authenticate_account(self, account: dict, state_callback: Optional[Callable[[str, str], None]] = None) -> bool:
        username = account.get("username") or account.get("email") or "guest"
        password = account.get("password") or ""
        gmail_addr = account.get("gmail_address")
        gmail_pwd = account.get("gmail_app_password")
        acc_id = account.get("id")
        cookies_raw = account.get("cookies_raw") or account.get("cookies_json") or ""

        masked_acc = f"{username[:3]}...@{username.split('@')[-1]}" if "@" in username else username
        logger.info(f"=== [Auth State Machine] Starting In-App Authentication for {masked_acc} ===")

        def report(st: str, reason: str = ""):
            logger.info(f"[AUTH_PHASE] {st}: {reason}")
            if state_callback:
                state_callback(st, reason)

        # 1. Hardware Identity
        device_id = account.get("device_id") or self._generate_device_id(username)
        self.adb.set_persistent_device_identity(device_id)

        # 2. Proxy
        if account.get("proxy"):
            self.adb.configure_proxy(account.get("proxy"))

        # 3. Cookies Injection قبل فتح التطبيق
        if cookies_raw:
            self._inject_session_cookies(cookies_raw)

        # 4. Launch TikTok
        report("TIKTOK_LAUNCHING", "Starting TikTok native Android activity")
        self.adb.shell(f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p {self.adb.package_name}")
        time.sleep(5)
        self.adb.dismiss_popups()

        # 5. Check login via profile
        if self._check_logged_in_via_profile():
            logger.info(f"[+] Account {masked_acc} is logged in!")
            report("TIKTOK_AUTHENTICATED", "Active user session found via Profile tab")
            report("LIVE_BROWSING_READY", "Ready for live stream")
            # رجوع للصفحة الرئيسية
            width = self.adb.screen_width or 1080
            height = self.adb.screen_height or 2400
            self.adb.shell(f"input tap {int(width * 0.10)} {int(height * 0.96)}")
            time.sleep(1.5)
            return True

        if not password:
            logger.info(f"No password for {masked_acc}. Proceeding in Guest mode.")
            report("LIVE_BROWSING_READY", "Guest Viewer Mode")
            return False

        # 6. UI Login Flow
        report("LOGIN_REQUIRED", "Not logged in; performing UI login")
        width = self.adb.screen_width or 1080
        height = self.adb.screen_height or 2400

        self._tap_profile_and_click_login()
        self.adb.dismiss_popups()
        time.sleep(1.5)

        # اختيار Use phone / email / username
        if not (self.adb.click_element(text="Use phone / email / username") or self.adb.click_element(text="Use phone") or self.adb.click_element(text="phone / email")):
            self.adb.shell(f"input tap {width // 2} {int(height * 0.55)}")
        time.sleep(2.5)

        # تبويب Email / Username
        if not (self.adb.click_element(text="Email / Username") or self.adb.click_element(text="Email or username") or self.adb.click_element(text="Email")):
            self.adb.shell(f"input tap {int(width * 0.72)} {int(height * 0.12)}")
        time.sleep(2)

        # إدخال الإيميل/اليوزر
        if not (self.adb.click_element(text="Email or username") or self.adb.click_element(resource_id="email_input") or self.adb.click_element(text="Email")):
            self.adb.shell(f"input tap {width // 2} {int(height * 0.20)}")
        time.sleep(1)
        clean_user = username.replace(" ", "").strip()
        self.adb.shell(f"input text {clean_user}")
        time.sleep(1.5)

        # Next / Password
        if not self.adb.click_element(text="Next"):
            self.adb.shell(f"input tap {width // 2} {int(height * 0.32)}")
        time.sleep(2.5)

        report("LOGIN_SUBMITTING", "Entering password")
        if not (self.adb.click_element(text="Password") or self.adb.click_element(resource_id="password_input")):
            self.adb.shell(f"input tap {width // 2} {int(height * 0.24)}")
        time.sleep(1)

        escaped_pwd = password.replace(" ", "%s").replace("&", "\\&").strip()
        self.adb.shell(f"input text {escaped_pwd}")
        time.sleep(1.5)

        if not self.adb.click_element(text="Log in"):
            self.adb.shell(f"input tap {width // 2} {int(height * 0.34)}")
        time.sleep(5)

        # 7. CAPTCHA / Puzzle / 2FA
        win_info = self.adb.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'").lower()
        if any(c in win_info for c in ["captcha", "sec_captcha", "puzzle", "challenge", "two_step"]):
            logger.warning(f"[Challenge Detected]: {win_info.strip()}")
            report("LOGIN_REQUIRES_USER_ACTION", "CAPTCHA/Challenge detected")
            for _ in range(20):
                time.sleep(2)
                if not self._is_login_screen_active():
                    break

        ui_dump = (self.adb.dump_ui_hierarchy() or "").lower()
        if "verification" in win_info or "verify" in win_info or "6-digit code" in ui_dump or "digit code" in ui_dump:
            report("VERIFICATION_REQUIRED", "2FA Code required")
            if gmail_addr and gmail_pwd:
                try:
                    email_srv = GmailVerificationService(gmail_addr, gmail_pwd)
                    code = email_srv.fetch_tiktok_verification_code(timeout_seconds=40)
                    if code:
                        self.adb.shell(f"input text {code}")
                        report("VERIFICATION_SUBMITTED", "Code submitted")
                        time.sleep(4)
                except Exception as e:
                    logger.warning(f"Gmail 2FA fetch error: {e}")
            else:
                report("LOGIN_REQUIRES_USER_ACTION", "2FA needed but no Gmail creds")
                time.sleep(15)

        # 8. تحقق نهائي عبر البروفايل
        self.adb.dismiss_popups()
        time.sleep(2)
        logged_in = self._check_logged_in_via_profile()
        if logged_in:
            logger.info(f"[+] [AUTH SUCCESS] {masked_acc} authenticated!")
            report("TIKTOK_AUTHENTICATED", "Authenticated")
            report("LIVE_BROWSING_READY", "Ready for live stream")
            self.adb.shell(f"input tap {int(width * 0.10)} {int(height * 0.96)}")
            time.sleep(1.5)
            return True
        else:
            logger.warning(f"[-] [AUTH FAILED] {masked_acc} remains not logged in.")
            report("LOGIN_REQUIRED", "Login failed or requires manual action")
            return False

    def _is_login_screen_active(self) -> bool:
        act = self.adb.get_foreground_activity().lower()
        login_indicators = [
            "signupactivity", "loginactivity", "i18nsignupactivity", "account.login", "authorizeactivity"
        ]
        return any(ind in act for ind in login_indicators)

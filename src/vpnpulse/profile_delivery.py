"""One-shot delivery of a client-built profile through Telegram."""
from __future__ import annotations

import json
import logging
import secrets
import urllib.error
import urllib.request
from collections.abc import Callable

log = logging.getLogger(__name__)


class TelegramProfileSender:
    def __init__(self, token: str, *, opener: Callable | None = None, timeout: float = 15.0) -> None:
        self.token = token
        self.opener = opener or urllib.request.urlopen
        self.timeout = timeout

    @staticmethod
    def _failure_code(result: dict) -> str:
        description = str(result.get("description") or "").lower()
        if int(result.get("error_code") or 0) in {400, 403} and any(
            marker in description for marker in
            ("chat not found", "bot was blocked", "user is deactivated", "forbidden", "can't initiate conversation")
        ):
            return "TELEGRAM_BOT_START_REQUIRED"
        return "TELEGRAM_DELIVERY_FAILED"

    def check(self, telegram_user_id: int) -> dict:
        """Check the private channel before provisioning without sending a document."""
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/sendChatAction",
            data=json.dumps({"chat_id": telegram_user_id, "action": "typing"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                result = json.loads(response.read() or b"{}")
            return {"ok": True} if result.get("ok") is True else {
                "ok": False, "safe_code": self._failure_code(result),
            }
        except urllib.error.HTTPError as error:
            try:
                result = json.loads(error.read() or b"{}")
            except (OSError, ValueError):
                result = {"error_code": error.code}
            return {"ok": False, "safe_code": self._failure_code(result)}
        except (urllib.error.URLError, OSError, ValueError):
            return {"ok": False, "safe_code": "TELEGRAM_DELIVERY_UNAVAILABLE"}

    def __call__(self, telegram_user_id: int, filename: str, content: str | bytes) -> dict:
        boundary = "----VPNPulse" + secrets.token_hex(12)
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{telegram_user_id}\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\nVPN-профиль готов. Импортируйте файл в AmneziaVPN.\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode(),
            content.encode("utf-8") if isinstance(content, str) else content,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/sendDocument", data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                result = json.loads(response.read() or b"{}")
            if result.get("ok") is True:
                message = result.get("result") or {}
                return {"ok": True, "message_id": message.get("message_id")}
            return {"ok": False, "safe_code": self._failure_code(result)}
        except urllib.error.HTTPError as error:
            try:
                result = json.loads(error.read() or b"{}")
            except (OSError, ValueError):
                result = {"error_code": error.code}
            log.warning("telegram profile delivery rejected: HTTP %s", error.code)
            return {"ok": False, "safe_code": self._failure_code(result)}
        except (urllib.error.URLError, OSError, ValueError) as error:
            log.warning("telegram profile delivery failed: %s", type(error).__name__)
            return {"ok": False, "safe_code": "TELEGRAM_DELIVERY_FAILED"}


class TelegramAccessRequestSender:
    """Notify the owner once when a new access request is created."""

    def __init__(self, token: str, admin_chat_id: str | int, *, open_url: str | None = None,
                 opener: Callable | None = None, timeout: float = 10.0) -> None:
        self.token = token
        self.admin_chat_id = admin_chat_id
        self.open_url = open_url
        self.opener = opener or urllib.request.urlopen
        self.timeout = timeout

    def __call__(self, member: dict, request: dict) -> bool:
        name = member.get("display_name") or ("@" + member["username"] if member.get("username") else "Участник без имени")
        username = (" (@" + member["username"] + ")") if member.get("username") and member.get("display_name") else ""
        support = f"\nID поддержки: {member['support_id']}" if member.get("support_id") else ""
        payload = {"chat_id": self.admin_chat_id,
                   "text": f"🔑 Новая заявка на VPN-доступ\n{name}{username}{support}\nЗаявка: {request['id'][:8]}",
                   "disable_notification": False}
        if self.open_url:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": "Открыть приложение", "url": self.open_url}]]}
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                     data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self.opener(req, timeout=self.timeout) as response:
                return json.loads(response.read() or b"{}").get("ok") is True
        except (urllib.error.URLError, OSError, ValueError) as error:
            log.warning("telegram access request notification failed: %s", type(error).__name__)
            return False

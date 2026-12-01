"""The bot's conversational side: answer `/start` with the Mini App button or a personal account link.

Everything else — outage and recovery messages — is sent by the monitoring loop through the
notification queue; this process only listens. It is the single `getUpdates` consumer of the token
(a second one would steal updates), reads only private-chat messages, replies to `/start` (and
`/help`) in the installation's default language and ignores every other update. Without a start
handler the reply is one Web App button and the caller may record only the fact that `/start` or
write access was granted. With a start handler (`vpnpulse.bot_invite`) the reply is a one-time
account link for a member or a neutral text, and no contact is recorded, so a stranger is never
stored. Message text is never stored.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from vpnpulse.i18n import Translator

log = logging.getLogger("vpnpulse.bot")

COMMANDS = ("/start", "/help")


class TelegramBot:
    def __init__(
        self,
        token: str,
        app_url: str,
        *,
        default_language: str = "ru",
        translator: Translator | None = None,
        opener: Callable | None = None,
        timeout: int = 50,
        membership_handler: Callable[[dict], None] | None = None,
        contact_handler: Callable[[dict], None] | None = None,
        maintenance: Callable[[], None] | None = None,
        coverage_chat_id: str | int | None = None,
        coverage_handler: Callable[[int], None] | None = None,
        start_handler: Callable[[dict], str | None] | None = None,
        undelivered_handler: Callable[[str], None] | None = None,
    ) -> None:
        self.token = token
        self.app_url = app_url
        self.default_language = default_language
        self.i18n = translator or Translator()
        self.opener = opener or urllib.request.urlopen
        self.timeout = timeout
        self.membership_handler = membership_handler
        self.contact_handler = contact_handler
        self.maintenance = maintenance
        self.coverage_chat_id = coverage_chat_id
        self.coverage_handler = coverage_handler
        # With a start handler /start answers with a personal account link or a neutral text, never
        # with the Mini App button.
        self.start_handler = start_handler
        self.undelivered_handler = undelivered_handler
        self._poll_count = 0
        self.offset: int | None = None
        self._stop = False

    # ---------- Bot API ----------
    def _call(self, method: str, **params):
        body = json.dumps(params).encode()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}", data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with self.opener(request, timeout=self.timeout + 10) as response:
                payload = json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            log.warning("bot api %s: http %s", method, error.code)
            return None
        except (urllib.error.URLError, OSError, ValueError) as error:
            log.warning("bot api %s failed: %s", method, type(error).__name__)
            return None
        if not payload.get("ok"):
            log.warning("bot api %s: %s", method, str(payload.get("description", ""))[:80])
            return None
        return payload.get("result")

    def _run_maintenance(self) -> None:
        if self.maintenance:
            self.maintenance()
        self._poll_count += 1
        # One count snapshot roughly every 15 minutes at the default long-poll interval. It is an
        # estimate for Admin coverage, never a substitute for per-member membership checks.
        if (self.coverage_handler and self.coverage_chat_id is not None
                and self._poll_count % 20 == 1):
            count = self._call("getChatMemberCount", chat_id=self.coverage_chat_id)
            if isinstance(count, int) and count >= 0:
                try:
                    self.coverage_handler(count)
                except Exception as error:
                    log.error("membership coverage snapshot failed: %s", type(error).__name__)

    # ---------- one poll ----------
    def poll_once(self) -> int:
        """Fetch pending updates, answer the commands, advance the offset. Returns the number of replies."""
        params = {"timeout": self.timeout, "allowed_updates": ["message", "chat_member"]}
        if self.offset is not None:
            params["offset"] = self.offset
        updates = self._call("getUpdates", **params)
        if updates is None:
            raise ConnectionError("getUpdates failed")  # run_forever backs off instead of spinning
        if not updates:
            self._run_maintenance()
            return 0
        replies = 0
        for update in updates:
            update_id = int(update.get("update_id", 0))
            self.offset = update_id + 1
            if update.get("chat_member") and self.membership_handler:
                try:
                    self.membership_handler(update)
                except (sqlite3.Error, OSError):
                    # Not recorded (busy database, disk): fetch this update again after the pause,
                    # because a lost ban would keep the member's VPN.
                    self.offset = update_id
                    raise
                except Exception as error:  # one malformed update must not stop the bot
                    log.error("membership update failed: %s", type(error).__name__)
                continue
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            text = (message.get("text") or "").strip()
            if chat.get("type") != "private":
                continue
            if message.get("write_access_allowed") and self.contact_handler and not self.start_handler:
                try:
                    self.contact_handler(message)
                except Exception as error:
                    log.error("bot contact update failed: %s", type(error).__name__)
                continue
            if not text:
                continue
            command = text.split()[0].split("@")[0].lower()
            if command not in COMMANDS:
                continue
            if command == "/start" and self.contact_handler and not self.start_handler:
                try:
                    self.contact_handler(message)
                except Exception as error:
                    log.error("bot contact update failed: %s", type(error).__name__)
            if self.start_handler:
                link = None
                if command == "/start":
                    try:
                        link = self.start_handler(message)
                    except Exception as error:  # a busy database or Telegram: the person may try again
                        log.error("bot account link failed: %s", type(error).__name__)
                if self.reply_link(chat["id"], self.default_language, link):
                    replies += 1
                elif link and self.undelivered_handler:
                    try:
                        self.undelivered_handler(link)
                    except Exception as error:
                        log.error("bot undelivered link cleanup failed: %s", type(error).__name__)
            elif self.reply(chat["id"], self.default_language):  # the app has the language switch
                replies += 1
        if replies:
            log.info("bot replied", extra={"event": "bot.reply", "details": {"replies": replies}})  # a count, never who
        self._run_maintenance()
        return replies

    def reply(self, chat_id: int, lang: str) -> bool:
        keyboard = {"inline_keyboard": [[{"text": self.i18n.t(lang, "bot.open"), "web_app": {"url": self.app_url}}]]}
        return self._call("sendMessage", chat_id=chat_id, text=self.i18n.t(lang, "bot.start"), reply_markup=keyboard, disable_notification=True) is not None

    def reply_link(self, chat_id: int, lang: str, link: str | None) -> bool:
        """A personal account link for a member, otherwise a neutral text without the account address."""
        text = self.i18n.t(lang, "bot.link", link=link) if link else self.i18n.t(lang, "bot.neutral")
        extra = {}
        if link:
            # The same account also opens right inside Telegram; Telegram signs who opened it.
            extra["reply_markup"] = {"inline_keyboard": [[{"text": self.i18n.t(lang, "bot.openAccount"),
                                                           "web_app": {"url": link.split("#", 1)[0]}}]]}
        return self._call("sendMessage", chat_id=chat_id, text=text, disable_notification=True,
                          link_preview_options={"is_disabled": True}, protect_content=True, **extra) is not None

    # ---------- the loop ----------
    def stop(self) -> None:
        self._stop = True

    def run_forever(self, *, sleep: Callable[[float], None] = time.sleep) -> None:
        failures = 0
        while not self._stop:
            try:
                self.poll_once()
                failures = 0
            except Exception as error:  # noqa: BLE001 - keep listening; the failure type is logged
                failures = min(failures + 1, 6)
                log.error("bot poll failed: %s", type(error).__name__)
                sleep(min(60, 2 ** failures))

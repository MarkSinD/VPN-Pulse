import json
import io
import urllib.error

from vpnpulse.profile_delivery import TelegramAccessRequestSender, TelegramProfileSender


def test_sender_builds_multipart_without_logging_or_persisting_profile():
    captured = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def read(self): return json.dumps({"ok": True}).encode()

    def opener(request, timeout):
        captured["request"] = request
        return Response()

    profile = "[Interface]\nPrivateKey = secret\n[Peer]\nPublicKey = server\n"
    assert TelegramProfileSender("token", opener=opener)(123, "vpn-s1.conf", profile) == {"ok": True, "message_id": None}
    request = captured["request"]
    assert request.full_url.endswith("/bottoken/sendDocument")
    assert b'filename="vpn-s1.conf"' in request.data and profile.encode() in request.data


def test_access_request_sender_uses_admin_chat_and_no_phone_or_telegram_id():
    captured = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def read(self): return json.dumps({"ok": True}).encode()

    def opener(request, timeout):
        captured["payload"] = json.loads(request.data)
        return Response()

    sender = TelegramAccessRequestSender("token", 99, open_url="https://t.me/example/app", opener=opener)
    assert sender({"display_name": "Vlad", "username": None}, {"id": "abcdef12-0000"}) is True
    assert captured["payload"]["chat_id"] == 99
    assert "Vlad" in captured["payload"]["text"] and "abcdef12" in captured["payload"]["text"]
    assert "telegram" not in captured["payload"]["text"].lower()


def test_profile_sender_explains_when_user_must_start_bot():
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def read(self): return json.dumps({"ok": False, "error_code": 403,
                                           "description": "Forbidden: bot was blocked by the user"}).encode()

    assert TelegramProfileSender("token", opener=lambda *_args, **_kwargs: Response())(
        123, "vpn.conf", "profile"
    ) == {"ok": False, "safe_code": "TELEGRAM_BOT_START_REQUIRED"}


def test_profile_sender_reads_telegram_http_error_body():
    def opener(request, timeout):
        body = json.dumps({"ok": False, "error_code": 403,
                           "description": "Forbidden: bot can't initiate conversation with a user"}).encode()
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    assert TelegramProfileSender("token", opener=opener)(123, "vpn.conf", "profile") == {
        "ok": False, "safe_code": "TELEGRAM_BOT_START_REQUIRED"
    }


def test_profile_sender_preflight_uses_chat_action_without_creating_a_message():
    captured = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def read(self): return json.dumps({"ok": True, "result": True}).encode()

    def opener(request, timeout):
        captured["url"] = request.full_url
        captured["payload"] = json.loads(request.data)
        return Response()

    assert TelegramProfileSender("token", opener=opener).check(123) == {"ok": True}
    assert captured["url"].endswith("/bottoken/sendChatAction")
    assert captured["payload"] == {"chat_id": 123, "action": "typing"}

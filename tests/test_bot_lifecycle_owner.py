"""Only the service bot takes back lifecycle jobs left running; a manual --once run does not."""
import json

import pytest
import yaml

from test_cli import example_config, run_cli
from vpnpulse.auth import Identity
from vpnpulse.storage import SqliteStore, apply_migrations, connect
from test_profile_service import ROOT


class QuietBot:
    def __init__(self, *args, **kwargs):
        pass

    def poll_once(self):
        return 0

    def run_forever(self, **kwargs):
        return None

    def stop(self):
        return None


@pytest.fixture
def bot_config(tmp_path, monkeypatch):
    monkeypatch.setattr("vpnpulse.bot.TelegramBot", QuietBot)
    database = tmp_path / "bot.sqlite3"
    path = example_config(tmp_path)
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    token = tmp_path / "token"
    token.write_text("123:example-token", encoding="utf-8")
    config["telegram"] = {"bot_token_file": str(token), "group_chat_id": "-1001"}
    config["app"]["public_url"] = "https://example.invalid/app/"
    config["storage"] = {"database": str(database)}
    config["access"].update(member_registry_enabled=True, issuance_enabled=True)
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "member-identity.key").write_text("identity", encoding="utf-8")
    (tmp_path / "secrets" / "access-deployment.json").write_text(json.dumps({"servers": {}}), encoding="utf-8")
    db = connect(database)
    apply_migrations(db, ROOT / "migrations")
    store = SqliteStore(db, analytics_schema=ROOT / "contracts" / "analytics-events.schema.json",
                        config=config, pepper="123:example-token", identity_key="identity")
    store.record_membership(Identity(7, "member"), "banned", source="chat_member")
    with db:
        db.execute("UPDATE access_lifecycle_jobs SET state='running'")
    return path, db


def job_state(db):
    return db.execute("SELECT state FROM access_lifecycle_jobs").fetchone()[0]


def test_bot_once_leaves_a_running_job_to_the_service(bot_config):
    path, db = bot_config
    code, sink = run_cli("bot", "--config", path, "--once", "--quiet")
    assert code == 0, sink.text
    assert job_state(db) == "running"


def test_service_bot_takes_back_a_job_left_running(bot_config):
    path, db = bot_config
    code, sink = run_cli("bot", "--config", path, "--quiet")
    assert code == 0, sink.text
    assert job_state(db) == "pending"

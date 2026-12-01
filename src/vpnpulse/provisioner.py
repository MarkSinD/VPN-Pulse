"""Narrow forced-command boundary for VPN peer provisioning.

The first delivery is deliberately read-only: inspect and issue/revoke dry-runs are usable, while
real writes require both a later adapter implementation and ``writes_enabled``. Paths and commands
come only from the root-owned local configuration, never from SSH input.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

PUBLIC_KEY = re.compile(r"^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$")
SAFE_LABEL = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class ProvisionerError(ValueError):
    pass


@dataclass(frozen=True)
class Peer:
    public_key: str
    fingerprint: str
    allowed_ips: tuple[str, ...]
    preshared_key: str | None = None


def fingerprint(public_key: str) -> str:
    return hashlib.sha256(public_key.encode()).hexdigest()[:12]


def peer_id(public_key: str) -> str:
    """Stable non-secret identifier used outside the forced-command boundary."""
    return hashlib.sha256(public_key.encode()).hexdigest()


def parse_awg_config(text: str) -> list[Peer]:
    peers: list[Peer] = []
    current_key: str | None = None
    current_ips: tuple[str, ...] = ()
    current_psk: str | None = None
    section = ""
    for raw in text.splitlines() + ["[end]"]:
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            if section == "Peer":
                if not current_key:
                    raise ProvisionerError("peer without public key")
                peers.append(Peer(current_key, fingerprint(current_key), current_ips, current_psk))
            section = line[1:-1]
            current_key, current_ips, current_psk = None, (), None
            continue
        if section != "Peer" or not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key == "PublicKey":
            if not PUBLIC_KEY.fullmatch(value):
                raise ProvisionerError("invalid peer public key")
            current_key = value
        elif key == "AllowedIPs":
            values = tuple(part.strip() for part in value.split(","))
            for item in values:
                ipaddress.ip_network(item, strict=False)
            current_ips = values
        elif key == "PresharedKey":
            if not PUBLIC_KEY.fullmatch(value):
                raise ProvisionerError("invalid peer preshared key")
            current_psk = value
    return peers


def validate_clients_table(value: Any) -> int:
    if not isinstance(value, list):
        raise ProvisionerError("clientsTable must be a JSON list")
    client_ids: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ProvisionerError("clientsTable entries must be objects")
        client_id = item.get("clientId")
        if not isinstance(client_id, str) or not PUBLIC_KEY.fullmatch(client_id):
            raise ProvisionerError("clientsTable entry has invalid clientId")
        if client_id in client_ids:
            raise ProvisionerError("clientsTable contains duplicate clientId")
        client_ids.add(client_id)
    return len(value)


@contextlib.contextmanager
def _locked(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except ImportError:  # tests on Windows; production is Linux
            pass
        yield
    finally:
        handle.close()


def _atomic_write(path: Path, content: str) -> None:
    previous = path.stat() if path.exists() else None
    mode = previous.st_mode & 0o777 if previous else 0o600
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        Path(name).chmod(mode)
        # A service that reads the file through its group (Xray as vpn-xray) must still read it.
        if previous and hasattr(os, "chown"):
            os.chown(name, previous.st_uid, previous.st_gid)
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


def _target_path(config: dict, value: str) -> str:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ProvisionerError("target path must be absolute")
    return str(path).replace("\\", "/")


def _read_target(config: dict, value: str) -> str:
    path = _target_path(config, value)
    container = config.get("container")
    if not container:
        return Path(path).read_text(encoding="utf-8")
    result = subprocess.run(["docker", "exec", str(container), "cat", path], capture_output=True,
                            text=True, timeout=15, check=False)
    if result.returncode != 0:
        raise ProvisionerError("container target is unreadable")
    return result.stdout


def _write_target(config: dict, value: str, content: str) -> None:
    path = _target_path(config, value)
    container = config.get("container")
    if not container:
        _atomic_write(Path(path), content); return
    fd, local = tempfile.mkstemp(prefix="vpn-pulse-target-")
    remote = f"/tmp/vpn-pulse-target-{secrets.token_hex(8)}"
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as target:
            target.write(content); target.flush()
        Path(local).chmod(0o600)
        copied = subprocess.run(["docker", "cp", local, f"{container}:{remote}"], capture_output=True,
                                text=True, timeout=15, check=False)
        moved = subprocess.run(["docker", "exec", str(container), "mv", remote, path], capture_output=True,
                               text=True, timeout=15, check=False) if copied.returncode == 0 else copied
        if moved.returncode != 0:
            raise ProvisionerError("container target write failed")
    finally:
        Path(local).unlink(missing_ok=True)
        subprocess.run(["docker", "exec", str(container), "rm", "-f", remote], capture_output=True,
                       timeout=10, check=False)


BACKUPS_KEPT = 20


def _backup_stamp() -> str:
    """UTC time with microseconds, so two changes within one second keep two copies."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _own_backups(path: str, names: list[str]) -> list[str]:
    """Backups this helper wrote for ``path``, oldest first; any other file is left alone.

    Older helpers wrote second-precision stamps; both forms are recognised.
    """
    pattern = re.compile(re.escape(PurePosixPath(path).name) + r"\.bak-\d{8}T\d{6}(?:\d{6})?Z")
    return sorted(name for name in names if pattern.fullmatch(name))


def _backup_target(config: dict, value: str, stamp: str) -> bool:
    """Copy the target before a change and keep only the newest BACKUPS_KEPT copies.

    The copies contain keys, so they must not pile up without limit. A failed copy stops the
    change; a failed cleanup does not, and returns False so the response can report it.
    """
    path = _target_path(config, value)
    backup = f"{path}.bak-{stamp}"
    directory = str(PurePosixPath(path).parent)
    container = config.get("container")
    if container:
        result = subprocess.run(["docker", "exec", str(container), "cp", "-p", path, backup],
                                capture_output=True, text=True, timeout=15, check=False)
        if result.returncode != 0:
            raise ProvisionerError("container backup failed")
        listing = subprocess.run(["docker", "exec", str(container), "ls", "-1", directory],
                                 capture_output=True, text=True, timeout=15, check=False)
        if listing.returncode != 0:
            return False
        old = _own_backups(path, listing.stdout.splitlines())[:-BACKUPS_KEPT]
        if old:
            removed = subprocess.run(["docker", "exec", str(container), "rm", "-f", "--",
                                      *(f"{directory}/{name}" for name in old)],
                                     capture_output=True, text=True, timeout=15, check=False)
            return removed.returncode == 0
        return True
    shutil.copy2(path, backup)
    folder = Path(path).parent
    try:
        for name in _own_backups(path, [item.name for item in folder.iterdir()])[:-BACKUPS_KEPT]:
            (folder / name).unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _without_peer(text: str, public_key: str) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    sections: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.strip().startswith("[") and current:
            sections.append(current); current = []
        current.append(line)
    if current:
        sections.append(current)
    kept, removed = [], False
    for section in sections:
        joined = "".join(section)
        if section[0].strip() == "[Peer]" and re.search(rf"(?m)^\s*PublicKey\s*=\s*{re.escape(public_key)}\s*$", joined):
            removed = True
        else:
            kept.append(joined)
    return "".join(kept).rstrip() + "\n", removed


def _peer_block(public_key: str, psk: str, allowed_ip: str) -> str:
    return f"\n[Peer]\nPublicKey = {public_key}\nPresharedKey = {psk}\nAllowedIPs = {allowed_ip}\n"


def _update_clients_table(value: list, operation: str, public_key: str, allowed_ip: str | None) -> list:
    retained = [item for item in value if item.get("clientId") != public_key]
    if operation == "issue":
        retained.append({"clientId": public_key, "userData": {"allowedIps": allowed_ip,
                         "clientName": f"vpn-pulse-{fingerprint(public_key)}",
                         "creationDate": datetime.now(timezone.utc).strftime("%a %b %d %H:%M:%S %Y"),
                         "dataReceived": "0 B", "dataSent": "0 B", "latestHandshake": "never"}})
    return retained


def _run_live(config: dict, operation: str, public_key: str, allowed_ip: str | None, psk: str | None) -> None:
    prefix = config.get("live_command")
    if not isinstance(prefix, list) or not prefix or not all(isinstance(v, str) and v for v in prefix):
        raise ProvisionerError("live_command must be a fixed string array")
    command = [*prefix, "peer", public_key]
    temp_name = None
    container_temp = None
    try:
        if operation == "issue":
            fd, temp_name = tempfile.mkstemp(prefix="vpn-pulse-psk-")
            with open(fd, "w", encoding="ascii") as target:
                target.write(psk or "")
            Path(temp_name).chmod(0o600)
            psk_path = temp_name
            container = config.get("container")
            if container:
                if not isinstance(container, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", container):
                    raise ProvisionerError("invalid container name")
                container_temp = f"/tmp/vpn-pulse-psk-{secrets.token_hex(8)}"
                copied = subprocess.run(["docker", "cp", temp_name, f"{container}:{container_temp}"],
                                        capture_output=True, text=True, timeout=15, check=False)
                if copied.returncode != 0:
                    raise ProvisionerError("container PSK copy failed")
                psk_path = container_temp
            command += ["preshared-key", psk_path, "allowed-ips", str(allowed_ip)]
        else:
            command += ["remove"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
        if result.returncode != 0:
            raise ProvisionerError("live apply failed")
    finally:
        if temp_name:
            Path(temp_name).unlink(missing_ok=True)
        if container_temp:
            subprocess.run(["docker", "exec", str(config["container"]), "rm", "-f", container_temp],
                           capture_output=True, timeout=10, check=False)


def _scoped_peer_id(public_key: str, source_id: str | None = None) -> str:
    identifier = peer_id(public_key)
    return hashlib.sha256(f"{source_id}:{identifier}".encode()).hexdigest() if source_id else identifier


def _live_peers(config: dict[str, Any], source_id: str | None = None) -> list[dict[str, Any]] | None:
    command = config.get("inspect_command")
    if command is None:
        return None
    if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
        raise ProvisionerError("inspect_command must be a fixed string array")
    result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
    if result.returncode != 0:
        raise ProvisionerError("live inspect failed")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise ProvisionerError("live inspect returned no interface row")
    if len(lines[0].split("\t")) < 4:
        raise ProvisionerError("invalid interface row")
    peers: list[dict[str, Any]] = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) < 7 or not PUBLIC_KEY.fullmatch(fields[0]):
            raise ProvisionerError("live inspect returned invalid peer data")
        try:
            latest_handshake = int(fields[4])
            rx_bytes = int(fields[5])
            tx_bytes = int(fields[6])
        except ValueError as error:
            raise ProvisionerError("live inspect returned invalid counters") from error
        allowed_ips = [] if fields[3] in {"", "(none)"} else [v.strip() for v in fields[3].split(",")]
        peers.append({"peer_id": _scoped_peer_id(fields[0], source_id), "fingerprint": fingerprint(fields[0]),
                      "allowed_ips": allowed_ips, "latest_handshake": max(0, latest_handshake),
                      "rx_bytes": max(0, rx_bytes), "tx_bytes": max(0, tx_bytes)})
    identifiers = [peer["peer_id"] for peer in peers]
    if len(identifiers) != len(set(identifiers)):
        raise ProvisionerError("live inspect returned duplicate peers")
    return sorted(peers, key=lambda peer: peer["peer_id"])


def _apply(request: dict[str, Any], config: dict[str, Any], config_path: Path,
           table_path: Path | None) -> dict[str, Any]:
    operation, public_key = request["operation"], request["public_key"]
    allowed_ip = request.get("allowed_ip")
    lock_path = Path(config.get("lock_file") or f"{config_path}.vpn-pulse.lock")
    journal_path = Path(config.get("journal_file") or f"{config_path}.vpn-pulse-journal.json")
    with _locked(lock_path):
        journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
        idem = request["idempotency_key"]
        tombstone = "removed:" + peer_id(public_key)
        if operation == "issue" and idem.startswith("browser:") and tombstone in journal:
            raise ProvisionerError("device peer was already removed")
        if operation == "revoke" and idem.startswith("remove-"):
            journal[tombstone] = True
        if operation == "issue" and idem in journal:
            return {**journal[idem], "replayed": True}
        original = _read_target(config, str(config_path))
        peers = parse_awg_config(original)
        exists = any(peer.public_key == public_key for peer in peers)
        live_present = None
        if operation == "revoke":
            def present_on_interface():
                live = _live_peers(config)
                if live is None:
                    raise ProvisionerError("live inspection required")
                return any(peer["peer_id"] == peer_id(public_key) for peer in live)
            live_present = present_on_interface()
        if (operation == "issue" and exists) or (operation == "revoke" and not exists and not live_present):
            response = {"ok": True, "operation": operation, "fingerprint": fingerprint(public_key),
                        "changed": False}
            journal[idem] = response
            _atomic_write(journal_path, json.dumps(journal, sort_keys=True, separators=(",", ":")) + "\n")
            return response
        table_original = _read_target(config, str(table_path)) if table_path else None
        table = json.loads(table_original) if table_original is not None else None
        if table is not None:
            validate_clients_table(table)
        stamp = _backup_stamp()
        cleaned = _backup_target(config, str(config_path), stamp)
        if table_path:
            cleaned = _backup_target(config, str(table_path), stamp) and cleaned
        psk = base64.b64encode(secrets.token_bytes(32)).decode("ascii") if operation == "issue" else None
        changed_config = original.rstrip() + _peer_block(public_key, psk or "", str(allowed_ip)) if operation == "issue" else _without_peer(original, public_key)[0]
        try:
            _write_target(config, str(config_path), changed_config)
            if table_path and table is not None:
                changed_table = _update_clients_table(table, operation, public_key, allowed_ip)
                _write_target(config, str(table_path), json.dumps(changed_table, ensure_ascii=False, indent=2) + "\n")
            if operation == "issue" or live_present:
                _run_live(config, operation, public_key, allowed_ip, psk)
            if operation == "revoke" and present_on_interface():
                raise ProvisionerError("live removal not confirmed")
            readback = parse_awg_config(_read_target(config, str(config_path)))
            present = any(peer.public_key == public_key for peer in readback)
            if present != (operation == "issue"):
                raise ProvisionerError("persistent read-back failed")
        except Exception:
            # Removal is monotonic. A retry removes any remaining copy of the peer.
            if operation == "revoke":
                raise
            _write_target(config, str(config_path), original)
            if table_path and table_original is not None:
                _write_target(config, str(table_path), table_original)
            try:
                _run_live(config, "revoke", public_key, allowed_ip, psk)
            except Exception:
                pass
            raise
        response = {"ok": True, "operation": operation, "fingerprint": fingerprint(public_key),
                    "changed": True}
        journal[idem] = response
        _atomic_write(journal_path, json.dumps(journal, sort_keys=True, separators=(",", ":")) + "\n")
        return {**response, **({"preshared_key": psk} if psk else {}),
                **({} if cleaned else {"backup_cleanup": "failed"})}


def _reality_inbound(document: dict[str, Any], tag: str) -> dict[str, Any]:
    matches = [item for item in document.get("inbounds") or []
               if isinstance(item, dict) and item.get("tag") == tag and item.get("protocol") == "vless"]
    if len(matches) != 1:
        raise ProvisionerError("reality inbound not found")
    settings = matches[0].get("settings")
    if not isinstance(settings, dict) or not isinstance(settings.get("clients"), list):
        raise ProvisionerError("reality clients list not found")
    return matches[0]


def _fixed_command(config: dict[str, Any], name: str, *suffix: str, timeout: int = 15) -> subprocess.CompletedProcess:
    prefix = config.get(name)
    if not isinstance(prefix, list) or not prefix or not all(isinstance(value, str) and value for value in prefix):
        raise ProvisionerError(f"{name} must be a fixed string array")
    result = subprocess.run([*prefix, *suffix], capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise ProvisionerError(f"{name} failed")
    return result


def _execute_reality(request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    config_path = Path(_target_path(config, str(config["persistent_config"])))
    tag = config.get("inbound_tag")
    if not isinstance(tag, str) or not SAFE_LABEL.fullmatch(tag):
        raise ProvisionerError("invalid reality inbound tag")
    lock_path = Path(config.get("lock_file") or f"{config_path}.vpn-pulse.lock")
    journal_path = Path(config.get("journal_file") or f"{config_path}.vpn-pulse-journal.json")
    with _locked(lock_path):
        journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
        idem = request["idempotency_key"]
        if idem in journal:
            return {**journal[idem], "replayed": True}
        original = _read_target(config, str(config_path))
        try:
            document = json.loads(original)
        except json.JSONDecodeError as error:
            raise ProvisionerError("invalid Xray config") from error
        inbound = _reality_inbound(document, tag)
        clients = inbound["settings"]["clients"]
        client_id = request["client_id"]
        email = "vpnpulse-" + request["label"]
        existing = next((item for item in clients if item.get("id") == client_id), None)
        if any(item.get("email") == email and item.get("id") != client_id for item in clients):
            raise ProvisionerError("reality label already exists")
        if existing is None:
            clients.append({"id": client_id, "email": email,
                            "flow": str(config.get("flow") or "xtls-rprx-vision")})
        candidate = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        if request.get("dry_run") is True or config.get("writes_enabled") is not True:
            return {"ok": True, "dry_run": True, "operation": "reality_issue",
                    "credential_ref": hashlib.sha256(client_id.encode()).hexdigest()[:12],
                    "would_change": existing is None}
        fd, candidate_name = tempfile.mkstemp(prefix="vpn-pulse-xray-", suffix=".json")
        try:
            with open(fd, "w", encoding="utf-8", newline="\n") as target:
                target.write(candidate); target.flush()
            Path(candidate_name).chmod(0o600)
            _fixed_command(config, "test_command", candidate_name)
            cleaned = _backup_target(config, str(config_path), _backup_stamp())
            _write_target(config, str(config_path), candidate)
            try:
                _fixed_command(config, "api_add_command", candidate_name)
            except Exception:
                _write_target(config, str(config_path), original)
                with contextlib.suppress(Exception):
                    _fixed_command(config, "api_remove_command", f"-tag={tag}", email)
                raise
            readback = json.loads(_read_target(config, str(config_path)))
            saved = _reality_inbound(readback, tag)["settings"]["clients"]
            if sum(1 for item in saved if item.get("id") == client_id and item.get("email") == email) != 1:
                raise ProvisionerError("reality persistent read-back failed")
        finally:
            Path(candidate_name).unlink(missing_ok=True)
        response = {"ok": True, "operation": "reality_issue",
                    "credential_ref": hashlib.sha256(client_id.encode()).hexdigest()[:12],
                    "changed": existing is None}
        journal[idem] = response
        _atomic_write(journal_path, json.dumps(journal, sort_keys=True, separators=(",", ":")) + "\n")
        return {**response, **({} if cleaned else {"backup_cleanup": "failed"})}


def _inspect_reality(config: dict[str, Any]) -> dict[str, Any]:
    """Inspect the persistent Reality client set without returning reusable UUIDs."""
    config_path = Path(_target_path(config, str(config["persistent_config"])))
    tag = config.get("inbound_tag")
    if not isinstance(tag, str) or not SAFE_LABEL.fullmatch(tag):
        raise ProvisionerError("invalid reality inbound tag")
    lock_path = Path(config.get("lock_file") or f"{config_path}.vpn-pulse.lock")
    with _locked(lock_path):
        try:
            document = json.loads(_read_target(config, str(config_path)))
        except json.JSONDecodeError as error:
            raise ProvisionerError("invalid Xray config") from error
        clients = _reality_inbound(document, tag)["settings"]["clients"]
        references = []
        for client in clients:
            client_id = client.get("id") if isinstance(client, dict) else None
            if not isinstance(client_id, str):
                raise ProvisionerError("invalid reality client in persistent config")
            try:
                parsed = uuid.UUID(client_id)
            except ValueError as error:
                raise ProvisionerError("invalid reality client in persistent config") from error
            references.append(hashlib.sha256(str(parsed).encode()).hexdigest())
        return {"ok": True, "operation": "inspect", "kind": "xray-reality",
                "persistent_checked": True, "credential_refs": sorted(references),
                "client_count": len(references)}


XRAY_OPERATIONS = {"xray_add", "xray_remove"}
XRAY_FLOW = re.compile(r"^[a-z0-9-]{1,40}$")


def _xray_settings(config: dict[str, Any]) -> tuple[dict[str, Any], Path, list[str], dict[str, str]]:
    """The optional `xray` block of an awg-host: per-device VLESS clients beside the AWG peers."""
    xray = config.get("xray")
    if not isinstance(xray, dict) or not isinstance(xray.get("persistent_config"), str):
        raise ProvisionerError("xray operations not enabled")
    tags = xray.get("inbound_tags")
    if (not isinstance(tags, list) or not tags or len(set(tags)) != len(tags)
            or not all(isinstance(tag, str) and SAFE_LABEL.fullmatch(tag) for tag in tags)):
        raise ProvisionerError("invalid xray inbound tags")
    flows = xray.get("flows") or {}
    if not isinstance(flows, dict) or not all(tag in tags and isinstance(flow, str) and XRAY_FLOW.fullmatch(flow)
                                              for tag, flow in flows.items()):
        raise ProvisionerError("invalid xray flows")
    return xray, Path(_target_path(xray, xray["persistent_config"])), tags, flows


def _vless_inbound(document: dict[str, Any], tag: str) -> dict[str, Any]:
    matches = [item for item in document.get("inbounds") or []
               if isinstance(item, dict) and item.get("tag") == tag and item.get("protocol") == "vless"]
    if len(matches) != 1:
        raise ProvisionerError("xray inbound not found")
    settings = matches[0].get("settings")
    if not isinstance(settings, dict) or not isinstance(settings.get("clients"), list):
        raise ProvisionerError("xray clients list not found")
    return matches[0]


def _xray_live_present(xray: dict[str, Any], tag: str, email: str) -> bool:
    """Ask the running Xray. Its api commands exit 0 even when they fail, so only this read is trusted."""
    result = _fixed_command(xray, "api_users_command", f"-tag={tag}", f"-email={email}")
    return json.dumps(email) in result.stdout


def _execute_xray(request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    xray, config_path, tags, flows = _xray_settings(config)
    lock_path = Path(xray.get("lock_file") or f"{config_path}.vpn-pulse.lock")
    journal_path = Path(xray.get("journal_file") or f"{config_path}.vpn-pulse-journal.json")
    operation, client_id = request["operation"], request.get("client_id")
    email = "vpnpulse-" + request["label"]
    reference = hashlib.sha256(email.encode()).hexdigest()[:12]
    with _locked(lock_path):
        journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
        idem = request["idempotency_key"]
        if idem in journal:
            return {**journal[idem], "replayed": True}
        # Labels are never reused: once removed, a label stays removed, so an add that arrives late
        # (after a timeout on the site and the removal that followed) cannot bring the client back.
        removed_labels = set(journal.get("__removed__") or [])
        if operation == "xray_add" and email in removed_labels:
            raise ProvisionerError("xray label was removed")
        original = _read_target(xray, str(config_path))
        try:
            document = json.loads(original)
        except json.JSONDecodeError as error:
            raise ProvisionerError("invalid Xray config") from error
        changed = False
        for tag in tags:
            clients = _vless_inbound(document, tag)["settings"]["clients"]
            if any(not isinstance(item, dict) for item in clients):
                raise ProvisionerError("invalid xray client in persistent config")
            if operation == "xray_add":
                if any((item.get("email") == email) != (item.get("id") == client_id) for item in clients):
                    raise ProvisionerError("xray label or client id already used")
                if not any(item.get("id") == client_id for item in clients):
                    clients.append({"id": client_id, "email": email, **({"flow": flows[tag]} if tag in flows else {})})
                    changed = True
            elif any(item.get("email") == email for item in clients):
                clients[:] = [item for item in clients if item.get("email") != email]
                changed = True
        if request.get("dry_run") is True or xray.get("writes_enabled", config.get("writes_enabled")) is not True:
            return {"ok": True, "dry_run": True, "operation": operation, "credential_ref": reference,
                    "would_change": changed}
        candidate = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        cleaned = True
        live_changed = False
        fd, scratch = tempfile.mkstemp(prefix="vpn-pulse-xray-", suffix=".json")
        os.close(fd)
        Path(scratch).chmod(0o600)
        try:
            if changed:
                Path(scratch).write_text(candidate, encoding="utf-8")
                _fixed_command(xray, "test_command", scratch)
                cleaned = _backup_target(xray, str(config_path), _backup_stamp())
                _write_target(xray, str(config_path), candidate)
            try:
                for tag in tags:
                    present = _xray_live_present(xray, tag, email)
                    if operation == "xray_add" and not present:
                        inbound = _vless_inbound(document, tag)
                        client = next(item for item in inbound["settings"]["clients"] if item.get("email") == email)
                        # adu needs listen and port to build the inbound; only the new client goes in.
                        Path(scratch).write_text(json.dumps({"inbounds": [{
                            "tag": tag, "listen": inbound.get("listen"), "port": inbound.get("port"),
                            "protocol": "vless", "settings": {"decryption": "none", "clients": [client]}}]}),
                            encoding="utf-8")
                        _fixed_command(xray, "api_add_command", scratch)
                        live_changed = True
                    elif operation == "xray_remove" and present:
                        _fixed_command(xray, "api_remove_command", f"-tag={tag}", email)
                        live_changed = True
                    if _xray_live_present(xray, tag, email) != (operation == "xray_add"):
                        raise ProvisionerError("live xray change not confirmed")
            except Exception:
                # Removal is monotonic: a retry finishes it. A failed add leaves nothing behind.
                if operation == "xray_add":
                    if changed:
                        _write_target(xray, str(config_path), original)
                    for tag in tags:
                        with contextlib.suppress(Exception):
                            _fixed_command(xray, "api_remove_command", f"-tag={tag}", email)
                raise
        finally:
            Path(scratch).unlink(missing_ok=True)
        readback = json.loads(_read_target(xray, str(config_path)))
        for tag in tags:
            count = sum(1 for item in _vless_inbound(readback, tag)["settings"]["clients"]
                        if isinstance(item, dict) and item.get("email") == email
                        and (operation == "xray_remove" or item.get("id") == client_id))
            if count != (1 if operation == "xray_add" else 0):
                raise ProvisionerError("xray persistent read-back failed")
        response = {"ok": True, "operation": operation, "credential_ref": reference,
                    "changed": changed or live_changed}
        journal[idem] = response
        if operation == "xray_remove":
            journal["__removed__"] = sorted(removed_labels | {email})
        _atomic_write(journal_path, json.dumps(journal, sort_keys=True, separators=(",", ":")) + "\n")
        return {**response, **({} if cleaned else {"backup_cleanup": "failed"})}


def _inspect_xray(config: dict[str, Any]) -> dict[str, Any]:
    """Our clients (vpnpulse-*) in the persistent config, as references; UUIDs never leave the node."""
    xray, config_path, tags, _ = _xray_settings(config)
    document = json.loads(_read_target(xray, str(config_path)))
    references: set[str] = set()
    for tag in tags:
        for item in _vless_inbound(document, tag)["settings"]["clients"]:
            # Same reference as the add/remove responses: derived from the label, not the credential.
            if isinstance(item, dict) and str(item.get("email") or "").startswith("vpnpulse-"):
                references.add(hashlib.sha256(str(item["email"]).encode()).hexdigest()[:12])
    return {"xray_checked": True, "xray_credential_refs": sorted(references)}


def validate_request(request: dict[str, Any]) -> dict[str, Any]:
    allowed = {"operation", "public_key", "allowed_ip", "client_id", "label", "dry_run", "idempotency_key"}
    if set(request) - allowed:
        raise ProvisionerError("unknown request field")
    operation = request.get("operation")
    if operation not in {"inspect", "issue", "revoke", "reality_issue", *XRAY_OPERATIONS}:
        raise ProvisionerError("unsupported operation")
    if operation in {"issue", "revoke"}:
        public_key = request.get("public_key")
        if not isinstance(public_key, str) or not PUBLIC_KEY.fullmatch(public_key):
            raise ProvisionerError("invalid public key")
        key = request.get("idempotency_key")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
            raise ProvisionerError("invalid idempotency_key")
    if operation == "issue":
        allowed_ip = request.get("allowed_ip")
        try:
            network = ipaddress.ip_network(str(allowed_ip), strict=True)
        except ValueError as error:
            raise ProvisionerError("invalid allowed_ip") from error
        if network.prefixlen != network.max_prefixlen:
            raise ProvisionerError("allowed_ip must describe one host")
    if operation in {"reality_issue", "xray_add"} or (operation == "xray_remove" and "client_id" in request):
        try:
            parsed = uuid.UUID(str(request.get("client_id")), version=4)
        except (ValueError, AttributeError) as error:
            raise ProvisionerError("invalid reality client id") from error
        if str(parsed) != request.get("client_id"):
            raise ProvisionerError("invalid reality client id")
    if operation in {"reality_issue", *XRAY_OPERATIONS}:
        if not isinstance(request.get("label"), str) or not SAFE_LABEL.fullmatch(request["label"]):
            raise ProvisionerError("invalid reality label")
        key = request.get("idempotency_key")
        # "__…" names are the journal's own entries (the removed-label list), never a request key.
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key) or key.startswith("__"):
            raise ProvisionerError("invalid idempotency_key")
    return request


def execute(request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    request = validate_request(request)
    if request["operation"] == "inspect" and config.get("kind") == "xray-reality":
        return _inspect_reality(config)
    if request["operation"] == "reality_issue":
        if config.get("kind") != "xray-reality":
            raise ProvisionerError("reality operation not enabled")
        return _execute_reality(request, config)
    if request["operation"] in XRAY_OPERATIONS:
        if config.get("kind") != "awg-host":
            raise ProvisionerError("xray operation not enabled")
        return _execute_xray(request, config)
    config_path = Path(config["persistent_config"])
    peers = parse_awg_config(_read_target(config, str(config_path)))
    table_count = None
    client_metadata: dict[str, dict[str, Any]] = {}
    if config.get("clients_table"):
        table = json.loads(_read_target(config, config["clients_table"]))
        table_count = validate_clients_table(table)
        for item in table:
            data = item.get("userData") if isinstance(item.get("userData"), dict) else {}
            client_metadata[peer_id(item["clientId"])] = {
                "client_label": str(data.get("clientName") or "")[:160] or None,
                "created_at": str(data.get("creationDate") or "")[:80] or None,
            }
    operation = request["operation"]
    if operation == "inspect":
        persistent_peers: list[dict[str, Any]] = []
        all_peers = [(None, None, config, peers, client_metadata)]
        source_ids: set[str] = set()
        for index, raw_source in enumerate(config.get("inventory_sources") or []):
            if not isinstance(raw_source, dict):
                raise ProvisionerError("inventory source must be an object")
            source_id = raw_source.get("id") or f"legacy-{index + 1}"
            if not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", source_id):
                raise ProvisionerError("invalid inventory source id")
            if source_id in source_ids:
                raise ProvisionerError("duplicate inventory source id")
            source_ids.add(source_id)
            source = dict(raw_source)
            source_path = Path(source["persistent_config"])
            source_peers = parse_awg_config(_read_target(source, str(source_path)))
            source_meta: dict[str, dict[str, Any]] = {}
            if source.get("clients_table"):
                source_table = json.loads(_read_target(source, source["clients_table"]))
                validate_clients_table(source_table)
                for item in source_table:
                    data = item.get("userData") if isinstance(item.get("userData"), dict) else {}
                    source_meta[peer_id(item["clientId"])] = {
                        "client_label": str(data.get("clientName") or "")[:160] or None,
                        "created_at": str(data.get("creationDate") or "")[:80] or None,
                    }
            all_peers.append((source_id, str(source.get("label") or source_id)[:80], source, source_peers, source_meta))
        live_peers: list[dict[str, Any]] = []
        live_checked = True
        for source_id, source_label, source, source_peers, source_meta in all_peers:
            for peer in source_peers:
                raw_identifier = peer_id(peer.public_key)
                metadata = dict(source_meta.get(raw_identifier, {}))
                if source_label and not metadata.get("client_label"):
                    metadata["client_label"] = f"{source_label} · {peer.fingerprint[-6:]}"
                persistent_peers.append({"peer_id": _scoped_peer_id(peer.public_key, source_id),
                                         "fingerprint": peer.fingerprint,
                                         "allowed_ips": list(peer.allowed_ips), **metadata})
            source_live = _live_peers(source, source_id)
            if source_live is None:
                live_checked = False
            else:
                live_peers.extend(source_live)
        persistent_peers.sort(key=lambda peer: peer["peer_id"])
        live_peers.sort(key=lambda peer: peer["peer_id"])
        identifiers = [peer["peer_id"] for peer in persistent_peers]
        if len(identifiers) != len(set(identifiers)):
            raise ProvisionerError("inventory sources returned duplicate peers")
        persistent = sorted(peer["fingerprint"] for peer in persistent_peers)
        if not live_checked:
            live_peers_result = None
        else:
            live_peers_result = live_peers
        live = sorted(peer["fingerprint"] for peer in live_peers_result) if live_peers_result is not None else None
        xray_view = {}
        if config.get("kind") == "awg-host" and config.get("xray"):
            try:
                xray_view = _inspect_xray(config)
            except Exception:  # AWG confirmations (bans included) must not depend on the Xray file
                xray_view = {"xray_checked": False}
        return {**xray_view, "ok": True, "peer_count": len(persistent_peers), "clients_table_count": table_count,
                "fingerprints": persistent, "persistent_peers": persistent_peers,
                "live_checked": live is not None,
                "live_peer_count": len(live) if live is not None else None,
                "live_fingerprints": live,
                "live_peers": live_peers_result,
                "persistent_live_match": live == persistent if live is not None else None}
    if operation == "issue" and config.get("managed_subnet"):
        subnet = ipaddress.ip_network(config["managed_subnet"])
        if ipaddress.ip_interface(request["allowed_ip"]).ip not in subnet:
            raise ProvisionerError("address outside managed subnet")
    if operation == "issue":
        wanted = ipaddress.ip_network(str(request["allowed_ip"]))
        # WireGuard silently moves an address to the newest peer: the old one would lose its link.
        if any(peer.public_key != request["public_key"] and any(
                ipaddress.ip_network(str(item), strict=False) == wanted for item in peer.allowed_ips) for peer in peers):
            raise ProvisionerError("address already used by another peer")
    fp = fingerprint(request["public_key"])
    if request.get("dry_run") is True or config.get("writes_enabled") is not True:
        return {"ok": True, "dry_run": True, "operation": operation, "fingerprint": fp,
                "would_change": (fp not in {p.fingerprint for p in peers}) if operation == "issue"
                                else (fp in {p.fingerprint for p in peers})}
    return _apply(request, config, config_path, Path(config["clients_table"]) if config.get("clients_table") else None)


def forced_command(original_command: str, *, config_path: Path = Path("/etc/vpn-pulse-provisioner/config.json")) -> dict[str, Any]:
    if original_command != "vpn-pulse-provisioner":
        raise ProvisionerError("forced command required")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    raw = sys.stdin.buffer.read(65_537)
    if not raw or len(raw) > 65_536:
        raise ProvisionerError("request size invalid")
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise ProvisionerError("request must be an object")
    return execute(request, config)

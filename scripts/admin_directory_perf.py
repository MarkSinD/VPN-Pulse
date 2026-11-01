"""Build a secret-free Admin Directory dataset and measure representative SQL v2 reads."""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import statistics
import tempfile
import time
import uuid
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))

from vpnpulse.admin_directory_repository import AdminDirectoryRepository
from vpnpulse.storage import apply_migrations, connect

NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)


def rss_bytes() -> int:
    """Return the current resident set without an optional third-party dependency."""
    if os.name == "nt":
        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb,
        ):
            return int(counters.WorkingSetSize)
        return 0
    statm = Path("/proc/self/statm")
    if statm.exists():
        return int(statm.read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    return 0


def percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * quantile) - 1))]


def build(members: int, peers: int):
    descriptor, raw_path = tempfile.mkstemp(prefix="vpnpulse-admin-directory-", suffix=".sqlite3")
    os.close(descriptor)
    path = Path(raw_path)
    path.unlink(missing_ok=True)
    db = connect(path)
    apply_migrations(db, ROOT / "migrations")
    stamp = NOW.isoformat()
    with db:
        for index in range(3):
            db.execute("INSERT INTO servers VALUES (?,?,?,?,?,?,?)",
                       (f"s{index}", f"s{index}", "awg-host", 1, index, stamp, stamp))
        member_rows = []
        for index in range(members):
            member_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"member:{index}"))
            name = f"Person {index:04d}"
            member_rows.append((member_id, b"x", index.to_bytes(8, "big"), name, f"person{index}",
                                "active", stamp, stamp, stamp, f"P{index:05d}", name.casefold(), name.casefold()))
        db.executemany("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", member_rows)
        peer_rows, assignment_rows, usage_rows = [], [], []
        for index in range(peers):
            peer_id = uuid.uuid5(uuid.NAMESPACE_URL, f"peer:{index}").hex
            member_id = member_rows[index % members][0]
            server = f"s{index % 3}"
            address = f"10.{index // 65025}.{(index // 255) % 255}.{index % 255}/32"
            label = f"Key {index:05d}"
            peer_rows.append((peer_id, server, f"public-{index}", peer_id[:12], json.dumps([address]),
                              label, "legacy", "present", None, stamp, stamp, None, stamp, index, index,
                              0, f"{label.casefold()} {address}", f"4:{index:032x}"))
            assignment_rows.append((str(uuid.uuid5(uuid.NAMESPACE_URL, f"assignment:{index}")), peer_id,
                                    member_id, "legacy", "imported", None, stamp, None))
            if index % 2 == 0:
                usage_rows.append((peer_id, NOW.date().isoformat(), index * 10, index * 20, 1, 0))
        db.executemany("INSERT INTO vpn_peer_inventory VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", peer_rows)
        db.executemany("INSERT INTO vpn_peer_assignments VALUES (?,?,?,?,?,?,?,?)", assignment_rows)
        db.executemany("INSERT INTO vpn_peer_usage_daily VALUES (?,?,?,?,?,?)", usage_rows)
    return path, db


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--members", type=int, default=500)
    parser.add_argument("--peers", type=int, default=5000)
    parser.add_argument("--runs", type=int, default=8)
    parser.add_argument("--deep-pages", type=int, default=100)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    path, db = build(args.members, args.peers)
    directory = AdminDirectoryRepository(db, cursor_secret="synthetic-performance", now=lambda: NOW)
    workloads = {
        "members_name": lambda: directory.members(params={"sort": "name", "direction": "asc"}, limit=25, cursor=None),
        "members_traffic": lambda: directory.members(params={"sort": "traffic", "direction": "desc"}, limit=25, cursor=None),
        "peers_address": lambda: directory.peers(params={"sort": "address", "direction": "asc"}, limit=25, cursor=None),
        "peers_owner": lambda: directory.peers(params={"sort": "owner", "direction": "asc"}, limit=25, cursor=None),
        "peer_search": lambda: directory.peers(params={"q": "Key 04999", "sort": "label", "direction": "asc"}, limit=25, cursor=None),
    }
    result = {"dataset": {"members": args.members, "peers": args.peers}, "timings_ms": {}}
    baseline_rss = rss_bytes()
    peak_rss = baseline_rss
    for name, call in workloads.items():
        call()
        values = []
        for _ in range(args.runs):
            started = time.perf_counter(); call(); values.append((time.perf_counter() - started) * 1000)
            peak_rss = max(peak_rss, rss_bytes())
        result["timings_ms"][name] = {"p50": round(statistics.median(values), 2),
                                             "p95": round(percentile(values, .95), 2),
                                             "max": round(max(values), 2)}
    cursor = None
    seen: set[str] = set()
    duplicates = 0
    pages = 0
    deep_started = time.perf_counter()
    while pages < args.deep_pages:
        page = directory.peers(
            params={"sort": "address", "direction": "asc"}, limit=50, cursor=cursor,
        )
        for item in page["items"]:
            if item["id"] in seen:
                duplicates += 1
            seen.add(item["id"])
        pages += 1
        cursor = page["next_cursor"]
        if not cursor:
            break
    expected_pages = min(args.deep_pages, (args.peers + 49) // 50)
    expected_items = min(args.peers, args.deep_pages * 50)
    expected_complete = args.peers <= args.deep_pages * 50
    deep_passed = (args.deep_pages == 0 or
                   (pages == expected_pages and len(seen) == expected_items and duplicates == 0
                    and (cursor is None) == expected_complete))
    result["deep_pagination"] = {
        "skipped": args.deep_pages == 0,
        "pages": pages,
        "items": len(seen),
        "duplicates": duplicates,
        "complete": None if args.deep_pages == 0 else cursor is None,
        "elapsed_ms": round((time.perf_counter() - deep_started) * 1000, 2),
        "passed": deep_passed,
    }
    page_names = ("members_name", "members_traffic", "peers_address", "peers_owner")
    page_passed = all(result["timings_ms"][name]["p95"] <= 150 for name in page_names)
    search_passed = result["timings_ms"]["peer_search"]["p95"] <= 250
    memory_delta_mb = round(max(0, peak_rss - baseline_rss) / 1024 / 1024, 2)
    memory_passed = baseline_rss == 0 or memory_delta_mb <= 30
    result["memory"] = {"rss_delta_mb": memory_delta_mb, "budget_mb": 30, "passed": memory_passed}
    result["budget"] = {
        "page_p95_ms": 150,
        "search_p95_ms": 250,
        "page_passed": page_passed,
        "search_passed": search_passed,
        "passed": page_passed and search_passed and memory_passed and deep_passed,
    }
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True); args.output.write_text(text, encoding="utf-8")
    print(text, end="")
    db.close(); path.unlink(missing_ok=True)
    return 0 if result["budget"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

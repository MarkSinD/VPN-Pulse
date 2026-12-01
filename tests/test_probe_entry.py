"""The entry probe passes a transport only when the echo is the exit address."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

PATH = Path(__file__).parents[1] / "deploy" / "probe-entry" / "vpn-pulse-probe-entry"
loader = SourceFileLoader("probe_entry", str(PATH))
probe = module_from_spec(spec_from_loader("probe_entry", loader))
loader.exec_module(probe)

EXIT, ENTRY = "198.51.100.7", "203.0.113.9"


def test_only_the_exit_address_passes():
    assert probe.classify(EXIT + "\n", EXIT, ENTRY) is None
    assert probe.classify(ENTRY, EXIT, ENTRY) == "LEFT_FROM_ENTRY"
    assert probe.classify("192.0.2.1", EXIT, ENTRY) == "WRONG_EXIT"
    assert probe.classify("", EXIT, ENTRY) == "NO_ANSWER"
    assert probe.classify("<html>captive</html>", EXIT, ENTRY) == "NO_ANSWER"


def test_each_transport_is_reported_and_a_crash_does_not_hide_the_others():
    def boom(_config):
        raise RuntimeError("no binary")

    checks = (("handshake", "AWG", lambda c: (None, 900)), ("https", "XHTTP", boom),
              ("tcp", "REALITY", lambda c: ("LEFT_FROM_ENTRY", 1200)))
    found = probe.results({"target": "nl-1"}, checks)
    assert [(r["check"], r["result"], r["error_code"]) for r in found] == [
        ("handshake", "success", None), ("https", "failure", "XHTTP_CHECK_CRASHED_RuntimeError"),
        ("tcp", "failure", "REALITY_LEFT_FROM_ENTRY")]
    assert all(r["target_id"] == "nl-1" and r["not_run_reason"] is None for r in found)

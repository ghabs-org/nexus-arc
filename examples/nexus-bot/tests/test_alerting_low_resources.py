"""Low memory, swap or disk space reaches Telegram once per incident."""

import asyncio
from collections import namedtuple

import pytest

alerting = pytest.importorskip("src.alerting")

GB = 1024**3
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def state_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(alerting, "NEXUS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ALERT_LOW_RESOURCE_PERCENT", raising=False)
    return tmp_path / "state"


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(alerting, "emit_alert", lambda message, **kw: messages.append(message) or True)
    return messages


@pytest.fixture
def machine(monkeypatch):
    """Percent free of each resource; a missing one cannot be read."""
    free = {"Memory": 40, "Swap": 40, "Disk": 40}
    monkeypatch.setattr(
        alerting, "_read_free_resources", lambda path: {name: (value * GB, 100 * GB) for name, value in free.items()}
    )
    return free


def check(system=None):
    system = system or alerting.AlertingSystem()
    asyncio.run(system._check_resources())
    return system


def test_enough_of_everything_sends_nothing(machine, sent):
    machine.update(Memory=10, Swap=10, Disk=10)
    check()
    assert sent == []


@pytest.mark.parametrize("name", ["Memory", "Swap", "Disk"])
def test_each_resource_is_reported_by_name_with_what_is_left(machine, sent, name):
    machine[name] = 9
    check()
    assert len(sent) == 1
    assert f"• {name}: 9.0 GB of 100.0 GB free" in sent[0]
    assert sent[0].count("•") == 1


def test_an_incident_is_reported_once_even_after_a_restart(machine, sent):
    machine["Swap"] = 0
    system = check()
    check(system)
    check()
    assert len(sent) == 1


def test_a_second_resource_is_reported_without_repeating_the_first(machine, sent):
    machine["Swap"] = 0
    system = check()
    machine["Disk"] = 5
    check(system)
    assert len(sent) == 2
    assert "Disk" in sent[1] and "Swap" not in sent[1]


def test_hovering_around_the_limit_is_one_incident_and_recovery_ends_it(machine, sent):
    system = alerting.AlertingSystem()
    for free in (9, 11, 9, 14, 9):
        machine["Memory"] = free
        check(system)
    assert len(sent) == 1
    for free in (15, 9):
        machine["Memory"] = free
        check(system)
    assert len(sent) == 2


def test_a_resource_that_cannot_be_read_for_a_while_is_not_reported_again(machine, sent):
    machine["Disk"] = 3
    system = check()
    del machine["Disk"]
    check(system)
    machine["Disk"] = 3
    check(system)
    assert len(sent) == 1


def test_a_refused_alert_is_retried_until_it_is_delivered(machine, monkeypatch):
    answers, sent = [False, True], []
    monkeypatch.setattr(alerting, "emit_alert", lambda message, **kw: sent.append(message) or answers.pop(0))
    machine["Disk"] = 3
    system = alerting.AlertingSystem()
    for _ in range(3):
        check(system)
    assert len(sent) == 2


def test_the_limit_can_be_changed_or_turned_off(machine, sent, monkeypatch):
    machine["Disk"] = 18
    monkeypatch.setenv("ALERT_LOW_RESOURCE_PERCENT", "20")
    check()
    assert len(sent) == 1 and "Limit: 20% free" in sent[0]
    machine["Memory"] = 0
    monkeypatch.setenv("ALERT_LOW_RESOURCE_PERCENT", "0")
    check()
    assert len(sent) == 1


def test_the_regular_check_includes_resources(machine, sent, monkeypatch):
    system = alerting.AlertingSystem()

    async def nothing():
        return None

    for name in ("_check_error_rates", "_check_stuck_workflows", "_check_agent_failures", "_check_router_plugin"):
        monkeypatch.setattr(system, name, nothing)
    machine["Memory"] = 2
    asyncio.run(system.check_for_alerts())
    assert len(sent) == 1


def fake_meminfo(monkeypatch, tmp_path, text):
    source = tmp_path / "meminfo"
    source.write_text(text)
    real_open = open
    monkeypatch.setattr(
        "builtins.open", lambda path, *a, **k: real_open(source if path == "/proc/meminfo" else path, *a, **k)
    )


def test_figures_come_from_available_memory_and_usable_disk_space(monkeypatch, tmp_path):
    fake_meminfo(
        monkeypatch,
        tmp_path,
        "MemTotal: 1000 kB\nMemFree: 10 kB\nMemAvailable: 400 kB\n"
        "SwapTotal: 200 kB\nSwapFree: 50 kB\nHugePages_Total: 0\n",
    )
    # 100 in total, of which 5 are reserved for root.
    monkeypatch.setattr(alerting.shutil, "disk_usage", lambda path: Usage(100, 90, 5))
    assert alerting._read_free_resources("/") == {
        "Memory": (400 * 1024, 1000 * 1024),
        "Swap": (50 * 1024, 200 * 1024),
        "Disk": (5, 95),
    }


def test_a_machine_without_swap_or_readable_figures_reports_nothing(monkeypatch, tmp_path, sent):
    monkeypatch.setattr(alerting.shutil, "disk_usage", lambda path: (_ for _ in ()).throw(OSError("gone")))
    fake_meminfo(monkeypatch, tmp_path, "MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    assert set(alerting._read_free_resources("/")) == {"Memory"}
    check()
    fake_meminfo(monkeypatch, tmp_path, "unexpected\n")
    assert alerting._read_free_resources("/") == {}
    check()
    assert sent == []

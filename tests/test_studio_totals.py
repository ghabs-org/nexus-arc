"""Totals are the same from files and from a database, and match a call-by-call sum."""

import os
import random
import uuid
from collections import Counter
from types import SimpleNamespace

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_routing import estimate_cost
from nexus.core.studio_totals import count, usage

TABLE = {
    "models": {
        "vendor/plain": {"input_per_mtok": 2.0, "output_per_mtok": 10.0},
        "vendor/tiered*": {
            "input_per_mtok": 1.0,
            "output_per_mtok": 5.0,
            "long_context": {
                "above_input_tokens": 100_000,
                "input_per_mtok": 2.0,
                "output_per_mtok": 7.5,
            },
        },
    }
}


@pytest.fixture(params=["files", "sql"])
def studio(request, tmp_path, monkeypatch):
    options = {}
    if request.param == "sql":
        url = os.environ.get("NEXUS_STUDIO_TEST_DATABASE_URL")
        options["state_options"] = {
            "url": url or f"sqlite:///{tmp_path}/state.sqlite",
            "namespace": uuid.uuid4().hex,
        }
    service = StudioService(tmp_path, **options)
    monkeypatch.setattr(service.telemetry, "pricing_table", lambda actor=None: TABLE)
    yield service
    service.close()


def put(studio, collection, **fields):
    record = {"id": uuid.uuid4().hex, **fields}
    studio._write(studio._path(collection, record["id"]), record)
    return record


def calls(studio, number=60):
    pick = random.Random(7)
    rows = []
    for _ in range(number):
        prompt, completion = pick.choice([0, 1, 99_999, 100_000, 100_001, 300_000]), pick.randrange(9)
        tokens = {"prompt_tokens": prompt, "completion_tokens": completion}
        rows.append(
            put(
                studio,
                "invocation-traces",
                run_id="r",
                owner_id=pick.choice(["ann", "bo", None]),
                provider=pick.choice(["agent-link", "codex", None]),
                model=pick.choice(["vendor/plain", "vendor/tiered-1", "vendor/other", None]),
                agent=pick.choice(["writer", None]),
                status=pick.choice(["completed", "failed"]),
                created_at=f"2026-{pick.choice(['11-30', '12-01', '12-02'])}T10:00:00+00:00",
                duration_seconds=pick.choice([0, 0.5, 1.25, None]),
                usage=pick.choice(
                    [tokens, {**tokens, "total_tokens": 7}, {"prompt_tokens": prompt}, None]
                ),
            )
        )
    return rows


def test_usage_matches_a_call_by_call_sum(studio):
    rows = [r for r in calls(studio) if r["created_at"] >= "2026-12-01" and r["owner_id"] == "ann"]
    expected, sums = Counter(), Counter()
    for row in rows:
        tokens = row["usage"] or {}
        prompt, completion = tokens.get("prompt_tokens", 0), tokens.get("completion_tokens", 0)
        usd, source = estimate_cost(TABLE, row["provider"], row["model"], prompt, completion)
        key = (row["created_at"][:10], row["provider"], row["model"], row["agent"], source)
        expected[key] += 1
        sums["usd"] += usd or 0
        sums["prompt"] += prompt
        sums["total"] += tokens.get("total_tokens", prompt + completion)
        sums["seconds"] += row["duration_seconds"] or 0
        sums["timed"] += bool(row["duration_seconds"])
        sums["reported"] += bool(tokens)
        sums["metered"] += "completion_tokens" in tokens

    groups = usage(studio, TABLE, ("day", "agent"), since="2026-12-01", owner="ann")
    found = Counter()
    for g in groups:
        found[(g["day"], g["provider"], g["model"], g["agent"], g["source"])] += g["calls"]
    assert found == expected and expected
    assert sum(g["usd"] or 0 for g in groups) == pytest.approx(sums["usd"], abs=1e-4)
    assert sum(g["prompt_tokens"] for g in groups) == sums["prompt"]
    assert sum(g["total_tokens"] for g in groups) == sums["total"]
    assert sum(g["seconds"] for g in groups) == pytest.approx(sums["seconds"])
    assert sum(g["timed"] for g in groups) == sums["timed"]
    assert sum(g["calls"] for g in groups if g["reported"]) == sums["reported"]
    assert sum(g["calls"] for g in groups if g["metered"]) == sums["metered"]


def test_a_daily_total_is_not_priced_as_one_long_call(studio):
    from datetime import UTC, datetime

    for _ in range(3):  # 180K tokens in the day, but no call over 100K
        put(
            studio,
            "invocation-traces",
            provider="agent-link",
            model="vendor/tiered-1",
            created_at=datetime.now(UTC).isoformat(),
            usage={"prompt_tokens": 60_000, "completion_tokens": 0},
        )
    result = studio.telemetry.summarize_usage(None)
    assert result["items"][0]["cost_usd"] == result["providers"][0]["cost_usd"] == 0.18
    assert {row["usd"] for row in result["breakdown"]} == {0.18}
    assert studio.spend_limits.spend()["usd"] == 0.18


def test_count_filters_by_owner_and_linked_record(studio):
    for index, (owner, status) in enumerate(
        [("ann", "completed"), ("ann", "failed"), ("bo", "completed"), ("", "completed")]
    ):
        for collection in ("runs", "evaluation-reports"):
            record = {
                "id": f"r{index}", "kind": "evaluation", "status": status, "ok": index > 0,
                "owner_id": None if collection == "runs" else owner, "requester_nexus_id": owner,
            }
            studio._write(studio._path(collection, record["id"]), record)
    assert count(studio, "runs", ("status",)) == {("completed",): 3, ("failed",): 1}
    assert count(studio, "runs", ("ok",)) == {(True,): 3, (False,): 1}
    assert count(studio, "runs", owner="ann").total() == 2
    linked = {"inside": ("runs", "completed")}
    assert count(studio, "evaluation-reports", **linked).total() == 3
    assert count(studio, "evaluation-reports", owner="ann", **linked).total() == 1
    assert count(studio, "missing").total() == 0


def test_feedback_counts_one_accounts_ratings(studio):
    for owner, rating in (("desktop", 1), ("desktop", 1), ("desktop", -1), ("other", 1)):
        put(studio, "response-feedback", owner_id=owner, rating=rating)
    assert studio.collaboration.count_feedback(None) == {"1": 2, "-1": 1}


def test_records_since_and_nested_fields(studio):
    for day, build in (("01", "a"), ("02", "b"), ("03", "b")):
        put(studio, "things", timestamp=f"2026-12-{day}T00:00:00+00:00", metadata={"build_id": build})
    since = studio.records("things", limit=None, since=("timestamp", "2026-12-02T00:00:00+00:00"))
    assert len(since) == 2
    assert len(studio.records("things", limit=None, **{"metadata.build_id": ("a", "c")})) == 1


def test_metrics_and_overview_do_not_load_every_record_from_a_database(studio, monkeypatch):
    if not studio.sql_state:
        pytest.skip("File state has to read the files")
    calls(studio, 5)
    put(studio, "runs", kind="chat", status="completed", requester_nexus_id=None)
    put(studio, "tool-traces", tool="search", ok=False)
    load, unlimited = studio.sql_state.records, []

    def records(collection, limit=None, **options):
        filtered = {"id", "metadata.build_id"} & options.keys()
        if limit is None and not filtered:
            unlimited.append(collection)
        return load(collection, limit, **options)

    monkeypatch.setattr(studio, "sql_state", SimpleNamespace(
        records=records, count=studio.sql_state.count, usage=studio.sql_state.usage,
        engine=studio.sql_state.engine, get=studio.sql_state.get,
    ))
    from nexus.core.studio_overview import StudioOverview

    text = studio.telemetry.export_prometheus_metrics(None)
    assert 'nexus_runs_total{kind="chat",status="completed"} 1' in text
    assert 'nexus_tool_calls_total{tool="search",status="failed"} 1' in text
    StudioOverview(studio).summary(None)
    studio.telemetry.summarize_usage(None)
    studio.spend_limits.spend()
    assert unlimited == []
    monkeypatch.undo()

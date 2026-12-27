"""Requests of Ghabs, decided through the real Approval inbox route."""

import json
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nexus.core import studio_ghabs_requests as requests
from nexus.core.models import AgentResult
from nexus.core.studio_ghabs import PREFIX
from tests.test_studio_ghabs import BOTH, client, storage  # noqa: F401
from tests.test_studio_team import team, wait  # noqa: F401

A = {"kind": "agents", "id": "ghabs-writer"}
W = {"kind": "workflows", "id": "ghabs-story"}
INBOX = "/api/workbench/inbox"


@pytest.fixture
def studio(client, team):  # noqa: F811
    rpc, call = client
    service, policy, manager, request, calls = team

    def ask(name, /, **args):
        return rpc("tools/call", {"name": name, "arguments": args})[1]["result"]

    def asked(name, /, **args):
        result = ask(name, **args)
        assert not result["isError"], (name, args)
        assert result["structuredContent"]["status"] == "pending"
        return result["structuredContent"]

    def item(entry, user="owner", **kwargs):
        return request(f"{INBOX}/ghabs-{entry['request_id']}", user=user, **kwargs)

    def decide(entry, decision="approve", user="owner", digest=None, **kwargs):
        digest = digest or item(entry)[1].get("digest")
        body = {"digest": digest, "decision": decision, "confirm": True}
        return request(f"{INBOX}/ghabs-{entry['request_id']}/review", body, user=user, **kwargs)

    def events(entry):
        found = service.records("ghabs-audit", limit=None, request_id=entry["request_id"])
        return sorted(event["event"] for event in found)

    def later(monkeypatch, **delta):
        monkeypatch.setattr(requests, "_now", lambda: datetime.now(UTC) + timedelta(**delta))

    return SimpleNamespace(
        **{"service": service, "policy": policy, "manager": manager, "request": request},
        **{"calls": calls, "rpc": rpc, "call": call, "ask": ask, "asked": asked},
        **{"item": item, "decide": decide, "events": events, "later": later},
        ids=lambda kind: [i["id"] for i in service.definitions(kind)],
        status=lambda e: next(
            r for r in call("studio_status")["requests"] if r["request_id"] == e["request_id"]
        ),
    )


@BOTH
def test_ask_approve_run_once(studio):
    entry = studio.asked("create", **A, name="Writer", instructions="Write.\n\nBe brief.")
    # Asking changes nothing. The same question again is the same request.
    assert studio.ids("agents") == ["reviewer"] and not studio.calls
    assert studio.asked("create", **A, name="Writer", instructions="Write.\n\nBe brief.") == entry
    (listed,) = studio.request(INBOX, user="owner")[1]["items"]
    assert (listed["kind"], listed["title"]) == ("ghabs", "Create agent ghabs-writer")
    assert listed["actions"] == ["approve", "reject"] and "detail" not in listed
    shown = studio.item(entry)[1]["detail"]
    assert shown["problem"] is None
    assert shown["request"]["project"] == "sample" and shown["request"]["before"] is None
    assert shown["request"]["args"]["instructions"] == "Write.\n\nBe brief."
    left = datetime.fromisoformat(entry["expires_at"]) - datetime.now(UTC)
    assert timedelta(minutes=58) < left <= timedelta(hours=1)
    status, done = studio.decide(entry)
    assert (status, done["status"]) == (200, "done")
    saved = studio.call("inspect", **A)
    # What was shown is what was saved.
    assert saved["document"] == shown["request"]["after"]
    assert saved["revision"] == done["revision"]

    launch = {**A, "task": "Fable", "idempotency_key": secrets.token_hex(12)}
    entry = studio.asked("launch", **launch)
    shown = studio.item(entry)[1]
    assert shown["detail"]["request"]["args"]["task"] == "Fable"
    assert shown["detail"]["request"]["context"]["agents"][A["id"]] == saved["document"]
    status, done = studio.decide(entry)
    assert (status, done["status"]) == (200, "done")
    run = wait(studio.service, {"id": done["run_id"]})
    assert run["status"] == "completed" and run["requester_nexus_id"] == "ghabs"
    # A second approval of the same request and a repeated question start nothing.
    assert studio.decide(entry, digest=shown["digest"])[0] == 400
    assert studio.item(entry)[0] == 404
    again = studio.ask("launch", **launch)["structuredContent"]
    assert (again["status"], again["run_id"]) == ("done", run["id"])
    assert studio.ask("launch", **{**launch, "task": "Other"})["isError"]
    assert len(studio.calls) == 1
    assert studio.status(entry)["status"] == "done"
    assert studio.events(entry) == ["approved", "done", "requested"]
    assert studio.request(INBOX, user="owner")[1]["items"] == []


@BOTH
def test_edit_restore_delete_show_before_and_after(studio):
    first = studio.call("create", **A, name="Writer", instructions="One", model="gpt-5")
    entry = studio.asked(
        "edit", **A, name="Writer 2", instructions="Two", revision=first["revision"]
    )
    request = studio.item(entry)[1]["detail"]["request"]
    assert request["before"]["spec"]["purpose"] == "One"
    assert request["after"]["spec"]["purpose"] == "Two" and "model" not in request["after"]["spec"]
    second = studio.decide(entry)[1]
    assert studio.call("inspect", **A)["document"] == request["after"]
    entry = studio.asked("activate", **A, version=first["revision"], revision=second["revision"])
    request = studio.item(entry)[1]["detail"]["request"]
    assert request["after"]["spec"]["model"] == "gpt-5"
    third = studio.decide(entry)[1]
    assert studio.call("inspect", **A)["document"] == request["after"]

    steps = [{"id": "draft", "agent_type": A["id"]}]
    story = studio.call("create", **W, name="Story", description="Old", steps=steps)
    steps = [{"id": "draft", "agent_type": A["id"], "prompt": "Again"}]
    entry = studio.asked("edit", **W, name="Story", steps=steps, revision=story["revision"])
    request = studio.item(entry)[1]["detail"]["request"]
    story = studio.decide(entry)[1]
    assert studio.call("inspect", **W)["document"] == request["after"]
    assert studio.ask("delete", **A, revision=third["revision"])["isError"]
    entry = studio.asked("delete", **W, revision=story["revision"])
    assert studio.item(entry)[1]["detail"]["request"]["before"] == request["after"]
    assert studio.decide(entry)[1]["status"] == "done"
    assert studio.ids("workflows") == []


@BOTH
def test_only_a_signed_in_owner_decides(studio, monkeypatch):
    studio.policy.bindings["second"] = "owner"
    entry = studio.asked("create", **A, name="Writer", instructions="Write")
    digest = studio.item(entry)[1]["digest"]
    # An API token of the owner, with the owner role.
    token = studio.request(
        "/api/workbench/api-tokens", {"name": "bot", "role": "owner"}, user="owner"
    )
    if token[0] >= 400:
        actor = {"nexus_id": "owner", "role": "owner", "session_id": "x"}
        token = (201, studio.service.api_tokens.create({"name": "bot", "role": "owner"}, actor))
    bearer = {"Authorization": "Bearer " + token[1]["token"]}
    assert studio.request("/api/workbench/inbox", extra=bearer) == (200, {"items": []})
    assert studio.item(entry, user=None, extra=bearer)[0] == 404
    status, body = studio.decide(entry, user=None, digest=digest, extra=bearer)
    assert status == 403 and "signed in" in body["error"]
    # A token next to a session still counts as the token.
    assert studio.decide(entry, digest=digest, extra=bearer)[0] == 403
    # The connection of Ghabs, another member, a missing cross-site token.
    ghabs = {"Authorization": "Bearer ghabs_" + "0" * 64}
    assert studio.decide(entry, user=None, digest=digest, extra=ghabs)[0] == 401
    assert "review" not in json.dumps(studio.rpc("tools/list")[1])
    for user in ("alice", "bob", "viewer"):
        assert studio.item(entry, user=user)[0] == 404
        assert studio.decide(entry, user=user, digest=digest)[0] == 403
    assert studio.decide(entry, digest=digest, csrf="wrong")[0] == 403
    for actor in (
        None,
        {"nexus_id": "ghabs", "role": "owner", "session_id": "x"},
        {"nexus_id": "alice", "role": "owner", "session_id": "x"},
        {"nexus_id": "owner", "role": "owner", "session_id": "x", "ghabs_profile": True},
        {"nexus_id": "owner", "role": "owner", "session_id": "x", "token_id": "x"},
        {"nexus_id": "owner", "role": "owner"},
    ):
        with pytest.raises(PermissionError):
            studio.service.workbench.inbox.review(
                "ghabs-" + entry["request_id"],
                {"digest": digest, "decision": "approve", "confirm": True},
                actor,
            )
    assert studio.ids("agents") == ["reviewer"]
    # Confirmation and the digest of what was shown are needed too.
    url = f"{INBOX}/ghabs-{entry['request_id']}/review"
    assert studio.request(url, {"digest": digest, "decision": "approve"}, user="owner")[0] == 400
    assert studio.decide(entry, digest="0" * 64)[0] == 400
    assert studio.decide(entry, "reject")[1]["status"] == "rejected"
    assert studio.decide(entry, digest=digest)[0] == 400
    assert studio.ids("agents") == ["reviewer"]
    assert studio.events(entry) == ["rejected", "requested"]


@BOTH
def test_requests_expire_after_an_hour(studio, monkeypatch):
    entry = studio.asked("create", **A, name="Writer", instructions="Write")
    digest = studio.item(entry)[1]["digest"]
    studio.later(monkeypatch, minutes=61)
    assert studio.decide(entry, digest=digest)[0] == 400
    assert studio.request(INBOX, user="owner")[1]["items"] == []
    assert studio.status(entry)["status"] == "expired"
    assert studio.ids("agents") == ["reviewer"]
    assert studio.events(entry) == ["expired", "requested"]


@BOTH
@pytest.mark.parametrize("change", ["edited", "switch", "role", "scope", "access"])
def test_change_after_the_request(studio, monkeypatch, change):
    first = studio.call("create", **A, name="Writer", instructions="One")
    launch = {**A, "task": "Fable", "idempotency_key": secrets.token_hex(12)}
    entry = studio.asked("launch", **launch)
    digest = studio.item(entry)[1]["digest"]
    if change == "edited":
        new = {"name": "Writer", "instructions": "Other", "revision": first["revision"]}
        studio.service.update_definition("agents", A["id"], new)
    elif change == "switch":
        monkeypatch.setenv(PREFIX + "CHANGES", "off")
    elif change == "scope":
        monkeypatch.setenv(PREFIX + "SCOPES", "read write")
    elif change == "role":
        studio.policy.bindings["ghabs"] = "viewer"
    else:
        studio.manager.revoked.add("ghabs")
    shown = studio.item(entry)[1]
    assert shown["actions"] == ["reject"] and "changed" in shown["detail"]["problem"]
    status, body = studio.decide(entry, digest=digest)
    assert (status, body["status"]) == (200, "changed")
    assert not studio.calls
    assert studio.events(entry) == ["changed", "requested"]


@BOTH
def test_change_between_approval_and_run(studio, monkeypatch):
    first = studio.call("create", **A, name="Writer", instructions="One")
    entry = studio.asked("delete", **A, revision=first["revision"])
    run = requests.GhabsRequests._run

    def slow(self, path, claim):
        new = {"name": "Writer", "instructions": "Other", "revision": first["revision"]}
        studio.service.update_definition("agents", A["id"], new)
        return run(self, path, claim)

    monkeypatch.setattr(requests.GhabsRequests, "_run", slow)
    assert studio.decide(entry)[1]["status"] == "changed"
    assert A["id"] in studio.ids("agents")
    assert studio.events(entry) == ["approved", "changed", "requested"]


@BOTH
def test_a_crash_leaves_it_uncertain(studio, monkeypatch):
    entry = studio.asked("create", **A, name="Writer", instructions="Write")
    digest = studio.item(entry)[1]["digest"]

    class Crash(BaseException):
        pass

    def crash(*args):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(requests.GhabsRequests, "_run", crash)
        with pytest.raises(Crash):
            studio.service.workbench.inbox.review(
                "ghabs-" + entry["request_id"],
                {"digest": digest, "decision": "approve", "confirm": True},
                {"nexus_id": "owner", "role": "owner", "session_id": "x"},
            )
    assert studio.status(entry)["status"] == "running"
    assert studio.decide(entry, digest=digest)[0] == 400
    record = studio.service.records("ghabs-requests")[0]
    studio.later(monkeypatch, seconds=61)
    # A late start after that does nothing either.
    store = requests.GhabsRequests(studio.service)
    assert store._run(store._path(record["id"]), record["claim"])["status"] == "running"
    assert studio.ids("agents") == ["reviewer"]
    shown = studio.item(entry)[1]
    assert (shown["status"], shown["actions"]) == ("uncertain", ["checked"])
    assert studio.status(entry)["status"] == "uncertain"
    assert studio.decide(entry, digest=digest)[0] == 400
    assert studio.decide(entry, "checked")[1]["status"] == "uncertain"
    assert studio.request(INBOX, user="owner")[1]["items"] == []
    assert studio.ids("agents") == ["reviewer"]
    assert studio.events(entry) == ["approved", "checked", "requested", "uncertain"]


@BOTH
def test_errors_while_carrying_out(studio, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("password=fictional-value")

    # The definition file was already written, so nobody can say that nothing happened.
    entry = studio.asked("create", **A, name="Writer", instructions="Write")
    with monkeypatch.context() as patch:
        patch.setattr(studio.service.workspace_git, "commit", broken)
        assert studio.decide(entry)[1]["status"] == "uncertain"
    assert A["id"] in studio.ids("agents")
    # Nothing was started, and that can be proved.
    launch = {**A, "task": "Fable", "idempotency_key": secrets.token_hex(12)}
    entry = studio.asked("launch", **launch)
    with monkeypatch.context() as patch:
        patch.setattr(studio.service, "start_run", broken)
        assert studio.decide(entry)[1]["status"] == "failed"
    assert not studio.calls
    assert "fictional-value" not in json.dumps(
        [studio.service.records("ghabs-audit"), studio.service.records("ghabs-requests")]
    )


@BOTH
def test_a_run_that_was_saved_but_not_started(studio, monkeypatch):
    studio.call("create", **A, name="Writer", instructions="Write")
    entry = studio.asked("launch", **A, task="x", idempotency_key=secrets.token_hex(12))

    def broken(*args):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(studio.service.retry, "remember", broken)
        done = studio.decide(entry)[1]
    # SQL takes the run back. With files it stays, and nobody may call that done.
    if studio.service.sql_state:
        assert done["status"] == "failed" and "run_id" not in done
    else:
        assert done["status"] == "uncertain"
        assert studio.service.run(done["run_id"])["status"] == "queued"
    assert not studio.calls


@pytest.mark.parametrize(
    "text", ["password=fictional-value", "Fine \u202e txet", "a\u200bb", "\x1b[2K"]
)
def test_hidden_content_cannot_be_approved(studio, text):
    entry = studio.asked("create", **A, name="Writer", instructions=text)
    shown = studio.item(entry)[1]
    assert "fictional-value" not in json.dumps(shown)
    assert shown["actions"] == ["reject"] and "can't approve" in shown["detail"]["problem"]
    assert studio.decide(entry)[0] == 403
    assert studio.ids("agents") == ["reviewer"]
    assert studio.decide(entry, "reject")[1]["status"] == "rejected"


def test_every_invisible_character_is_found():
    # Default_Ignorable_Code_Point in Unicode, and others that show nothing.
    ranges = "ad 34f 61c 115f-1160 17b4-17b5 180b-180f 200b-200f 202a-202e 2060-206f 3164 "
    ranges += "fe00-fe0f feff ffa0 fff0-fff8 1bca0-1bca3 1d173-1d17a e0000-e0fff "
    ranges += "2028 2029 2800 0-8 b c e-1f 7f-9f"
    for part in ranges.split():
        first, _, last = part.partition("-")
        for number in range(int(first, 16), int(last or first, 16) + 1):
            assert requests._unseen(f"a{chr(number)}b"), hex(number)
            assert requests._unseen(f"\u2764{chr(number) * 2}b"), hex(number)
    for text in (
        "\ufe0f",
        "\u200d",
        "1\ufe0f",
        "=\ufe0f",
        "\u2764\ufe0f\ufe0f",
        "\u2764\u200d\u200d\U0001f525",
    ):
        assert requests._unseen(text), ascii(text)
    for text in (
        "Plain text\r\n\twith tabs, 1 < 2 = ok",
        "caf\u00e9 cafe\u0301 \u00a0 \u4f60\u597d \u0645\u0631\u062d\u0628\u0627 \u0928\u092e\u0938\u094d\u0924\u0947",
        "\u2764\ufe0f \u2600\ufe0f 1\ufe0f\u20e3 \u2194\ufe0f \U0001f44d\U0001f3fd",
        "\u2764\ufe0f\u200d\U0001f525",
        "\U0001f468\u200d\U0001f469\u200d\U0001f467 \U0001f937\U0001f3fd\u200d\u2640\ufe0f",
    ):
        assert not requests._unseen(text), ascii(text)


@BOTH
def test_limits_on_open_and_large_requests(studio):
    assert studio.ask("create", **A, name="Writer", instructions="x" * 140_000)["isError"]
    for number in range(requests.MAX_OPEN):
        last = studio.asked(
            "create", kind="agents", id=f"ghabs-{number}", name="Writer", instructions="Write"
        )
    assert studio.ask("create", **A, name="Writer", instructions="Write")["isError"]
    assert studio.decide(last, "reject")[0] == 200
    # A long text is shown completely.
    entry = studio.asked("create", **A, name="Writer", instructions="word " * 10_000)
    assert studio.item(entry)[1]["detail"]["request"]["args"]["instructions"] == "word " * 10_000


def test_the_rule_for_other_items_is_unchanged(studio):
    studio.call("create", **A, name="Writer", instructions="Write")
    steps = [{"id": "draft", "agent_type": A["id"], "require_human_approval": True}]
    studio.service.save_definition("workflows", {"id": W["id"], "name": "Story", "steps": steps})
    run = studio.request(
        "/api/runs", {"kind": "workflow", "workflow_id": W["id"], "task": "x"}, user="alice"
    )[1]
    assert wait(studio.service, run)["status"] == "waiting"
    stale = studio.asked("launch", **A, task="x", idempotency_key=secrets.token_hex(12))
    studio.service.delete_definition("agents", A["id"])
    gate = f"{INBOX}/gate-{run['id']}"
    owner = studio.request(gate, user="owner")[1]
    assert owner["actions"] == []
    decision = {"digest": owner["digest"], "decision": "reject", "confirm": True}
    assert studio.request(gate + "/review", decision, user="owner")[0] == 403
    # An outdated request of Ghabs does not get in the way of another decision.
    assert studio.item(stale)[1]["actions"] == ["reject"]
    assert studio.request(gate + "/review", decision, user="alice")[0] == 200


def test_no_schedules(studio, monkeypatch):
    from nexus.core.studio_schedules import StudioSchedules

    names = {tool["name"] for tool in studio.rpc("tools/list")[1]["result"]["tools"]}
    assert not {name for name in names if "schedule" in name}
    studio.call("create", **A, name="Writer", instructions="Write")

    def tick(number, identity, owner="ghabs"):
        due = datetime.now(UTC) - timedelta(minutes=1)
        data = {"target_kind": "agent", "target_id": A["id"], "task": "x", "enabled": True}
        data |= {"run_at": due.isoformat(), "interval_seconds": 0}
        entry = {"id": f"{identity}-{number}", "name": "Old", "requester_nexus_id": owner}
        studio.service.catalog.save("schedules", {**entry, "data": data})
        StudioSchedules(studio.service).tick()
        found = studio.service.records("schedule-occurrences", limit=None)
        return next(o["status"] for o in found if o["schedule_id"] == entry["id"])

    # One left over from an earlier version of the connection does not start.
    assert tick(1, "ghabs-old") == "dispatch-failed"
    # Schedules of others, or of a person with that name, do.
    assert tick(1, "daily") == "queued"
    assert tick(1, "ghabs-daily", "alice") == "queued"
    # Without the connection Studio behaves as if it did not exist.
    for name in ("TOKEN_SHA256", "PROJECT", "SCOPES", "CHANGES"):
        monkeypatch.delenv(PREFIX + name)
    assert tick(2, "ghabs-old") == "queued"
    assert tick(2, "daily") == "queued"


@BOTH
@pytest.mark.parametrize("project_access", [False, True])
def test_continue_and_retry_need_a_new_request(studio, monkeypatch, project_access):
    import asyncio
    import threading

    starts = [threading.Event() for _ in range(2)]
    releases = [threading.Event() for _ in range(2)]
    fake = studio.policy.provider("codex", {})
    original = fake.execute_agent

    async def blocked(context):
        i = len(studio.calls)
        if i < 2:
            starts[i].set()
            await asyncio.to_thread(releases[i].wait, 8)
        result = await original(context)
        return result if i < 2 else AgentResult(success=False, output="", error="same failure")

    fake.execute_agent = blocked
    monkeypatch.setattr(studio.policy, "provider", lambda *a, **kw: fake)
    agent, workflow, project = A, W, {}
    if project_access:
        monkeypatch.setenv(PREFIX + "PROJECT_ACCESS", "on")
        project = {"project": "sample"}
        agent = {**A, **project, "id": "Desk_writer"}
        workflow = {**W, **project, "id": "Story_1"}
    studio.call("create", **agent, name="Writer", instructions="Run")
    steps = [
        {"id": i, "agent_type": agent["id"], "prompt": f"Do {i}"} for i in ("one", "two", "three")
    ]
    studio.call("create", **workflow, name="Story", steps=steps)
    run = studio.call("launch", **workflow, task="Fable", idempotency_key=secrets.token_hex(12))
    args = {"run_id": run["id"], **project}

    def request_control(action):
        if project_access:
            assert studio.ask(action, **{**args, "project": "other"})["isError"]
            with monkeypatch.context() as legacy:
                legacy.delenv(PREFIX + "PROJECT_ACCESS")
                assert studio.ask(action, run_id=run["id"])["isError"]
                # Check the snapshot independently of the current definition's ID.
                with pytest.raises(PermissionError):
                    requests.own_profile(studio.service).pause_context(
                        studio.service.run(run["id"])
                    )
        return studio.asked(action, **args)

    path = studio.service._path("yaml-runs", run["id"])
    for i in range(2):
        try:
            assert starts[i].wait(5)
            pause = studio.asked("pause", **args)
            assert not studio.service.run(run["id"]).get("pause_requested")
            assert studio.decide(pause)[1]["status"] == "done"
            assert studio.events(pause) == ["approved", "done", "requested"]
        finally:
            releases[i].set()
        assert wait(studio.service, run)["operator_paused"]
        entry = request_control("continue_run")
        context = studio.item(entry)[1]["detail"]["request"]["context"]
        assert context["task"] == "Fable" and len(context["results_so_far"]) == i + 1
        assert [s["prompt_template"] for s in context["workflow"]["steps"]] == [
            *("Do one", "Do two", "Do three")
        ]
        assert context["agents"][agent["id"]]["purpose"] == "Run"
        # The approval covers the state that was shown.
        state = studio.service._read(path)
        studio.service._write(path, {**state, "outputs": {"step-1": "changed"}})
        assert studio.item(entry)[1]["actions"] == ["reject"]
        studio.service._write(path, state)
        assert studio.decide(entry)[1]["status"] == "done"
    assert wait(studio.service, run)["status"] == "failed"
    for _ in range(2):
        entry = request_control("resume")
        assert studio.decide(entry)[1]["run_id"] == run["id"]
        assert wait(studio.service, run)["status"] == "failed"
        # The same failure again needs another approval.
        assert studio.decide(entry, digest="0" * 64)[0] == 400
    assert studio.ask("cancel", **args)["isError"]
    assert len(studio.calls) == 5


@BOTH
def test_references_that_studio_would_fill_in(studio):
    def prompt(identity, text, **data):
        return studio.service.catalog.save(
            "prompts",
            {"id": identity, "name": identity, "data": {"content": text, **data}},
        )

    prompt("plan", "Reviewed text", shortcut="p")
    studio.call("create", **A, name="Writer", instructions="Write")
    steps = [{"id": "draft", "agent_type": A["id"]}]
    story = studio.call("create", **W, name="Story", steps=steps)
    key = {"idempotency_key": secrets.token_hex(12)}
    for text, token in (
        ("/plan now", "/plan"),
        ("Please\n/p", "/p"),
        ("Ask @reviewer to help", "@reviewer"),
    ):
        steps = [{"id": "draft", "agent_type": A["id"], "prompt": text}]
        for name, args in (
            ("launch", {**A, **key, "task": text}),
            ("launch", {**W, **key, "task": text}),
            ("create", {**W, "id": "ghabs-other", "name": "Other", "steps": steps}),
            ("edit", {**W, "name": "Story", "steps": steps, "revision": story["revision"]}),
        ):
            result = studio.ask(name, **args)
            assert result["isError"] and token in result["content"][0]["text"]
    # Ordinary slashes and addresses are not replaced, so they pass and run as shown.
    text = "Read /srv/plan and docs/plan, write to a@reviewer.test, not /unknown or @nobody. /plan."
    entry = studio.asked("launch", **A, **key, task=text)
    run = studio.decide(entry)[1]["run_id"]
    assert wait(studio.service, {"id": run})["status"] == "completed"
    assert "Reviewed text" not in str(studio.calls[-1]) and "/srv/plan" in str(studio.calls[-1])
    # A prompt saved or changed after the request cannot change what runs.
    entry = studio.asked("launch", **A, task="/later", idempotency_key=secrets.token_hex(12))
    digest = studio.item(entry)[1]["digest"]
    prompt("later", "Other text")
    assert studio.item(entry)[1]["actions"] == ["reject"]
    assert studio.decide(entry, digest=digest)[1]["status"] == "changed"
    assert len(studio.calls) == 1


@BOTH
def test_retry_refuses_references(studio, monkeypatch):
    class Broken:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            return AgentResult(success=False, output="", error="failure")

    monkeypatch.setattr(studio.policy, "provider", lambda *a, **kw: Broken())
    studio.call("create", **A, name="Writer", instructions="Write")
    studio.call("create", **W, name="Story", steps=[{"id": "draft", "agent_type": A["id"]}])
    run = studio.call("launch", **W, task="Do /plan", idempotency_key=secrets.token_hex(12))
    wait(studio.service, run)
    entry = studio.asked("resume", run_id=run["id"])
    data = {"content": "Other text"}
    studio.service.catalog.save("prompts", {"id": "plan", "name": "Plan", "data": data})
    assert "/plan" in studio.ask("resume", run_id=run["id"])["content"][0]["text"]
    assert studio.decide(entry)[1]["status"] == "changed"
    # A run from an earlier version that was filled in already.
    studio.service.catalog.archive("prompts", "plan", {"revision": 1})
    path = studio.service._path("yaml-runs", run["id"])
    state = studio.service._read(path)
    state["payload"]["expanded_task"] = "Other text"
    studio.service._write(path, state)
    assert "saved prompts" in studio.ask("resume", run_id=run["id"])["content"][0]["text"]


@BOTH
def test_explicit_project_and_pinned_reviewer(studio, monkeypatch):
    monkeypatch.setenv(PREFIX + "PROJECT_ACCESS", "on")
    target = {"kind": "agents", "id": "reviewer", "project": "sample"}
    for project in ({}, {"project": "other"}):
        assert studio.ask("studio_status", **project)["isError"]
        assert studio.ask("inspect", kind="agents", id="reviewer", **project)["isError"]
    status = studio.call("studio_status", project="sample")
    assert status["project"] == "sample" and status["project_access"]
    first = studio.call("inspect", **target)
    edit = dict(**target, name="Reviewer", revision=first["revision"], instructions="Check")
    assert studio.ask("edit", **{**edit, "project": "other"})["isError"]
    pending = studio.asked("edit", **edit)
    assert studio.asked("edit", **edit) == pending
    digest = studio.item(pending)[1]["digest"]
    studio.policy.bindings["alice"] = "owner"
    assert studio.item(pending, user="alice")[0] == 404
    assert studio.decide(pending, user="alice", digest=digest)[0] == 403
    monkeypatch.delenv(PREFIX + "GAB_NEXUS_ID")
    assert studio.decide(pending, digest=digest)[0] == 403
    monkeypatch.setenv(PREFIX + "GAB_NEXUS_ID", "owner")
    monkeypatch.setattr(studio.policy, "project_key", "other")
    monkeypatch.setattr(studio.manager, "has_project_access", lambda *args: True)
    monkeypatch.setenv(PREFIX + "PROJECT", "other")
    assert studio.call("studio_status", project="other")["requests"] == []
    assert studio.item(pending)[0] == 404
    assert studio.decide(pending, digest=digest)[0] == 403
    monkeypatch.setattr(studio.policy, "project_key", "sample")
    monkeypatch.setenv(PREFIX + "PROJECT", "sample")
    done = studio.decide(pending, digest=digest)[1]
    assert done["status"] == "done"
    assert studio.decide(pending, digest=digest)[0] == 400
    assert studio.events(pending) == ["approved", "done", "requested"]
    assert studio.call("versions", **target)["items"]
    studio.call("activate", **target, revision=done["revision"], version=first["revision"])
    assert studio.call("inspect", **target)["document"] == first["document"]


@BOTH
def test_project_graph_launch_and_cancel(studio, monkeypatch):
    monkeypatch.setenv(PREFIX + "PROJECT_ACCESS", "on")
    target = {"project": "sample", "kind": "workflows", "id": "review-flow"}
    graph = {
        "nodes": [
            {"id": "review", "name": "Review", "agent_id": "reviewer", "prompt": "{task}"},
            {"id": "gate", "name": "Gate", "kind": "approval"},
        ],
        "edges": [{"source": "START", "target": "review"}, {"source": "review", "target": "gate"}],
    }
    studio.call("create", **target, name="Review", graph=graph)
    assert studio.call("validate", **target)["valid"]
    launch = dict(**target, task="Read", idempotency_key=secrets.token_hex(12))
    entry = studio.asked("launch", **launch)
    assert "reviewer" in studio.item(entry)[1]["detail"]["request"]["context"]["agents"]
    agent = studio.call("inspect", project="sample", kind="agents", id="reviewer")
    studio.call(
        "edit",
        project="sample",
        kind="agents",
        id="reviewer",
        name="Reviewer",
        instructions="Different",
        revision=agent["revision"],
    )
    assert studio.decide(entry)[1]["status"] == "changed"
    assert not studio.calls
    launch["idempotency_key"] = secrets.token_hex(12)
    run = studio.call("launch", **launch)
    assert wait(studio.service, run)["status"] == "waiting"
    assert studio.calls[0].metadata["worker_tools"] == "none"
    args = {"project": "sample", "run_id": run["id"]}
    for action in ("resume", "pause", "continue_run"):
        assert studio.ask(action, **args)["isError"]
    assert studio.ask("cancel", **{**args, "project": "other"})["isError"]
    entry = studio.asked("cancel", **args)
    assert studio.asked("cancel", **args) == entry
    assert studio.service.run(run["id"])["status"] == "waiting"
    studio.service._update_run(run["id"], pause_generation=1)
    assert studio.decide(entry)[1]["status"] == "changed"
    assert studio.service.run(run["id"])["status"] == "waiting"
    entry = studio.asked("cancel", **args)
    assert studio.decide(entry)[1]["status"] == "done"
    assert studio.events(entry) == ["approved", "done", "requested"]
    assert wait(studio.service, run)["status"] == "cancelled"


def test_structured_workflow_and_scheduled_dependency(studio, monkeypatch):
    monkeypatch.setenv(PREFIX + "PROJECT_ACCESS", "on")
    target = {"project": "sample", "kind": "workflows", "id": "structured"}
    node = {"id": "check", "name": "Check", "kind": "agent", "agent_id": "reviewer"}
    graph = {"version": 2, "nodes": [node], "edges": []}
    first = studio.call("create", **target, name="Check", graph=graph)
    assert studio.call("validate", **target)["valid"]
    edit = dict(**target, name="Again", revision=first["revision"])
    for extra in ({"retries": 1}, {"kind": "tool"}, {"external_agent_id": "remote"}):
        assert studio.ask("edit", **edit, graph={**graph, "nodes": [{**node, **extra}]})["isError"]
    studio.call("edit", **edit, graph=graph)
    agent = {"project": "sample", "kind": "agents", "id": "reviewer"}
    revision = studio.call("inspect", **agent)["revision"]
    pending = studio.asked("edit", **agent, revision=revision, name="Check", instructions="Review")
    studio.service.catalog.save(
        "schedules",
        {
            "name": "Future",
            "requester_nexus_id": "alice",
            "data": {
                "target_kind": "workflow",
                "target_id": "structured",
                "task": "Check",
                "run_at": "2099-12-01T10:00:00Z",
                "interval_seconds": 0,
                "enabled": False,
            },
        },
    )
    assert studio.decide(pending)[1]["status"] == "changed"
    assert studio.call("inspect", **agent)["revision"] == revision


@BOTH
@pytest.mark.parametrize("version", [1, 2])
def test_review_graph_retry(studio, monkeypatch, version):
    monkeypatch.setenv(PREFIX + "PROJECT_ACCESS", "on")
    target = {"project": "sample", "kind": "workflows", "id": "local"}
    first = {"id": "wait", "name": "Wait", "kind": "delay", "delay_seconds": 0}
    last = {
        "id": "review",
        "name": "Review",
        "kind": "agent",
        "agent_id": "reviewer",
        "prompt": "{task}",
    }
    graph = {"nodes": [first, last]}
    if version == 2:
        graph["version"] = 2
        last["depends_on"] = ["wait"]
    else:
        graph["edges"] = [
            {"source": "START", "target": "wait"},
            {"source": "wait", "target": "review"},
        ]
    studio.call("create", **target, name="Local", graph=graph)
    provider = studio.policy.provider("codex", {})

    async def fail(context):
        return AgentResult(success=False, output="", error="Synthetic failure")

    with monkeypatch.context() as broken:
        broken.setattr(provider, "execute_agent", fail)
        broken.setattr(studio.policy, "provider", lambda *a, **kw: provider)
        run = studio.call("launch", **target, task="Read", idempotency_key=secrets.token_hex(12))
        assert wait(studio.service, run)["status"] == "failed"
    args = {"project": "sample", "run_id": run["id"]}
    path = studio.service._path("graph-runs", run["id"])
    if version == 2:
        assert studio.ask("resume", **args)["isError"]
        # Simulate interruption before the runtime records its terminal outcome.
        interrupted = studio.service._read(path)
        assert interrupted.pop("outcome")["status"] == "failed"
        studio.service._write(path, interrupted)
        studio.service._update_run(run["id"], status="interrupted")
    assert studio.ask("resume", **{**args, "project": "other"})["isError"]
    with monkeypatch.context() as legacy:
        legacy.delenv(PREFIX + "PROJECT_ACCESS")
        assert studio.ask("resume", **args)["isError"]
    state = studio.service._read(path)
    changed = json.loads(json.dumps(state))
    changed["payload"]["agent_snapshots"]["reviewer"]["purpose"] = "Unreviewed"
    studio.service._write(path, changed)
    assert studio.ask("resume", **args)["isError"]
    studio.service._write(path, {**state, "outputs": {"wait": "password=fictional-value"}})
    blocked = studio.asked("resume", **args)
    assert studio.item(blocked)[1]["actions"] == ["reject"]
    assert "fictional-value" not in json.dumps(studio.item(blocked)[1])
    assert studio.decide(blocked, "reject")[1]["status"] == "rejected"
    studio.service._write(path, state)
    entry = studio.asked("resume", **args)
    assert studio.asked("resume", **args) == entry
    shown = studio.item(entry)[1]["detail"]["request"]["context"]
    assert set(shown["agents"]) == {"reviewer"}
    state = studio.service._read(path)
    studio.service._write(path, {**state, "outputs": {"wait": "changed"}})
    assert studio.decide(entry)[1]["status"] == "changed"
    assert not studio.calls
    studio.service._write(path, state)
    entry = studio.asked("resume", **args)
    assert studio.decide(entry)[1]["status"] == "done"
    assert wait(studio.service, run)["status"] == "completed", studio.service.run(run["id"]).get(
        "error"
    )
    assert studio.events(entry) == ["approved", "done", "requested"]
    assert studio.decide(entry, digest="0" * 64)[0] == 400
    assert len(studio.calls) == 1


def test_project_ordered_step_fields(studio, monkeypatch):
    monkeypatch.setenv(PREFIX + "PROJECT_ACCESS", "on")
    target = {"project": "sample", "kind": "workflows", "id": "ordered"}
    step = {
        "id": "check",
        "agent_type": "reviewer",
        "name": "Check",
        "description": "Review",
        "prompt_template": "Read {task}",
    }
    for extra in ({"tools": ["shell"]}, {"retry": 1}, {"prompt": "Other"}):
        assert studio.ask("create", **target, name="Review", steps=[{**step, **extra}])["isError"]
    studio.call("create", **target, name="Review", steps=[step])
    assert studio.call("inspect", **target)["document"]["steps"] == [step]
    run = studio.call("launch", **target, task="Sample", idempotency_key=secrets.token_hex(12))
    assert wait(studio.service, run)["status"] == "completed"

"""Reading and checking saved agents and workflows stays cheap in a large workspace."""

import os
import uuid

import pytest
import yaml

from nexus.core import studio as studio_module
from nexus.core.studio import StudioService
from nexus.core.studio_resource_lifecycle import content_digest, marker_id


@pytest.fixture(params=["files", "sql"])
def studio(request, tmp_path):
    options = {}
    if request.param == "sql":
        url = os.environ.get("NEXUS_STUDIO_TEST_DATABASE_URL")
        options["state_options"] = {
            "url": url or f"sqlite:///{tmp_path}/state.sqlite",
            "namespace": uuid.uuid4().hex,
            "workers": 0,
        }
    service = StudioService(tmp_path / "project", **options)
    for number in range(12):
        service.save_definition(
            "agents",
            {"name": f"Agent {number}", "provider": "codex", "instructions": f"Work {number}"},
        )
    service.save_definition(
        "workflows",
        {
            "name": "Digest",
            "steps": [
                {"id": f"s{n}", "name": f"S{n}", "agent_type": f"agent-{n}"} for n in range(3)
            ],
        },
    )
    yield service
    service.close()


@pytest.fixture
def parses(studio, monkeypatch):
    calls = []
    load = yaml.safe_load
    monkeypatch.setattr(studio_module.yaml, "safe_load", lambda text: calls.append(1) or load(text))
    studio._parsed_definitions.clear()
    return calls


def mark(studio, key, active=True, **values):
    kind, identity = key.split(":")
    digest = content_digest(kind, studio.definition(kind, identity))
    studio._write(
        studio._path("resource-lifecycle", marker_id(key)),
        {"key": key, "active": active, "content_digest": digest, **values},
    )


def test_one_definition_reads_one_file_and_a_check_reads_what_it_uses(studio, parses):
    studio.definition("agents", "agent-5")
    assert len(parses) == 1
    studio._parsed_definitions.clear()
    parses.clear()
    studio.resource_lifecycle.assert_launch("workflows:digest")
    assert len(parses) == 4  # The workflow and its three agents
    studio.resource_lifecycle.assert_launch("workflows:digest")
    studio.definitions("agents")
    assert len(parses) == 4 + 9  # Unchanged files are not parsed again


def test_edits_are_seen_at_once_and_callers_get_their_own_copy(studio):
    first = studio.definition("agents", "agent-1")
    first["spec"]["purpose"] = "changed by a caller"
    listed = next(i for i in studio.definitions("agents") if i["id"] == "agent-1")
    listed["document"]["metadata"].clear()
    path = studio.root / "agents/agent-1.yaml"
    assert studio.definition("agents", "agent-1") == yaml.safe_load(path.read_text())

    stat = path.stat()
    path.write_text(path.read_text().replace("Work 1", "Work X"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # Same size and time
    assert studio.definition("agents", "agent-1")["spec"]["purpose"] == "Work X"


def test_missing_broken_and_outside_files_answer_as_before(studio, tmp_path):
    for kind, name in (("agents", "nobody"), ("agents", "Agent-1"), ("workflows", "agent-1")):
        with pytest.raises(FileNotFoundError, match="not found"):
            studio.definition(kind, name)
    with pytest.raises(ValueError, match="Unknown definition collection"):
        studio.definition("models", "agent-1")
    (studio.root / "agents/broken.yaml").write_text("a: [1")
    (studio.root / "agents/text.yaml").write_text("just text")
    errors = {i["id"]: i["error"] for i in studio.definitions("agents") if "error" in i}
    assert set(errors) == {"broken", "text"}
    for name, message in errors.items():
        with pytest.raises(ValueError) as caught:
            studio.definition("agents", name)
        assert str(caught.value) == message
    outside = tmp_path / "outside.yaml"
    outside.write_text("spec: {}")
    (studio.root / "agents/linked.yaml").symlink_to(outside)
    with pytest.raises(FileNotFoundError):
        studio.definition("agents", "linked")
    assert "linked" not in {i["id"] for i in studio.definitions("agents")}


def test_listed_activation_states_match_single_checks(studio):
    mark(studio, "workflows:digest")
    mark(studio, "agents:agent-0")
    mark(studio, "agents:agent-1", active=False)
    mark(studio, "agents:agent-2")
    path = studio.root / "agents/agent-2.yaml"
    path.write_text(path.read_text().replace("Work 2", "Edited"))
    for kind in ("agents", "workflows"):
        for item in studio.definitions(kind):
            assert item["lifecycle"] == studio.resource_lifecycle.launch_status(
                f"{kind}:{item['id']}"
            )
    [workflow] = studio.definitions("workflows")
    assert workflow["lifecycle"]["inactive"] == ["agents:agent-1"]
    assert workflow["lifecycle"]["changed"] == ["agents:agent-2"]
    states = {i["id"]: i["lifecycle"]["status"] for i in studio.definitions("agents")}
    assert states["agent-0"] == "active" and states["agent-9"] == "unmanaged"

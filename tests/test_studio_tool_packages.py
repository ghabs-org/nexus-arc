"""Tool packages: the in-container wrapper runs here directly instead of in Docker."""

import asyncio
import base64
import json
import subprocess
import sys
import tempfile

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_tool_packages import TOOL_WRAPPER

# A stand-in package speaking the tool-runner contract with the standard library only.
TOOL = r"""
import json, os, sys

SECRET = {"key": "api_token", "type": "string", "required": True, "secret": True}
SCHEMA = {"tools": {
    "lookup": {
        "description": "Look up a ticket.",
        "parameters": {"type": "object", "properties": {"ticket": {"type": "string"}}},
        "effect": "read_only",
        "config_schema": [{"key": "region", "type": "string", "required": True}, SECRET],
    },
    "notify": {"description": "Notify a channel.", "parameters": {"type": "object"}},
    "shout": {
        "description": "Uppercase a file.",
        "parameters": {"type": "object", "properties": {"doc": {"type": "string"}}},
        "artifact_params": {"doc": {"is_list": False, "is_optional": False}},
        "effect": "read_only",
    },
}}

if "--schema" in sys.argv:
    print(json.dumps(SCHEMA))
    sys.exit(0)
runner = json.load(open(sys.argv[1]))
pipe = os.open(runner["status_pipe"], os.O_WRONLY | os.O_NONBLOCK)
os.write(pipe, b'{"status": "working"}\n')
os.close(pipe)
args, config, tool = runner["args"], runner["tool_config"], runner["tool_name"]
if tool == "lookup" and args["ticket"] == "boom":
    result = {"result": None, "error": "Execution error: boom\nTraceback ..."}
elif tool == "lookup":
    with open(os.path.join(runner["output_dir"], "lookup.txt"), "w") as out:
        out.write("found")
    result = {"result": {"status": "success", "message": "Ticket " + args["ticket"] + " in "
              + config["region"], "data": {"token_length": len(config["api_token"])}}, "error": ""}
elif tool == "shout":
    text = open(runner["artifact_paths"]["doc"]).read()
    with open(os.path.join(runner["output_dir"], "SHOUT.txt"), "w") as out:
        out.write(text.upper() + " from " + runner["artifact_metadata"]["doc"]["filename"])
    result = {"result": {"status": "success", "message": "shouted"}, "error": ""}
else:
    result = {"result": {"status": "success", "message": "notified"}, "error": ""}
with open(runner["result_file"], "w") as out:
    out.write(json.dumps(result))
"""


def local_execute(code, files=None, profile="python", *, wrapper, mount):
    """Stand-in for the Docker sandbox: same wrapper, same frame, host paths."""
    assert wrapper is TOOL_WRAPPER and mount[1] == "/package"
    spec = {**json.loads(code), "root": tempfile.mkdtemp(), "package": mount[0]}
    frame = {"code": json.dumps(spec), "files": files or [], "timeout": 30, "open_files": 256}
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", wrapper],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    process.stdin.write(json.dumps(frame).encode() + b"\n")
    process.stdin.flush()  # stdin stays open: EOF means the owner went away
    output = process.stdout.read()
    error = process.stderr.read()
    process.stdin.close()
    if process.wait():
        raise ValueError("Analysis worker failed: " + error.decode()[-800:])
    return json.loads(output)


@pytest.fixture
def studio(tmp_path, monkeypatch):
    package = tmp_path / "package"
    (package / "python" / "bin").mkdir(parents=True)
    (package / "python" / "bin" / "demo-tool").write_text(TOOL)
    (package / "manifest.yaml").write_text("executable: python/bin/demo-tool\n")
    monkeypatch.setenv("DEMO_TOOL_TOKEN", "synthetic-tool-token-1234")
    service = StudioService(
        tmp_path / "studio",
        data_tool_options={"profiles": {"python": {"image": "sha256:" + "0" * 64}}},
    )
    monkeypatch.setattr(service.data_tools.sandbox, "execute", local_execute)
    service.package_path = package
    yield service
    service.close()


def run(coroutine):
    return asyncio.run(coroutine)


def connect(studio, name="Demo tools", **data):
    record = studio.catalog.save(
        "connectors",
        {
            "name": name,
            "data": {"type": "toolpackage", "path": str(studio.package_path), **data},
        },
    )
    return record


def call(studio, identity, action, tool=None, approved=False, **arguments):
    payload = {"action": action, "tool": tool, "arguments": arguments}
    return run(studio.connections.execute(identity, payload, approved=approved, probe=False))


def enabled(studio):
    draft = connect(studio)
    review = run(studio.connections.execute(draft["id"], {"action": "discover"}, probe=True))
    return studio.catalog.save(
        "connectors",
        {
            "id": draft["id"],
            "revision": draft["revision"],
            "name": "Demo tools",
            "data": {
                "type": "toolpackage",
                "path": str(studio.package_path),
                "enabled": True,
                "digest": review["digest"],
                "tools": ["lookup", "notify", "shout"],
                "read_only_tools": ["lookup", "shout"],
                "config": {"region": "eu"},
                "config_env": {"api_token": "DEMO_TOOL_TOKEN"},
            },
        },
    ), review


def test_discovery_reviews_schemas_and_effects(studio):
    record, review = enabled(studio)
    assert {t["executable"] for t in review["tools"].values()} == {"python/bin/demo-tool"}
    effects = {name: tool["effect"] for name, tool in review["tools"].items()}
    # Undeclared means side-effecting.
    assert effects == {"lookup": "read_only", "notify": "side_effecting", "shout": "read_only"}
    listed = call(studio, record["id"], "list_operations")
    assert [(t["tool"], t["action"]) for t in listed] == [
        ("lookup", "read"),
        ("notify", "invoke"),
        ("shout", "read"),
    ]


def test_enable_requires_an_honest_review(studio):
    with pytest.raises(ValueError, match="Discover the package"):
        connect(studio, enabled=True, tools=["lookup"])
    draft = connect(studio)
    digest = run(studio.connections.execute(draft["id"], {"action": "discover"}, probe=True))[
        "digest"
    ]
    base = {
        "enabled": True,
        "digest": digest,
        "config": {"region": "eu"},
        "config_env": {"api_token": "DEMO_TOOL_TOKEN"},
    }
    with pytest.raises(ValueError, match="declare read_only"):
        connect(studio, "B", **base, tools=["notify"], read_only_tools=["notify"])
    with pytest.raises(ValueError, match="needs its api_token"):
        connect(studio, "C", **{**base, "config_env": {}}, tools=["lookup"])
    with pytest.raises(ValueError, match="reviewed tools"):
        connect(studio, "D", **base, tools=["missing"])


def test_discovery_failures_explain_themselves(studio):
    (studio.package_path / "manifest.yaml").write_text("executable: ../outside\n")
    draft = connect(studio)
    with pytest.raises(PermissionError, match="Discovery failed: manifest.yaml must name"):
        run(studio.connections.execute(draft["id"], {"action": "discover"}, probe=True))


def test_read_only_call_passes_config_secrets_and_outputs(studio):
    record, _ = enabled(studio)
    result = call(studio, record["id"], "read", "lookup", ticket="T-42")
    assert result["status"] == "success" and result["message"] == "Ticket T-42 in eu"
    assert result["data"] == {"token_length": len("synthetic-tool-token-1234")}
    [artifact] = result["artifacts"]
    saved = studio.catalog.get("artifacts", artifact["id"])
    assert saved["data"]["filename"] == "lookup.txt"
    assert studio.artifacts.get(saved) == b"found"


def test_side_effecting_tools_need_approval(studio):
    record, _ = enabled(studio)
    with pytest.raises(PermissionError, match="approved action"):
        call(studio, record["id"], "read", "notify")
    with pytest.raises(ValueError, match="explicitly confirm"):
        call(studio, record["id"], "invoke", "notify")
    assert call(studio, record["id"], "invoke", "notify", approved=True)["message"] == "notified"


def test_artifact_inputs_errors_and_tampering(studio):
    record, _ = enabled(studio)
    doc = studio.catalog.save(
        "artifacts",
        {
            "name": "note",
            "data": {
                "filename": "note.txt",
                "content_base64": base64.b64encode(b"hello").decode(),
            },
        },
    )
    result = call(studio, record["id"], "read", "shout", doc=doc["id"])
    [artifact] = result["artifacts"]
    content = studio.artifacts.get(studio.catalog.get("artifacts", artifact["id"]))
    assert content == b"HELLO from note.txt"
    # Tool error text can echo its config, so the connector reports a generic failure.
    with pytest.raises(ValueError, match="Integration action failed"):
        call(studio, record["id"], "read", "lookup", ticket="boom")
    (studio.package_path / "python" / "extra.py").write_text("changed = True\n")
    with pytest.raises(PermissionError, match="changed since its review"):
        call(studio, record["id"], "read", "lookup", ticket="T-1")

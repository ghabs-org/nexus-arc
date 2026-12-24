"""Owner-approved periodic read probes pinned to one connector revision."""

import logging
import threading
import time
from datetime import UTC, datetime

from nexus.core.studio_resource_health import SQLITE_PROBE, probe_action


def probe(studio, identity, request, actor, *, scheduled=False):
    studio.configuration.authorize(actor)
    owner = actor["nexus_id"] if actor else None
    if studio.team:
        if actor.get("token_id") or studio.team.bindings.get(owner) != "owner":
            raise PermissionError("Use an owner session to manage connector checks")
        studio.team.assert_execution(owner)
    mode = request.get("mode")
    if mode not in {"check", "watch", "stop"}:
        raise ValueError("Choose check, watch or stop")
    path = studio._path("connector-watches", identity)
    with studio.lock:
        row = studio._read(path) if path.exists() else {}
        if mode == "stop":
            path.unlink(missing_ok=True)
            return {"status": "stopped"}
        connector = studio.catalog.get("connectors", identity)
        data = connector["data"]
        if not data["enabled"] or request.get("revision") != connector["revision"]:
            raise ValueError("Refresh and review the current enabled connector")
        action = probe_action("connectors:" + identity, connector)
        if not action:
            raise ValueError("No reviewed read probe for this connector")
        if scheduled and (row != request or not row.get("watch") or row["next"] > time.time()):
            return {"status": "superseded"}
        if mode == "check" and row.get("watch") and row["owner_id"] != owner:
            raise PermissionError("Stop the existing watch before changing its owner")
        watch = mode == "watch" or (
            row.get("watch", False) and row["revision"] == connector["revision"]
        )
        ticket = {
            "id": identity,
            "owner_id": owner,
            "revision": connector["revision"],
            "watch": watch,
            "mode": "watch" if watch else "check",
            "next": time.time() + 300,
            "status": "checking",
            "checked": datetime.now(UTC).isoformat(),
        }
        studio._write(path, ticket)
    args = {"query": SQLITE_PROBE} if action == "select_one" else {"action": action}
    if data["type"] == "openapi":
        args["arguments"] = {"operation_id": data["health_operation"]}
    try:
        # Keep standard execution and activation checks for enabled connectors.
        studio.resource_lifecycle.assert_launch("connectors:" + identity)
        studio.operations.call_connector(identity, args, owner, probe=True, expected_data=data)
        status = "passed"
    except Exception:
        status = "failed"
    with studio.lock:
        if not path.exists() or studio._read(path) != ticket:
            return {"status": "superseded"}
        if studio.catalog.get("connectors", identity)["revision"] != ticket["revision"]:
            status = "stale"
            ticket["watch"] = False
        studio._write(path, {**ticket, "status": status})
    return {"status": status}


def tick(studio):
    for row in studio.records("connector-watches", limit=None):
        if not row.get("watch") or row["next"] > time.time():
            continue
        actor = {"nexus_id": row["owner_id"], "role": "owner"} if studio.team else None
        try:
            if bool(studio.team) != bool(row.get("owner_id")):
                raise PermissionError("Workspace mode changed")
            probe(studio, row["id"], row, actor, scheduled=True)
        except (ValueError, PermissionError, FileNotFoundError):
            path = studio._path("connector-watches", row["id"])
            with studio.lock:
                if path.exists() and studio._read(path) == row:
                    studio._write(path, {**row, "watch": False, "status": "stale"})


def start(studio, stop):
    def loop():
        while not stop.wait(30):
            try:
                tick(studio)
            except Exception:
                logging.getLogger(__name__).exception("Connector monitoring interrupted")

    thread = threading.Thread(target=loop, name="studio-health", daemon=True)
    thread.start()
    return thread

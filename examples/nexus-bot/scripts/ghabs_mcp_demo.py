"""Use the loopback test client's tool calls. No bot startup or provider credentials.

Each change and run is a request that the owner approves in Studio's Approval inbox.
``call`` waits for that and returns the result.
"""

from secrets import token_hex


def story(invoke, project):
    """Create a writer, reference it twice and submit the workflow once."""

    def call(tool, **args):
        return invoke(tool, project=project, **args)

    if call("studio_status")["project"] != project:
        raise ValueError("Unexpected Studio project")
    writer = call(
        "create", kind="agents", id="ghabs-author", name="Author", instructions="Write fiction"
    )
    target = {"kind": "workflows", "id": "ghabs-fable"}
    call(
        "create",
        **target,
        name="Fable",
        steps=[
            {"id": "draft", "agent_type": writer["id"]},
            {"id": "polish", "agent_type": writer["id"], "prompt": "Polish {result}"},
        ],
    )
    if not call("validate", **target)["valid"]:
        raise ValueError("Invalid story workflow")
    return call("launch", **target, task="Write a fable", idempotency_key=token_hex(16))

"""Legacy YAML steps: misspelt keys fail at save; only generation retries by itself."""

import pytest

from nexus.core.studio import StudioService
from nexus.core.yaml_loader import YamlWorkflowLoader


@pytest.fixture
def studio(tmp_path):
    service = StudioService(tmp_path)
    service.save_definition("agents", {"name": "Coder", "provider": "codex"})
    service.save_definition("agents", {"name": "Writer", "provider": "openai"})
    yield service
    service.close()


def test_misspelt_step_keys_are_rejected_with_a_suggestion(studio):
    with pytest.raises(ValueError, match=r"retires \(did you mean retry\?\)"):
        studio.save_definition(
            "workflows",
            {"name": "Typo", "steps": [{"id": "a", "agent_type": "coder", "retires": 2}]},
        )
    studio.save_definition(
        "workflows",
        {
            "name": "Fine",
            "steps": [{"id": "a", "agent_type": "coder", "retry": 0, "outputs": ["x"]}],
        },
    )


def _workflow(*steps):
    return YamlWorkflowLoader.load_from_dict(
        {
            "apiVersion": "nexus-arc/v1",
            "kind": "Workflow",
            "metadata": {"name": "w"},
            "steps": list(steps),
        }
    )


def test_only_api_agents_without_tools_retry_automatically(studio):
    legacy = studio.legacy
    with pytest.raises(ValueError, match="Automatic agent retries"):
        legacy.check_retries(_workflow({"id": "a", "agent_type": "coder", "retry": 2}), {})

    workflow = _workflow({"id": "a", "agent_type": "coder"}, {"id": "b", "agent_type": "writer"})
    legacy.check_retries(workflow, {})
    coder, writer = workflow.steps
    assert coder.retry == 0  # the engine default would have repeated a coding CLI
    assert writer.retry is None and writer.agent.max_retries > 0

    # A run-time provider override counts: the writer on a CLI must not retry either.
    workflow = _workflow({"id": "b", "agent_type": "writer"})
    legacy.check_retries(workflow, {"provider": "codex"})
    assert workflow.steps[0].retry == 0

"""Workflow conditions are interpreted over an allowlist, never executed."""

import pytest

from nexus.core.workflow import WorkflowDefinition
from nexus.core.workflow_engine.condition_eval import (
    ConditionError,
    UndefinedNameError,
    evaluate_condition,
    resolve_condition,
    validate_condition,
)
from nexus.core.yaml_loader import YamlWorkflowLoader

CONTEXT = {
    "triage": {"complexity": "high", "score": 7, "tags": ["ui", "api"]},
    "result": {"verdict": "reject", "nested": {"deep": 1}},
    "approval_status": "approved",
    "needs_design": True,
    "retry_count": 1,
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("triage.complexity == 'high'", True),
        ("result['verdict'] == 'reject'", True),
        ("result.nested.deep == 1", True),
        ("approval_status == 'approved' and needs_design == true", True),
        ("needs_design == false", False),
        ("not needs_design or retry_count >= 1", True),
        ("'ui' in triage.tags and 'cli' not in triage.tags", True),
        ("triage.tags[0] == 'ui'", True),
        ("0 < retry_count + 1 < 3", True),
        ("triage.score % 2 == 1", True),
        ("result.get('missing') is null", True),
        ("result.get('missing', 'none') == 'none'", True),
        ("approval_status.upper().startswith('APP')", True),
        ("approval_status in ['approved', 'waived']", True),
        ("true if needs_design else false", True),
        ("'{{literal}}' == 'x'", False),
        ("", True),
        (None, True),
        (True, True),
        (False, False),
    ],
)
def test_supported_expressions(expression, expected):
    validate_condition(expression)
    assert resolve_condition(expression, CONTEXT) is expected


@pytest.mark.parametrize(
    "expression",
    [
        "len(triage.tags) == 2",
        "print('x')",
        "approval_status.format(1)",
        "approval_status.__class__",
        "triage._private",
        "__name__ == 'x'",
        "[x for x in triage.tags]",
        "lambda: 1",
        "(y := 1)",
        "f'{approval_status}'",
        "2 ** 9",
        "1 << 9",
        "b'x' == b'x'",
        "{**triage}",
        "result.get(key='x')",
        "x = 1",
        "x ==",
        "\0",
        "(" * 300 + "1" + ")" * 300,
        "1" + " + 1" * 600,
        "'" + "a" * 5000 + "'",
        7,
    ],
)
def test_unsupported_syntax_is_rejected_before_evaluation(expression):
    with pytest.raises(ConditionError):
        validate_condition(expression)
    assert evaluate_condition(expression, CONTEXT) is False


@pytest.mark.parametrize(
    "expression",
    ["result['missing'] == 1", "triage.missing", "retry_count / 0", "'a' * 3", "retry_count.x"],
)
def test_runtime_problems_are_not_met(expression):
    validate_condition(expression)
    with pytest.raises(ConditionError):
        resolve_condition(expression, CONTEXT)
    assert evaluate_condition(expression, CONTEXT) is False


def test_undefined_names_are_distinct():
    with pytest.raises(UndefinedNameError):
        resolve_condition("nobody == 1", CONTEXT)


def test_text_cannot_grow_without_bound():
    with pytest.raises(ConditionError):
        resolve_condition("big + big", {"big": "a" * 600_000})


def test_context_wins_over_yaml_literals_like_before():
    assert resolve_condition("null == 1", {"null": 1}) is True


def _definition(**step):
    return {
        "name": "wf",
        "steps": [
            {"id": "one", "agent_type": "a", "prompt": "x"},
            {"id": "two", "agent_type": "b", "prompt": "x", **step},
        ],
    }


@pytest.mark.parametrize(
    "step",
    [{"condition": "open('x')"}, {"routes": [{"when": "open('x')", "goto": "one"}]}],
)
def test_loading_and_validating_report_unsupported_expressions(step):
    data = _definition(**step)
    with pytest.raises(ValueError, match="malformed"):
        YamlWorkflowLoader.load_from_dict(data)
    with pytest.raises(ValueError, match="malformed"):
        WorkflowDefinition.from_dict(data)
    report = WorkflowDefinition.dry_run(data)
    assert any("malformed" in error for error in report.errors)


def test_dry_run_predicts_without_outputs():
    flow = WorkflowDefinition.dry_run(_definition(condition="one.ok == true")).predicted_flow
    assert flow[1].startswith("RUN  two")
    flow = WorkflowDefinition.dry_run(_definition(condition="1 == 2")).predicted_flow
    assert flow[1].startswith("SKIP two")
    flow = WorkflowDefinition.dry_run(_definition(condition=False)).predicted_flow
    assert flow[1].startswith("SKIP two")

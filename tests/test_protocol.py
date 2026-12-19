import pytest
from pydantic import ValidationError

from repopilot.schemas.protocol import (
    AgentPayload,
    ApprovalDecision,
    ArtifactRef,
    GateFeedback,
)


def test_agent_payload_roundtrip():
    payload = AgentPayload(
        run_id="run-1",
        task_id="frontend.generate",
        source_agent="architect",
        target_agent="frontend",
        payload_type="generation_request",
        payload={"contract": {"openapi": "3.1.0"}},
        artifact_refs=[ArtifactRef(path="contract/openapi.json", sha256="abc", size_bytes=12)],
        attempt=2,
    )

    data = payload.model_dump()
    restored = AgentPayload.model_validate(data)

    assert restored.run_id == "run-1"
    assert restored.schema_version == 1
    assert restored.attempt == 2
    assert restored.artifact_refs[0].path == "contract/openapi.json"
    assert restored.created_at


def test_agent_payload_requires_core_fields():
    with pytest.raises(ValidationError):
        AgentPayload(run_id="run-1", task_id="t", source_agent="a", target_agent="b")


def test_approval_decision_defaults():
    decision = ApprovalDecision(approved=False, comment="缺少详情接口")
    assert decision.reviewer == "cli-user"
    assert decision.decision_id
    assert decision.decided_at
    assert decision.approved is False


def test_gate_feedback_defaults():
    feedback = GateFeedback(gate_name="backend_pytest", passed=False, failure_code="TEST_FAILED")
    assert feedback.attempt == 0
    assert feedback.failed_checks == []
    assert feedback.reproduction == []
    assert feedback.details == ""


def test_manifest_and_decision_extra_fields():
    from repopilot.schemas.protocol import ArtifactManifest

    manifest = ArtifactManifest(
        producer="backend", run_id="run-1", attempt=2, contract_version="v1-abcdef12"
    )
    assert manifest.run_id == "run-1"
    assert manifest.attempt == 2
    assert manifest.contract_version == "v1-abcdef12"

    decision = ApprovalDecision(approved=True, approval_id="run-1:contract")
    assert decision.approval_id == "run-1:contract"

"""Check that automation cannot advance invalid or already active runs."""

import json

import pytest

from ALB.surrogate.training import thermal_memory_workflow as workflow


def test_readiness_requires_explicit_true_and_successful_terminal_state():
    assert workflow.readiness_error({"state": "completed", "data_ready": True}) is None
    assert workflow.readiness_error({"state": "budget_exhausted", "data_ready": True}) is None
    assert workflow.readiness_error({"state": "failed", "data_ready": True})
    assert workflow.readiness_error({"state": "completed", "data_ready": "true"})
    assert workflow.readiness_error({"state": "completed"})


def test_live_controller_cannot_be_replaced(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock.json"
    path.write_text(json.dumps({"pid": 789}), encoding="utf-8")
    monkeypatch.setattr(workflow, "_process_exists", lambda pid: pid == 789)
    with pytest.raises(RuntimeError, match="already active"):
        with workflow._controller_lock(path):
            pytest.fail("The live controller lock was replaced")
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == 789


def test_stale_controller_lock_is_reclaimed_and_released(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock.json"
    path.write_text(json.dumps({"pid": 789}), encoding="utf-8")
    monkeypatch.setattr(workflow, "_process_exists", lambda pid: False)
    with workflow._controller_lock(path):
        assert json.loads(path.read_text(encoding="utf-8"))["pid"] == workflow.os.getpid()
    assert not path.exists()


def test_once_does_not_take_lock_or_start_training(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(workflow, "inspect_remote", lambda config: {"task_state": "Running"})
    assert workflow.supervise({"workflow_output_root": str(tmp_path / "never-created")}, once=True) == 0
    assert not (tmp_path / "never-created").exists()
    assert json.loads(capsys.readouterr().out)["task_state"] == "Running"


def test_inaccessible_process_is_not_reclaimed(monkeypatch):
    psutil = pytest.importorskip("psutil")

    def inaccessible(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", inaccessible)
    assert workflow._process_exists(123) is True


def test_failed_gate_preserves_evidence_without_training(tmp_path, monkeypatch):
    calls = []
    config = {"run_id": "test", "workflow_output_root": str(tmp_path / "workflow")}
    monkeypatch.setattr(workflow, "inspect_remote", lambda _: {
        "summary": {"state": "failed", "data_ready": False,
                    "readiness_failures": ["physical_time_resolution_not_accepted"]},
        "available_artifacts": ["sampling_summary.json", "audits"], "task_state": "Ready"})
    monkeypatch.setattr(workflow, "download_artifacts", lambda _, **kwargs: calls.append(kwargs))
    assert workflow.supervise(config) == 3
    assert calls == [{"entries": ["sampling_summary.json", "audits"]}]
    result = json.loads((tmp_path / "workflow/workflow_status.json").read_text(encoding="utf-8"))
    assert result["phase"] == "blocked_data_gate"


@pytest.mark.parametrize("acceptance_status,expected_code", [("passed", 0), ("failed", 1), ("incomplete", 1)])
def test_handoff_uses_trainer_acceptance_status(tmp_path, monkeypatch, acceptance_status, expected_code):
    from ALB.surrogate.training import thermal_memory_training

    config_path = tmp_path / "training.json"
    config_path.write_text("{}", encoding="utf-8")
    config = {"run_id": "test", "workflow_output_root": str(tmp_path / "workflow"),
              "model_output_root": str(tmp_path / "model"),
              "local_data_root": str(tmp_path / "data"), "training_config": str(config_path)}
    monkeypatch.setattr(workflow, "inspect_remote", lambda _: {
        "summary": {"state": "completed", "data_ready": True}, "task_state": "Ready"})
    monkeypatch.setattr(workflow, "download_artifacts", lambda _: None)
    monkeypatch.setattr(thermal_memory_training, "train_from_config", lambda *args, **kwargs: {
        "status": "complete", "acceptance_status": acceptance_status,
        "accepted": acceptance_status == "passed"})
    assert workflow.supervise(config) == expected_code
    result = json.loads((tmp_path / "workflow/workflow_status.json").read_text(encoding="utf-8"))
    assert result["phase"] == "completed"
    assert result["accepted"] is (expected_code == 0)

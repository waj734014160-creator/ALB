"""Verify authorized budget reallocation without replaying a finished pilot."""

import copy
import dataclasses
import json
from pathlib import Path

import pytest

from ALB.surrogate.training import thermal_memory_sampling as sampling


REFERENCE = Path(__file__).resolve().parents[3] / "refs/thermal_memory_budget_reference_v1.json"


@pytest.fixture
def original_config():
    return json.loads(REFERENCE.read_text(encoding="utf-8"))["original_resolved_config"]


def _load_config(tmp_path, original_config, **updates):
    config = copy.deepcopy(original_config)
    # Embedded sources use the content digest rather than the original file hash.
    config.pop("source_sha256", None)
    config.update(updates)
    path = tmp_path / "sampling.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return sampling.load_config(path)


def test_authorized_sixteen_hour_audit_keeps_absolute_budget(tmp_path, original_config):
    config = _load_config(tmp_path, original_config,
                          budgets_hours={"pilot": 3, "audit": 16, "production": 16, "finalize": 1})
    assert config["workers"] == 32
    assert config["total_hours"] == 36
    assert sum(config["budgets_hours"].values()) == 36
    assert config["budgets_hours"]["audit"] == 16
    assert config["physical_source"] == original_config["physical_source"]


def test_default_phase_budgets_remain_original(tmp_path, original_config):
    config = copy.deepcopy(original_config)
    config.pop("budgets_hours")
    loaded = _load_config(tmp_path, config)
    assert loaded["budgets_hours"] == {"pilot": 3, "audit": 4, "production": 28, "finalize": 1}


@pytest.mark.parametrize("updates", [
    {"budgets_hours": {"pilot": 3, "audit": 17, "production": 15, "finalize": 1}},
    {"budgets_hours": {"pilot": 3, "audit": 16, "production": 17, "finalize": 1}},
    {"workers": 33},
    {"total_hours": 37},
])
def test_reallocated_budget_still_rejects_unapproved_limits(tmp_path, original_config, updates):
    with pytest.raises(ValueError):
        _load_config(tmp_path, original_config, **updates)


@pytest.fixture
def cached_pilot(tmp_path, monkeypatch):
    specs = [sampling.TrajectorySpec(f"pilot_{index:04d}", f"pilot_{index:04d}", "train",
                                     "periodic", 50., 25., 2, 1,
                                     {"center": [.2, .2], "amplitudes": [.001, .001]})
             for index in range(2)]
    report = {"phase": "pilot", "requested": 2, "completed": 1, "failed": 1,
              "failed_ids": [specs[1].trajectory_id], "elapsed_s": 8083.770242929459,
              "budget_exhausted": False, "trajectory_seconds": [7309.058253225005],
              "sample_count": 3, "timings": {"failure_count": 1,
              "failure_elapsed_s": 12556.653277000034, "transient_steps": 2,
              "p75_step_seconds": 32.19334940000408},
              "p75_full_trajectory_s": 7309.058253225005}
    path = tmp_path / "pilot_summary.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    committed = {specs[0].trajectory_id}
    observed = []

    def complete_record(root, spec, source_hash):
        observed.append((root, spec.trajectory_id, source_hash))
        return {"trajectory_id": spec.trajectory_id, "complete": True} if spec.trajectory_id in committed else None

    monkeypatch.setattr(sampling, "complete_record", complete_record)
    return {"root": tmp_path, "specs": specs, "report": report, "path": path,
            "committed": committed, "observed": observed}


def test_cached_pilot_preserves_original_timing_and_failure_cost(cached_pilot):
    item = cached_pilot
    before = item["path"].read_bytes()
    loaded = sampling._completed_pilot_report(item["root"], item["specs"], "frozen-source")
    assert loaded == item["report"]
    assert loaded["elapsed_s"] == 8083.770242929459
    assert loaded["timings"]["failure_elapsed_s"] == 12556.653277000034
    assert item["path"].read_bytes() == before
    assert item["observed"] == [(item["root"], spec.trajectory_id, "frozen-source")
                                for spec in item["specs"]]


@pytest.mark.parametrize("updates", [
    {"phase": "audit"},
    {"requested": 3},
    {"failed_ids": ["pilot_0001", "pilot_0001"]},
    {"failed_ids": ["unknown"]},
    {"completed": 0},
    {"failed": 0},
    {"failed_ids": ["pilot_0000"]},
])
def test_cached_pilot_rejects_summary_identity_or_count_mismatch(cached_pilot, updates):
    item = cached_pilot
    item["path"].write_text(json.dumps({**item["report"], **updates}), encoding="utf-8")
    with pytest.raises(ValueError):
        sampling._completed_pilot_report(item["root"], item["specs"], "source")


@pytest.mark.parametrize("committed", [set(), {"pilot_0000", "pilot_0001"}])
def test_cached_pilot_requires_markers_to_complement_failures(cached_pilot, committed):
    item = cached_pilot
    item["committed"].clear()
    item["committed"].update(committed)
    with pytest.raises(ValueError):
        sampling._completed_pilot_report(item["root"], item["specs"], "source")


def test_cached_pilot_rejects_zero_success_even_if_counts_match(cached_pilot):
    item = cached_pilot
    item["committed"].clear()
    item["report"].update(completed=0, failed=2,
                          failed_ids=[spec.trajectory_id for spec in item["specs"]])
    item["path"].write_text(json.dumps(item["report"]), encoding="utf-8")
    with pytest.raises(ValueError):
        sampling._completed_pilot_report(item["root"], item["specs"], "source")


def test_cached_pilot_cannot_silently_recreate_missing_summary(cached_pilot):
    item = cached_pilot
    item["path"].unlink()
    with pytest.raises(FileNotFoundError):
        sampling._completed_pilot_report(item["root"], item["specs"], "source")


def test_cached_pilot_propagates_committed_artifact_identity_failure(cached_pilot, monkeypatch):
    item = cached_pilot

    def changed_artifact(*args):
        raise ValueError("Cannot resume changed trajectory")

    monkeypatch.setattr(sampling, "complete_record", changed_artifact)
    with pytest.raises(ValueError, match="changed trajectory"):
        sampling._completed_pilot_report(item["root"], item["specs"], "source")


def test_audit_resume_skips_pilot_and_preserves_original_absolute_deadline(
        tmp_path, original_config, cached_pilot, monkeypatch):
    item = cached_pilot
    config = _load_config(tmp_path, original_config,
                          budgets_hours={"pilot": 3, "audit": 16, "production": 16, "finalize": 1})
    absolute = 1790294801.7662604
    original_start = 1790165201.7662604
    audit_start = 1790173473.5018704
    audit_deadline = audit_start + 16 * 3600
    manifest = {"schema": sampling.RUN_SCHEMA, "run_id": config["run_id"],
                "config_sha256": sampling._digest(config),
                "physical_source_sha256": config["source_sha256"],
                "started_at_unix": original_start, "absolute_deadline_unix": absolute,
                "smoke": False, "phases": {
                    "pilot": {"started_at_unix": original_start, "deadline_unix": original_start + 10800},
                    "audit": {"started_at_unix": audit_start, "deadline_unix": audit_deadline}}}
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    calls = []

    def phase(specs, raw, root, source_hash, workers, deadline, name, absolute_deadline):
        assert name != "pilot", "A completed pilot was started again"
        calls.append((name, workers, deadline, absolute_deadline))
        return {"phase": name, "completed": 0, "failed": 0, "trajectory_seconds": []}

    monkeypatch.setattr(sampling, "configure_resources", lambda *args: None)
    monkeypatch.setattr(sampling.time, "time", lambda: 1790177000.)
    monkeypatch.setattr(sampling, "design_trajectories", lambda *args, **kwargs: item["specs"])
    monkeypatch.setattr(sampling, "make_audits", lambda *args, **kwargs: ([], {}))
    monkeypatch.setattr(sampling, "run_phase", phase)
    monkeypatch.setattr(sampling, "audit_results", lambda *args: {
        "low_resolution_passed": False, "resolution_passed": False,
        "resolution": [{"complete": False}], "history_observable": False, "kc_complete": False})
    monkeypatch.setattr(sampling, "estimate_time_scales", lambda *args: {"effective_time_scale_s": None})
    before_report = item["path"].read_bytes()
    summary = sampling.run_pipeline(config, tmp_path)
    assert calls == [("audit", 32, audit_deadline, absolute)]
    assert summary["phase_counts"]["pilot"] == item["report"]
    assert summary["absolute_deadline_unix"] == absolute
    after_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after_manifest["started_at_unix"] == original_start
    assert after_manifest["absolute_deadline_unix"] == absolute
    assert after_manifest["phases"]["audit"]["deadline_unix"] == audit_deadline
    assert item["path"].read_bytes() == before_report


def test_budget_only_change_keeps_frozen_pilot_and_audit_designs(original_config):
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    constants = sampling.physical_constants(original_config["physical_source"])
    pilot = sampling.design_trajectories(original_config["seed"],
                                         original_config["pilot"]["trajectories"], constants,
                                         prefix="pilot", cycles=original_config["production"]["cycles"])
    audits, _ = sampling.make_audits(original_config["seed"] + 1, constants,
                                    cases=original_config["audit"]["timestep_cases"],
                                    paired_cases=original_config["audit"]["paired_history_cases"],
                                    kc_cycles=original_config["audit"]["kc_cycles"],
                                    cycles=original_config["production"]["cycles"])
    assert sampling._digest([dataclasses.asdict(spec) for spec in pilot]) == reference["pilot_design_sha256"]
    assert sampling._digest([dataclasses.asdict(spec) for spec in audits]) == reference["audit_design_sha256"]

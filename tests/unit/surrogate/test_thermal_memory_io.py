"""Protect thermal-memory artifacts from transient Windows reader locks."""

import ctypes
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from ALB.surrogate.training import thermal_memory_sampling as sampling
from ALB.surrogate.training import thermal_memory_workflow as workflow


REFERENCE = Path(__file__).resolve().parents[3] / "refs/thermal_memory_io_reference_v1.json"


def test_sampling_json_keeps_frozen_publication_bytes(tmp_path):
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    target = tmp_path / "progress.json"
    sampling.atomic_json(target, reference["input"])
    assert target.read_bytes() == bytes.fromhex(reference["expected_sampling_utf8_hex"])


@pytest.mark.skipif(os.name != "nt", reason="The frozen workflow bytes use Windows native newlines")
def test_workflow_json_keeps_frozen_windows_publication_bytes(tmp_path):
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    target = tmp_path / "workflow.json"
    workflow._write_json(target, reference["input"])
    assert target.read_bytes() == bytes.fromhex(reference["expected_workflow_utf8_hex"])


@pytest.mark.parametrize("publisher", ["sampling_json", "sampling_npz", "workflow_json"])
def test_artifact_publication_recovers_after_temporary_permission_error(tmp_path, monkeypatch, publisher):
    original_replace = os.replace
    attempts = []
    sleeps = []

    def briefly_locked(source, destination):
        attempts.append((Path(source), Path(destination)))
        if len(attempts) <= 2:
            raise PermissionError(errno.EACCES, "Temporary reader lock")
        return original_replace(source, destination)

    monkeypatch.setattr(sampling.os, "replace", briefly_locked)
    monkeypatch.setattr(sampling.time, "sleep", sleeps.append)
    target = tmp_path / ("artifact.npz" if publisher == "sampling_npz" else "artifact.json")
    if publisher == "sampling_npz":
        expected = np.array([[1.0, 2.0], [3.0, 4.0]])
        sampling._atomic_npz(target, {"force": expected})
        with np.load(target, allow_pickle=False) as arrays:
            np.testing.assert_array_equal(arrays["force"], expected)
    else:
        publish = sampling.atomic_json if publisher == "sampling_json" else workflow._write_json
        publish(target, {"complete": True, "samples": 257})
        assert json.loads(target.read_text(encoding="utf-8")) == {"complete": True, "samples": 257}
    assert len(attempts) == 3
    assert sleeps == pytest.approx([0.02, 0.04])
    assert not list(tmp_path.glob("*.tmp"))


def test_replace_permanent_permission_error_is_bounded_and_preserves_files(tmp_path, monkeypatch):
    source = tmp_path / "new.tmp"
    destination = tmp_path / "published.json"
    source.write_bytes(b"new")
    destination.write_bytes(b"old")
    attempts = []
    sleeps = []
    failure = PermissionError(errno.EACCES, "Persistent reader lock")

    def always_locked(*args):
        attempts.append(args)
        raise failure

    monkeypatch.setattr(sampling.os, "replace", always_locked)
    monkeypatch.setattr(sampling.time, "sleep", sleeps.append)
    with pytest.raises(PermissionError) as caught:
        sampling._replace_with_retry(source, destination)
    assert caught.value is failure
    assert len(attempts) == 8
    assert len(sleeps) == 7
    assert all(0 < delay <= 0.25 for delay in sleeps)
    assert sum(sleeps) < 2
    assert source.read_bytes() == b"new"
    assert destination.read_bytes() == b"old"


def test_replace_does_not_retry_other_os_errors(tmp_path, monkeypatch):
    attempts = []
    failure = OSError(errno.ENOSPC, "Disk full")

    def no_space(*args):
        attempts.append(args)
        raise failure

    monkeypatch.setattr(sampling.os, "replace", no_space)
    monkeypatch.setattr(sampling.time, "sleep", lambda _: pytest.fail("Non-permission error was retried"))
    with pytest.raises(OSError) as caught:
        sampling._replace_with_retry(tmp_path / "source", tmp_path / "destination")
    assert caught.value is failure
    assert len(attempts) == 1


@pytest.mark.parametrize("exception", [PermissionError(errno.EACCES, "Locked"), FileNotFoundError("Gone")])
def test_unavailable_progress_does_not_hide_other_trajectory_progress(tmp_path, monkeypatch, exception):
    blocked = tmp_path / "blocked.json"
    readable = tmp_path / "readable.json"
    readable.write_text('{"completed_steps": 17}', encoding="utf-8")
    original_read = Path.read_text

    def read_except_blocked(path, *args, **kwargs):
        if path == blocked:
            raise exception
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_except_blocked)
    assert sampling._read_progress(blocked) is None
    assert sampling._read_progress(readable) == {"completed_steps": 17}


def test_progress_read_does_not_swallow_other_io_errors(tmp_path, monkeypatch):
    failure = OSError(errno.EIO, "Device read failure")

    def broken_read(*args, **kwargs):
        raise failure

    monkeypatch.setattr(Path, "read_text", broken_read)
    with pytest.raises(OSError) as caught:
        sampling._read_progress(tmp_path / "progress.json")
    assert caught.value is failure


def test_progress_read_does_not_swallow_corrupt_json(tmp_path):
    path = tmp_path / "progress.json"
    path.write_text("{invalid", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        sampling._read_progress(path)


def test_remote_status_reader_shares_delete_access(monkeypatch):
    scripts = []
    connection = object()

    def capture_remote(actual_connection, script, *, timeout):
        assert actual_connection is connection
        assert timeout == 60
        scripts.append(script)
        return SimpleNamespace(returncode=0, stdout='{"task_state":"Running"}', stderr="")

    monkeypatch.setattr(workflow, "RemoteConnection", lambda **kwargs: connection)
    monkeypatch.setattr(workflow, "run_remote_powershell", capture_remote)
    result = workflow.inspect_remote({"remote_data_root": "G:/run/data",
                                      "remote_task_name": "run-monitor", "connection": {}})
    assert result == {"task_state": "Running"}
    assert len(scripts) == 1
    assert "[IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete" in scripts[0]
    assert "Get-Content" not in scripts[0]
    assert "Read-SharedJson $statusPath" in scripts[0]
    assert "Read-SharedJson $summaryPath" in scripts[0]
    assert "Read-SharedJson $pilotPath" in scripts[0]


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-sharing behavior")
def test_replace_recovers_after_real_windows_reader_releases_delete_lock(tmp_path, monkeypatch):
    source = tmp_path / "new.tmp"
    destination = tmp_path / "published.json"
    source.write_bytes(b"new")
    destination.write_bytes(b"old")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                  ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    # Share reads and writes, but deliberately deny deletion until the retry.
    handle = kernel.CreateFileW(str(destination), 0x80000000, 0x3, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    sleeps = []

    def release_reader(delay):
        nonlocal handle
        sleeps.append(delay)
        if handle is not None:
            assert kernel.CloseHandle(handle)
            handle = None

    monkeypatch.setattr(sampling.time, "sleep", release_reader)
    try:
        sampling._replace_with_retry(source, destination)
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)
    assert sleeps == pytest.approx([0.02])
    assert destination.read_bytes() == b"new"
    assert not source.exists()

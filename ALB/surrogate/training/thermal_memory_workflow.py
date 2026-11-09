"""Supervise an authorized remote sampling run and hand it to local training.

The controller never starts a remote job implicitly. It watches the explicitly
named scheduled task, downloads only this run's numerical artifacts, checks the
sampler's readiness gate, and calls the local trainer once. Its persistent lock
and phase record make restarts resumable without extending the remote budget.
"""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from ALB.infrastructure.remote.transport import (
    RemoteConnection,
    ps_quote,
    run_remote_powershell,
)
from ALB.surrogate.training.thermal_memory_sampling import _replace_with_retry


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _replace_with_retry(temporary, path)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _process_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil

        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except ImportError:
        # Missing process inspection is not evidence that a controller died.
        return True
    except psutil.NoSuchProcess:
        return False
    except (OSError, psutil.Error):
        return True


@contextlib.contextmanager
def _controller_lock(path: Path):
    """Take a process lock, reclaiming only a demonstrably dead controller."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            with path.open("x", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "started_at": _now()}, handle)
            break
        except FileExistsError:
            previous = _read_json(path)
            if _process_exists(int(previous.get("pid", -1))):
                raise RuntimeError(f"A controller is already active: PID {previous['pid']}")
            path.unlink()
    else:
        raise RuntimeError("Could not acquire the workflow lock")
    try:
        yield
    finally:
        if path.exists() and _read_json(path).get("pid") == os.getpid():
            path.unlink()


def inspect_remote(config: dict[str, Any]) -> dict[str, Any]:
    """Read sampler progress and the explicitly named task without changing it."""
    remote_root = str(config["remote_data_root"]).rstrip("/\\")
    task_name = str(config["remote_task_name"])
    script = f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Read-SharedJson($path) {{
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $stream = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
    try {{
        $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::UTF8)
        try {{ $content = $reader.ReadToEnd() }} finally {{ $reader.Dispose() }}
    }} finally {{ $stream.Dispose() }}
    return ($content | ConvertFrom-Json)
}}
$root = {ps_quote(remote_root)}
$statusPath = Join-Path $root 'status.json'
$summaryPath = Join-Path $root 'sampling_summary.json'
$pilotPath = Join-Path $root 'pilot_summary.json'
$status = $null
$summary = $null
$pilot = $null
if (Test-Path -LiteralPath $statusPath) {{
    $status = Read-SharedJson $statusPath
}}
if (Test-Path -LiteralPath $summaryPath) {{
    $summary = Read-SharedJson $summaryPath
}}
if (Test-Path -LiteralPath $pilotPath) {{
    $pilot = Read-SharedJson $pilotPath
}}
$task = Get-ScheduledTask -TaskName {ps_quote(task_name)} -ErrorAction SilentlyContinue
$taskState = if ($null -eq $task) {{ 'missing' }} else {{ $task.State.ToString() }}
$taskInfo = if ($null -eq $task) {{ $null }} else {{ $task | Get-ScheduledTaskInfo }}
$lastResult = if ($null -eq $taskInfo) {{ $null }} else {{ $taskInfo.LastTaskResult }}
$artifacts = @('trajectories','audits','failures','progress','designs','manifest.json','sampling_summary.json','status.json','pilot_summary.json','audit_summary.json','production_summary.json') | Where-Object {{ Test-Path -LiteralPath (Join-Path $root $_) }}
[ordered]@{{status=$status;summary=$summary;pilot_summary=$pilot;task_state=$taskState;last_task_result=$lastResult;available_artifacts=@($artifacts)}} | ConvertTo-Json -Depth 20 -Compress
"""
    connection = RemoteConnection(**config["connection"])
    result = run_remote_powershell(connection, script, timeout=60)
    if result.returncode:
        raise RuntimeError(f"Remote status failed ({result.returncode}): {result.stderr[-1200:]}")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        raise RuntimeError("Remote status contained no structured result")
    return json.loads(lines[-1])


def download_artifacts(config: dict[str, Any], *, entries: list[str] | None = None) -> None:
    """Copy this run's data and audit files, leaving source and caches remote."""
    connection = RemoteConnection(**config["connection"])
    remote_root = str(config["remote_data_root"]).rstrip("/\\")
    destination = Path(config["local_data_root"]).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    allowed = {"trajectories", "audits", "failures", "progress", "designs", "manifest.json", "sampling_summary.json", "status.json", "pilot_summary.json", "audit_summary.json", "production_summary.json"}
    entries = entries if entries is not None else ["trajectories", "audits", "manifest.json", "sampling_summary.json", "status.json"]
    for entry in entries:
        if entry not in allowed:
            raise ValueError(f"Unexpected remote artifact: {entry}")
        command = [
            "scp", "-r", "-o", "BatchMode=yes", "-o",
            f"ConnectTimeout={connection.connect_timeout}", "-i", connection.key,
            f"{connection.target}:{remote_root}/{entry}", str(destination),
        ]
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
        if result.returncode:
            raise RuntimeError(f"Download failed for {entry}: {result.stderr[-1200:]}")


def readiness_error(summary: dict[str, Any]) -> str | None:
    """Return a reason when a terminal sampling run is not safe to train."""
    if summary.get("data_ready") is not True:
        return "Sampling data gate failed: " + "; ".join(map(str, summary.get("readiness_failures", [])))
    if summary.get("state") not in {"completed", "budget_exhausted"}:
        return f"Unexpected sampler terminal state: {summary.get('state')!r}"
    return None


def supervise(config: dict[str, Any], *, once: bool = False) -> int:
    """Watch a scheduled sampler and run its authorized local training handoff."""
    if once:
        print(json.dumps(inspect_remote(config), ensure_ascii=False), flush=True)
        return 0
    root = Path(config["workflow_output_root"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    state_path = root / "workflow_status.json"
    events_path = root / "workflow_events.jsonl"
    previous = _read_json(state_path) if state_path.exists() else {}
    if previous.get("phase") == "completed":
        print(json.dumps(previous, ensure_ascii=False), flush=True)
        return int(previous.get("exit_code", 0))

    def record(phase: str, **details: Any) -> None:
        payload = {"run_id": config["run_id"], "updated_at": _now(), "pid": os.getpid(), "phase": phase, **details}
        _write_json(state_path, payload)
        with events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    with _controller_lock(root / "controller.lock.json"):
        failures = 0
        not_running_since: float | None = None
        while True:
            try:
                remote = inspect_remote(config)
                failures = 0
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                failures += 1
                record("connection_retry", attempts=failures, error=str(exc))
                if once:
                    return 2
                time.sleep(min(600, int(config.get("poll_seconds", 120)) * failures))
                continue
            summary = remote.get("summary")
            record("sampling", remote=remote)
            if once:
                return 0
            if summary is not None:
                error = readiness_error(summary)
                if error:
                    # Retain failed physical evidence locally without starting
                    # training or silently weakening the readiness gate.
                    try:
                        download_artifacts(config, entries=remote.get("available_artifacts", ["sampling_summary.json", "status.json"]))
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                        record("diagnostic_sync_failed", error=str(exc))
                    record("blocked_data_gate", error=error, sampling_summary=summary)
                    return 3
                break
            if remote.get("task_state") not in {"Running", "Queued"}:
                if not_running_since is None:
                    not_running_since = time.monotonic()
                elif time.monotonic() - not_running_since >= 600:
                    record("remote_stopped_without_summary", remote=remote)
                    return 4
            else:
                not_running_since = None
            time.sleep(int(config.get("poll_seconds", 120)))

        for attempt in range(1, 6):
            try:
                record("syncing", attempt=attempt)
                if remote.get("available_artifacts"):
                    download_artifacts(config, entries=remote["available_artifacts"])
                else:
                    download_artifacts(config)
                break
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                record("sync_retry", attempt=attempt, error=str(exc))
                if attempt == 5:
                    return 5
                time.sleep(60 * attempt)

        from ALB.surrogate.training.thermal_memory_training import train_from_config

        training_config = _read_json(Path(config["training_config"]))
        model_root = Path(config["model_output_root"])
        model_root.mkdir(parents=True, exist_ok=True)
        record("training", output_dir=str(model_root))
        try:
            with (root / "local_training.stdout.log").open("a", encoding="utf-8", buffering=1) as stdout, (root / "local_training.stderr.log").open("a", encoding="utf-8", buffering=1) as stderr:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    result = train_from_config(training_config, Path(config["local_data_root"]), model_root, resume=True)
        except Exception as exc:
            record("training_failed", error=f"{type(exc).__name__}: {exc}", output_dir=str(model_root))
            raise
        accepted = (isinstance(result, dict) and result.get("acceptance_status") == "passed"
                    and result.get("accepted") is True)
        record("completed", accepted=accepted, output_dir=str(model_root), exit_code=0 if accepted else 1)
        return 0 if accepted else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true", help="Read status once without downloading or training")
    args = parser.parse_args(argv)
    return supervise(_read_json(Path(args.config)), once=args.once)


if __name__ == "__main__":
    sys.exit(main())

"""Glue jobs on the Glue engine: CreateJob, StartJobRun, GetJobRun and the rest.

A job is a definition: a script in S3 (``Command.ScriptLocation``), default
arguments, a timeout. ``StartJobRun`` downloads the script from oblako's S3 and
runs it through :class:`oblako.services.glue.GlueService`, in a background
thread, as Glue does: a Spark job (``Command.Name`` ``glueetl``) in the Glue 5
container, a Python shell job (``pythonshell``) as plain Python 3.9 with Glue's
``library-set``, ``--additional-python-modules`` and ``--extra-py-files``. The script gets the same arguments Glue
passes (``--JOB_NAME``, ``--JOB_RUN_ID`` and the job's arguments), so
``getResolvedOptions`` works unchanged, and its ``s3://`` paths reach oblako's S3
through the runner's Spark settings, with no endpoint in the script.

A run's output goes where Glue sends it: the script's stdout to the CloudWatch
Logs group ``/aws-glue/jobs/output`` and stderr to ``/aws-glue/jobs/error``
(``/aws-glue/python-jobs/...`` for a Python shell job), one stream per run id
(in moto, when it is running), and to ``~/.oblako/logs/glue-jobs/<run id>.log``.

Job bookmarks (``--job-bookmark-option job-bookmark-enable``) work for reads
that name ``jobBookmarkKeys``: each run reads only the rows past what the last
committed run reached, as Glue does for JDBC sources (see
``oblako/services/glue_assets/run_job.py``). ``GetJobBookmark`` and
``ResetJobBookmark`` read and clear them.

Definitions, runs and bookmarks are kept in ``~/.oblako/glue/jobs.json``.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from oblako import ports
from oblako.engines.glue_catalog import GlueError, _action, _not_found

STATE = Path.home() / ".oblako" / "glue" / "jobs.json"
LOG_DIR = Path.home() / ".oblako" / "logs" / "glue-jobs"
DEFAULT_TIMEOUT_MINUTES = 2880  # Glue's default: 48 hours
_TERMINAL = ("SUCCEEDED", "FAILED", "TIMEOUT", "STOPPED", "ERROR")

_lock = threading.RLock()


# ---------------------------------------------------------------------------
# State: {"jobs": {name: job}, "runs": {name: [run, ...]}}
# ---------------------------------------------------------------------------
def _load() -> dict:
    """Return the jobs state from disk."""
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"jobs": {}, "runs": {}}


def _save(state: dict) -> None:
    """Write the jobs state to disk atomically."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, default=str))
    tmp.replace(STATE)


def _require_job(state: dict, name: str) -> dict:
    """Return a job, raising EntityNotFoundException if there is none."""
    job = state["jobs"].get(name)
    if job is None:
        raise _not_found(f"Job {name} not found.")
    return job


def _update_run(job_name: str, run_id: str, **fields) -> None:
    """Set fields on a job run and its LastModifiedOn."""
    with _lock:
        state = _load()
        for run in state["runs"].get(job_name, []):
            if run["Id"] == run_id:
                run.update(fields, LastModifiedOn=time.time())
        _save(state)


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
_JOB_FIELDS = (
    "Description",
    "Role",
    "Command",
    "DefaultArguments",
    "NonOverridableArguments",
    "MaxRetries",
    "Timeout",
    "GlueVersion",
    "WorkerType",
    "NumberOfWorkers",
    "MaxCapacity",
    "ExecutionProperty",
)


def _check_command(command: dict) -> dict:
    """Validate a job's Command; a Python shell job's ``3`` means Python 3.9, as on Glue."""
    if not command.get("ScriptLocation"):
        raise GlueError("InvalidInputException", "Command.ScriptLocation is required.")
    if command.get("Name") != "pythonshell":
        return command
    version = command.get("PythonVersion", "3.9")
    if version not in ("3", "3.9"):
        raise GlueError(
            "InvalidInputException",
            f"Python shell jobs support PythonVersion 3.9, not {version}.",
        )
    return {**command, "PythonVersion": "3.9"}


@_action("AWSGlue.CreateJob")
def _create_job(body):
    """CreateJob: store a new job definition."""
    name = body["Name"]
    command = _check_command(body.get("Command") or {})
    with _lock:
        state = _load()
        if name in state["jobs"]:
            raise GlueError("AlreadyExistsException", f"Job {name} already exists.")
        now = time.time()
        job = {k: body[k] for k in _JOB_FIELDS if k in body}
        job.update(Name=name, Command=command, CreatedOn=now, LastModifiedOn=now)
        if command.get("Name") == "pythonshell":
            job.setdefault("MaxCapacity", 0.0625)  # Glue's default for Python shell
        else:
            job.setdefault("GlueVersion", "5.0")
        job.setdefault("Timeout", DEFAULT_TIMEOUT_MINUTES)
        state["jobs"][name] = job
        _save(state)
    return {"Name": name}


@_action("AWSGlue.GetJob")
def _get_job(body):
    """GetJob: return one job by name."""
    return {"Job": _require_job(_load(), body["JobName"])}


@_action("AWSGlue.GetJobs")
def _get_jobs(_body):
    """GetJobs: return every job."""
    return {"Jobs": sorted(_load()["jobs"].values(), key=lambda j: j["Name"])}


@_action("AWSGlue.ListJobs")
def _list_jobs(_body):
    """ListJobs: return the job names."""
    return {"JobNames": sorted(_load()["jobs"])}


@_action("AWSGlue.UpdateJob")
def _update_job(body):
    """UpdateJob: change a job's definition."""
    name = body["JobName"]
    with _lock:
        state = _load()
        job = _require_job(state, name)
        update = body.get("JobUpdate") or {}
        if "Command" in update:
            update = {**update, "Command": _check_command(update["Command"])}
        job.update({k: update[k] for k in _JOB_FIELDS if k in update})
        job["LastModifiedOn"] = time.time()
        _save(state)
    return {"JobName": name}


@_action("AWSGlue.DeleteJob")
def _delete_job(body):
    """DeleteJob: remove a job and its runs."""
    name = body["JobName"]
    with _lock:
        state = _load()
        state["jobs"].pop(name, None)
        state["runs"].pop(name, None)
        state.get("bookmarks", {}).pop(name, None)
        _save(state)
    return {"JobName": name}  # idempotent, as on Glue


# ---------------------------------------------------------------------------
# Job bookmarks: what a job has already processed, per transformation_ctx. The
# job's container (glue_assets/run_job.py) filters reads by them and saves them
# on job.commit() through OblakoCommitJobBookmark, an action only it calls.
# ---------------------------------------------------------------------------
def _require_bookmark(state: dict, name: str) -> dict:
    """Return a job's bookmark, raising EntityNotFoundException as Glue does."""
    entry = state.get("bookmarks", {}).get(name)
    if entry is None:
        raise _not_found(f"Continuation for job {name} not found")
    return entry


@_action("AWSGlue.GetJobBookmark")
def _get_job_bookmark(body):
    """GetJobBookmark: return a job's bookmark entry."""
    return {"JobBookmarkEntry": _require_bookmark(_load(), body["JobName"])}


@_action("AWSGlue.ResetJobBookmark")
def _reset_job_bookmark(body):
    """ResetJobBookmark: forget what a job has processed, so its next run reads all."""
    name = body["JobName"]
    with _lock:
        state = _load()
        entry = _require_bookmark(state, name)
        state["bookmarks"].pop(name)
        _save(state)
    return {"JobBookmarkEntry": entry}


@_action("AWSGlue.OblakoCommitJobBookmark")
def _commit_job_bookmark(body):
    """Save the bookmark a run's job.commit() reached (called by the job container)."""
    name = body["JobName"]
    with _lock:
        state = _load()
        _require_job(state, name)
        previous = state.setdefault("bookmarks", {}).get(name) or {}
        run = previous.get("Run", 0) + 1
        state["bookmarks"][name] = {
            "JobName": name,
            "Version": run,
            "Run": run,
            "Attempt": 0,
            "PreviousRunId": previous.get("RunId", ""),
            "RunId": body["RunId"],
            "JobBookmark": body["JobBookmark"],
        }
        _save(state)
        return {"JobBookmarkEntry": state["bookmarks"][name]}


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------
@_action("AWSGlue.StartJobRun")
def _start_job_run(body):
    """StartJobRun: record a run and execute the job's script in the background."""
    name = body["JobName"]
    with _lock:
        state = _load()
        job = _require_job(state, name)
        run_id = "jr_" + uuid.uuid4().hex + uuid.uuid4().hex[:32]
        arguments = {
            **(job.get("DefaultArguments") or {}),
            **(body.get("Arguments") or {}),
        }
        arguments.update(job.get("NonOverridableArguments") or {})
        timeout = int(
            body.get("Timeout") or job.get("Timeout") or DEFAULT_TIMEOUT_MINUTES
        )
        now = time.time()
        run = {
            "Id": run_id,
            "Attempt": 0,
            "JobName": name,
            "StartedOn": now,
            "LastModifiedOn": now,
            "JobRunState": "STARTING",
            "Arguments": arguments,
            "Timeout": timeout,
            "ExecutionTime": 0,
            "LogGroupName": _log_group(job["Command"]),
        }
        if "GlueVersion" in job:
            run["GlueVersion"] = job["GlueVersion"]
        if "MaxCapacity" in job:
            run["MaxCapacity"] = job["MaxCapacity"]
        state["runs"].setdefault(name, []).insert(0, run)
        _save(state)
    threading.Thread(
        target=_execute,
        args=(name, run_id, job["Command"], arguments, timeout),
        daemon=True,
    ).start()
    return {"JobRunId": run_id}


def _find_run(name: str, run_id: str) -> dict:
    """Return one run of a job, raising EntityNotFoundException if there is none."""
    state = _load()
    _require_job(state, name)
    for run in state["runs"].get(name, []):
        if run["Id"] == run_id:
            return run
    raise _not_found(f"Job run {run_id} not found.")


@_action("AWSGlue.GetJobRun")
def _get_job_run(body):
    """GetJobRun: return one job run by id."""
    return {"JobRun": _find_run(body["JobName"], body["RunId"])}


@_action("AWSGlue.GetJobRuns")
def _get_job_runs(body):
    """GetJobRuns: return a job's runs, newest first."""
    state = _load()
    _require_job(state, body["JobName"])
    return {"JobRuns": state["runs"].get(body["JobName"], [])}


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
def _argv(name: str, run_id: str, arguments: dict) -> list[str]:
    """Build the script's arguments as Glue passes them: ``--key value`` pairs."""
    argv = ["--JOB_NAME", name, "--JOB_RUN_ID", run_id]
    for key, value in arguments.items():
        argv += [key if key.startswith("--") else f"--{key}", str(value)]
    return argv


def _read_object(location: str) -> bytes:
    """Return an object from oblako's S3 by its ``s3://`` URI."""
    from oblako.services.boto import client

    bucket, _, key = location.removeprefix("s3://").partition("/")
    s3 = client("s3", f"http://localhost:{ports.S3}")
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


def _read_script(location: str) -> str:
    """Return the job script's text from oblako's S3."""
    return _read_object(location).decode()


def _argument(arguments: dict, name: str) -> str:
    """Return a job argument given as ``--name`` or ``name``, or ``""``."""
    return str(arguments.get(f"--{name}", arguments.get(name, "")))


def _run_python_shell(
    name: str, run_id: str, script: str, arguments: dict, timeout: int
) -> dict:
    """Run a Python shell job with its library set, pip modules and extra files."""
    import shlex

    from oblako.services.glue import GlueService

    library_set = _argument(arguments, "library-set") or "analytics"
    if library_set not in ("analytics", "none"):
        raise ValueError(f"library-set must be analytics or none, not {library_set}")
    modules = _argument(arguments, "additional-python-modules")
    python_modules = [arg for spec in modules.split(",") for arg in shlex.split(spec)]
    extra_py_files = {
        location.rsplit("/", 1)[-1]: _read_object(location)
        for location in filter(
            None, map(str.strip, _argument(arguments, "extra-py-files").split(","))
        )
    }
    return GlueService().run_python_shell(
        script,
        args=_argv(name, run_id, arguments),
        library_set=library_set,
        python_modules=python_modules,
        extra_py_files=extra_py_files,
        timeout=timeout * 60,
    )


def _error_message(logs: str, exit_code: int) -> str:
    """Pick the run's last error line (a Python traceback may be on either stream)."""
    lines = [ln for ln in logs.splitlines() if "Error" in ln or "Exception" in ln]
    return (lines[-1].strip() if lines else f"exit code {exit_code}")[:2000]


def _log_group(command: dict) -> str:
    """Return the prefix of a job's log groups: Python shell jobs have their own."""
    if command.get("Name") == "pythonshell":
        return "/aws-glue/python-jobs"
    return "/aws-glue/jobs"


def _publish_logs(run_id: str, group: str, stdout: str, stderr: str) -> None:
    """Send the run's streams to CloudWatch Logs in moto, as Glue does (best effort)."""
    try:
        from oblako.services.boto import client

        logs = client("logs", f"http://localhost:{ports.MOTO}")
        for group, text in (
            (f"{group}/output", stdout),
            (f"{group}/error", stderr),
        ):
            try:
                logs.create_log_group(logGroupName=group)
            except logs.exceptions.ResourceAlreadyExistsException:
                pass
            logs.create_log_stream(logGroupName=group, logStreamName=run_id)
            now = int(time.time() * 1000)
            events = [
                {"timestamp": now, "message": line}
                for line in text.splitlines()
                if line.strip()
            ][-5000:]
            if events:
                logs.put_log_events(
                    logGroupName=group, logStreamName=run_id, logEvents=events
                )
    except Exception:
        pass  # moto not running: the log file still has everything


def _execute(name: str, run_id: str, command: dict, arguments: dict, timeout: int):
    """Run the job's script in its container and record how the run ended."""
    from oblako.services.glue import GlueService

    started = time.time()
    _update_run(name, run_id, JobRunState="RUNNING")
    try:
        script = _read_script(command["ScriptLocation"])
        if command.get("Name") == "pythonshell":
            result = _run_python_shell(name, run_id, script, arguments, timeout)
        else:
            result = GlueService().submit_job(
                script, args=_argv(name, run_id, arguments), timeout=timeout * 60
            )
    except Exception as err:
        state = "TIMEOUT" if "timed out" in str(err).lower() else "FAILED"
        _update_run(
            name,
            run_id,
            JobRunState=state,
            ErrorMessage=str(err)[:2000],
            CompletedOn=time.time(),
            ExecutionTime=int(time.time() - started),
        )
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (LOG_DIR / f"{run_id}.log").write_text(result["logs"])
    _publish_logs(
        run_id, _log_group(command), result.get("stdout", ""), result.get("stderr", "")
    )
    ok = result["exit_code"] == 0
    fields = {
        "JobRunState": "SUCCEEDED" if ok else "FAILED",
        "CompletedOn": time.time(),
        "ExecutionTime": int(time.time() - started),
    }
    if not ok:
        fields["ErrorMessage"] = _error_message(result["logs"], result["exit_code"])
    _update_run(name, run_id, **fields)

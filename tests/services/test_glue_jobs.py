"""Unit tests for the Glue job API on the Glue engine (no container, no S3).

The runner (GlueService.submit_job) needs Docker and the ~5 GB Glue image, so it
is stubbed, as is the script download; these tests cover the API, the run states
and the arguments a script receives.
"""

from __future__ import annotations

import time

import pytest
from starlette.testclient import TestClient

from oblako.engines import glue_catalog
from oblako.engines.glue_catalog import jobs


@pytest.fixture
def glue(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "STATE", tmp_path / "jobs.json")
    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(jobs, "_read_script", lambda location: "print('hi')")
    monkeypatch.setattr(jobs, "_publish_logs", lambda *a: None)
    calls = []

    def submit_job(self, script, *, args=None, env=None, timeout=600):
        calls.append({"script": script, "args": args, "timeout": timeout})
        failing = "--fail" in (args or [])
        return {
            "exit_code": 1 if failing else 0,
            "logs": "out\nValueError: bad input" if failing else "out",
            "stdout": "out",
            "stderr": "ValueError: bad input" if failing else "",
        }

    def run_python_shell(self, script, *, args=None, timeout=600, **options):
        calls.append({"python_shell": options, "args": args, "timeout": timeout})
        return {"exit_code": 0, "logs": "out", "stdout": "out", "stderr": ""}

    from oblako.services.glue import GlueService

    monkeypatch.setattr(GlueService, "submit_job", submit_job)
    monkeypatch.setattr(GlueService, "run_python_shell", run_python_shell)
    monkeypatch.setattr(jobs, "_read_object", lambda location: location.encode())
    http = TestClient(glue_catalog.create_app())

    def call(action, body):
        resp = http.post("/", json=body, headers={"X-Amz-Target": f"AWSGlue.{action}"})
        return resp.status_code, resp.json()

    call.calls = calls
    return call


def _wait(glue, name, run_id):
    for _ in range(100):
        _, body = glue("GetJobRun", {"JobName": name, "RunId": run_id})
        if body["JobRun"]["JobRunState"] in jobs._TERMINAL:
            return body["JobRun"]
        time.sleep(0.02)
    raise TimeoutError(run_id)


def _create(glue, name="etl", **extra):
    return glue(
        "CreateJob",
        {
            "Name": name,
            "Role": "arn:aws:iam::123456789012:role/glue",
            "Command": {"Name": "glueetl", "ScriptLocation": "s3://b/job.py"},
            "DefaultArguments": {"--source": "s3://b/raw/"},
            **extra,
        },
    )


def test_create_get_list(glue):
    assert _create(glue) == (200, {"Name": "etl"})
    status, body = glue("GetJob", {"JobName": "etl"})
    assert status == 200 and body["Job"]["GlueVersion"] == "5.0"
    assert glue("ListJobs", {})[1] == {"JobNames": ["etl"]}
    status, body = _create(glue)
    assert status == 400 and body["__type"] == "AlreadyExistsException"


def test_run_passes_glue_arguments_and_succeeds(glue):
    _create(glue)
    _, body = glue(
        "StartJobRun", {"JobName": "etl", "Arguments": {"--target": "s3://b/out/"}}
    )
    run = _wait(glue, "etl", body["JobRunId"])
    assert run["JobRunState"] == "SUCCEEDED"
    assert run["LogGroupName"] == "/aws-glue/jobs"
    args = glue.calls[0]["args"]
    assert args[:4] == ["--JOB_NAME", "etl", "--JOB_RUN_ID", body["JobRunId"]]
    assert "--source" in args and "--target" in args
    assert glue.calls[0]["timeout"] == jobs.DEFAULT_TIMEOUT_MINUTES * 60


def test_failed_run_reports_the_error(glue):
    _create(glue)
    _, body = glue("StartJobRun", {"JobName": "etl", "Arguments": {"--fail": "1"}})
    run = _wait(glue, "etl", body["JobRunId"])
    assert run["JobRunState"] == "FAILED"
    assert run["ErrorMessage"] == "ValueError: bad input"


def test_unknown_job_and_delete(glue):
    status, body = glue("StartJobRun", {"JobName": "nope"})
    assert status == 400 and body["__type"] == "EntityNotFoundException"
    _create(glue)
    assert glue("DeleteJob", {"JobName": "etl"})[1] == {"JobName": "etl"}
    assert glue("ListJobs", {})[1] == {"JobNames": []}


def test_error_message_reads_either_stream():
    logs = "starting\nTraceback (most recent call last):\nKeyError: 'source'\nshutting down"
    assert jobs._error_message(logs, 1) == "KeyError: 'source'"
    assert jobs._error_message("nothing useful", 3) == "exit code 3"


def test_job_bookmarks_commit_get_and_reset(glue):
    _create(glue)
    status, body = glue("GetJobBookmark", {"JobName": "etl"})
    assert status == 400 and body["__type"] == "EntityNotFoundException"
    assert body["Message"] == "Continuation for job etl not found"
    for run_id, bookmark in (("jr_1", '{"a": 1}'), ("jr_2", '{"a": 2}')):
        glue(
            "OblakoCommitJobBookmark",
            {"JobName": "etl", "RunId": run_id, "JobBookmark": bookmark},
        )
    entry = glue("GetJobBookmark", {"JobName": "etl"})[1]["JobBookmarkEntry"]
    assert entry["Run"] == 2 and entry["RunId"] == "jr_2"
    assert entry["PreviousRunId"] == "jr_1" and entry["JobBookmark"] == '{"a": 2}'
    assert glue("ResetJobBookmark", {"JobName": "etl"})[1]["JobBookmarkEntry"] == entry
    assert glue("GetJobBookmark", {"JobName": "etl"})[0] == 400
    glue(
        "OblakoCommitJobBookmark",
        {"JobName": "etl", "RunId": "jr_3", "JobBookmark": "{}"},
    )
    glue("DeleteJob", {"JobName": "etl"})
    _create(glue)
    assert glue("GetJobBookmark", {"JobName": "etl"})[0] == 400


def test_python_shell_job_defaults_and_versions(glue):
    command = {
        "Name": "pythonshell",
        "PythonVersion": "3",
        "ScriptLocation": "s3://b/job.py",
    }
    _create(glue, "shell", Command=command)
    job = glue("GetJob", {"JobName": "shell"})[1]["Job"]
    assert job["Command"]["PythonVersion"] == "3.9"
    assert job["MaxCapacity"] == 0.0625 and "GlueVersion" not in job
    status, body = _create(glue, "old", Command={**command, "PythonVersion": "3.6"})
    assert status == 400 and body["__type"] == "InvalidInputException"


def test_python_shell_run_gets_libraries_modules_and_files(glue):
    command = {"Name": "pythonshell", "ScriptLocation": "s3://b/job.py"}
    _create(
        glue,
        "shell",
        Command=command,
        DefaultArguments={
            "library-set": "none",
            "--additional-python-modules": "pyarrow==7.0.0,requests -i https://pypi.org/simple/",
            "--extra-py-files": "s3://b/lib/helpers.py, s3://b/lib/pkg-1.0-py3-none-any.whl",
        },
    )
    _, body = glue(
        "StartJobRun", {"JobName": "shell", "Arguments": {"--day": "2026-11-06"}}
    )
    run = _wait(glue, "shell", body["JobRunId"])
    assert run["JobRunState"] == "SUCCEEDED" and run["MaxCapacity"] == 0.0625
    assert run["LogGroupName"] == "/aws-glue/python-jobs"
    call = glue.calls[0]
    assert call["python_shell"] == {
        "library_set": "none",
        "python_modules": [
            "pyarrow==7.0.0",
            "requests",
            "-i",
            "https://pypi.org/simple/",
        ],
        "extra_py_files": {
            "helpers.py": b"s3://b/lib/helpers.py",
            "pkg-1.0-py3-none-any.whl": b"s3://b/lib/pkg-1.0-py3-none-any.whl",
        },
    }
    assert call["args"][:2] == ["--JOB_NAME", "shell"] and "--day" in call["args"]


def test_python_shell_rejects_an_unknown_library_set(glue):
    command = {"Name": "pythonshell", "ScriptLocation": "s3://b/job.py"}
    _create(glue, "shell", Command=command, DefaultArguments={"library-set": "full"})
    _, body = glue("StartJobRun", {"JobName": "shell"})
    run = _wait(glue, "shell", body["JobRunId"])
    assert run["JobRunState"] == "FAILED" and "library-set" in run["ErrorMessage"]

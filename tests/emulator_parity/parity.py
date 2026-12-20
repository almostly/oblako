"""Compare oblako with AWS Emulator, call for call, and report where they differ.

AWS Emulator (https://github.com/aws/aws-emulator) is AWS's own local emulator of
its APIs. It is no oracle (its fidelity is scored per service, and it isn't for
security testing), but where oblako and it disagree, one of them is likely wrong,
and that is worth a look. So the same scripted boto3 calls (scenarios.py) run
against both, and each call's outcome is kept in a form that can be compared:

* an error: its code and HTTP status;
* a success: its HTTP status and the response's shape (every key and the type of
  its value; a list by the shape of its items), without values such as ETags,
  dates and ids that differ by nature;
* where a value is the point (an item count, an object's body), that value.

Run it with both up (oblako's S3, DynamoDB and moto; the emulator on 9297):

    uv run python tests/emulator_parity/parity.py --out parity-report

It writes report.md and report.json there, and exits 0 whatever it finds: it
informs, it doesn't gate. --strict exits 1 on a difference.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import uuid
import warnings
from pathlib import Path
from typing import Any, Callable

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scenarios  # noqa: E402

REGION = "us-east-1"
# the ports an oblako profile points at: DynamoDB through its vector-search front,
# SQS through its validating front
OBLAKO = {"s3": 9000, "dynamodb": 8007, "sqs": 8025}
EMULATOR = "https://127.0.0.1:9297"


# -----------------------------------------------------------------------------------------------
# Outcomes
# -----------------------------------------------------------------------------------------------
def shape(value: Any, suffix: str = "") -> Any:
    """Return the shape of a response value: its keys and their types, not its data.

    A key naming this run's resources (BatchGetItem's table) loses the run's suffix.
    """
    if isinstance(value, dict):
        return {
            (k.replace(suffix, "*") if suffix else k): shape(v, suffix)
            for k, v in sorted(value.items())
        }
    if isinstance(value, list):
        merged: dict = {}
        for item in value:
            s = shape(item, suffix)
            if not isinstance(s, dict):
                return [s]
            merged.update(s)
        return [dict(sorted(merged.items()))] if merged else []
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, (bytes, bytearray)):
        return "bytes"
    if isinstance(value, datetime.datetime):
        return "datetime"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    return type(value).__name__  # a StreamingBody, say


class Recorder:
    """Run a scenario's calls against one target and keep each call's outcome."""

    def __init__(self, clients: dict[str, Any], suffix: str):
        """Keep the target's clients and the name suffix this run's resources share."""
        self.clients = clients
        self.suffix = suffix
        self.outcomes: dict[str, dict] = {}

    def __call__(
        self,
        step: str,
        call: Callable[[], dict],
        values: Callable[[dict], dict] | None = None,
    ) -> dict | None:
        """Make one call; record its error, or its status, shape and chosen values."""
        try:
            response = call()
        except ClientError as e:
            self.outcomes[step] = {
                "error": e.response.get("Error", {}).get("Code", "?"),
                "status": e.response.get("ResponseMetadata", {}).get("HTTPStatusCode"),
            }
            return None
        except Exception as e:  # a connection or parsing failure: say what it was
            self.outcomes[step] = {
                "exception": type(e).__name__,
                "detail": str(e)[:200],
            }
            return None
        meta = response.pop("ResponseMetadata", {})
        outcome: dict = {"status": meta.get("HTTPStatusCode")}
        if values:
            outcome["values"] = values(response)  # before shape: it may read a body
        outcome["shape"] = shape(response, self.suffix)
        self.outcomes[step] = outcome
        return response


# -----------------------------------------------------------------------------------------------
# Targets
# -----------------------------------------------------------------------------------------------
def _config() -> Config:
    """Return a client config with no retries, so an error shows as it is."""
    return Config(
        region_name=REGION,
        retries={"max_attempts": 1, "mode": "standard"},
        s3={"addressing_style": "path"},
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )


def oblako_clients(host: str) -> dict[str, Any]:
    """Return S3, DynamoDB and SQS clients for oblako on ``host``."""
    return {
        name: boto3.client(
            name,
            endpoint_url=f"http://{host}:{port}",
            aws_access_key_id="test",
            aws_secret_access_key="test",
            config=_config(),
        )
        for name, port in OBLAKO.items()
    }


def emulator_clients(url: str, ca: str | None) -> dict[str, Any]:
    """Return S3, DynamoDB and SQS clients for AWS Emulator, run with --auth off."""
    if not ca:
        warnings.filterwarnings("ignore", message="Unverified HTTPS request")
    return {
        name: boto3.client(
            name,
            endpoint_url=url,
            aws_access_key_id="test",
            aws_secret_access_key="test",
            verify=ca or False,
            config=_config(),
        )
        for name in OBLAKO
    }


def run(clients: dict[str, Any], services: list[str]) -> dict[str, dict[str, dict]]:
    """Run every scenario of ``services`` against one target; return the outcomes."""
    out: dict[str, dict[str, dict]] = {}
    for service in services:
        for name, scenario in scenarios.SCENARIOS[service]:
            record = Recorder(clients, uuid.uuid4().hex[:8])
            try:
                scenario(record)
            finally:
                scenarios.cleanup(service, record)
            out[f"{service}: {name}"] = record.outcomes
    return out


# -----------------------------------------------------------------------------------------------
# Comparing
# -----------------------------------------------------------------------------------------------
def _paths(s: Any, prefix: str = "") -> set[str]:
    """Return every key path in a shape, with its type: ``Buckets[].Name: string``."""
    if isinstance(s, dict):
        paths = [_paths(v, f"{prefix}.{k}" if prefix else k) for k, v in s.items()]
        return (
            set().union(*paths) if paths else ({f"{prefix}: {{}}"} if prefix else set())
        )
    if isinstance(s, list):
        return _paths(s[0], f"{prefix}[]") if s else {f"{prefix}: []"}
    return {f"{prefix}: {s}"}


def differences(a: dict, b: dict) -> list[str]:
    """Return how two outcomes of one call differ (a is oblako's, b the emulator's)."""
    if a == b:
        return []
    for side, other, who in ((a, b, "oblako"), (b, a, "emulator")):
        if "exception" in side:
            return [f"{who} failed: {side['exception']}: {side['detail']}"]
    if "error" in a or "error" in b:

        def say(o: dict) -> str:
            return (
                f"{o['error']} ({o['status']})"
                if "error" in o
                else f"success ({o['status']})"
            )

        return [f"oblako: {say(a)}; emulator: {say(b)}"]
    out = []
    if a["status"] != b["status"]:
        out.append(f"status: oblako {a['status']}, emulator {b['status']}")
    if a.get("values") != b.get("values"):
        out.append(f"values: oblako {a.get('values')}, emulator {b.get('values')}")
    pa, pb = _paths(a["shape"]), _paths(b["shape"])
    if pa - pb:
        out.append("only oblako: " + ", ".join(sorted(pa - pb)))
    if pb - pa:
        out.append("only emulator: " + ", ".join(sorted(pb - pa)))
    return out


def compare(ours: dict, theirs: dict) -> dict[str, dict[str, list[str]]]:
    """Return, per scenario and call, the differences (an empty list where they agree)."""
    result: dict[str, dict[str, list[str]]] = {}
    for scenario, calls in ours.items():
        other = theirs.get(scenario, {})
        result[scenario] = {}
        for step in dict.fromkeys([*calls, *other]):
            if step not in calls or step not in other:
                result[scenario][step] = [
                    f"only {'oblako' if step in calls else 'the emulator'} got this far"
                ]
            else:
                result[scenario][step] = differences(calls[step], other[step])
    return result


def report(diff: dict[str, dict[str, list[str]]], emulator_version: str) -> str:
    """Return the comparison as Markdown: a summary, then each call that differs."""
    calls = [(s, c, d) for s, steps in diff.items() for c, d in steps.items()]
    differ = [(s, c, d) for s, c, d in calls if d]
    lines = [
        "# oblako and AWS Emulator",
        "",
        f"AWS Emulator {emulator_version}. {len(calls) - len(differ)} of {len(calls)} "
        "calls agree (error code and status, or status and response shape).",
        "",
        "| Service | Calls | Agree |",
        "|:---|---:|---:|",
    ]
    for service in dict.fromkeys(s.split(":")[0] for s, _, _ in calls):
        mine = [d for s, _, d in calls if s.split(":")[0] == service]
        lines.append(f"| {service} | {len(mine)} | {sum(1 for d in mine if not d)} |")
    if differ:
        lines += ["", "## Where they differ", ""]
        for scenario, call, d in differ:
            lines.append(f"- **{scenario}**, `{call}`: " + "; ".join(d))
    return "\n".join(lines) + "\n"


# -----------------------------------------------------------------------------------------------
# Entry Point
# -----------------------------------------------------------------------------------------------
def main() -> int:
    """Run the scenarios on both, write the report, and return the exit code."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--oblako-host", default="localhost")
    p.add_argument("--emulator", default=os.environ.get("EMULATOR_URL", EMULATOR))
    p.add_argument("--emulator-ca", default=os.environ.get("EMULATOR_CA"))
    p.add_argument(
        "--emulator-version", default=os.environ.get("EMULATOR_VERSION", "?")
    )
    p.add_argument("--services", default=",".join(scenarios.SCENARIOS))
    p.add_argument("--out", default="parity-report")
    p.add_argument("--strict", action="store_true", help="exit 1 on a difference")
    args = p.parse_args()

    services = args.services.split(",")
    ours = run(oblako_clients(args.oblako_host), services)
    theirs = run(emulator_clients(args.emulator, args.emulator_ca), services)
    diff = compare(ours, theirs)
    text = report(diff, args.emulator_version)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(text)
    (out / "report.json").write_text(
        json.dumps(
            {"oblako": ours, "emulator": theirs, "differences": diff},
            indent=2,
            default=str,
        )
    )
    print(text)
    differs = any(d for steps in diff.values() for d in steps.values())
    return 1 if args.strict and differs else 0


if __name__ == "__main__":
    sys.exit(main())

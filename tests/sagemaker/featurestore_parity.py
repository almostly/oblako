"""Feature Store cases whose answers were recorded on SageMaker, replayed on any target.

``run_cases`` sends the same calls to whatever clients it is given and returns
each case's outcome: ``ok``, a value read back, or ``<code>: <message>``. The
answers SageMaker gave are kept in ``featurestore_parity_aws.json``, with the
run's random id replaced by ``<run>``, and the test compares oblako with them.

To record them again (needs an AWS profile allowed to use SageMaker)::

    uv run python -m tests.sagemaker.featurestore_parity --profile admin
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError, ParamValidationError

RECORDED = Path(__file__).with_name("featurestore_parity_aws.json")
RUN_PLACEHOLDER = "<run>"

BASE = [
    {"FeatureName": "customer_id", "FeatureType": "String"},
    {"FeatureName": "age", "FeatureType": "Integral"},
]
ISO = [*BASE, {"FeatureName": "event_time", "FeatureType": "String"}]
FRAC = [*BASE, {"FeatureName": "event_time", "FeatureType": "Fractional"}]

ISO_EVENT_TIMES = [
    "2026-08-25T00:00:00Z",
    "2026-08-25T00:00:00.1Z",
    "2026-08-25T00:00:00.12Z",
    "2026-08-25T00:00:00.123Z",
    "2026-08-25T00:00:00.123456Z",
    "2026-08-25T00:00:00.1234Z",
    "2026-08-25T00:00:00.123456789Z",
    "2026-08-25T00:00:00.1234567891Z",
    "2026-08-25T00:00:00",
    "2026-08-25 00:00:00Z",
    "2026-08-25T00:00:00+00:00",
    "2026-08-25T00:00:00.000+0000",
    "2026-08-25",
    "2026-02-30T00:00:00Z",
    "2026-08-25T24:00:00Z",
    "0000-01-01T00:00:00Z",
    "9999-12-31T23:59:59Z",
    "1756000000",
]
FRACTIONAL_EVENT_TIMES = [
    "1787572800",
    "-1",
    "1e9",
    "2026-08-24T12:00:00Z",
    "253402300800",
    "-62167219201",
]


def outcome(call: Callable[[], Any]) -> str:
    """Run a call and describe how it ended, the way the recorded answers do."""
    try:
        call()
        return "ok"
    except ClientError as err:
        error = err.response["Error"]
        return f"{error['Code']}: {error['Message'][:160]}"
    except ParamValidationError as err:
        return f"client-side: {str(err).splitlines()[-1][:160]}"


def run_cases(sm: Any, fs: Any, wait_seconds: float = 5) -> dict[str, str]:
    """Run every case against a SageMaker and a Feature Store runtime client.

    Groups are named ``parity-<run>-...`` with a random 12-character run id,
    which the returned outcomes carry as ``<run>``, and all of them are deleted at
    the end.
    """
    run = uuid.uuid4().hex[:12]
    attempted: list[str] = []  # every name a create was sent for, created or not
    results: dict[str, str] = {}

    def create(name: str, defs: list[dict[str, str]]) -> str:
        def go() -> None:
            attempted.append(name)
            sm.create_feature_group(
                FeatureGroupName=name,
                RecordIdentifierFeatureName="customer_id",
                EventTimeFeatureName="event_time",
                FeatureDefinitions=defs,
                OnlineStoreConfig={"EnableOnlineStore": True},
            )

        return outcome(go)

    def wait(name: str) -> None:
        for _ in range(120):
            status = sm.describe_feature_group(FeatureGroupName=name)[
                "FeatureGroupStatus"
            ]
            if status == "Created":
                return
            if status == "CreateFailed":
                raise RuntimeError(f"{name} CreateFailed")
            time.sleep(wait_seconds)
        raise RuntimeError(f"{name} not created in time")

    def put(group: str, age: str, event_time: str) -> str:
        record = [
            {"FeatureName": "customer_id", "ValueAsString": "c1"},
            {"FeatureName": "age", "ValueAsString": age},
            {"FeatureName": "event_time", "ValueAsString": event_time},
        ]
        return outcome(lambda: fs.put_record(FeatureGroupName=group, Record=record))

    def age(group: str) -> str:
        got = fs.get_record(FeatureGroupName=group, RecordIdentifierValueAsString="c1")
        values = {f["FeatureName"]: f["ValueAsString"] for f in got.get("Record", [])}
        return values.get("age", "<none>")

    try:
        # control plane refusals (a group SageMaker accepts is deleted at the end)
        bad_defs = {
            "reserved write_time": [
                *ISO,
                {"FeatureName": "write_time", "FeatureType": "String"},
            ],
            "reserved is_deleted": [
                *ISO,
                {"FeatureName": "is_deleted", "FeatureType": "String"},
            ],
            "name with space": [
                *ISO,
                {"FeatureName": "has space", "FeatureType": "String"},
            ],
            "name 65 chars": [*ISO, {"FeatureName": "x" * 65, "FeatureType": "String"}],
            "name 64 chars": [*ISO, {"FeatureName": "y" * 64, "FeatureType": "String"}],
            "name trailing _": [
                *ISO,
                {"FeatureName": "trailing_", "FeatureType": "String"},
            ],
            "name leading -": [*ISO, {"FeatureName": "-lead", "FeatureType": "String"}],
            "identifier missing": ISO[1:],
            "event time Integral": [
                *BASE,
                {"FeatureName": "event_time", "FeatureType": "Integral"},
            ],
            "2501 features": [
                *ISO,
                *(
                    {"FeatureName": f"f{i}", "FeatureType": "String"}
                    for i in range(2498)
                ),
            ],
            "no definitions": [],
        }
        for label, defs in bad_defs.items():
            results[f"create: {label}"] = create(
                f"parity-{run}-bad-{len(results)}", defs
            )

        iso, frac = f"parity-{run}-iso", f"parity-{run}-frac"
        results["create: iso group"] = create(iso, ISO)
        results["create: fractional group"] = create(frac, FRAC)
        wait(iso)
        wait(frac)

        # which write the online store keeps
        results["put t12"] = put(iso, "30", "2026-08-24T12:00:00Z")
        results["put t11 (older, later)"] = put(iso, "29", "2026-08-24T11:00:00Z")
        results["  age after older write"] = age(iso)
        results["put t12 again (equal)"] = put(iso, "28", "2026-08-24T12:00:00Z")
        results["  age after equal write"] = age(iso)
        results["put t12 + 1ns"] = put(iso, "31", "2026-08-24T12:00:00.000000001Z")
        results["  age after +1ns write"] = age(iso)
        results["put t12 + 1ms"] = put(iso, "32", "2026-08-24T12:00:00.001Z")
        results["  age after +1ms write"] = age(iso)

        for value in ISO_EVENT_TIMES:
            results[f"iso put {value}"] = put(iso, "40", value)

        results["frac put 1787572800.5"] = put(frac, "30", "1787572800.5")
        results["frac put 1787572800.25 (older)"] = put(frac, "29", "1787572800.25")
        results["  frac age after older write"] = age(frac)
        for value in FRACTIONAL_EVENT_TIMES:
            results[f"frac put {value}"] = put(frac, "50", value)

        results["put missing event time"] = outcome(
            lambda: fs.put_record(
                FeatureGroupName=iso,
                Record=[{"FeatureName": "customer_id", "ValueAsString": "c2"}],
            )
        )
        results["put unknown feature"] = outcome(
            lambda: fs.put_record(
                FeatureGroupName=iso,
                Record=[
                    {"FeatureName": "customer_id", "ValueAsString": "c3"},
                    {
                        "FeatureName": "event_time",
                        "ValueAsString": "2026-08-24T12:00:00Z",
                    },
                    {"FeatureName": "nope", "ValueAsString": "1"},
                ],
            )
        )
        results["put age not integral"] = put(iso, "abc", "2026-08-26T00:00:00Z")
    finally:
        _delete_groups(sm, attempted)
    return {
        case: answer.replace(run, RUN_PLACEHOLDER) for case, answer in results.items()
    }


def _delete_groups(sm: Any, names: list[str]) -> None:
    """Delete every group a create was sent for, then raise the first failure.

    A refused or lost create leaves no group, so a not-found answer is expected.
    """
    failures: list[ClientError] = []
    for name in names:
        try:
            sm.delete_feature_group(FeatureGroupName=name)
        except ClientError as err:
            if err.response["Error"]["Code"] not in (
                "ResourceNotFound",
                "ValidationException",
            ):
                failures.append(err)
    if failures:
        raise failures[0]


def main() -> None:
    """Record SageMaker's answers into ``featurestore_parity_aws.json``."""
    import boto3

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", required=True, help="an AWS profile, not oblako")
    parser.add_argument("--region", default="us-east-1")
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    results = run_cases(
        session.client("sagemaker"), session.client("sagemaker-featurestore-runtime")
    )
    partial = RECORDED.with_suffix(".json.tmp")  # replaced whole, never half written
    partial.write_text(json.dumps(results, indent=1) + "\n")
    partial.replace(RECORDED)
    print(f"recorded {len(results)} cases in {RECORDED}")


if __name__ == "__main__":
    main()

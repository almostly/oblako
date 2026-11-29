"""SageMaker Feature Store: control plane + online/offline data planes.

The control plane (create/describe/list/delete_feature_group) and the online
store (put/get/delete/batch_get_record via sagemaker-featurestore-runtime) are
in-process, so those tests need no external services. The offline store writes
Parquet to S3, so that test needs S3Proxy (override OBLAKO_TEST_S3_ENDPOINT to
point at an isolated one). Unmodified boto3 throughout.
"""

import io
import os
import re
import time
import uuid

import boto3
import pytest
from botocore.config import Config

S3_ENDPOINT = os.environ.get("OBLAKO_TEST_S3_ENDPOINT", "http://localhost:9000")
BUCKET = "sm-fs-ci"
ROLE = "arn:aws:iam::000000000000:role/oblako"

DEFS = [
    {"FeatureName": "customer_id", "FeatureType": "String"},
    {"FeatureName": "age", "FeatureType": "Integral"},
    {"FeatureName": "score", "FeatureType": "Fractional"},
    {"FeatureName": "event_time", "FeatureType": "String"},
]


def _s3():
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id="test",
        aws_secret_access_key="test",
        region_name="us-east-1",
        config=Config(
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
        ),
    )


@pytest.fixture(scope="module")
def clients():
    from oblako.services import SageMakerService

    svc = SageMakerService()
    return svc.get_client(), svc.get_featurestore_runtime_client()


def _record(cid, age, score, event_time="2026-08-24T00:00:00Z"):
    return [
        {"FeatureName": "customer_id", "ValueAsString": cid},
        {"FeatureName": "age", "ValueAsString": str(age)},
        {"FeatureName": "score", "ValueAsString": str(score)},
        {"FeatureName": "event_time", "ValueAsString": event_time},
    ]


def _online_group(sm, fg, defs=DEFS):
    sm.create_feature_group(
        FeatureGroupName=fg,
        RecordIdentifierFeatureName="customer_id",
        EventTimeFeatureName="event_time",
        FeatureDefinitions=defs,
        OnlineStoreConfig={"EnableOnlineStore": True},
        RoleArn=ROLE,
    )


def _age(fs, fg, cid):
    got = fs.get_record(FeatureGroupName=fg, RecordIdentifierValueAsString=cid)
    return {f["FeatureName"]: f["ValueAsString"] for f in got["Record"]}["age"]


# The cases below were run against SageMaker on 2026-11-28 and oblako matches
# what it answered.


def _put(fs, fg, cid, age, event_time):
    fs.put_record(FeatureGroupName=fg, Record=_record(cid, age, 0.5, event_time))


def test_online_store_keeps_the_latest_event_time(clients):
    sm, fs = clients
    fg = f"fg-order-{uuid.uuid4().hex[:8]}"
    _online_group(sm, fg)
    _put(fs, fg, "c1", 30, "2026-08-24T12:00:00Z")
    # an older event time arrives later: historic, so the online record stays
    _put(fs, fg, "c1", 29, "2026-08-24T11:00:00Z")
    assert _age(fs, fg, "c1") == "30"
    # the same event time replaces it
    _put(fs, fg, "c1", 28, "2026-08-24T12:00:00Z")
    assert _age(fs, fg, "c1") == "28"
    # nanoseconds count in the comparison
    _put(fs, fg, "c1", 31, "2026-08-24T12:00:00.000000001Z")
    assert _age(fs, fg, "c1") == "31"
    # an offset is resolved to UTC: 13:00+02:00 is 11:00Z, older than 12:00Z
    _put(fs, fg, "c1", 27, "2026-08-24T13:00:00+02:00")
    assert _age(fs, fg, "c1") == "31"
    # 24:00:00 is the next day's midnight
    _put(fs, fg, "c2", 1, "2026-08-25T00:00:00Z")
    _put(fs, fg, "c2", 2, "2026-08-24T24:00:00Z")
    assert _age(fs, fg, "c2") == "2"
    sm.delete_feature_group(FeatureGroupName=fg)


def test_delete_record_follows_the_event_time(clients):
    sm, fs = clients
    fg = f"fg-delete-{uuid.uuid4().hex[:8]}"
    _online_group(sm, fg)

    def delete(event_time):
        fs.delete_record(
            FeatureGroupName=fg, RecordIdentifierValueAsString="d", EventTime=event_time
        )

    def present():
        got = fs.get_record(FeatureGroupName=fg, RecordIdentifierValueAsString="d")
        return "Record" in got

    _put(fs, fg, "d", 7, "2026-08-25T12:00:00Z")
    delete("2026-08-25T11:00:00Z")  # older than the record: no effect online
    assert present()
    delete("2026-08-25T13:00:00Z")
    assert not present()
    _put(fs, fg, "d", 8, "2026-08-25T12:30:00Z")  # older than the deletion
    assert not present()
    _put(fs, fg, "d", 9, "2026-08-25T14:00:00Z")
    assert _age(fs, fg, "d") == "9"
    fs.delete_record(  # an identifier never written is no error
        FeatureGroupName=fg,
        RecordIdentifierValueAsString="never",
        EventTime="2026-08-25T13:00:00Z",
    )
    sm.delete_feature_group(FeatureGroupName=fg)


def test_integral_values_are_kept_as_integers(clients):
    sm, fs = clients
    fg = f"fg-integral-{uuid.uuid4().hex[:8]}"
    defs = [{"FeatureName": "customer_id", "FeatureType": "Integral"}, *DEFS[1:]]
    _online_group(sm, fg, defs)
    _put(fs, fg, "1", 30, "2026-08-25T00:00:00Z")
    _put(fs, fg, "001", 31, "2026-08-26T00:00:00Z")  # the same id
    got = fs.get_record(FeatureGroupName=fg, RecordIdentifierValueAsString="1")
    values = {f["FeatureName"]: f["ValueAsString"] for f in got["Record"]}
    assert values["customer_id"] == "1" and values["age"] == "31"
    _put(fs, fg, "2", "+5", "2026-08-25T00:00:00Z")
    assert _age(fs, fg, "2") == "5"
    sm.delete_feature_group(FeatureGroupName=fg)


def test_fractional_event_time_is_unix_seconds(clients):
    sm, fs = clients
    fg = f"fg-fractional-{uuid.uuid4().hex[:8]}"
    defs = [*DEFS[:3], {"FeatureName": "event_time", "FeatureType": "Fractional"}]
    _online_group(sm, fg, defs)
    for value in ("1787572800.5", "1787572800", "-1", "1e9"):
        _put(fs, fg, f"ok{value}", 1, value)
    _put(fs, fg, "c1", 30, "1787572800.5")
    _put(fs, fg, "c1", 29, "1787572800.25")
    assert _age(fs, fg, "c1") == "30"
    with pytest.raises(fs.exceptions.ClientError, match="of type Fractional"):
        _put(fs, fg, "c1", 30, "2026-08-24T12:00:00Z")
    with pytest.raises(fs.exceptions.ClientError, match="must be a Unix timestamp"):
        _put(fs, fg, "c1", 30, "253402300800")  # year 10000
    sm.delete_feature_group(FeatureGroupName=fg)


ACCEPTED_TIMES = [
    "2026-08-25T00:00:00Z",
    "2026-08-25T00:00:00.1Z",
    "2026-08-25T00:00:00.12Z",
    "2026-08-25T00:00:00.123456Z",
    "2026-08-25T00:00:00.123456789Z",
    "2026-08-25T02:00:00+02:00",
    "2026-08-25T00:00:00-05:00",
    "2026-08-25T00:00:00.5+02:00",
    "2026-08-25T00:00:00+18:00",
    "2026-08-25T00:00:00-18:00",
    "2026-08-25T00:00:00z",
    "2026-08-25t00:00:00Z",
    "2026-08-25T24:00:00Z",
    "2026-08-25T23:59:60Z",
    "0000-01-01T00:00:00Z",
    "9999-12-31T23:59:59Z",
]
REFUSED_TIMES = [
    "2026-08-25T00:00:00.1234567891Z",
    "2026-08-25T00:00:00",
    "2026-08-25 00:00:00Z",
    "2026-08-25T00:00:00+0200",
    "2026-08-25T00:00:00.000+0000",
    "2026-08-25",
    "2026-08-25T00:00Z",
    "2026-08-25T24:00:00.5Z",
    "+2026-08-25T00:00:00Z",
    "2026-8-25T00:00:00Z",
    " 2026-08-25T00:00:00Z",
    "2026-08-25T00:00:00,5Z",
    "2026-02-30T00:00:00Z",
    "2026-08-25T00:00:00+18:01",
    "2026-08-25T00:00:00+19:00",
    "2026-08-25T00:00:00+05:60",
    "9999-12-31T23:59:59-05:00",  # year 10000 in UTC
    "0000-01-01T00:00:00+05:00",  # before year 0000 in UTC
    "1756000000",
    "",
]


def test_put_record_event_time_formats(clients):
    sm, fs = clients
    fg = f"fg-times-{uuid.uuid4().hex[:8]}"
    _online_group(sm, fg)
    for i, value in enumerate(ACCEPTED_TIMES):
        _put(fs, fg, f"a{i}", 1, value)
    for value in REFUSED_TIMES:
        with pytest.raises(fs.exceptions.ClientError) as err:
            _put(fs, fg, "r", 1, value)
        assert err.value.response["Error"]["Code"] == "ValidationError"
        assert err.value.response["Error"]["Message"] == (
            "Validation Error: Unable to parse the value provided for the EventTime "
            "timestamp. String EventTime FeatureValues must be an ISO-8601 string in "
            "the format(s) [yyyy-MM-dd'T'HH:mm:ssZ, yyyy-MM-dd'T'HH:mm:ss.SSSZ]."
        )
    sm.delete_feature_group(FeatureGroupName=fg)


def test_put_record_refuses_values_as_sagemaker_does(clients):
    sm, fs = clients
    fg = f"fg-values-{uuid.uuid4().hex[:8]}"
    _online_group(sm, fg)

    def put(*features):
        record = [
            {"FeatureName": "customer_id", "ValueAsString": "v"},
            {"FeatureName": "event_time", "ValueAsString": "2026-08-25T00:00:00Z"},
            *({"FeatureName": n, "ValueAsString": v} for n, v in features),
        ]
        fs.put_record(FeatureGroupName=fg, Record=record)

    put(("age", "+5"), ("score", "1e3"))
    for value in (" 5", "5.0", "9223372036854775808", ""):
        with pytest.raises(fs.exceptions.ClientError, match=r"named \[age\] into a"):
            put(("age", value))
    for value in ("nan", "inf", ""):
        with pytest.raises(fs.exceptions.ClientError, match=r"named \[score\] into a"):
            put(("score", value))
    with pytest.raises(fs.exceptions.ClientError) as err:
        put(("nope", "1"))
    assert err.value.response["Error"]["Message"] == (
        f"Validation Error: Provided values for Feature(s) [nope] which don't exist "
        f"in FeatureGroup [{fg}]."
    )
    with pytest.raises(
        fs.exceptions.ClientError, match=r"with the name \[customer_id\]"
    ):
        fs.put_record(
            FeatureGroupName=fg,
            Record=[
                {"FeatureName": "event_time", "ValueAsString": "2026-08-25T00:00:00Z"}
            ],
        )
    with pytest.raises(fs.exceptions.ClientError) as err:
        fs.get_record(FeatureGroupName="fg-absent", RecordIdentifierValueAsString="x")
    assert err.value.response["Error"]["Code"] == "ValidationError"
    assert err.value.response["Error"]["Message"] == (
        "Resource Not Found: Amazon SageMaker can't find a FeatureGroup with name "
        "[arn:aws:sagemaker:us-east-1:000000000000:feature-group/fg-absent]."
    )
    sm.delete_feature_group(FeatureGroupName=fg)


@pytest.mark.parametrize(
    ("defs", "message"),
    [
        (
            [*DEFS, {"FeatureName": "write_time", "FeatureType": "String"}],
            "Validation Error: FeatureName: [write_time] is a reserved name of "
            "SageMaker FeatureStore. Please select another FeatureName and retry the "
            "request. Full list of SageMaker FeatureStore reserved names: "
            "[is_deleted, write_time, api_invocation_time]",
        ),
        (
            [*DEFS, {"FeatureName": "has space", "FeatureType": "String"}],
            "1 validation error detected: Value 'has space' at "
            "'featureDefinitions.5.member.featureName' failed to satisfy constraint: "
            "Member must satisfy regular expression pattern: "
            "[a-zA-Z0-9]([-_]*[a-zA-Z0-9]){0,63}",
        ),
        (
            [*DEFS, {"FeatureName": "x" * 65, "FeatureType": "String"}],
            f"2 validation errors detected: Value '{'x' * 65}' at "
            "'featureDefinitions.5.member.featureName' failed to satisfy constraint: "
            "Member must satisfy regular expression pattern: "
            "[a-zA-Z0-9]([-_]*[a-zA-Z0-9]){0,63}; "
            f"Value '{'x' * 65}' at 'featureDefinitions.5.member.featureName' failed "
            "to satisfy constraint: Member must have length less than or equal to 64",
        ),
        (
            [*DEFS, {"FeatureName": "trailing_", "FeatureType": "String"}],
            "1 validation error detected: Value 'trailing_' at",
        ),
        (
            [*DEFS, {"FeatureName": "-lead", "FeatureType": "String"}],
            "1 validation error detected: Value '-lead' at",
        ),
        (
            [*DEFS, {"FeatureName": "age", "FeatureType": "String"}],
            "Validation Error: FeatureDefinitions cannot have duplicate feature names.",
        ),
        (
            [*DEFS, {"FeatureName": "flag", "FeatureType": "Boolean"}],
            "1 validation error detected: Value 'Boolean' at "
            "'featureDefinitions.5.member.featureType' failed to satisfy constraint: "
            "Member must satisfy enum value set: [Integral, Fractional, String]",
        ),
        (
            DEFS[1:],
            "Validation Error: RecordIdentifierFeatureName is not found in names of "
            "FeatureDefinitions.",
        ),
        (
            DEFS[:3],
            "Validation Error: EventTimeFeatureName is not found in names of "
            "FeatureDefinitions.",
        ),
        (
            [*DEFS[:3], {"FeatureName": "event_time", "FeatureType": "Integral"}],
            "Validation Error: invalid event time event_time feature type provided "
            "Integral. Event time type should be either Fractional(Unix timestamp in "
            "seconds) or String (ISO-8601 format) type",
        ),
        (
            [{"FeatureName": f"f{i}", "FeatureType": "String"} for i in range(2497)]
            + DEFS,
            "at 'featureDefinitions' failed to satisfy constraint: Member must have "
            "length less than or equal to 2500",
        ),
    ],
)
def test_create_feature_group_refuses_invalid_definitions(clients, defs, message):
    sm, _ = clients
    with pytest.raises(sm.exceptions.ClientError) as err:
        _online_group(sm, f"fg-invalid-{uuid.uuid4().hex[:8]}", defs)
    assert err.value.response["Error"]["Code"] == "ValidationException"
    assert message in err.value.response["Error"]["Message"]


def test_control_plane_and_online_store(clients):
    sm, fs = clients
    fg = "fg-online"
    sm.create_feature_group(
        FeatureGroupName=fg,
        RecordIdentifierFeatureName="customer_id",
        EventTimeFeatureName="event_time",
        FeatureDefinitions=DEFS,
        OnlineStoreConfig={"EnableOnlineStore": True},
        RoleArn=ROLE,
    )
    desc = sm.describe_feature_group(FeatureGroupName=fg)
    assert desc["FeatureGroupStatus"] == "Created"
    assert desc["RecordIdentifierFeatureName"] == "customer_id"
    assert fg in [
        g["FeatureGroupName"] for g in sm.list_feature_groups()["FeatureGroupSummaries"]
    ]

    fs.put_record(FeatureGroupName=fg, Record=_record("c1", 30, 0.9))
    fs.put_record(FeatureGroupName=fg, Record=_record("c2", 41, 0.2))

    got = fs.get_record(FeatureGroupName=fg, RecordIdentifierValueAsString="c1")
    values = {f["FeatureName"]: f["ValueAsString"] for f in got["Record"]}
    assert values["age"] == "30" and values["score"] == "0.9"

    # feature projection
    got = fs.get_record(
        FeatureGroupName=fg,
        RecordIdentifierValueAsString="c1",
        FeatureNames=["score"],
    )
    assert [f["FeatureName"] for f in got["Record"]] == ["score"]

    # batch across identifiers
    batch = fs.batch_get_record(
        Identifiers=[
            {"FeatureGroupName": fg, "RecordIdentifiersValueAsString": ["c1", "c2"]}
        ]
    )
    assert {r["RecordIdentifierValueAsString"] for r in batch["Records"]} == {
        "c1",
        "c2",
    }

    # a missing record comes back with no Record member (not an error)
    miss = fs.get_record(FeatureGroupName=fg, RecordIdentifierValueAsString="nope")
    assert "Record" not in miss

    fs.delete_record(
        FeatureGroupName=fg,
        RecordIdentifierValueAsString="c1",
        EventTime="2026-08-24T00:00:00Z",
    )
    assert "Record" not in fs.get_record(
        FeatureGroupName=fg, RecordIdentifierValueAsString="c1"
    )

    sm.delete_feature_group(FeatureGroupName=fg)
    with pytest.raises(sm.exceptions.ClientError):
        sm.describe_feature_group(FeatureGroupName=fg)


def _offline_group(sm, fg, **offline):
    sm.create_feature_group(
        FeatureGroupName=fg,
        RecordIdentifierFeatureName="customer_id",
        EventTimeFeatureName="event_time",
        FeatureDefinitions=DEFS,
        OnlineStoreConfig={"EnableOnlineStore": True},
        OfflineStoreConfig={
            "S3StorageConfig": {"S3Uri": f"s3://{BUCKET}/offline"},
            **offline,
        },
        RoleArn=ROLE,
    )
    desc = sm.describe_feature_group(FeatureGroupName=fg)
    _OFFLINE_GROUPS.append((sm, desc))
    return desc


_OFFLINE_GROUPS: list = []  # deleted, with their Glue tables, after each test


@pytest.fixture
def offline_store(clients):
    try:
        _s3().list_buckets()
    except Exception:
        pytest.skip("S3Proxy not available")
    os.environ["AWS_ENDPOINT_URL_S3"] = S3_ENDPOINT
    s3 = _s3()
    try:
        s3.create_bucket(Bucket=BUCKET)
    except s3.exceptions.ClientError:
        pass
    yield s3
    _drop_offline_groups()
    # the Athena test's query results
    for obj in s3.list_objects_v2(Bucket=BUCKET, Prefix="athena/").get("Contents", []):
        s3.delete_object(Bucket=BUCKET, Key=obj["Key"])


def _drop_offline_groups() -> None:
    """Delete the groups a test made, their S3 folders and their Glue tables.

    DeleteFeatureGroup leaves the Glue table, as on SageMaker, so it is dropped here.
    """
    from oblako.engines.sagemaker.executor import _glue_client

    glue, s3 = _glue_client(), _s3()
    while _OFFLINE_GROUPS:
        sm, desc = _OFFLINE_GROUPS.pop()
        sm.delete_feature_group(FeatureGroupName=desc["FeatureGroupName"])
        offline = desc["OfflineStoreConfig"]
        # the group's folder: its Parquet files under data/ and the marker beside it
        resolved = offline["S3StorageConfig"]["ResolvedOutputS3Uri"]
        bucket, _, prefix = resolved.removeprefix("s3://").partition("/")
        folder = prefix.removesuffix("/data") + "/"
        for obj in s3.list_objects_v2(Bucket=bucket, Prefix=folder).get("Contents", []):
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
        if offline.get("DisableGlueTableCreation"):
            continue
        catalog = offline["DataCatalogConfig"]
        try:
            glue.delete_table(
                DatabaseName=catalog["Database"], Name=catalog["TableName"]
            )
        except glue.exceptions.EntityNotFoundException:
            pass


def _offline_rows(s3, resolved: str) -> list[tuple[str, dict]]:
    import pyarrow.parquet as pq

    bucket, _, prefix = resolved.removeprefix("s3://").partition("/")
    rows = []
    for obj in s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", []):
        body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
        table = pq.read_table(io.BytesIO(body))
        assert table.schema.field("age").type == "int64"
        assert table.schema.field("score").type == "double"
        assert table.schema.field("is_deleted").type == "bool"
        assert str(table.schema.field("write_time").type) == "timestamp[ms, tz=UTC]"
        rows.append((obj["Key"].removeprefix(prefix), table.to_pylist()[0]))
    return rows


def test_offline_store_uses_sagemakers_layout_and_columns(clients, offline_store):
    sm, fs = clients
    fg = f"fg-offline-{uuid.uuid4().hex[:8]}"
    desc = _offline_group(sm, fg)
    resolved = desc["OfflineStoreConfig"]["S3StorageConfig"]["ResolvedOutputS3Uri"]
    assert re.fullmatch(
        rf"s3://{BUCKET}/offline/000000000000/sagemaker/us-east-1/offline-store/"
        rf"{fg}-\d+/data",
        resolved,
    )
    created = resolved.rsplit("-", 1)[1].removesuffix("/data")
    assert desc["OfflineStoreConfig"]["DataCatalogConfig"] == {
        "TableName": f"{fg.replace('-', '_')}_{created}",
        "Catalog": "AwsDataCatalog",
        "Database": "sagemaker_featurestore",
    }
    assert "OfflineStoreStatus" not in desc  # until data arrives
    store = resolved.removesuffix("/data")
    bucket, _, prefix = store.removeprefix("s3://").partition("/")
    marker = offline_store.list_objects_v2(Bucket=bucket, Prefix=f"{prefix}/{fg}2")
    assert re.fullmatch(
        rf"{prefix}/{fg}\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{{3}}Z\.txt",
        marker["Contents"][0]["Key"],
    )

    fs.put_record(
        FeatureGroupName=fg, Record=_record("c1", 30, 0.9, "2026-08-24T07:44:01Z")
    )
    fs.put_record(
        FeatureGroupName=fg, Record=_record("c1", 29, 0.8, "2026-08-24T06:00:00Z")
    )
    fs.delete_record(
        FeatureGroupName=fg,
        RecordIdentifierValueAsString="c1",
        EventTime="2026-08-24T08:00:00Z",
    )
    status = sm.describe_feature_group(FeatureGroupName=fg)["OfflineStoreStatus"]
    assert status == {"Status": "Active"}
    rows = _offline_rows(offline_store, resolved)
    # every write lands offline, the older one too, in its event time's hour
    keys = sorted(key for key, _ in rows)
    assert [re.sub(r"_[A-Za-z0-9]{16}\.parquet$", "", k) for k in keys] == [
        "/year=2026/month=08/day=24/hour=06/20260824T060000Z",
        "/year=2026/month=08/day=24/hour=07/20260824T074401Z",
        "/year=2026/month=08/day=24/hour=08/20260824T080000Z",
    ]
    by_hour = {key.split("/")[4]: row for key, row in rows}
    assert by_hour["hour=07"]["age"] == 30 and not by_hour["hour=07"]["is_deleted"]
    assert (
        by_hour["hour=07"]["write_time"] and by_hour["hour=07"]["api_invocation_time"]
    )
    # the deletion is a row of its own: the identifier, its event time, is_deleted
    deleted = by_hour["hour=08"]
    assert deleted["is_deleted"] and deleted["customer_id"] == "c1"
    assert deleted["age"] is None and deleted["event_time"] == "2026-08-24T08:00:00Z"


def test_offline_store_without_pyarrow_is_refused_up_front(clients, monkeypatch):
    from oblako.engines.sagemaker import executor

    def created(*_args, **_kwargs):
        raise AssertionError("an S3 location or Glue table was created")

    monkeypatch.setattr(executor, "_has_pyarrow", lambda: False)
    monkeypatch.setattr(executor, "_s3_client", created)
    monkeypatch.setattr(executor, "_glue_client", created)
    sm, _ = clients
    fg = f"fg-no-arrow-{uuid.uuid4().hex[:8]}"
    with pytest.raises(sm.exceptions.ClientError, match=r"oblako\[sagemaker\]"):
        _offline_group(sm, fg)
    with pytest.raises(sm.exceptions.ClientError):  # nothing was created
        sm.describe_feature_group(FeatureGroupName=fg)


def test_offline_store_table_in_the_glue_catalog(clients, offline_store):
    from oblako.engines.sagemaker.executor import _glue_client

    sm, _ = clients
    fg = f"fg-catalog-{uuid.uuid4().hex[:8]}"
    offline = _offline_group(sm, fg)["OfflineStoreConfig"]
    catalog = offline["DataCatalogConfig"]
    resolved = offline["S3StorageConfig"]["ResolvedOutputS3Uri"]
    table = _glue_client().get_table(
        DatabaseName=catalog["Database"], Name=catalog["TableName"]
    )["Table"]
    assert [(c["Name"], c["Type"]) for c in table["StorageDescriptor"]["Columns"]] == [
        ("customer_id", "string"),
        ("age", "bigint"),
        ("score", "double"),
        ("event_time", "string"),
        ("write_time", "timestamp"),
        ("api_invocation_time", "timestamp"),
        ("is_deleted", "boolean"),
    ]
    # the table reads the store's resolved location
    assert table["StorageDescriptor"]["Location"] == f"{resolved}/"
    assert "Parameters" not in table and not table.get("PartitionKeys")

    # a named catalog is used as given; with creation disabled, nothing is created
    named = {
        "TableName": f"t_{uuid.uuid4().hex[:8]}",
        "Catalog": "AwsDataCatalog",
        "Database": "sagemaker_featurestore",
    }
    fg2 = f"fg-named-{uuid.uuid4().hex[:8]}"
    desc = _offline_group(
        sm, fg2, DataCatalogConfig=named, DisableGlueTableCreation=True
    )
    assert desc["OfflineStoreConfig"]["DataCatalogConfig"] == named
    glue = _glue_client()
    with pytest.raises(glue.exceptions.EntityNotFoundException):
        glue.get_table(DatabaseName=named["Database"], Name=named["TableName"])


def test_athena_point_in_time_query_over_the_offline_store(clients, offline_store):
    """The SDK-style query: the latest non-deleted row per id as of a time.

    The writes and the expected answers are the ones SageMaker and Athena gave for
    the same writes on 2026-11-28.
    """
    from oblako.services.trino import TrinoService

    try:
        if "error" in TrinoService().query("SELECT 1"):
            pytest.skip("Trino not ready")
    except Exception:
        pytest.skip("Trino not available")
    from oblako.engines import athena

    athena.start_in_thread()
    sm, fs = clients
    fg = f"fg-athena-{uuid.uuid4().hex[:8]}"
    catalog = _offline_group(sm, fg)["OfflineStoreConfig"]["DataCatalogConfig"]
    table = f'"{catalog["Database"]}"."{catalog["TableName"]}"'
    fs.put_record(
        FeatureGroupName=fg, Record=_record("c1", 30, 0.9, "2026-08-24T07:00:00Z")
    )
    fs.put_record(
        FeatureGroupName=fg, Record=_record("c1", 31, 0.8, "2026-08-24T09:00:00Z")
    )
    fs.put_record(
        FeatureGroupName=fg, Record=_record("c2", 41, 0.2, "2026-08-24T07:00:00Z")
    )
    fs.delete_record(
        FeatureGroupName=fg,
        RecordIdentifierValueAsString="c2",
        EventTime="2026-08-24T07:30:00Z",
    )
    fs.put_record(  # older, with an offset
        FeatureGroupName=fg,
        Record=_record("c1", 29, 0.7, "2026-08-24T06:15:00.123+02:00"),
    )
    fs.put_record(  # a partial record
        FeatureGroupName=fg,
        Record=[
            {"FeatureName": "customer_id", "ValueAsString": "c3"},
            {"FeatureName": "event_time", "ValueAsString": "2026-08-24T07:44:01Z"},
        ],
    )
    client = boto3.client(
        "athena",
        endpoint_url="http://localhost:8009",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )

    def query(sql):
        qid = client.start_query_execution(
            QueryString=sql,
            QueryExecutionContext={"Database": catalog["Database"]},
            ResultConfiguration={"OutputLocation": f"s3://{BUCKET}/athena/"},
        )["QueryExecutionId"]
        for _ in range(120):
            state = client.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
            if state["Status"]["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                break
            time.sleep(0.5)
        assert state["Status"]["State"] == "SUCCEEDED", state["Status"]
        rows = client.get_query_results(QueryExecutionId=qid)["ResultSet"]["Rows"]
        return [[d.get("VarCharValue") for d in r["Data"]] for r in rows[1:]]

    point_in_time = query(f"""
        SELECT customer_id, age, is_deleted FROM (
            SELECT *, row_number() OVER (
                PARTITION BY customer_id
                ORDER BY event_time DESC, api_invocation_time DESC, write_time DESC
            ) AS rn
            FROM {table}
            WHERE event_time <= '2026-08-24T08:00:00Z'
        ) WHERE rn = 1 AND NOT is_deleted
        ORDER BY customer_id
    """)
    # c1 as of 08:00 is its 07:00 row; c2 was deleted at 07:30; c3 has no age
    assert point_in_time == [["c1", "30", "false"], ["c3", None, "false"]]
    every_row = query(
        "SELECT customer_id, age, score, event_time, is_deleted "
        f"FROM {table} ORDER BY customer_id, event_time"
    )
    assert every_row == [
        ["c1", "29", "0.7", "2026-08-24T06:15:00.123+02:00", "false"],
        ["c1", "30", "0.9", "2026-08-24T07:00:00Z", "false"],
        ["c1", "31", "0.8", "2026-08-24T09:00:00Z", "false"],
        ["c2", "41", "0.2", "2026-08-24T07:00:00Z", "false"],
        ["c2", None, None, "2026-08-24T07:30:00Z", "true"],
        ["c3", None, None, "2026-08-24T07:44:01Z", "false"],
    ]
    times = query(f"SELECT write_time, api_invocation_time FROM {table} LIMIT 1")[0]
    # Athena renders timestamps to the millisecond; api_invocation_time is whole seconds
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", times[0])
    assert times[1].endswith(".000")


def test_featurestore_matches_answers_recorded_on_sagemaker(clients):
    """Every case answers as SageMaker did (featurestore_parity_aws.json)."""
    import json

    from tests.sagemaker.featurestore_parity import RECORDED, run_cases

    recorded = json.loads(RECORDED.read_text())
    answers = run_cases(*clients, wait_seconds=0.1)
    assert answers.keys() == recorded.keys()
    differ = {
        case: {"sagemaker": recorded[case], "oblako": answers[case]}
        for case in recorded
        if answers[case] != recorded[case]
    }
    assert not differ, json.dumps(differ, indent=1)

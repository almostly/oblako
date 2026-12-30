"""Unit tests for the Athena engine: CTAS translation, statement types, workgroups."""

import json

import pytest
from starlette.testclient import TestClient

from oblako.engines.athena.app import AthenaExecutor, _column_info, create_app
from oblako.engines.athena.ctas import rewrite, statement_type
from oblako.engines.athena.workgroups import DEFAULT_OUTPUT, WorkGroupError, WorkGroups

# ---------------------------------------------------------------------------
# CTAS
# ---------------------------------------------------------------------------
_WRANGLER_CTAS = """CREATE TABLE "lake"."temp_table_1"
WITH(
    external_location = 's3://results/temp_table_1',
    write_compression = 'SNAPPY',
    format = 'PARQUET'
)
AS SELECT order_month, avg(aov) FROM orders GROUP BY 1"""


def test_wrangler_ctas_keeps_location_and_moves_compression_to_session():
    ctas = rewrite(_WRANGLER_CTAS, "s3://results", "q1")
    assert ctas is not None and not ctas.iceberg
    assert ctas.table == '"lake"."temp_table_1"'
    assert "external_location = 's3://results/temp_table_1'" in ctas.sql
    assert "format = 'PARQUET'" in ctas.sql
    assert "write_compression" not in ctas.sql
    assert ctas.session == {"awsdatacatalog.compression_codec": "SNAPPY"}
    assert ctas.sql.endswith("AS SELECT order_month, avg(aov) FROM orders GROUP BY 1")


def test_ctas_without_location_lands_under_the_results():
    sql = "CREATE TABLE t WITH (format = 'textfile', field_delimiter = ',', partitioned_by = ARRAY['a', 'b']) AS SELECT 1 AS x, 'p' AS a, 'q' AS b"
    ctas = rewrite(sql, "s3://results/", "q2")
    assert ctas is not None
    assert "external_location = 's3://results/tables/q2'" in ctas.sql
    assert "textfile_field_separator = ','" in ctas.sql
    assert "partitioned_by = ARRAY['a', 'b']" in ctas.sql
    assert "format = 'TEXTFILE'" in ctas.sql


def test_iceberg_ctas_runs_in_the_iceberg_catalog():
    sql = (
        "CREATE TABLE lake.apps WITH (table_type = 'ICEBERG', is_external = false, "
        "location = 's3://lake/apps', partitioning = ARRAY['day(ts)'], "
        "vacuum_min_snapshots_to_keep = 5, write_compression = 'zstd') AS SELECT 1 AS id"
    )
    ctas = rewrite(sql, "s3://results", "q3")
    assert ctas is not None and ctas.iceberg
    assert "location = 's3://lake/apps'" in ctas.sql
    assert "partitioning = ARRAY['day(ts)']" in ctas.sql
    for gone in ("table_type", "is_external", "vacuum_", "external_location"):
        assert gone not in ctas.sql
    assert ctas.session == {"iceberg.compression_codec": "ZSTD"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "CREATE TABLE t (a int)",
        "CREATE TABLE t WITH (format = 'PARQUET')",
        "CREATE TABLE t AS SELECT 1",
    ],
)
def test_not_a_ctas_with_properties(sql):
    assert rewrite(sql, "s3://results", "q") is None


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("SELECT 1", "DML"),
        ("  (SELECT 1)", "DML"),
        ("WITH a AS (SELECT 1) SELECT * FROM a", "DML"),
        ("INSERT INTO t VALUES (1)", "DML"),
        ("CREATE TABLE t WITH (format='PARQUET') AS SELECT 1", "DDL"),
        ("SHOW TABLES", "DDL"),
        ("EXPLAIN SELECT 1", "UTILITY"),
        ("", "UTILITY"),
    ],
)
def test_statement_type(sql, kind):
    assert statement_type(sql) == kind


# ---------------------------------------------------------------------------
# Workgroups
# ---------------------------------------------------------------------------
def test_primary_has_a_local_output_location(tmp_path):
    groups = WorkGroups(tmp_path / "wg.json")
    primary = groups.get("primary")
    assert (
        primary["Configuration"]["ResultConfiguration"]["OutputLocation"]
        == DEFAULT_OUTPUT
    )
    assert primary["Configuration"]["EnforceWorkGroupConfiguration"] is False
    # the query's own location wins unless the workgroup enforces its own
    assert groups.output_location("primary", "s3://mine/") == "s3://mine/"
    assert groups.output_location("primary", None) == DEFAULT_OUTPUT


def test_workgroup_lifecycle_persists(tmp_path):
    path = tmp_path / "wg.json"
    groups = WorkGroups(path)
    groups.create(
        {
            "Name": "analysts",
            "Description": "team",
            "Configuration": {
                "ResultConfiguration": {"OutputLocation": "s3://team/"},
                "EnforceWorkGroupConfiguration": True,
            },
        }
    )
    with pytest.raises(WorkGroupError):
        groups.create({"Name": "analysts"})
    assert groups.output_location("analysts", "s3://mine/") == "s3://team/"

    reloaded = WorkGroups(path)
    assert [g["Name"] for g in reloaded.summaries()] == ["analysts", "primary"]
    reloaded.update(
        {
            "WorkGroup": "analysts",
            "ConfigurationUpdates": {
                "EnforceWorkGroupConfiguration": False,
                "ResultConfigurationUpdates": {"RemoveOutputLocation": True},
            },
        }
    )
    with pytest.raises(WorkGroupError, match="No output location"):
        reloaded.output_location("analysts", None)
    reloaded.update({"WorkGroup": "analysts", "State": "DISABLED"})
    with pytest.raises(WorkGroupError, match="disabled"):
        reloaded.output_location("analysts", "s3://mine/")
    reloaded.delete("analysts")
    with pytest.raises(WorkGroupError):
        reloaded.get("analysts")
    with pytest.raises(WorkGroupError):
        reloaded.delete("primary")


def test_workgroup_api(tmp_path):
    client = TestClient(create_app(AthenaExecutor(WorkGroups(tmp_path / "wg.json"))))

    def call(op, body):
        resp = client.post(
            "/",
            content=json.dumps(body),
            headers={"X-Amz-Target": f"AmazonAthena.{op}"},
        )
        return resp.status_code, resp.json()

    status, body = call("GetWorkGroup", {"WorkGroup": "primary"})
    assert status == 200 and body["WorkGroup"]["State"] == "ENABLED"
    status, body = call("GetWorkGroup", {"WorkGroup": "ghost"})
    assert status == 400 and body["__type"] == "InvalidRequestException"
    assert call("CreateWorkGroup", {"Name": "etl"})[0] == 200
    _, body = call("ListWorkGroups", {})
    assert [g["Name"] for g in body["WorkGroups"]] == ["etl", "primary"]
    # etl has no output location: a query without one is refused, as on AWS
    status, body = call(
        "StartQueryExecution", {"QueryString": "SELECT 1", "WorkGroup": "etl"}
    )
    assert status == 400 and "No output location" in body["message"]


def test_s3tables_catalog_resolves_to_iceberg():
    from oblako.engines.athena import catalogs

    assert catalogs.resolve(None, "shop") == ("awsdatacatalog", "shop")
    assert catalogs.resolve("AwsDataCatalog", "shop") == ("awsdatacatalog", "shop")
    assert catalogs.resolve("s3tablescatalog/Analytics", "Web") == (
        "iceberg",
        "analytics.web",
    )
    assert catalogs.resolve("s3tablescatalog/analytics", None) == ("iceberg", None)


def test_s3tables_qualified_names_are_rewritten():
    from oblako.engines.athena import catalogs

    sql = 'SELECT * FROM "s3tablescatalog/analytics"."web"."page_views" JOIN "s3tablescatalog/analytics".web.x ON true'
    assert catalogs.rewrite(sql) == (
        'SELECT * FROM iceberg."analytics.web"."page_views" '
        'JOIN iceberg."analytics.web".x ON true'
    )
    assert catalogs.rewrite("SELECT 1") == "SELECT 1"


def _failed_query(monkeypatch, error: dict) -> dict:
    """Run a query whose Trino call fails with ``error``; return its record."""
    from oblako.services import trino

    monkeypatch.setattr(trino.TrinoService, "__init__", lambda self: None)
    monkeypatch.setattr(
        trino.TrinoService, "query", lambda self, *a, **k: {"error": error}
    )
    executor = AthenaExecutor(WorkGroups())
    executor._queries["q"] = {
        "Query": "SELECT 1",
        "Catalog": "awsdatacatalog",
        "Database": None,
        "OutputDir": "s3://r",
    }
    executor._run("q")
    return executor._queries["q"]


def test_a_failure_leads_with_the_error_name_as_athena_does(monkeypatch):
    # dlt and other PyAthena users match on SCHEMA_NOT_FOUND to create a database
    record = _failed_query(
        monkeypatch,
        {
            "errorName": "SCHEMA_NOT_FOUND",
            "message": "line 1:15: Schema 'sales' does not exist",
        },
    )
    assert record["State"] == "FAILED"
    assert record["StateChangeReason"] == (
        "SCHEMA_NOT_FOUND: line 1:15: Schema 'sales' does not exist"
    )
    # a message without a name, such as Trino being down, is kept as it is
    record = _failed_query(monkeypatch, {"message": "Trino is not running"})
    assert record["StateChangeReason"] == "Trino is not running"


def test_result_columns_carry_athenas_metadata():
    # PyAthena reads Precision and Scale on every column
    assert _column_info("n", "bigint") == {
        "CatalogName": "hive",
        "SchemaName": "",
        "TableName": "",
        "Name": "n",
        "Label": "n",
        "Type": "bigint",
        "Precision": 19,
        "Scale": 0,
        "Nullable": "UNKNOWN",
        "CaseSensitive": False,
    }
    name = _column_info("name", "varchar(10)")
    assert name["Precision"] == 2147483647 and name["CaseSensitive"] is True
    assert _column_info("ok", "boolean")["Precision"] == 0


def test_rest_json_routes_reach_the_same_operations(tmp_path):
    # botocore 1.44 and later call Athena over REST-JSON: a method and path per
    # operation instead of POST / with X-Amz-Target
    client = TestClient(create_app(AthenaExecutor(WorkGroups(tmp_path / "wg.json"))))
    assert client.post("/workgroups", json={"Name": "etl"}).status_code == 200
    resp = client.get("/workgroups", params={"MaxResults": "10"})
    assert [g["Name"] for g in resp.json()["WorkGroups"]] == ["etl", "primary"]
    resp = client.patch("/workgroups/etl", json={"Description": "nightly"})
    assert resp.status_code == 200
    assert client.get("/workgroups/etl").json()["WorkGroup"]["Description"] == "nightly"
    # an error keeps its type in X-Amzn-Errortype, which botocore reads
    resp = client.get("/workgroups/ghost")
    assert resp.status_code == 400
    assert resp.headers["x-amzn-errortype"] == "InvalidRequestException"
    resp = client.post(
        "/query-executions", json={"QueryString": "SELECT 1", "WorkGroup": "etl"}
    )
    assert resp.status_code == 400 and "No output location" in resp.json()["message"]
    resp = client.get("/query-executions/nope")
    assert resp.headers["x-amzn-errortype"] == "InvalidRequestException"
    assert client.delete("/workgroups/etl").status_code == 200
    assert [g["Name"] for g in client.get("/workgroups").json()["WorkGroups"]] == [
        "primary"
    ]


def test_a_data_manifest_lists_the_files_a_ctas_wrote(tmp_path):
    # awswrangler 3.19 reads a CTAS's files with QueryResultType=DATA_MANIFEST
    executor = AthenaExecutor(WorkGroups(tmp_path / "wg.json"))
    executor._queries["q"] = {
        "State": "SUCCEEDED",
        "columns": ["rows"],
        "types": ["bigint"],
        "rows": [[2]],
        "ManifestFiles": ["s3://r/tables/q/a.parquet", "s3://r/tables/q/b.parquet"],
    }
    manifest = executor.get_query_results("q", "DATA_MANIFEST")["ResultSet"]["Rows"]
    assert [r["Data"][0]["VarCharValue"] for r in manifest] == [
        "s3://r/tables/q/a.parquet",
        "s3://r/tables/q/b.parquet",
    ]
    rows = executor.get_query_results("q")["ResultSet"]["Rows"]
    assert [r["Data"][0]["VarCharValue"] for r in rows] == ["rows", "2"]
    with pytest.raises(ValueError):
        executor.get_query_results("q", "SOMETHING_ELSE")

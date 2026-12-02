"""Integration tests for Redshift's hash functions (SHA2, SHA1 and CRC32).

Requires the engine (docker compose up redshift). The test applies the shipped
`16_hash_functions.sql` (idempotent) so it is stable whether or not the running
image already bundles it, then checks the hashes against hashlib and the
documented AWS example.
"""

import hashlib
from collections.abc import Iterator
from pathlib import Path

import psycopg2
import pytest
from psycopg2.extensions import cursor as Cursor

RS_CONFIG = dict(
    host="localhost", port=5439, user="oblako", password="oblako", dbname="oblako"
)
SQL = (
    Path(__file__).parents[2] / "oblako/images/redshift/initdb.d/16_hash_functions.sql"
).read_text()
TEXT = "Amazon Redshift"


@pytest.fixture
def cursor() -> Iterator[Cursor]:
    c = psycopg2.connect(**RS_CONFIG)
    c.autocommit = True
    cur = c.cursor()
    cur.execute(SQL)
    yield cur
    c.close()


def _scalar(cursor: Cursor, sql: str, *params: object) -> object:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    assert row is not None
    return row[0]


@pytest.mark.parametrize(
    ("bits", "algorithm"),
    [(0, "sha256"), (224, "sha224"), (256, "sha256"), (384, "sha384"), (512, "sha512")],
)
def test_sha2(cursor: Cursor, bits: int, algorithm: str) -> None:
    expected = hashlib.new(algorithm, TEXT.encode()).hexdigest()
    assert _scalar(cursor, "SELECT sha2(%s, %s)", TEXT, bits) == expected


def test_sha2_invalid_bits_return_an_empty_string(cursor: Cursor) -> None:
    assert _scalar(cursor, "SELECT sha2(%s, 128)", TEXT) == ""


def test_sha1_and_its_synonyms(cursor: Cursor) -> None:
    expected = hashlib.sha1(TEXT.encode()).hexdigest()
    for fn in ("sha1", "sha", "func_sha1"):
        assert _scalar(cursor, f"SELECT {fn}(%s)", TEXT) == expected


def test_crc32_is_crc32c(cursor: Cursor) -> None:
    assert _scalar(cursor, "SELECT crc32(%s)", TEXT) == "f2726906"  # the AWS example
    assert _scalar(cursor, "SELECT crc32('')") == "00000000"


def test_null_input_returns_null(cursor: Cursor) -> None:
    assert _scalar(cursor, "SELECT sha2(NULL, 256)") is None
    assert _scalar(cursor, "SELECT crc32(NULL)") is None

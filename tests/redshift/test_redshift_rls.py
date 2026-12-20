"""Integration tests: Redshift row-level security (RLS) policies.

Requires the engine (docker compose up redshift). redshift-local keeps RLS
policies, their attachments and each table's RLS state, answers svv_rls_policy,
svv_rls_attached_policy and svv_rls_relation with Redshift's columns, and
filters SELECT, UPDATE and DELETE as Redshift documents: the policies that reach
a user combine with AND (or OR, per table), a user no policy reaches sees no
rows, INSERT is never filtered, and IGNORE RLS reads past it. The two
conjunction tests are the examples of Redshift's "Combining multiple policies
per user" page.

Override the port with OBLAKO_TEST_RS_PORT to run against an isolated stack. To
run them against Redshift itself, set OBLAKO_TEST_RS_HOST, _USER, _PASSWORD and
_DATABASE to a superuser's connection (TLS is required then); they passed against
Redshift Serverless on 2026-12-20, but for polqual, which Redshift stores
rewritten.
"""

import json
import os

import pytest

psycopg = pytest.importorskip("psycopg")

RS_PORT = int(os.environ.get("OBLAKO_TEST_RS_PORT", "5439"))
RS = dict(
    host=os.environ.get("OBLAKO_TEST_RS_HOST", "localhost"),
    port=RS_PORT,
    user=os.environ.get("OBLAKO_TEST_RS_USER", "oblako"),
    password=os.environ.get("OBLAKO_TEST_RS_PASSWORD", "oblako"),
    dbname=os.environ.get("OBLAKO_TEST_RS_DATABASE", "oblako"),
)
if RS["host"] != "localhost":
    RS["sslmode"] = "require"
ADMIN, DB = RS["user"], RS["dbname"]
PASSWORD = "Abcdef12"
POLICIES = ("rls_sports", "rls_nba", "rls_concerts", "rls_mine")
USERS = ("rls_alice", "rls_bob", "rls_admin", "rls_owner")
ROLES = ("rls_analyst", "rls_ignorer")
ROWS = [
    (1, "Sports", "NBA"),
    (2, "Sports", "NHL"),
    (3, "Concerts", "Pop"),
    (4, "Shows", "Musicals"),
]


def _engine_up() -> bool:
    try:
        psycopg.connect(connect_timeout=20, **RS).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _engine_up(), reason="redshift engine not running")


def _drop(c) -> None:
    # the schema first: its tables take their attachments, then the policies can go
    for stmt in [
        "DROP SCHEMA IF EXISTS rls CASCADE",
        *(f"DROP RLS POLICY IF EXISTS {p} CASCADE" for p in POLICIES),
        *(f"DROP USER IF EXISTS {u}" for u in USERS),
        *(f"DROP ROLE {r} FORCE" for r in ROLES),  # no IF EXISTS on Redshift
    ]:
        try:
            c.execute(stmt)
        except psycopg.Error:
            pass  # not there yet


@pytest.fixture
def conn():
    with psycopg.connect(autocommit=True, **RS) as c:
        _drop(c)
        for stmt in [
            "CREATE SCHEMA rls",
            "CREATE TABLE rls.category (catid int, catgroup varchar(10), catname varchar(10))",
            "INSERT INTO rls.category VALUES "
            + ", ".join(f"({i}, '{g}', '{n}')" for i, g, n in ROWS),
            "CREATE ROLE rls_analyst",
            "CREATE ROLE rls_ignorer",
            *(f"CREATE USER {u} PASSWORD '{PASSWORD}'" for u in USERS),
            "GRANT ROLE rls_analyst TO rls_alice",
            "GRANT USAGE ON SCHEMA rls TO PUBLIC",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON rls.category TO PUBLIC",
            "CREATE RLS POLICY rls_sports WITH (catgroup varchar(10)) USING (catgroup = 'Sports')",
            "CREATE RLS POLICY rls_nba WITH (catname varchar(10)) AS c USING (c.catname = 'NBA')",
            "CREATE RLS POLICY rls_concerts WITH (catgroup varchar(10)) "
            "USING (catgroup = 'Concerts')",
        ]:
            c.execute(stmt)
        yield c
        _drop(c)


def _read(
    user: str, sql: str = "SELECT catid FROM rls.category ORDER BY catid"
) -> list:
    with psycopg.connect(**{**RS, "user": user, "password": PASSWORD}) as c:
        return [r[0] if len(r) == 1 else r for r in c.execute(sql).fetchall()]


def _run(user: str, sql: str) -> int:
    with psycopg.connect(
        autocommit=True, **{**RS, "user": user, "password": PASSWORD}
    ) as c:
        return c.execute(sql).rowcount


def test_policies_read_back_in_redshifts_format(conn):
    rows = conn.execute(
        "SELECT poldb, polname, polalias, polatts, polqual, polenabled, polmodifiedby "
        "FROM svv_rls_policy WHERE polname LIKE 'rls\\_%' ORDER BY polname"
    ).fetchall()
    assert [r[1] for r in rows] == ["rls_concerts", "rls_nba", "rls_sports"]
    db, _, alias, atts, qual, enabled, by = rows[1]
    assert (db, alias, enabled, by) == (DB, "c", True, ADMIN)
    # as written here; Redshift rewrites it
    assert qual in ("c.catname = 'NBA'", """"c"."catname" = CAST('NBA' AS TEXT)""")
    assert json.loads(atts) == [{"colname": "catname", "type": "character varying(10)"}]
    assert rows[2][2] == "rls_table"  # no alias given: Redshift's
    with pytest.raises(psycopg.Error, match="already exists"):
        conn.execute("CREATE RLS POLICY rls_sports USING (true)")
    with pytest.raises(psycopg.Error, match="must be type boolean"):
        conn.execute(
            "CREATE RLS POLICY rls_mine WITH (catgroup varchar(10)) USING (catgroup)"
        )
    conn.execute("CREATE RLS POLICY rls_mine WITH (catid int) USING (catid + 1)")
    conn.execute("DROP RLS POLICY rls_mine")  # an integer is cast to boolean
    with pytest.raises(psycopg.Error, match="catname"):  # a column outside WITH
        conn.execute(
            "CREATE RLS POLICY rls_mine WITH (catid int) USING (catname = 'x')"
        )


def test_rls_off_filters_nothing_and_on_without_policies_shows_no_rows(conn):
    assert _read("rls_bob") == [1, 2, 3, 4]
    conn.execute("ALTER TABLE rls.category ROW LEVEL SECURITY ON")
    assert _read("rls_bob") == []
    conn.execute("ALTER TABLE rls.category ROW LEVEL SECURITY OFF")
    assert _read("rls_bob") == [1, 2, 3, 4]


def test_policies_combine_with_and(conn):
    for stmt in [
        "ATTACH RLS POLICY rls_sports ON rls.category TO ROLE rls_analyst",
        "ATTACH RLS POLICY rls_nba ON rls.category TO ROLE rls_analyst",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON CONJUNCTION TYPE AND",
    ]:
        conn.execute(stmt)
    assert _read("rls_alice", "SELECT catgroup, catname FROM rls.category") == [
        ("Sports", "NBA")
    ]
    assert _read("rls_bob") == []  # no policy reaches bob


def test_policies_combine_with_or(conn):
    for stmt in [
        "ATTACH RLS POLICY rls_concerts ON rls.category TO ROLE rls_analyst",
        "ATTACH RLS POLICY rls_sports ON rls.category TO ROLE rls_analyst",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON CONJUNCTION TYPE OR",
    ]:
        conn.execute(stmt)
    assert _read(
        "rls_alice",
        "SELECT catgroup, count(*) FROM rls.category GROUP BY catgroup ORDER BY catgroup",
    ) == [("Concerts", 1), ("Sports", 2)]


def test_a_user_reaches_policies_through_users_roles_and_public(conn):
    for stmt in [
        "ATTACH RLS POLICY rls_sports ON rls.category TO ROLE rls_analyst, rls_bob",
        "ATTACH RLS POLICY rls_concerts ON rls.category TO PUBLIC",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON CONJUNCTION TYPE OR",
    ]:
        conn.execute(stmt)
    assert _read("rls_alice") == [1, 2, 3]
    assert _read("rls_bob") == [1, 2, 3]
    assert _read("rls_owner") == [3]  # PUBLIC's only


def test_insert_is_not_filtered_update_and_delete_are(conn):
    for stmt in [
        "ATTACH RLS POLICY rls_concerts ON rls.category TO rls_bob",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON",
    ]:
        conn.execute(stmt)
    assert _run("rls_bob", "INSERT INTO rls.category VALUES (5, 'Sports', 'MLB')") == 1
    assert (
        _run("rls_bob", "UPDATE rls.category SET catname = 'x'") == 1
    )  # Concerts only
    assert _run("rls_bob", "DELETE FROM rls.category WHERE catid > 0") == 1
    assert conn.execute("SELECT catid FROM rls.category ORDER BY catid").fetchall() == [
        (1,),
        (2,),
        (4,),
        (5,),
    ]


def test_the_table_owner_is_filtered_too(conn):
    conn.execute("ALTER TABLE rls.category OWNER TO rls_owner")
    conn.execute("ALTER TABLE rls.category ROW LEVEL SECURITY ON")
    assert _read("rls_owner") == []


def test_ignore_rls_reads_past_it(conn):
    for stmt in [
        "GRANT ROLE rls_ignorer TO rls_bob",
        "GRANT IGNORE RLS TO ROLE rls_ignorer",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON",
    ]:
        conn.execute(stmt)
    assert _read("rls_bob") == [1, 2, 3, 4]
    conn.execute("REVOKE IGNORE RLS FROM ROLE rls_ignorer")
    assert _read("rls_bob") == []


def test_alter_policy_changes_what_attached_tables_show(conn):
    for stmt in [
        "ATTACH RLS POLICY rls_sports ON rls.category TO rls_bob",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON",
    ]:
        conn.execute(stmt)
    assert _read("rls_bob") == [1, 2]
    conn.execute("ALTER RLS POLICY rls_sports USING (catgroup = 'Shows')")
    assert _read("rls_bob") == [4]


def test_attach_needs_the_policys_columns(conn):
    conn.execute("CREATE TABLE rls.other (id int)")
    with pytest.raises(psycopg.Error, match='no column "catgroup" matching'):
        conn.execute("ATTACH RLS POLICY rls_sports ON rls.other TO PUBLIC")
    with pytest.raises(psycopg.Error, match="does not exist"):
        conn.execute("ATTACH RLS POLICY rls_none ON rls.category TO PUBLIC")
    with pytest.raises(psycopg.Error, match="not attached"):
        conn.execute("DETACH RLS POLICY rls_sports ON rls.category FROM PUBLIC")
    with pytest.raises(psycopg.Error):  # Redshift has no GROUP grantee here
        conn.execute("ATTACH RLS POLICY rls_sports ON rls.category TO GROUP g")


def test_drop_refuses_while_attached_unless_cascade(conn):
    conn.execute("ATTACH RLS POLICY rls_sports ON rls.category TO rls_bob")
    with pytest.raises(psycopg.Error, match="other objects depend on it"):
        conn.execute("DROP RLS POLICY rls_sports")
    conn.execute("DROP RLS POLICY rls_sports CASCADE")
    assert _attached(conn) == []
    conn.execute("DROP RLS POLICY IF EXISTS rls_sports")
    with pytest.raises(psycopg.Error, match="does not exist"):
        conn.execute("DROP RLS POLICY rls_sports")


def _attached(c) -> list[tuple]:
    return c.execute(
        "SELECT relschema, relname, relkind, polname, grantor, grantee, granteekind, "
        "is_pol_on, is_rls_on, rls_conjunction_type FROM svv_rls_attached_policy "
        "WHERE relschema = 'rls' ORDER BY polname, grantee"
    ).fetchall()


def test_attached_policies_and_relations_read_back(conn):
    for stmt in [
        "ATTACH RLS POLICY rls_sports ON TABLE rls.category TO ROLE rls_analyst, rls_bob",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON CONJUNCTION TYPE OR",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON FOR DATASHARES",
    ]:
        conn.execute(stmt)
    assert _attached(conn) == [
        (
            "rls",
            "category",
            "table",
            "rls_sports",
            ADMIN,
            "rls_analyst",
            "role",
            True,
            True,
            "or",
        ),
        (
            "rls",
            "category",
            "table",
            "rls_sports",
            ADMIN,
            "rls_bob",
            "user",
            True,
            True,
            "or",
        ),
    ]
    assert conn.execute(
        "SELECT datname, relschema, relname, relkind, is_rls_on, is_rls_datashare_on, "
        "rls_conjunction_type, rls_datashare_conjunction_type FROM svv_rls_relation "
        "WHERE relschema = 'rls'"
    ).fetchall() == [(DB, "rls", "category", "table", "t", "t", "or", "or")]
    conn.execute("DROP TABLE rls.category")
    assert _attached(conn) == []


def test_only_superusers_and_secadmin_manage_policies(conn):
    with pytest.raises(psycopg.Error, match="sys:secadmin"):
        _run("rls_bob", "CREATE RLS POLICY rls_mine USING (true)")
    conn.execute('GRANT ROLE "sys:secadmin" TO rls_admin')
    # a sys:secadmin member that neither owns nor can alter the table
    conn.execute("REVOKE ALL ON rls.category FROM PUBLIC")
    for stmt in [
        "CREATE RLS POLICY rls_mine WITH (catid int) USING (catid = 4)",
        "ATTACH RLS POLICY rls_mine ON rls.category TO rls_owner",
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON",
    ]:
        _run("rls_admin", stmt)
    conn.execute("GRANT SELECT ON rls.category TO rls_owner")
    assert _read("rls_owner") == [4]
    assert len(_read("rls_admin", "SELECT * FROM svv_rls_attached_policy")) == 1
    assert _read("rls_bob", "SELECT * FROM svv_rls_attached_policy") == []


def test_a_column_an_attached_policy_reads_cannot_be_dropped(conn):
    conn.execute("ALTER TABLE rls.category DROP COLUMN catname")  # no policy reads it
    conn.execute("ATTACH RLS POLICY rls_sports ON rls.category TO PUBLIC")
    with pytest.raises(psycopg.Error, match="rls policies depend on it"):
        conn.execute("ALTER TABLE rls.category DROP COLUMN catgroup")
    conn.execute("DETACH RLS POLICY rls_sports ON rls.category FROM PUBLIC")
    conn.execute("ALTER TABLE rls.category DROP COLUMN catgroup")


def _relation(c) -> list[tuple]:
    return c.execute(
        "SELECT is_rls_on, is_rls_datashare_on, rls_conjunction_type, "
        "rls_datashare_conjunction_type FROM svv_rls_relation WHERE relschema = 'rls'"
    ).fetchall()


def test_the_first_on_sets_datashares_too_and_then_they_part(conn):
    conn.execute("ALTER TABLE rls.category ROW LEVEL SECURITY ON CONJUNCTION TYPE OR")
    assert _relation(conn) == [("t", "t", "or", "or")]
    conn.execute(
        "ALTER TABLE rls.category ROW LEVEL SECURITY ON CONJUNCTION TYPE AND FOR DATASHARES"
    )
    conn.execute("ALTER TABLE rls.category ROW LEVEL SECURITY OFF")
    assert _relation(conn) == [("f", "t", "or", "and")]  # listed: on for datashares
    conn.execute("ALTER TABLE rls.category ROW LEVEL SECURITY ON")  # keeps OR
    assert _relation(conn) == [("t", "t", "or", "and")]

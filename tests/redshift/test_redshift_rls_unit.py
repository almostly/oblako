"""Unit tests for the row-level security statement rewrite (no services)."""

import importlib.util
import pathlib
import sys

_PROXY = pathlib.Path(__file__).parents[2] / "oblako/images/redshift/proxy"
sys.path.insert(0, str(_PROXY))  # rls imports masking's helpers, as in the image
try:
    _spec = importlib.util.spec_from_file_location("_rls", _PROXY / "rls.py")
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
finally:
    sys.path.remove(str(_PROXY))
r = _mod.rewrite_rls


def _call(function: str, args: str, tail: str = ";") -> str:
    return (
        f"DO $oblako_ddm$ BEGIN PERFORM pg_oblako.{function}({args}); "
        f"END $oblako_ddm${tail}"
    )


def test_create_with_columns_alias_and_predicate():
    assert r(
        "CREATE RLS POLICY p WITH (catgroup VARCHAR(10), id int) AS t "
        "USING (t.catgroup = 'Sports');"
    ) == _call(
        "rls_create",
        "'p', ARRAY['catgroup', 'id']::text[], ARRAY['VARCHAR(10)', 'int']::text[], "
        "'t', 't.catgroup = ''Sports'''",
    )


def test_create_without_with_or_alias_and_a_database_prefix():
    assert r("CREATE RLS POLICY dev.p USING (current_user = 'bob')") == _call(
        "rls_create",
        "'p', ARRAY[]::text[], ARRAY[]::text[], NULL, 'current_user = ''bob'''",
        "",
    )
    assert r("CREATE RLS POLICY p WITH (a int) USING (a > 0)") == _call(
        "rls_create", "'p', ARRAY['a']::text[], ARRAY['int']::text[], NULL, 'a > 0'", ""
    )


def test_alter_and_drop():
    assert r("ALTER RLS POLICY p USING (catgroup = 'x');") == _call(
        "rls_alter", "'p', 'catgroup = ''x'''"
    )
    assert r("DROP RLS POLICY p") == _call("rls_drop", "'p', false, false", "")
    assert r("DROP RLS POLICY IF EXISTS p CASCADE;") == _call(
        "rls_drop", "'p', true, true"
    )
    assert r("DROP RLS POLICY p RESTRICT") == _call("rls_drop", "'p', false, false", "")


def test_attach_and_detach_take_lists_of_tables_and_grantees():
    assert r(
        'ATTACH RLS POLICY p ON TABLE s.cat, dev.s."Other" TO ROLE analyst, bob, PUBLIC;'
    ) == _call(
        "rls_attach",
        "'p', ARRAY['s.cat', 's.\"Other\"']::text[], "
        "ARRAY['analyst', 'bob', 'public']::text[], ARRAY['role', 'user', 'public']::text[]",
    )
    assert r("DETACH RLS POLICY p ON cat FROM ROLE analyst") == _call(
        "rls_detach",
        "'p', ARRAY['cat']::text[], ARRAY['analyst']::text[], ARRAY['role']::text[]",
        "",
    )


def test_alter_table_row_level_security():
    assert r("ALTER TABLE s.cat ROW LEVEL SECURITY ON CONJUNCTION TYPE OR;") == _call(
        "rls_set", "'s.cat', true, 'or', false"
    )
    assert r("alter table cat row level security off for datashares") == _call(
        "rls_set", "'cat', false, NULL, true", ""
    )


def test_other_statements_and_redshifts_refusals_pass_through():
    for stmt in [
        "ALTER TABLE cat ADD COLUMN x int",
        "ATTACH RLS POLICY p ON cat TO GROUP g",  # no GROUP grantee in Redshift
        "CREATE RLS POLICY p WITH (a int)",  # no USING
        "DROP RLS POLICY p SOMETHING",
    ]:
        assert r(stmt) == stmt

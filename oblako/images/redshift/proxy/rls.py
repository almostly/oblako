"""Redshift row-level security statements, on redshift-local.

PostgreSQL's own row-level security has other statements, so the proxy turns
Redshift's into calls to pg_oblako functions (initdb.d/17_rls.sql), which keep
policies, attachments and each table's RLS state in tables and enforce them with
PostgreSQL policies:

    CREATE RLS POLICY name [ WITH (column type [, ...]) [ [AS] alias ] ] USING (predicate)
    ALTER RLS POLICY name USING (predicate)
    DROP RLS POLICY [ IF EXISTS ] name [ CASCADE | RESTRICT ]
    ATTACH RLS POLICY name ON [ TABLE ] relation [, ...]
        TO { user | ROLE role | PUBLIC } [, ...]
    DETACH RLS POLICY name ON [ TABLE ] relation [, ...]
        FROM { user | ROLE role | PUBLIC } [, ...]
    ALTER TABLE relation ROW LEVEL SECURITY { ON | OFF }
        [ CONJUNCTION TYPE { AND | OR } ] [ FOR DATASHARES ]

Each becomes one DO statement, so it also runs on the extended protocol. A form
Redshift refuses is left as written and fails in PostgreSQL's parser. A
``database.`` prefix on a policy or a relation is accepted and dropped:
redshift-local has one database per connection.
"""

from __future__ import annotations

import re

from masking import _call, _ident, _literal, _parens, _skip, _split

_START = re.compile(r"(?is)^(\s*)(create|alter|drop|attach|detach)\s+rls\s+policy\s+")
_ALTER_TABLE = re.compile(r"(?is)^(\s*)alter\s+table\s+")
_IDENT = r'(?:"(?:[^"]|"")+"|[a-z_][\w$]*)'
_NAME = re.compile(rf"(?is)^(?:{_IDENT}\.)?({_IDENT})\s*")
_RELATION = re.compile(
    rf"(?is)^({_IDENT})(?:\s*\.\s*({_IDENT}))?(?:\s*\.\s*({_IDENT}))?\s*"
)
_GRANTEE = re.compile(rf"(?is)^(?:(role)\s+({_IDENT})|(public)\b|({_IDENT}))\s*")
_RLS_SETTING = re.compile(
    r"(?is)^row\s+level\s+security\s+(on|off)"
    r"(?:\s+conjunction\s+type\s+(and|or))?(\s+for\s+datashares)?\s*$"
)

# a statement this module rewrites: the proxy's gate
MARKER = re.compile(r"(?i)\brls\s+policy\b|\brow\s+level\s+security\s+(?:on|off)\b")


def _array(items: list[str]) -> str:
    """Return a text[] literal of ``items``."""
    return "ARRAY[" + ", ".join(_literal(i) for i in items) + "]::text[]"


def _relation(text: str) -> tuple[str, str] | None:
    """Return (relation as to_regclass reads it, the rest) for a name at the start."""
    m = _RELATION.match(text)
    if not m:
        return None
    parts = [p for p in m.groups() if p]
    return ".".join(parts[-2:]), text[m.end() :]  # db.schema.table: the db dropped


def _list(text: str, item) -> tuple[list, str] | None:
    """Parse ``item`` [, ``item``]* at the start of ``text``; return the items and the rest."""
    items = []
    while True:
        found = item(text)
        if found is None:
            return None
        value, text = found
        items.append(value)
        m = re.match(r"\s*,\s*", text)
        if not m:
            return items, text
        text = text[m.end() :]


def _grantee(text: str) -> tuple[tuple[str, str], str] | None:
    """Return ((name, kind), the rest) for a grantee at the start of ``text``."""
    g = _GRANTEE.match(text)
    if not g:
        return None
    if g.group(1):
        found = (_ident(g.group(2)), "role")
    elif g.group(3):
        found = ("public", "public")
    else:
        found = (_ident(g.group(4)), "user")
    return found, text[g.end() :]


def _body(stmt: str, end: int) -> tuple[str, str]:
    """Return a statement's text from ``end`` without its semicolon, and the semicolon."""
    body = stmt[end:]
    semi = ";" if body.rstrip().endswith(";") else ""
    return body.rstrip().rstrip(";").rstrip(), semi


def rewrite_rls(stmt: str) -> str:
    """Rewrite one RLS statement into a pg_oblako call; others are returned as is."""
    try:
        if m := _START.match(stmt):
            body, semi = _body(stmt, m.end())
            return _rewrite_policy(m.group(2).lower(), m.group(1), body, semi) or stmt
        if m := _ALTER_TABLE.match(stmt):
            body, semi = _body(stmt, m.end())
            return _rewrite_alter_table(m.group(1), body, semi) or stmt
    except ValueError:
        pass  # malformed: PostgreSQL's parser reports it
    return stmt


def _rewrite_alter_table(lead: str, body: str, semi: str) -> str | None:
    """ALTER TABLE relation ROW LEVEL SECURITY ...: a pg_oblako.rls_set call."""
    found = _relation(body)
    if found is None:
        return None
    relation, rest = found
    m = _RLS_SETTING.match(rest)
    if not m:
        return None
    conjunction = _literal(m.group(2).lower()) if m.group(2) else "NULL"
    return _call(
        lead,
        "rls_set",
        [
            _literal(relation),
            "true" if m.group(1).lower() == "on" else "false",
            conjunction,
            "true" if m.group(3) else "false",
        ],
        semi,
    )


def _rewrite_policy(verb: str, lead: str, body: str, semi: str) -> str | None:
    """Rewrite one RLS POLICY statement into its pg_oblako call, or return None."""
    if_exists = False
    if verb == "drop" and (m := re.match(r"(?is)^if\s+exists\s+", body)):
        if_exists, body = True, body[m.end() :]
    name_m = _NAME.match(body)
    if not name_m:
        return None
    policy = _literal(_ident(name_m.group(1)))
    rest = body[name_m.end() :]

    if verb == "drop":
        option = rest.strip().lower()
        if option not in ("", "cascade", "restrict"):
            return None
        return _call(
            lead,
            "rls_drop",
            [policy, str(if_exists).lower(), str(option == "cascade").lower()],
            semi,
        )

    if verb in ("create", "alter"):
        names: list[str] = []
        types: list[str] = []
        alias = "NULL"
        if verb == "create" and (m := re.match(r"(?is)^with\s*", rest)):
            columns, end = _parens(rest, m.end())
            for item in _split(columns):
                col = re.match(rf"(?is)^({_IDENT})\s+(.+)$", item)
                if not col:
                    return None
                names.append(_ident(col.group(1)))
                types.append(col.group(2).strip())
            rest = rest[_skip(rest, end) :]
            if a := re.match(rf"(?is)^(?:as\s+)?(?!using\b)({_IDENT})\s*", rest):
                alias, rest = _literal(_ident(a.group(1))), rest[a.end() :]
        m = re.match(r"(?is)^using\s*", rest)
        if not m:
            return None
        predicate, end = _parens(rest, m.end())
        if rest[end:].strip():
            return None
        if verb == "alter":
            return _call(lead, "rls_alter", [policy, _literal(predicate.strip())], semi)
        return _call(
            lead,
            "rls_create",
            [policy, _array(names), _array(types), alias, _literal(predicate.strip())],
            semi,
        )

    # ATTACH / DETACH: ON [TABLE] relation [, ...] TO|FROM grantee [, ...]
    m = re.match(r"(?is)^on\s+(?:table\s+)?", rest)
    if not m:
        return None
    found = _list(rest[m.end() :], _relation)
    if found is None:
        return None
    relations, rest = found
    keyword = "to" if verb == "attach" else "from"
    m = re.match(rf"(?is)^{keyword}\s+", rest)
    if not m:
        return None
    found = _list(rest[m.end() :], _grantee)
    if found is None or found[1].strip():
        return None
    grantees = found[0]
    return _call(
        lead,
        f"rls_{verb}",
        [
            policy,
            _array(relations),
            _array([g[0] for g in grantees]),
            _array([g[1] for g in grantees]),
        ],
        semi,
    )

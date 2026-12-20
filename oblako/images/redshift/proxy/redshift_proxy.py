"""A thin PostgreSQL wire proxy that makes the engine tolerate Redshift SQL.

PostgreSQL's parser rejects Redshift-only syntax (DISTSTYLE/DISTKEY/SORTKEY/
ENCODE) at parse time, before any in-engine extension can intervene. So the only
place to fix it is *before* the bytes reach the parser: this proxy sits in front
of the engine, relays the startup/auth handshake transparently, and rewrites the
SQL inside simple-query ('Q') and Parse ('P') messages, stripping the Redshift
physical-DDL clauses that PostgreSQL ignores anyway. Everything else is passed
through byte-for-byte, so md5 auth, the extended protocol, COPY, etc. are
untouched.

Bundled inside the redshift-local image: it listens on the published port and
forwards to PostgreSQL on an internal port, so from the outside it's still just
"the redshift container".

It also answers the Redshift-only catalog columns that reflection drivers read
(``pg_class.reldiststyle``, ``pg_attribute.attencodingtype`` …) with neutral
literals, since PostgreSQL's system catalogs can't grow those columns; see
``_rewrite_catalog``.

TLS: the proxy terminates SSL with a fixed self-signed cert baked into the image
(stable across ``down -v`` and clones) and forwards plaintext to PostgreSQL on the
loopback. So clients connect with ``sslmode=require`` (encrypt) exactly as they
would against real Redshift, no ``ssl=False`` local special-case. To fully verify,
point ``sslrootcert`` at the container's cert. Disable with OBLAKO_SSL=0.

On the Citus MPP variant (OBLAKO_CITUS=1) it also turns Redshift distribution DDL
into real Citus distribution: it records what a ``CREATE TABLE`` with DISTKEY /
DISTSTYLE ALL should become and, once that transaction commits, runs
create_distributed_table / create_reference_table on a side connection (see
``_distribute``). There it also presents Redshift's server_version on the wire.

Env:
  OBLAKO_PROXY_PORT  port to listen on            (default 5439, Redshift's port)
  OBLAKO_PG_HOST     upstream PostgreSQL host     (default 127.0.0.1)
  OBLAKO_PG_PORT     upstream PostgreSQL port     (default 5433)
  OBLAKO_SSL         offer TLS (1, default) or not (0)
  OBLAKO_SSL_CERT    server cert path             (default /etc/oblako-redshift/server.crt)
  OBLAKO_SSL_KEY     server key path              (default /etc/oblako-redshift/server.key)
  OBLAKO_CITUS       (=1) auto-distribute DISTKEY/DISTSTYLE tables via Citus
  OBLAKO_PROXY_SERVER_VERSION  server_version to present to clients (Citus variant)
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import re
import ssl
import struct
import time

# The COPY/UNLOAD <-> S3 bridge. Optional: if its deps (botocore/pyarrow)
# aren't present the proxy still runs, just without COPY/UNLOAD rewriting.
try:
    import copy_unload
except Exception:  # any import failure disables the feature
    copy_unload = None

# Iceberg tables: CREATE EXTERNAL SCHEMA / CREATE TABLE ... USING ICEBERG / SHOW
# TABLE -> pg_oblako calls. Pure-stdlib at import; optional all the same.
try:
    import iceberg_tables
except Exception:  # any import failure disables the feature
    iceberg_tables = None

# SUPER (PartiQL) dot-navigation rewriting. Pure-stdlib; optional all the same.
try:
    import super_nav
except Exception:  # any import failure disables the feature
    super_nav = None

# LISTAGG -> string_agg rewriting. Pure-stdlib; optional all the same.
try:
    import listagg
except Exception:  # any import failure disables the feature
    listagg = None

# Bare datepart keywords (DATEADD(month, ...)) -> quoted. Pure-stdlib; optional.
try:
    import datepart
except Exception:  # any import failure disables the feature
    datepart = None

# AVG(...) -> pg_oblako.avg(...): BIGINT for integer arguments. Pure-stdlib.
try:
    import integer_avg
except Exception:  # any import failure disables the feature
    integer_avg = None

# CREATE/SHOW/DROP MODEL -> Redshift ML functions. Pure-stdlib; optional.
try:
    import redshift_ml
except Exception:  # any import failure disables the feature
    redshift_ml = None

# CREATE/ALTER/DROP/ATTACH/DETACH MASKING POLICY -> pg_oblako calls. Pure-stdlib.
try:
    import masking
except Exception:  # any import failure disables the feature
    masking = None

# CREATE/ALTER/DROP/ATTACH/DETACH RLS POLICY and ALTER TABLE ... ROW LEVEL
# SECURITY -> pg_oblako calls. Pure-stdlib; shares masking's parsing helpers.
try:
    import rls
except Exception:  # any import failure disables the feature
    rls = None

# GRANT/REVOKE of ALTER and DROP -> pg_oblako.object_privilege. Pure-stdlib.
try:
    import object_privileges
except Exception:  # any import failure disables the feature
    object_privileges = None

# Quoted object names folded to lower case, as Redshift does. Pure-stdlib.
try:
    import identifiers
except Exception:  # any import failure disables the feature
    identifiers = None

# PIVOT/UNPIVOT -> standard SQL (needs sqlglot as a parser). Optional.
try:
    import pivot_unpivot
except Exception:  # any import failure disables the feature
    pivot_unpivot = None

LISTEN_PORT = int(os.environ.get("OBLAKO_PROXY_PORT", "5439"))
_MASKING_POLICY = re.compile(r"(?i)\bmasking\s+policy\b")
PG_HOST = os.environ.get("OBLAKO_PG_HOST", "127.0.0.1")
PG_PORT = int(os.environ.get("OBLAKO_PG_PORT", "5433"))
# The proxy's own connections (auto-distribution) use the Unix socket, which is
# trusted; loopback TCP requires a password (initdb.d/12_password_auth.sh).
PG_SOCKET = os.path.join(
    os.environ.get("OBLAKO_PG_SOCKET_DIR", "/var/run/postgresql"), f".s.PGSQL.{PG_PORT}"
)

# Redshift version to present to the client in the startup ParameterStatus. Set
# only on the Citus MPP variant, where the engine can't spoof server_version
# itself (it breaks CREATE EXTENSION citus), so the proxy rewrites the value on
# the wire while the engine keeps its real version. Unset on the single-node image
# (the oblako_redshift extension spoofs it in-engine there), so server->client is
# a transparent byte copy.
PROXY_SERVER_VERSION = os.environ.get("OBLAKO_PROXY_SERVER_VERSION") or None

# Citus MPP variant: when set, the proxy turns Redshift distribution DDL into real
# Citus distribution. It strips DISTKEY/DISTSTYLE as usual, but also records what
# the table should become and, once the CREATE's transaction commits, runs
# create_distributed_table / create_reference_table on a *side* connection (a
# separate transaction, since doing it inside the CREATE deadlocks). Unset on the
# single-node image, where distribution DDL is simply stripped.
OBLAKO_CITUS = os.environ.get("OBLAKO_CITUS") == "1"
PG_USER = os.environ.get("POSTGRES_USER", "oblako")
PG_DATABASE = os.environ.get("POSTGRES_DB", "oblako")

SSL_REQUEST = 80877103
GSSENC_REQUEST = 80877104
STARTUP_PROTOCOL = 196608  # 3.0


def _load_ssl_context() -> ssl.SSLContext | None:
    """Build a TLS server context from the cert/key, or None if SSL is off/absent."""
    if os.environ.get("OBLAKO_SSL", "1") != "1":
        return None
    cert = os.environ.get("OBLAKO_SSL_CERT", "/etc/oblako-redshift/server.crt")
    key = os.environ.get("OBLAKO_SSL_KEY", "/etc/oblako-redshift/server.key")
    if not (os.path.exists(cert) and os.path.exists(key)):
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


SSL_CTX = _load_ssl_context()

# Redshift physical-DDL clauses PostgreSQL doesn't understand. Stripped only from
# CREATE TABLE statements; they're storage hints with no effect on a PG engine.
# Matches plain / TEMP / TEMPORARY / UNLOGGED / GLOBAL|LOCAL TEMP table creates.
_CREATE_TABLE = re.compile(
    r"(?i)\bcreate\s+(?:(?:global|local)\s+)?(?:temp(?:orary)?\s+|unlogged\s+)?table\b"
)
# a statement that is a CREATE TABLE, after any leading comments
_CREATE_TABLE_START = re.compile(
    r"(?i)^(?:\s+|--[^\n]*\n|/\*.*?\*/)*create\s+(?:(?:global|local)\s+)?"
    r"(?:temp(?:orary)?\s+|unlogged\s+)?table\b",
    re.DOTALL,
)
_STRIPPERS = [
    re.compile(r"(?i)\bdiststyle\s+\w+"),
    re.compile(r"(?i)\bdistkey\s*(?:\([^)]*\))?"),
    re.compile(
        r"(?i)\b(?:compound\s+|interleaved\s+)?sortkey\s*(?:auto\s*)?(?:\([^)]*\))?"
    ),
    re.compile(r"(?i)\bencode\s+\w+"),
    re.compile(r"(?i)\bbackup\s+(?:yes|no)"),
]

# Redshift VARCHAR(MAX) / CHARACTER VARYING(MAX) is VARCHAR(65535), and Redshift
# stores and reports it so; PostgreSQL has no (MAX) length, so the length is
# spelled out. Applied to any statement (CREATE/ALTER TABLE, casts), since the
# token only appears in type declarations and never in valid PG. (dlt's redshift
# destination emits this DDL.)
_VARCHAR_MAX = re.compile(r"(?i)\b(?:character\s+varying|varchar)\s*\(\s*max\s*\)")

# Redshift CREATE USER ... CREATEUSER (a superuser-ish privilege) -> PostgreSQL
# SUPERUSER, and ALTER USER ... NOCREATEUSER -> NOSUPERUSER. Matches the one-word
# keywords, not the two-word "CREATE USER".
_CREATEUSER = re.compile(r"(?i)\b(no)?createuser\b")

# Redshift CREATE/ALTER USER ... PASSWORD DISABLE -> PostgreSQL PASSWORD NULL.
# DISABLE is how an IAM-only Redshift account is provisioned: the account exists and
# holds grants, but carries no password. PostgreSQL spells that PASSWORD NULL, which
# leaves pg_shadow.passwd NULL exactly as Redshift does. PostgreSQL has no DISABLE
# keyword and rejects the statement outright, so any script provisioning passwordless
# accounts fails on the first line.
#
# This is about accepting the statement and recording the same account state, not
# about enforcement: the image ships pg_hba as trust and the proxy reaches the engine
# over loopback, so no password is checked for any account either way.
_PASSWORD_DISABLE = re.compile(r"(?i)\bpassword\s+disable\b")

# Hide PostgreSQL's predefined pg_* roles from pg_group, so Redshift access tools
# (pgsesame) see only real groups (Redshift has no pg_* roles), whether the query
# names it pg_catalog.pg_group or pg_group, with an alias or without. Wrap the table
# in a filtered subquery named as the query names it: re.sub does not re-scan its
# replacement, so the inner pg_catalog.pg_group is not itself rewritten (no
# recursion, no stored view that the catalog tests would re-create through the
# proxy into a self-reference). A pg_group followed by a dot is a qualifier (as in
# pg_group.groname) and stays.
_PG_GROUP = re.compile(
    r"(?i)(?<![\w.\"])(?:pg_catalog\s*\.\s*)?pg_group\b(?!\s*\.)"
    r"(?:\s+(?:as\s+)?(?!(?:where|join|left|right|inner|outer|full|cross|natural|on"
    r"|using|group|order|limit|offset|union|except|intersect|having|window|fetch|for"
    r")\b)([a-z_][\w$]*))?"
)
_PG_GROUP_SUB = (
    "(SELECT groname, grosysid, grolist FROM pg_catalog.pg_group "
    "WHERE groname !~ '^pg_' AND coalesce(pg_catalog.shobj_description(grosysid, "
    "'pg_authid'), '') NOT LIKE 'oblako:redshift-role%') AS {alias}"
)


def _pg_group(m: re.Match) -> str:
    """Return the filtered pg_group subquery, under the query's alias if it has one."""
    return _PG_GROUP_SUB.format(alias=m.group(1) or "pg_group")


# Redshift's system permissions, granted to roles: ACCESS SYSTEM TABLE lets its
# holders read every row of the SVV views as a superuser does; CREATE USER, ALTER
# USER, DROP USER and CREATE ROLE are recorded and listed in svv_system_privileges.
# PostgreSQL has no such permissions; the grant goes to pg_oblako.system_privilege
# (initdb.d/14_redshift_identities.sql).
_SYSTEM_PRIVILEGE_NAME = (
    r"(?:access\s+system\s+table|(?:create|alter|drop)\s+user|create\s+role"
    r"|ignore\s+rls)"
)
_SYSTEM_PRIVILEGE = re.compile(
    rf"(?i)^(\s*)(grant|revoke)\s+({_SYSTEM_PRIVILEGE_NAME}"
    rf"(?:\s*,\s*{_SYSTEM_PRIVILEGE_NAME})*)\s+(?:to|from)\s+role\s+"
    r'("(?:[^"]|"")+"|[a-z_][\w$]*)\s*(;?)(\s*)$'
)

# Redshift refuses a superuser without a password: CREATE USER ... CREATEUSER
# PASSWORD DISABLE is a syntax error there. The statement becomes a DO block
# raising Redshift's error.
_SUPERUSER_WITHOUT_PASSWORD = re.compile(
    r"(?is)^\s*create\s+user\b(?=.*\bcreateuser\b)(?=.*\bpassword\s+disable\b)"
)


# Redshift's late-binding view, CREATE VIEW ... WITH NO SCHEMA BINDING, isn't bound
# to the tables it reads. PostgreSQL has no such view, so the clause is dropped and
# the view is an ordinary one: created, granted and read as on Redshift, but bound
# (its tables must exist, and dropping one needs CASCADE).
_NO_SCHEMA_BINDING = re.compile(
    r"(?is)^(\s*create\s+(?:or\s+replace\s+)?view\b.*?)\s+with\s+no\s+schema\s+binding"
    r"(\s*;?\s*)$"
)


# Redshift has no CONNECT privilege: GRANT or REVOKE CONNECT ON DATABASE is a
# syntax error there, where PostgreSQL would accept it (and the SVV views would
# never show it). The statement becomes a DO block raising Redshift's error.
_CONNECT_ON_DATABASE = re.compile(
    r"(?is)^\s*(grant|revoke)\b(?:(?!\bon\b).)*\bconnect\b.*?\bon\s+database\b"
)


def _refuse_connect(stmt: str) -> str:
    """Return a statement raising Redshift's syntax error for CONNECT ON DATABASE."""
    if not (m := _CONNECT_ON_DATABASE.match(stmt)):
        return stmt
    message = (
        f'syntax error at or near "DATABASE" in context "{m.group(1).upper()} '
        f'CONNECT ON DATABASE"'
    ).replace("'", "''")
    semi = ";" if stmt.rstrip().endswith(";") else ""
    return (
        f"DO $oblako_connect$ BEGIN RAISE EXCEPTION '{message}' "
        f"USING ERRCODE = 'syntax_error'; END $oblako_connect${semi}"
    )


def _refuse_superuser_without_password(stmt: str) -> str:
    """Return a statement raising Redshift's error for a superuser without a password."""
    if not _SUPERUSER_WITHOUT_PASSWORD.match(stmt):
        return stmt
    semi = ";" if stmt.rstrip().endswith(";") else ""
    # the message split, so the CREATEUSER and PASSWORD DISABLE rewrites pass it by
    return (
        "DO $oblako_user$ BEGIN RAISE EXCEPTION '%', 'CREATE' || 'USER and PASSWORD' || "
        "' DISABLE are incompatible' USING ERRCODE = 'syntax_error'; "
        f"END $oblako_user${semi}"
    )


# Redshift roles (RBAC). Redshift keeps roles apart from users and groups;
# PostgreSQL has only roles. A Redshift role is created here as a role that can't
# log in, marked with a shared comment naming its creator, which is how
# initdb.d/14_redshift_identities.sql (svv_roles, oblako_identity_type) and the
# pg_group filter above tell it from a group. PostgreSQL has no event trigger for
# role DDL, so the proxy sets the marker: Redshift's CREATE ROLE becomes one DO
# statement (the extended protocol takes a single statement) that creates and
# marks the role. Only Redshift's form is rewritten; PostgreSQL's CREATE ROLE with
# options (LOGIN, PASSWORD, ...) is not Redshift SQL and passes through.
_CREATE_ROLE = re.compile(
    r'(?i)^(\s*)create\s+role\s+("(?:[^"]|"")+"|[a-z_][\w$]*)'
    r"(?:\s+externalid\s+(?:'(?:[^']|'')*'|\S+))?\s*(;?)(\s*)$"
)
# Redshift's DROP ROLE r [ FORCE | RESTRICT ]: RESTRICT (the default) refuses a
# role that is still granted or holds another role, which PostgreSQL would drop
# along with its memberships. It becomes a call to pg_oblako.drop_role
# (initdb.d/14_redshift_identities.sql), which checks and drops.
_DROP_ROLE = re.compile(
    r'(?i)^(\s*)drop\s+role\s+(if\s+exists\s+)?("(?:[^"]|"")+"|[a-z_][\w$]*)'
    r"(?:\s+(force|restrict))?\s*(;?)(\s*)$"
)
# GRANT ROLE r TO u, GRANT ROLE r TO ROLE r2, REVOKE [ADMIN OPTION FOR] ROLE r
# FROM u, and the TO ROLE / FROM ROLE grantee of any GRANT, REVOKE or ALTER
# DEFAULT PRIVILEGES: PostgreSQL spells all of them without the ROLE keyword. Only a ROLE that follows GRANT,
# REVOKE, FOR, TO, FROM or a comma is dropped, so GRANT CREATE ROLE (a system
# permission) and a schema named role are left alone.
_GRANT_REVOKE_START = re.compile(
    r"(?i)^\s*(?:grant|revoke|alter\s+default\s+privileges)\b"
)
_ROLE_KEYWORD = re.compile(
    r'(?i)(\b(?:grant|revoke|for|to|from)\s+|,\s*)role\s+(?=["\w])'
)


def _role_name(ident: str) -> str:
    """Return the role name an identifier denotes (quoted verbatim, bare folded)."""
    if ident.startswith('"'):
        return ident[1:-1].replace('""', '"')
    return ident.lower()


def _rewrite_roles(stmt: str) -> str:
    """Apply the Redshift role rewrites to one statement."""
    if m := _CREATE_ROLE.match(stmt):
        lead, ident, semi, tail = m.group(1), m.group(2), m.group(3), m.group(4)
        name = _role_name(ident).replace("'", "''")
        return (
            f"{lead}DO $oblako_role$ BEGIN CREATE ROLE {ident} NOLOGIN; "
            f"EXECUTE format('COMMENT ON ROLE %I IS %L', '{name}', "
            f"'oblako:redshift-role owner=' || current_user); END $oblako_role${semi}{tail}"
        )
    if m := _SYSTEM_PRIVILEGE.match(stmt):
        lead, verb, privileges, ident, semi, tail = m.groups()
        name = _role_name(ident).replace("'", "''")
        calls = " ".join(
            f"PERFORM pg_oblako.system_privilege({verb.lower() == 'grant'}, "
            f"'{' '.join(p.split()).upper()}', '{name}');"
            for p in privileges.split(",")
        )
        return f"{lead}DO $oblako_role$ BEGIN {calls} END $oblako_role${semi}{tail}"
    if m := _DROP_ROLE.match(stmt):
        lead, if_exists, ident, option, semi, tail = m.groups()
        name = _role_name(ident).replace("'", "''")
        force = (option or "").lower() == "force"
        return (
            f"{lead}DO $oblako_role$ BEGIN PERFORM pg_oblako.drop_role('{name}', "
            f"{bool(if_exists)}, {force}); END $oblako_role${semi}{tail}"
        )
    if _GRANT_REVOKE_START.match(stmt):
        return _ROLE_KEYWORD.sub(r"\1", stmt)
    return stmt


# ACL strings: Redshift prefixes a group grantee (`group analysts=r/bi_analyst`),
# PostgreSQL does not (`analysts=r/bi_analyst`), because roles and groups are
# unified. Clients parse that string, so without the prefix a group grant reads as a
# user grant: an access tool then files the group as a user, sees it holding
# nothing, and re-plans the same GRANTs forever. Point any array_to_string over an ACL array at
# redshift_acl(), which takes the same two arguments and adds the prefix (see
# initdb.d/05_catalog_views.sql). Only the function name is replaced, so the
# arguments and any surrounding cast are left as written.
#
# An explicit pg_catalog. qualifier is consumed with it (sqlalchemy-redshift's
# reflection writes pg_catalog.array_to_string(c.relacl, ...)): redshift_acl lives in
# public, so leaving the qualifier would point at a schema it is not in. Every ACL
# reader gets the Redshift rendering, which is what the real cluster returns them.
#
# Ungated: an array_to_string over an *acl column is specific enough on its own, and
# an ACL read need not carry any of the catalog markers below.
_ACL_TO_STRING = re.compile(
    r"(?i)\b(?:pg_catalog\s*\.\s*)?array_to_string\s*\(\s*"
    r'(?=[\w".]*\b(?:rel|nsp|dat)acl\b)'
)

# Redshift reflection drivers (sqlalchemy-redshift, and thus Alembic) run three
# fixed catalog queries against a forked pg_catalog. Each SELECTs local relations
# and UNIONs in Spectrum / late-binding-view externals, using Redshift-only SQL
# PostgreSQL rejects. oblako has no external catalog, so the proxy drops those
# UNION branches (always empty here) and translates what remains:
#
#   * Redshift-only catalog columns -> neutral literals, honest for a row-store
#     engine with no distribution / sort keys or encodings: pg_class.reldiststyle,
#     pg_attribute.attencodingtype and .attsortkeyord -> 0, .attisdistkey ->
#     false, and the pre-PG12 pg_attrdef.adsrc -> NULL.
#   * output-column aliases used in WHERE (a Redshift extension) -> the real
#     column: `schema` -> n.nspname, `table_name` -> c.relname (`relname` in the
#     relations query is already the real pg_class column). This keeps the
#     filter working, which is how has_table decides a table exists.
#
# Dropping the external branches first makes each alias unambiguous (one SELECT
# left). format_encoding() and the svv_external_* views the same drivers may
# query directly live in the engine (initdb.d/05_catalog_views.sql). Gated on a
# Redshift-specific marker so ordinary catalog queries pass through untouched.
_CATALOG_MARKER = re.compile(
    r"(?i)\b(?:reldiststyle|attencodingtype|attisdistkey|attsortkeyord"
    r"|svv_external_\w+|pg_get_late_binding_view_cols)\b"
)
_EXTERNAL_BRANCH = re.compile(r"(?i)svv_external_\w+|pg_get_late_binding_view_cols")
_UNION = re.compile(r"(?i)\bunion\b(?!\s+all\b)")
_CATALOG_REWRITES = [
    (re.compile(r"(?i)\b\w+\.reldiststyle\b"), "0"),
    (re.compile(r"(?i)\b\w+\.attencodingtype\b"), "0"),
    (re.compile(r"(?i)\b\w+\.attisdistkey\b"), "false"),
    (re.compile(r"(?i)\b\w+\.attsortkeyord\b"), "0"),
    # pre-PG12 pg_attrdef.adsrc, referenced unqualified (not <alias>.adsrc).
    (re.compile(r'(?i)(?<![."\w])adsrc\b'), "NULL::text AS adsrc"),
    # output-column aliases used in WHERE -> the real columns they alias.
    (re.compile(r"(?i)\band\s+schema\s*=\s*('[^']*')"), r"AND n.nspname = \1"),
    (re.compile(r"(?i)\band\s+table_name\s*=\s*('[^']*')"), r"AND c.relname = \1"),
]
# pg_user.usecatupd, a Redshift column PostgreSQL dropped in 9.5, selected bare
# from pg_catalog.pg_user, is answered as a neutral literal. Only in a query on
# pg_user: pg_user_info has the column (initdb.d/14_redshift_identities.sql).
_PG_USER = re.compile(r"(?i)\bpg_user\b")
_USECATUPD = re.compile(r'(?i)(?<![."\w])usecatupd\b')


def _rewrite_catalog(sql: str) -> str:
    """Make Redshift's reflection queries run on PostgreSQL (gated). See above."""
    if _PG_USER.search(sql):
        sql = _USECATUPD.sub("false AS usecatupd", sql)
    if not _CATALOG_MARKER.search(sql):
        return sql
    # Drop the always-empty Spectrum / late-binding UNION branches. The first
    # (local-relations) branch never carries an external marker, so it survives.
    parts = _UNION.split(sql)
    if len(parts) > 1:
        kept = [p for p in parts if not _EXTERNAL_BRANCH.search(p)]
        if kept:
            sql = " UNION ".join(kept)
    for pat, repl in _CATALOG_REWRITES:
        sql = pat.sub(repl, sql)
    return sql


_EXTERNAL_CACHE: tuple[float, set[str]] = (0.0, set())
# the database the current client connection asked for (its StartupMessage)
CLIENT_DATABASE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "client_database", default=""
)
# and the user it signed in as (masked tables read as that user's columns)
CLIENT_USER: contextvars.ContextVar[str] = contextvars.ContextVar(
    "client_user", default=""
)
# The session's enable_case_sensitive_identifier, which the client SETs and RESETs
CASE_SENSITIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "case_sensitive", default=False
)
_MOUNTED: dict[tuple[str, str], float] = {}


def _startup_user(startup: bytes) -> str:
    """Return the ``user`` parameter of a StartupMessage."""
    fields = startup[8:].split(b"\x00")
    params = dict(zip(fields[0::2], fields[1::2]))
    return params.get(b"user", b"").decode("utf-8", "replace")


def _startup_database(startup: bytes) -> str:
    """Return the ``database`` (else ``user``) parameter of a StartupMessage."""
    fields = startup[8:].split(b"\x00")
    params = dict(zip(fields[0::2], fields[1::2]))
    db = params.get(b"database") or params.get(b"user") or PG_DATABASE.encode()
    return db.decode("utf-8", "replace")


def _mount_awsdatacatalog(glue_databases: set[str]) -> None:
    """Mount each Glue database as the external schema "awsdatacatalog.<db>".

    In the client's database, before its statement runs, as Redshift auto-mounts
    the Data Catalog. Re-mounted at most every two seconds, which picks up tables
    created since. Failures are logged; the statement then fails as it would.
    """
    global _EXTERNAL_CACHE
    client_db = CLIENT_DATABASE.get() or PG_DATABASE
    now = time.monotonic()
    todo = [d for d in glue_databases if now - _MOUNTED.get((client_db, d), 0) >= 2]
    if not todo:
        return
    try:
        import psycopg

        conninfo = (
            f"host={os.path.dirname(PG_SOCKET)} port={PG_PORT} user={PG_USER} "
            f"dbname={client_db} connect_timeout=5"
        )
        with psycopg.connect(conninfo, autocommit=True) as conn:
            for db in todo:
                conn.execute(
                    "SELECT pg_oblako.create_external_schema(%s, %s, false, true)",
                    (
                        '"awsdatacatalog.' + db.replace('"', '""') + '"',
                        db,
                    ),
                )
                _MOUNTED[(client_db, db)] = now
                _EXTERNAL_CACHE = (0.0, set())  # a new external schema
    except Exception as exc:  # the statement then fails as it would
        print(f"oblako: mounting awsdatacatalog failed: {exc!r}", flush=True)


def _external_schemas() -> set[str]:
    """Return the external (Data Catalog) schema names of every database.

    Asked only for a MERGE or ALTER TABLE, whose target may be an Iceberg table, and cached for
    two seconds. Over the trusted Unix socket; empty if anything fails, so the
    MERGE then runs as sent.
    """
    global _EXTERNAL_CACHE
    now = time.monotonic()
    if now - _EXTERNAL_CACHE[0] < 2:
        return _EXTERNAL_CACHE[1]
    names: set[str] = set()
    try:
        import psycopg

        def conninfo(db: str) -> str:
            """Return the connection string for a database on the engine's socket."""
            return (
                f"host={os.path.dirname(PG_SOCKET)} port={PG_PORT} user={PG_USER} "
                f"dbname={db} connect_timeout=2"
            )

        with psycopg.connect(conninfo(PG_DATABASE), autocommit=True) as conn:
            dbs = [
                r[0]
                for r in conn.execute(
                    "SELECT datname FROM pg_database "
                    "WHERE datallowconn AND NOT datistemplate"
                )
            ]
        for db in dbs:
            with psycopg.connect(conninfo(db), autocommit=True) as conn:
                row = conn.execute(
                    "SELECT to_regclass('pg_oblako.external_schemas')"
                ).fetchone()
                if row and row[0]:
                    names |= {
                        r[0]
                        for r in conn.execute(
                            "SELECT schemaname FROM pg_oblako.external_schemas"
                        )
                    }
    except Exception as exc:  # the MERGE then runs as sent
        print(f"oblako: external schema lookup failed: {exc!r}", flush=True)
    _EXTERNAL_CACHE = (now, names)
    return names


def rewrite_sql(sql: str) -> str:
    """Rewrite Redshift-only SQL PostgreSQL can't parse.

    ``VARCHAR(MAX)`` -> ``varchar(65535)`` and ``PASSWORD DISABLE`` -> ``PASSWORD NULL``
    (any statement); Redshift's CREATE ROLE, GRANT ROLE and REVOKE ROLE become
    marked PostgreSQL roles and plain role grants (see ``_rewrite_roles``); Redshift ML's CREATE/SHOW/DROP MODEL become calls to the
    in-engine Redshift ML functions (see ``redshift_ml``); bare datepart keywords (``DATEADD(month, ...)``) are quoted
    (see ``datepart``); Redshift-only pg_catalog columns
    reflection drivers read are answered with neutral literals (see
    ``_rewrite_catalog``); ACL arrays are rendered with Redshift's ``group ``
    prefix (see ``_ACL_TO_STRING``); Redshift physical-DDL storage clauses (DISTSTYLE/
    DISTKEY/SORTKEY/ENCODE/BACKUP) are stripped from CREATE TABLE; ``COPY``/
    ``UNLOAD`` to/from ``s3://`` are rewritten into oblako_* S3 bridge calls (see
    ``copy_unload``); external schemas, ``CREATE TABLE ... USING ICEBERG`` and
    ``SHOW TABLE`` become pg_oblako calls (see ``iceberg_tables``); dynamic data
    masking statements become pg_oblako calls (see ``masking``), and so do RLS
    statements (see ``rls``). Everything else
    is left untouched.
    """
    s = sql
    # quoted object names first, so every rewrite below sees Redshift's names
    if identifiers is not None and ('"' in s or "case_sensitive" in s.lower()):
        s, sensitive = identifiers.fold(s, CASE_SENSITIVE.get())
        CASE_SENSITIVE.set(sensitive)
    # masking DDL first: a policy's expression becomes a string literal the
    # rewrites below leave alone (the policy is rewritten when it's used)
    if masking is not None and _MASKING_POLICY.search(s):
        s = "".join(masking.rewrite_masking(stmt) for stmt in _segments(s))
    # RLS DDL likewise: a predicate becomes a string literal
    if rls is not None and rls.MARKER.search(s):
        s = "".join(rls.rewrite_rls(stmt) for stmt in _segments(s))
    # awsdatacatalog.<db>.<table> first: the rest then see a two-part name
    if iceberg_tables is not None and "awsdatacatalog" in s.lower():
        s, glue_databases = iceberg_tables.rewrite_awsdatacatalog(s)
        if glue_databases:
            _mount_awsdatacatalog(glue_databases)
    # first, so the rewrites below also reach the column list and AS query
    if iceberg_tables is not None and iceberg_tables.has_iceberg_ddl(s):
        s = iceberg_tables.rewrite_iceberg(s)
    if iceberg_tables is not None and (target := iceberg_tables.merge_target(s)):
        if len(target) >= 2 and target[-2] in _external_schemas():
            s = iceberg_tables.rewrite_merge(s)
    if iceberg_tables is not None and (target := iceberg_tables.alter_target(s)):
        if len(target) >= 2 and target[-2] in _external_schemas():
            s = iceberg_tables.rewrite_alter(s)
    if pivot_unpivot is not None:
        s = pivot_unpivot.rewrite_pivot_unpivot(s)  # PIVOT/UNPIVOT -> standard SQL
    if copy_unload is not None and copy_unload.has_s3_copy_or_unload(s):
        s = copy_unload.rewrite_copy_unload(s)
    if super_nav is not None:
        super_nav.record_super_columns(s)  # learn SUPER columns from DDL
        s = super_nav.rewrite_super_paths(s)  # dot-navigation -> jsonb path
    if listagg is not None:
        s = listagg.rewrite_listagg(s)  # LISTAGG -> string_agg
    if datepart is not None:
        s = datepart.rewrite_dateparts(s)  # DATEADD(month, ..) -> ('month', ..)
    if integer_avg is not None:
        s = integer_avg.rewrite_avg(s)  # avg( -> pg_oblako.avg( (BIGINT for ints)
    s = _VARCHAR_MAX.sub("varchar(65535)", s)
    if _PASSWORD_DISABLE.search(s):
        s = "".join(_refuse_superuser_without_password(st) for st in _segments(s))
    s = _CREATEUSER.sub(lambda m: "NOSUPERUSER" if m.group(1) else "SUPERUSER", s)
    s = _PASSWORD_DISABLE.sub("PASSWORD NULL", s)
    if re.search(r"(?i)\bschema\s+binding\b", s):
        s = "".join(_NO_SCHEMA_BINDING.sub(r"\1\2", stmt) for stmt in _segments(s))
    if re.search(r"(?i)\bconnect\b", s):
        s = "".join(_refuse_connect(stmt) for stmt in _segments(s))
    if object_privileges is not None and re.search(r"(?i)\b(?:alter|drop)\b", s):
        s = "".join(
            object_privileges.rewrite_object_privileges(stmt) for stmt in _segments(s)
        )
    if re.search(r"(?i)\brole\b", s):
        s = "".join(_rewrite_roles(stmt) for stmt in _segments(s))
    s = _PG_GROUP.sub(_pg_group, s)
    s = _ACL_TO_STRING.sub("redshift_acl(", s)
    s = _rewrite_catalog(s)
    if redshift_ml is not None:
        s = redshift_ml.rewrite_ml(s)  # CREATE/SHOW/DROP MODEL -> oblako_ml_* calls
    if _CREATE_TABLE.search(s):
        # only the CREATE TABLE statements of a multi-statement string: a SELECT
        # beside one may name a column distkey or encoding
        s = "".join(
            _strip_physical_ddl(stmt) if _CREATE_TABLE_START.match(stmt) else stmt
            for stmt in _segments(s)
        )
    # last: masked tables read by the query become their masking SELECT
    if masking is not None:
        s = _mask_reads(s, sql)
    return s


_MASKED_CACHE: dict[tuple[str, str], tuple[float, dict[tuple[str, str], str]]] = {}
# after DDL the cache is bypassed for a while: the DDL is seen before it runs, so
# a lookup in between would cache the state it is about to change
_MASKED_DIRTY: dict[str, float] = {}
_DDL = re.compile(r"(?i)\b(create|alter|drop|attach|detach|rename|grant|revoke)\b")


def _masked_tables(db: str, user: str) -> dict[tuple[str, str], str]:
    """Return the client database's masked tables and the SELECT for each.

    The SELECT reads only the columns ``user`` may read, as Redshift expands
    ``*`` for a user granted some columns. Over the trusted Unix socket, cached
    for two seconds per database and user; empty if anything fails (no masking
    catalog yet, say), so queries then run as sent.
    """
    now = time.monotonic()
    cached = _MASKED_CACHE.get((db, user))
    if cached and now - cached[0] < 2 and now >= _MASKED_DIRTY.get(db, 0):
        return cached[1]
    tables: dict[tuple[str, str], str] = {}
    try:
        import psycopg

        conninfo = (
            f"host={os.path.dirname(PG_SOCKET)} port={PG_PORT} user={PG_USER} "
            f"dbname={db} connect_timeout=2"
        )
        with psycopg.connect(conninfo, autocommit=True) as conn:
            row = conn.execute(
                "SELECT to_regprocedure('pg_oblako.ddm_masked_tables(name)')"
            ).fetchone()
            if row and row[0]:
                for schema, table, select in conn.execute(
                    "SELECT * FROM pg_oblako.ddm_masked_tables(%s)", (user or PG_USER,)
                ):
                    tables[(schema, table)] = select
    except Exception as exc:  # queries then run unmasked, as before
        print(f"oblako: masking lookup failed: {exc!r}", flush=True)
    _MASKED_CACHE[(db, user)] = (now, tables)
    return tables


def _mask_reads(sql: str, sent: str) -> str:
    """Rewrite reads of masked tables (see ``masking.rewrite_reads``).

    ``sent`` is the statement as the client sent it: DDL is recognized there, as
    the rewrites before this one turn ATTACH MASKING POLICY into a DO block.
    """
    db = CLIENT_DATABASE.get() or PG_DATABASE
    if _DDL.search(sent):
        _MASKED_DIRTY[db] = time.monotonic() + 2  # attachments or columns may change
        if _MASKING_POLICY.search(sent):
            return sql
    tables = _masked_tables(db, CLIENT_USER.get())
    if not tables:
        return sql
    lowered = sql.lower()
    if not any(table.lower() in lowered for _, table in tables):
        return sql
    return masking.rewrite_reads(sql, tables)


def _strip_physical_ddl(stmt: str) -> str:
    """Remove Redshift's storage clauses from one CREATE TABLE statement."""
    for pat in _STRIPPERS:
        stmt = pat.sub(" ", stmt)
    # tidy the artifacts the removals leave behind (without touching literals)
    stmt = re.sub(r" {2,}", " ", stmt)
    stmt = re.sub(r"\s+,", ",", stmt)
    stmt = re.sub(r",\s*\)", ")", stmt)
    return re.sub(r"\(\s+", "(", stmt)


def _segments(sql: str) -> list[str]:
    """Split ``sql`` after each ``;`` outside single quotes, keeping every character."""
    out, start, in_str = [], 0, False
    for i, ch in enumerate(sql):
        if ch == "'":
            in_str = not in_str  # a doubled quote toggles twice
        elif ch == ";" and not in_str:
            out.append(sql[start : i + 1])
            start = i + 1
    out.append(sql[start:])
    return out


# Capture the table name and (if present) the Redshift distribution/sort intent
# from a CREATE TABLE, so the Citus variant can turn it into real distribution.
# Names/columns are limited to identifier characters, so the values are safe to
# interpolate (no quotes/semicolons can appear). DISTKEY -> distributed, DISTSTYLE
# ALL -> reference; EVEN/AUTO/none stay local. SORTKEY -> a btree index on those
# columns (a stand-in for Redshift's sort order), but only on a distributed /
# reference table -- a plain local table is left untouched.
_CREATE_TABLE_NAME = re.compile(
    r"(?i)\bcreate\s+(?:(?:global|local)\s+)?(?:temp(?:orary)?\s+|unlogged\s+)?"
    r'table\s+(?:if\s+not\s+exists\s+)?"?([\w.$]+)"?'
)
_DISTKEY_COL = re.compile(r'(?i)\bdistkey\s*\(\s*"?([\w$]+)"?\s*\)')
_DISTSTYLE_ALL = re.compile(r"(?i)\bdiststyle\s+all\b")
_SORTKEY_COLS = re.compile(
    r"(?i)\b(?:compound\s+|interleaved\s+)?sortkey\s*\(\s*([\w$, ]+?)\s*\)"
)


def extract_distribution(sql: str) -> list[str]:
    """Return the Citus commands a CREATE TABLE's Redshift DDL implies (may be empty).

    ``DISTKEY(col)`` -> ``create_distributed_table``; ``DISTSTYLE ALL`` ->
    ``create_reference_table``; a ``SORTKEY`` on a distributed/reference table adds
    a btree index on those columns. Anything else (EVEN/AUTO/no distkey) stays a
    plain local table and yields no commands. Returned in the order they must run
    on the side connection after the CREATE commits.
    """
    if not _CREATE_TABLE.search(sql):
        return []
    name = _CREATE_TABLE_NAME.search(sql)
    if not name:
        return []
    table = name.group(1)
    commands: list[str] = []
    distkey = _DISTKEY_COL.search(sql)
    if distkey:
        commands.append(
            f"SELECT create_distributed_table('{table}', '{distkey.group(1)}')"
        )
    elif _DISTSTYLE_ALL.search(sql):
        commands.append(f"SELECT create_reference_table('{table}')")
    if commands:  # only index the sort key on a table we actually distribute
        sortkey = _SORTKEY_COLS.search(sql)
        if sortkey:
            cols = " ".join(sortkey.group(1).split())  # normalize whitespace
            commands.append(f"CREATE INDEX ON {table} ({cols})")
    return commands


def _rewrite_query_message(body: bytes) -> bytes:
    """Rewrite the SQL in a simple-query ('Q') message body (SQL + NUL)."""
    sql = body[:-1].decode("utf-8", "surrogatepass")
    new = rewrite_sql(sql).encode("utf-8", "surrogatepass") + b"\x00"
    return b"Q" + struct.pack("!I", len(new) + 4) + new


def _rewrite_parse_message(body: bytes) -> bytes:
    """Rewrite the SQL in a Parse ('P') message: name NUL query NUL <param types>."""
    i = body.index(b"\x00")  # end of statement name
    j = body.index(b"\x00", i + 1)  # end of query string
    query = body[i + 1 : j].decode("utf-8", "surrogatepass")
    new_query = rewrite_sql(query).encode("utf-8", "surrogatepass")
    new_body = body[: i + 1] + new_query + body[j:]
    return b"P" + struct.pack("!I", len(new_body) + 4) + new_body


async def _pipe_raw(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Server -> client: pass everything through untouched."""
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _read_until_ready(reader: asyncio.StreamReader) -> None:
    """Consume typed messages up to the next ReadyForQuery ('Z').

    Reads *through* the ReadyForQuery even on an ErrorResponse, so the connection
    is left clean for the next query, then raises the error text.
    """
    err = None
    while True:
        header = await reader.readexactly(5)
        body = await reader.readexactly(struct.unpack("!I", header[1:])[0] - 4)
        if header[:1] == b"E":
            err = body.decode("utf-8", "replace")
        if header[:1] == b"Z":
            if err is not None:
                raise RuntimeError(err)
            return


async def _distribute(commands: list[str]) -> None:
    """Run the pending distribution commands on a fresh side connection to PG.

    A separate connection (hence a separate transaction) is required: running
    create_distributed_table inside the CREATE's own transaction deadlocks. This
    fires after the client's CREATE commits, but the two happen on different
    connections, so it may briefly race ahead of the commit being visible; a
    "relation does not exist" is therefore retried a few times. Best effort: any
    other failure is logged, never surfaced to the client. It connects over the
    Unix socket, which is trusted, so there is no password step.
    """
    writer = None
    try:
        reader, writer = await asyncio.open_unix_connection(PG_SOCKET)
        params = (
            b"user\x00" + PG_USER.encode() + b"\x00"
            b"database\x00" + PG_DATABASE.encode() + b"\x00\x00"
        )
        writer.write(struct.pack("!II", len(params) + 8, STARTUP_PROTOCOL) + params)
        await writer.drain()
        await _read_until_ready(reader)  # auth (trust) + params -> ReadyForQuery
        for cmd in commands:
            q = cmd.encode("utf-8") + b"\x00"
            for attempt in range(8):
                writer.write(b"Q" + struct.pack("!I", len(q) + 4) + q)
                await writer.drain()
                try:
                    await _read_until_ready(reader)
                    break
                except RuntimeError as err:
                    # the client's CREATE hasn't become visible yet -> back off
                    if "does not exist" in str(err) and attempt < 7:
                        await asyncio.sleep(0.25)
                        continue
                    print(f"oblako: auto-distribute failed: {cmd}: {err}", flush=True)
                    break
    except Exception as exc:  # best effort, must not affect the client
        print(f"oblako: auto-distribute error: {exc!r}", flush=True)
    finally:
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()


def _rewrite_parameter_status(body: bytes) -> bytes:
    """Rewrite a ParameterStatus ('S') body if it reports server_version."""
    i = body.index(b"\x00")
    if PROXY_SERVER_VERSION is None or body[:i] != b"server_version":
        return b"S" + struct.pack("!I", len(body) + 4) + body
    new = b"server_version\x00" + PROXY_SERVER_VERSION.encode() + b"\x00"
    return b"S" + struct.pack("!I", len(new) + 4) + new


async def _pipe_server(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    session: dict,
) -> None:
    """Server -> client, framed, for the Citus variant.

    Rewrites the server_version ParameterStatus (so clients see Redshift's version
    while the engine keeps its own), and watches ReadyForQuery: when one arrives
    with status 'I' (idle, i.e. the transaction just committed) and tables are
    pending distribution, it runs create_distributed_table on a side connection
    before passing that ReadyForQuery on.
    Used only when PROXY_SERVER_VERSION or OBLAKO_CITUS is set; otherwise the
    single-node path is a raw byte copy (``_pipe_raw``).
    """
    try:
        while True:
            header = await reader.readexactly(5)  # type(1) + length(4)
            type_byte = header[:1]
            length = struct.unpack("!I", header[1:])[0]
            body = await reader.readexactly(length - 4)
            # Each ReadyForQuery completes one client statement, in order: dequeue
            # its distribution (if any) and hold it until the transaction commits
            # (status 'I'). Doing this synchronously here (before the drain below
            # yields to the other pipe) keeps the queue aligned with the RFQ stream.
            to_distribute = None
            if type_byte == b"Z" and OBLAKO_CITUS:
                if session["queue"]:
                    session["ready"].extend(session["queue"].pop(0))
                if body[:1] == b"I" and session["ready"]:
                    to_distribute, session["ready"] = session["ready"], []
            if to_distribute:
                # Distribute before the client sees its CREATE complete, so the
                # table is distributed when CREATE TABLE returns, as on Redshift.
                await _distribute(to_distribute)
            if type_byte == b"S" and PROXY_SERVER_VERSION:
                writer.write(_rewrite_parameter_status(body))
            else:
                writer.write(header + body)
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
        with contextlib.suppress(Exception):
            writer.close()


async def _negotiate_startup(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> bytes:
    """Answer the client's SSL/GSS negotiation, then return its StartupMessage.

    On ``SSLRequest`` the proxy terminates TLS itself (reply 'S' + start_tls with
    the self-signed cert), so client<->proxy is encrypted while proxy<->PG stays
    plaintext on the loopback. If SSL is off, reply 'N'. The returned bytes are
    the raw StartupMessage (or CancelRequest) to forward to PostgreSQL.
    """
    while True:
        header = await reader.readexactly(4)
        length = struct.unpack("!I", header)[0]
        body = await reader.readexactly(length - 4)
        if length == 8 and struct.unpack("!I", body)[0] in (
            SSL_REQUEST,
            GSSENC_REQUEST,
        ):
            is_ssl = struct.unpack("!I", body)[0] == SSL_REQUEST
            if is_ssl and SSL_CTX is not None:
                writer.write(b"S")
                await writer.drain()
                await writer.start_tls(SSL_CTX)  # client<->proxy now encrypted
            else:
                writer.write(b"N")  # no TLS (or GSS, which we don't offer)
                await writer.drain()
            continue  # the real StartupMessage follows
        return header + body


async def _pipe_typed(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    session: dict,
) -> None:
    """Client -> server (post-startup): rewrite SQL in Q/P, relay the rest.

    On the Citus variant it also records the distribution each statement implies
    (from the original SQL, before DISTKEY is stripped), enqueued one entry per
    statement so it aligns 1:1 with the server's ReadyForQuery replies even when
    the client pipelines. ``_pipe_server`` dequeues and fires them on commit.
    """
    try:
        while True:
            type_byte = await reader.readexactly(1)
            length_b = await reader.readexactly(4)
            length = struct.unpack("!I", length_b)[0]
            body = await reader.readexactly(length - 4)
            if type_byte == b"Q":  # simple query: self-contained, one ReadyForQuery
                if OBLAKO_CITUS:
                    sql = body[:-1].decode("utf-8", "surrogatepass")
                    session["queue"].append(extract_distribution(sql))
                writer.write(_rewrite_query_message(body))
            elif type_byte == b"P":  # Parse: stage the distribution until its Sync
                if OBLAKO_CITUS:
                    i = body.index(b"\x00")
                    j = body.index(b"\x00", i + 1)
                    sql = body[i + 1 : j].decode("utf-8", "surrogatepass")
                    session["staged"] = extract_distribution(sql)
                writer.write(_rewrite_parse_message(body))
            else:
                if OBLAKO_CITUS and type_byte == b"E":  # Execute: the statement runs
                    session["executed"] = True
                if OBLAKO_CITUS and type_byte == b"S":  # Sync ends an extended stmt
                    # Clients such as redshift_connector send Parse/Describe/Sync
                    # before Bind/Execute/Sync; only the Sync after an Execute
                    # carries the distribution, the others an empty entry, so the
                    # queue stays aligned with the server's ReadyForQuery replies.
                    if session["executed"]:
                        session["queue"].append(session["staged"])
                        session["staged"] = []
                    else:
                        session["queue"].append([])
                    session["executed"] = False
                writer.write(type_byte + length_b + body)
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle(client_reader, client_writer) -> None:
    """Relay one client connection to the engine, rewriting its SQL."""
    # Terminate SSL and read the StartupMessage before opening the backend, so no
    # relay task touches the client stream during the TLS handshake.
    try:
        startup = await _negotiate_startup(client_reader, client_writer)
    except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
        with contextlib.suppress(Exception):
            client_writer.close()
        return
    try:
        server_reader, server_writer = await asyncio.open_connection(PG_HOST, PG_PORT)
    except OSError:
        with contextlib.suppress(Exception):
            client_writer.close()
        return
    CLIENT_DATABASE.set(_startup_database(startup))  # seen by this connection's tasks
    CLIENT_USER.set(_startup_user(startup))
    server_writer.write(startup)  # forward the StartupMessage plaintext to PG
    await server_writer.drain()
    # Per-connection distribution state (Citus variant only): `queue` holds one
    # entry per client statement (a list of distribution/index commands, possibly
    # empty), `staged` is the extended-protocol statement's commands pending its
    # Sync, and `ready` accumulates them until the transaction commits.
    session: dict = {"queue": [], "staged": [], "ready": [], "executed": False}
    # server -> client: the framed path rewrites server_version and fires pending
    # distributions (Citus variant); the single-node path is a raw byte copy.
    if PROXY_SERVER_VERSION or OBLAKO_CITUS:
        server_to_client = _pipe_server(server_reader, client_writer, session)
    else:
        server_to_client = _pipe_raw(server_reader, client_writer)
    await asyncio.gather(
        _pipe_typed(client_reader, server_writer, session),
        server_to_client,
    )


async def main() -> None:
    """Run the proxy: listen for clients and relay each to the engine."""
    server = await asyncio.start_server(_handle, "0.0.0.0", LISTEN_PORT)
    tls = "on" if SSL_CTX is not None else "off"
    print(
        f"oblako redshift proxy: :{LISTEN_PORT} -> {PG_HOST}:{PG_PORT} (tls {tls})",
        flush=True,
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())

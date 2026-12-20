-- Redshift row-level security (RLS), the catalog side and its enforcement.
--
-- The proxy (proxy/rls.py) turns CREATE / ALTER / DROP / ATTACH / DETACH RLS
-- POLICY and ALTER TABLE ... ROW LEVEL SECURITY into calls to the rls_*
-- functions below, which keep policies, attachments and each table's RLS state in
-- pg_oblako tables and answer svv_rls_policy, svv_rls_attached_policy and
-- svv_rls_relation with Redshift's columns. What Redshift documents, and this
-- follows:
--   * superusers and sys:secadmin members manage policies and switch RLS on;
--   * RLS filters SELECT, UPDATE and DELETE, never INSERT or COPY;
--   * with RLS on, a user that no attached policy reaches sees no rows;
--   * the policies that reach a user (attached to it, to a role it holds,
--     through other roles, or to PUBLIC) combine with AND, or with OR when the
--     table says CONJUNCTION TYPE OR;
--   * GRANT IGNORE RLS TO ROLE r lets r's members read past RLS;
--   * ATTACH needs the table to have every column of the policy's WITH clause;
--   * DROP refuses while the policy is attached, unless CASCADE;
--   * the predicate sees the WITH columns by name and as alias.column.
-- Enforcement is PostgreSQL's own row-level security: rls_rebuild gives each
-- protected table one policy per command, TO PUBLIC, whose expression it
-- regenerates from the catalog whenever a policy, an attachment or the table's
-- RLS state changes. The table is FORCEd, so its owner is filtered too. A
-- PostgreSQL superuser bypasses it, as PostgreSQL superusers always do.
-- Dropping a column an attached policy reads is refused, as on Redshift. Not
-- here yet: RLS on views, and policies reading lookup tables through GRANT SELECT
-- ... TO RLS POLICY (a predicate reads them with the querying user's privileges).
-- Checked against Redshift Serverless on 2026-12-20; where it differs: polqual
-- keeps the predicate as written, where Redshift stores it rewritten
-- ("rls_table"."g" = CAST('a' AS TEXT)).
--
-- Idempotent; the entrypoint re-applies it to every database on start.

SET allow_system_table_mods = on;
SET citus.enable_ddl_propagation = off;
CREATE SCHEMA IF NOT EXISTS pg_oblako;

CREATE TABLE IF NOT EXISTS pg_oblako.rls_policies (
    name           text PRIMARY KEY,
    alias          text,
    att_names      text[] NOT NULL,
    att_types      text[] NOT NULL,
    predicate      text NOT NULL,
    modified_by    text NOT NULL,
    modified_time  timestamp NOT NULL
);

CREATE TABLE IF NOT EXISTS pg_oblako.rls_attachments (
    policy         text NOT NULL REFERENCES pg_oblako.rls_policies(name),
    relid          oid NOT NULL,
    grantor        text NOT NULL,
    grantee        text NOT NULL,
    grantee_type   text NOT NULL,
    PRIMARY KEY (policy, relid, grantee, grantee_type)
);

CREATE TABLE IF NOT EXISTS pg_oblako.rls_relations (
    relid                  oid PRIMARY KEY,
    rls_on                 boolean NOT NULL DEFAULT false,
    conjunction            text NOT NULL DEFAULT 'and',
    datashare_on           boolean NOT NULL DEFAULT false,
    datashare_conjunction  text NOT NULL DEFAULT 'and'
);

CREATE OR REPLACE FUNCTION pg_oblako.rls_require_admin()
    RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF NOT ((SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user)
            OR pg_catalog.oblako_has_role('sys:secadmin')) THEN
        RAISE EXCEPTION 'permission denied: only superusers and users with sys:secadmin can manage RLS policies'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
END $$;

-- Query time, for every user: whether the current user holds IGNORE RLS, and
-- whether it is one of the grantees (a user by name, a role through grants
-- followed role to role, or PUBLIC). Not pg_has_role, which counts a superuser a
-- member of every role.
CREATE OR REPLACE FUNCTION pg_oblako.rls_ignored()
    RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT pg_catalog.oblako_holds_system_privilege('IGNORE RLS')
$$;

CREATE OR REPLACE FUNCTION pg_oblako.rls_holds(grantees text[], kinds text[])
    RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM unnest(grantees, kinds) AS g(name, kind)
         WHERE g.kind = 'public'
            OR (g.kind = 'user' AND g.name = current_user)
            OR (g.kind = 'role' AND pg_catalog.oblako_is_member(
                    (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user),
                    (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = g.name))))
$$;
GRANT EXECUTE ON FUNCTION pg_oblako.rls_ignored(), pg_oblako.rls_holds(text[], text[]) TO PUBLIC;

-- the table a statement names, looked up as the catalog's owner: a sys:secadmin
-- member manages policies without access to the table. No fixed search_path, so
-- an unqualified name resolves as the caller's would.
CREATE OR REPLACE FUNCTION pg_oblako.rls_regclass(relation text)
    RETURNS oid LANGUAGE plpgsql STABLE SECURITY DEFINER AS $$
DECLARE
    rel oid := to_regclass(relation)::oid;
BEGIN
    IF rel IS NULL THEN
        RAISE EXCEPTION 'relation "%" does not exist', relation USING ERRCODE = 'undefined_table';
    END IF;
    IF (SELECT relkind FROM pg_catalog.pg_class WHERE oid = rel) NOT IN ('r', 'p') THEN
        RAISE EXCEPTION 'redshift-local supports row-level security on tables only: "%"', relation
            USING ERRCODE = 'feature_not_supported';
    END IF;
    IF (SELECT relpersistence FROM pg_catalog.pg_class WHERE oid = rel) = 't' THEN
        RAISE EXCEPTION 'RLS policy cannot be attached to temporary table "%"', relation
            USING ERRCODE = 'feature_not_supported';
    END IF;
    RETURN rel;
END $$;

-- the predicate of one policy over one table's row: the policy's WITH columns,
-- read from the row, under the policy's alias, so the predicate sees them by name
-- and as alias.column and sees nothing else of the table
CREATE OR REPLACE FUNCTION pg_oblako.rls_predicate(policy text, rel oid)
    RETURNS text LANGUAGE sql STABLE AS $$
    SELECT format('coalesce((SELECT (%s)::boolean FROM (SELECT %s) AS %I), false)',
                  p.predicate,
                  coalesce((SELECT string_agg(format('%I.%I AS %I', c.relname, n, n), ', ')
                              FROM unnest(p.att_names) AS n), ''),
                  coalesce(p.alias, 'rls_table'))
      FROM pg_oblako.rls_policies p, pg_catalog.pg_class c
     WHERE p.name = policy AND c.oid = rel
$$;

-- one table's PostgreSQL policies, from the catalog. As the catalog's owner: it
-- alters a table the caller (a sys:secadmin member) may not own. A predicate's
-- unqualified names resolve as on Redshift's default search path, in public.
CREATE OR REPLACE FUNCTION pg_oblako.rls_rebuild(rel oid)
    RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    r pg_oblako.rls_relations;
    pol record;
    reaches text[] := '{}';
    terms text[] := '{}';
    expr text;
    cmd text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = rel) THEN
        RETURN;
    END IF;
    FOR pol IN SELECT polname FROM pg_policy WHERE polrelid = rel AND polname LIKE 'oblako_rls_%' LOOP
        EXECUTE format('DROP POLICY %I ON %s', pol.polname, rel::regclass);
    END LOOP;
    SELECT * INTO r FROM pg_oblako.rls_relations WHERE relid = rel;
    IF NOT FOUND OR NOT r.rls_on THEN
        EXECUTE format('ALTER TABLE %s NO FORCE ROW LEVEL SECURITY', rel::regclass);
        EXECUTE format('ALTER TABLE %s DISABLE ROW LEVEL SECURITY', rel::regclass);
        RETURN;
    END IF;
    -- each policy: who it reaches (one initplan per query, not per row) and its predicate
    FOR pol IN
        SELECT a.policy, array_agg(a.grantee ORDER BY a.grantee) AS grantees,
               array_agg(a.grantee_type ORDER BY a.grantee) AS kinds
          FROM pg_oblako.rls_attachments a WHERE a.relid = rel
         GROUP BY a.policy ORDER BY a.policy
    LOOP
        expr := format('(SELECT pg_oblako.rls_holds(%L::text[], %L::text[]))', pol.grantees, pol.kinds);
        reaches := reaches || expr;
        IF r.conjunction = 'or' THEN
            terms := terms || format('(%s AND %s)', expr, pg_oblako.rls_predicate(pol.policy, rel));
        ELSE
            terms := terms || format('(NOT %s OR %s)', expr, pg_oblako.rls_predicate(pol.policy, rel));
        END IF;
    END LOOP;
    IF cardinality(reaches) = 0 THEN
        expr := 'false';  -- no policy reaches anyone: no rows
    ELSIF r.conjunction = 'or' THEN
        expr := array_to_string(terms, ' OR ');
    ELSE
        expr := format('(%s) AND %s', array_to_string(reaches, ' OR '), array_to_string(terms, ' AND '));
    END IF;
    expr := format('(SELECT pg_oblako.rls_ignored()) OR (%s)', expr);
    FOREACH cmd IN ARRAY ARRAY['select', 'delete'] LOOP
        EXECUTE format('CREATE POLICY %I ON %s FOR %s TO PUBLIC USING (%s)',
                       'oblako_rls_' || cmd, rel::regclass, cmd, expr);
    END LOOP;
    EXECUTE format('CREATE POLICY oblako_rls_update ON %s FOR UPDATE TO PUBLIC USING (%s) WITH CHECK (true)',
                   rel::regclass, expr);
    EXECUTE format('CREATE POLICY oblako_rls_insert ON %s FOR INSERT TO PUBLIC WITH CHECK (true)',
                   rel::regclass);
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', rel::regclass);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', rel::regclass);
END $$;

-- the predicate must be a condition (or an integer) over the WITH columns: planned over typed
-- NULLs in a throwaway view, as the caller
CREATE OR REPLACE FUNCTION pg_oblako.rls_check(
    policy text, names text[], types text[], alias text, predicate text)
    RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    cols text;
    result text;
BEGIN
    SELECT string_agg(format('NULL::%s AS %I', t, n), ', ')
      INTO cols FROM unnest(names, types) AS u(n, t);
    EXECUTE format('CREATE TEMP VIEW oblako_rls_probe AS SELECT (%s) AS out FROM (SELECT %s) AS %I',
                   predicate, coalesce(cols, ''), coalesce(alias, 'rls_table'));
    SELECT format_type(a.atttypid, NULL) INTO result FROM pg_catalog.pg_attribute a
     WHERE a.attrelid = 'oblako_rls_probe'::regclass AND a.attname = 'out';
    DROP VIEW oblako_rls_probe;
    -- Redshift casts an integer to boolean, as PostgreSQL does
    IF result NOT IN ('boolean', 'integer') THEN
        RAISE EXCEPTION 'argument of POLICY must be type boolean, not type %', result
            USING ERRCODE = 'datatype_mismatch';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION pg_oblako.rls_create(
    policy text, names text[], types text[], alias text, predicate text)
    RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_oblako.rls_require_admin();
    IF EXISTS (SELECT 1 FROM pg_oblako.rls_policies WHERE name = policy) THEN
        RAISE EXCEPTION 'RLS policy "%" already exists', policy USING ERRCODE = 'duplicate_object';
    END IF;
    PERFORM pg_oblako.rls_check(policy, names, types, alias, predicate);
    -- without AS, Redshift names the alias rls_table
    INSERT INTO pg_oblako.rls_policies VALUES (
        policy, coalesce(alias, 'rls_table'), coalesce(names, '{}'),
        ARRAY(SELECT format_type(t::regtype, NULL) || coalesce(
                  substring(t FROM '\([0-9, ]+\)$'), '') FROM unnest(coalesce(types, '{}')) AS t),
        predicate, current_user, now()::timestamp);
END $$;

CREATE OR REPLACE FUNCTION pg_oblako.rls_alter(policy text, predicate text)
    RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    p pg_oblako.rls_policies;
    rel oid;
BEGIN
    PERFORM pg_oblako.rls_require_admin();
    SELECT * INTO p FROM pg_oblako.rls_policies WHERE name = policy;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'RLS policy "%" does not exist', policy USING ERRCODE = 'undefined_object';
    END IF;
    PERFORM pg_oblako.rls_check(policy, p.att_names, p.att_types, p.alias, predicate);
    UPDATE pg_oblako.rls_policies
       SET predicate = rls_alter.predicate, modified_by = current_user,
           modified_time = now()::timestamp
     WHERE name = policy;
    FOR rel IN SELECT DISTINCT relid FROM pg_oblako.rls_attachments a WHERE a.policy = rls_alter.policy LOOP
        PERFORM pg_oblako.rls_rebuild(rel);
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION pg_oblako.rls_drop(policy text, if_exists boolean, cascade boolean)
    RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    rel oid;
BEGIN
    PERFORM pg_oblako.rls_require_admin();
    IF NOT EXISTS (SELECT 1 FROM pg_oblako.rls_policies WHERE name = policy) THEN
        IF if_exists THEN RETURN; END IF;
        RAISE EXCEPTION 'RLS policy "%" does not exist', policy USING ERRCODE = 'undefined_object';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_oblako.rls_attachments a WHERE a.policy = rls_drop.policy) THEN
        IF NOT cascade THEN
            RAISE EXCEPTION 'cannot drop rls policy % because other objects depend on it', policy
                USING ERRCODE = 'dependent_objects_still_exist',
                      HINT = 'Use DROP ... CASCADE to drop the dependent objects too.';
        END IF;
        FOR rel IN DELETE FROM pg_oblako.rls_attachments a WHERE a.policy = rls_drop.policy RETURNING relid LOOP
            PERFORM pg_oblako.rls_rebuild(rel);
        END LOOP;
    END IF;
    DELETE FROM pg_oblako.rls_policies WHERE name = policy;
END $$;

CREATE OR REPLACE FUNCTION pg_oblako.rls_attach(
    policy text, relations text[], grantees text[], kinds text[])
    RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    p pg_oblako.rls_policies;
    relation text;
    rel oid;
    col text;
    i integer;
BEGIN
    PERFORM pg_oblako.rls_require_admin();
    SELECT * INTO p FROM pg_oblako.rls_policies WHERE name = policy;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'RLS policy "%" does not exist', policy USING ERRCODE = 'undefined_object';
    END IF;
    FOR i IN 1 .. cardinality(grantees) LOOP
        IF kinds[i] <> 'public' AND NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = grantees[i]) THEN
            RAISE EXCEPTION '% "%" does not exist', kinds[i], grantees[i] USING ERRCODE = 'undefined_object';
        END IF;
    END LOOP;
    FOREACH relation IN ARRAY relations LOOP
        rel := pg_oblako.rls_regclass(relation);
        FOREACH col IN ARRAY p.att_names LOOP
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                            WHERE attrelid = rel AND attname = col AND attnum > 0 AND NOT attisdropped) THEN
                RAISE EXCEPTION 'relation "%" has no column "%" matching RLS policy "%"',
                    (SELECT relname FROM pg_catalog.pg_class WHERE oid = rel), col, policy
                    USING ERRCODE = 'undefined_object';
            END IF;
        END LOOP;
        FOR i IN 1 .. cardinality(grantees) LOOP
            INSERT INTO pg_oblako.rls_attachments VALUES (policy, rel, current_user, grantees[i], kinds[i])
                ON CONFLICT DO NOTHING;
        END LOOP;
        PERFORM pg_oblako.rls_rebuild(rel);
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION pg_oblako.rls_detach(
    policy text, relations text[], grantees text[], kinds text[])
    RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    relation text;
    rel oid;
    i integer;
    removed integer;
BEGIN
    PERFORM pg_oblako.rls_require_admin();
    IF NOT EXISTS (SELECT 1 FROM pg_oblako.rls_policies WHERE name = policy) THEN
        RAISE EXCEPTION 'RLS policy "%" does not exist', policy USING ERRCODE = 'undefined_object';
    END IF;
    FOREACH relation IN ARRAY relations LOOP
        rel := pg_oblako.rls_regclass(relation);
        FOR i IN 1 .. cardinality(grantees) LOOP
            DELETE FROM pg_oblako.rls_attachments a
             WHERE a.policy = rls_detach.policy AND a.relid = rel
               AND a.grantee = grantees[i] AND a.grantee_type = kinds[i];
            GET DIAGNOSTICS removed = ROW_COUNT;
            IF removed = 0 THEN
                RAISE EXCEPTION 'RLS policy "%" is not attached to relation "%" for %', policy, relation,
                    CASE kinds[i] WHEN 'public' THEN 'PUBLIC' ELSE format('%s "%s"', kinds[i], grantees[i]) END
                    USING ERRCODE = 'undefined_object';
            END IF;
        END LOOP;
        PERFORM pg_oblako.rls_rebuild(rel);
    END LOOP;
END $$;

-- ALTER TABLE t ROW LEVEL SECURITY { ON | OFF } [ CONJUNCTION TYPE { AND | OR } ]
-- [ FOR DATASHARES ]: FOR DATASHARES changes only the datashare setting. As
-- Redshift does, a table's first plain ON (or OFF) gives the datashare setting
-- the same state; after that the two are set apart.
DROP FUNCTION IF EXISTS pg_oblako.rls_set(text, boolean, text, boolean);
CREATE OR REPLACE FUNCTION pg_oblako.rls_set(
    relation text, turn_on boolean, conj text, for_datashares boolean)
    RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    rel oid;
BEGIN
    PERFORM pg_oblako.rls_require_admin();
    rel := pg_oblako.rls_regclass(relation);
    IF NOT for_datashares THEN
        INSERT INTO pg_oblako.rls_relations VALUES (rel, turn_on, coalesce(conj, 'and'), turn_on, coalesce(conj, 'and'))
            ON CONFLICT DO NOTHING;
    END IF;
    INSERT INTO pg_oblako.rls_relations (relid) VALUES (rel) ON CONFLICT DO NOTHING;
    IF for_datashares THEN
        UPDATE pg_oblako.rls_relations
           SET datashare_on = turn_on,
               datashare_conjunction = coalesce(conj, datashare_conjunction)
         WHERE relid = rel;
    ELSE
        UPDATE pg_oblako.rls_relations
           SET rls_on = turn_on, conjunction = coalesce(conj, conjunction)
         WHERE relid = rel;
        PERFORM pg_oblako.rls_rebuild(rel);
    END IF;
END $$;

-- a dropped table (or schema) takes its attachments and RLS state with it; as
-- the catalog's owner, since any user may drop its own table. Dropping a column
-- an attached policy reads is refused, as on Redshift.
CREATE OR REPLACE FUNCTION pg_oblako.rls_forget_dropped()
    RETURNS event_trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    d record;
BEGIN
    FOR d IN SELECT o.objid, o.address_names FROM pg_event_trigger_dropped_objects() o
              WHERE o.object_type = 'table column' AND o.original LOOP
        IF EXISTS (SELECT 1 FROM pg_oblako.rls_attachments a
                     JOIN pg_oblako.rls_policies p ON p.name = a.policy
                    WHERE a.relid = d.objid AND d.address_names[3] = ANY (p.att_names)) THEN
            RAISE EXCEPTION 'cannot drop table %.% column % because rls policies depend on it',
                d.address_names[1], d.address_names[2], d.address_names[3]
                USING ERRCODE = 'dependent_objects_still_exist',
                      HINT = 'Use DROP or DETACH RLS POLICY to drop or detach dependent rls policies.';
        END IF;
    END LOOP;
    DELETE FROM pg_oblako.rls_attachments a
     WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c WHERE c.oid = a.relid);
    DELETE FROM pg_oblako.rls_relations r
     WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c WHERE c.oid = r.relid);
END $$;

DROP EVENT TRIGGER IF EXISTS oblako_rls_forget_dropped;
CREATE EVENT TRIGGER oblako_rls_forget_dropped ON sql_drop
    EXECUTE FUNCTION pg_oblako.rls_forget_dropped();

-- who sees every row of the RLS views
CREATE OR REPLACE FUNCTION pg_oblako.rls_admin()
    RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT coalesce((SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user), false)
        OR pg_catalog.oblako_has_role('sys:secadmin')
$$;

-- Redshift's JSON text for polatts, built by hand to match its spacing and key order
CREATE OR REPLACE VIEW pg_catalog.svv_rls_policy AS
SELECT current_database()::text AS poldb,
       p.name AS polname,
       p.alias AS polalias,
       '[' || coalesce((SELECT string_agg(format('{"colname":%s,"type":%s}', to_json(n), to_json(t)), ',')
                          FROM unnest(p.att_names, p.att_types) AS u(n, t)), '') || ']' AS polatts,
       p.predicate AS polqual,
       true AS polenabled,
       p.modified_by AS polmodifiedby,
       p.modified_time AS polmodifiedtime
FROM pg_oblako.rls_policies p
WHERE pg_oblako.rls_admin() OR p.modified_by = current_user;

UPDATE pg_oblako.rls_policies SET alias = 'rls_table' WHERE alias IS NULL;

-- the view's column types changed (character(3) to varchar(3), boolean to char(1))
DROP VIEW IF EXISTS pg_catalog.svv_rls_attached_policy, pg_catalog.svv_rls_relation;

CREATE OR REPLACE VIEW pg_catalog.svv_rls_attached_policy AS
SELECT n.nspname::text AS relschema,
       c.relname::text AS relname,
       'table'::text AS relkind,
       a.policy AS polname,
       a.grantor,
       a.grantee,
       a.grantee_type AS granteekind,
       true AS is_pol_on,
       coalesce(r.rls_on, false) AS is_rls_on,
       coalesce(r.conjunction, 'and')::character varying(3) AS rls_conjunction_type
FROM pg_oblako.rls_attachments a
JOIN pg_catalog.pg_class c ON c.oid = a.relid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_oblako.rls_relations r ON r.relid = a.relid
WHERE pg_oblako.rls_admin();

CREATE OR REPLACE VIEW pg_catalog.svv_rls_relation AS
SELECT current_database()::text AS datname,
       n.nspname::text AS relschema,
       c.relname::text AS relname,
       'table'::text AS relkind,
       (CASE WHEN r.rls_on THEN 't' ELSE 'f' END)::character(1) AS is_rls_on,
       (CASE WHEN r.datashare_on THEN 't' ELSE 'f' END)::character(1) AS is_rls_datashare_on,
       r.conjunction::character varying(3) AS rls_conjunction_type,
       r.datashare_conjunction::character varying(3) AS rls_datashare_conjunction_type
FROM pg_oblako.rls_relations r
JOIN pg_catalog.pg_class c ON c.oid = r.relid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE (r.rls_on OR r.datashare_on)
  AND (pg_oblako.rls_admin() OR pg_catalog.pg_has_role(current_user, c.relowner, 'USAGE'));

-- sys:secadmin manages policies: it writes the catalog; the table work runs as
-- the owner (rls_rebuild, rls_regclass)
GRANT SELECT, INSERT, UPDATE, DELETE
    ON pg_oblako.rls_policies, pg_oblako.rls_attachments, pg_oblako.rls_relations
    TO "sys:secadmin";
GRANT SELECT ON pg_oblako.rls_policies, pg_oblako.rls_attachments, pg_oblako.rls_relations TO PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_oblako.rls_rebuild(oid), pg_oblako.rls_regclass(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pg_oblako.rls_rebuild(oid), pg_oblako.rls_regclass(text) TO "sys:secadmin";

GRANT SELECT ON pg_catalog.svv_rls_policy, pg_catalog.svv_rls_attached_policy,
    pg_catalog.svv_rls_relation TO PUBLIC;
GRANT USAGE ON SCHEMA pg_oblako TO PUBLIC;

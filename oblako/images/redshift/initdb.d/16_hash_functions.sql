-- Redshift's hash functions that PostgreSQL lacks: SHA2, SHA1 (and its synonyms
-- SHA and FUNC_SHA1) and CRC32. MD5 needs nothing, as PostgreSQL's md5() already
-- returns Redshift's 32-character hex string.
--
-- Each returns the hash as lowercase hex text, as Redshift does. SHA2 accepts
-- 0 (same as 256), 224, 256, 384 and 512 bits and returns an empty string for any
-- other value. CRC32 is CRC-32C (the Castagnoli polynomial), as Redshift's is,
-- not the zlib CRC-32. SHA1 comes from pgcrypto, installed into pg_oblako so its
-- other functions stay out of the user's schemas.
--
-- Everything is created in pg_catalog, where Redshift keeps its built-in
-- functions. The file is idempotent; entrypoint.sh re-applies it to every
-- database on start, so volumes from before it existed get the functions too.

SET allow_system_table_mods = on;
-- every node creates these itself; Citus must not replay them
SET citus.enable_ddl_propagation = off;

CREATE SCHEMA IF NOT EXISTS pg_oblako;
GRANT USAGE ON SCHEMA pg_oblako TO PUBLIC;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA pg_oblako;

CREATE OR REPLACE FUNCTION pg_catalog.sha2(string text, bits integer)
RETURNS varchar IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE bits
        WHEN 0 THEN encode(sha256(convert_to(string, 'UTF8')), 'hex')
        WHEN 224 THEN encode(sha224(convert_to(string, 'UTF8')), 'hex')
        WHEN 256 THEN encode(sha256(convert_to(string, 'UTF8')), 'hex')
        WHEN 384 THEN encode(sha384(convert_to(string, 'UTF8')), 'hex')
        WHEN 512 THEN encode(sha512(convert_to(string, 'UTF8')), 'hex')
        ELSE ''
    END;
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION pg_catalog.sha1(string text)
RETURNS varchar IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT encode(pg_oblako.digest(convert_to(string, 'UTF8'), 'sha1'), 'hex');
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION pg_catalog.sha(string text)
RETURNS varchar IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT pg_catalog.sha1(string);
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION pg_catalog.func_sha1(string text)
RETURNS varchar IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT pg_catalog.sha1(string);
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION pg_catalog.crc32(string text)
RETURNS varchar IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
    data bytea := convert_to(string, 'UTF8');
    crc bigint := 4294967295;
BEGIN
    FOR i IN 0 .. length(data) - 1 LOOP
        crc := crc # get_byte(data, i);
        FOR j IN 1 .. 8 LOOP
            IF crc & 1 = 1 THEN
                crc := (crc >> 1) # 2197175160;  -- 0x82F63B78, CRC-32C reflected
            ELSE
                crc := crc >> 1;
            END IF;
        END LOOP;
    END LOOP;
    RETURN lpad(to_hex(crc # 4294967295), 8, '0');
END;
$$ LANGUAGE plpgsql;

-- back to the session defaults, for whoever runs this file next in the session
RESET allow_system_table_mods;
RESET citus.enable_ddl_propagation;

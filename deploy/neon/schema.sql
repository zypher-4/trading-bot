-- Run once as the owner of a dedicated Neon Free database, never in Actions.
-- This file contains no passwords. Set the LOGIN password privately afterward.
BEGIN;
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'paper_runner') THEN
    CREATE ROLE paper_runner LOGIN NOINHERIT;
  END IF;
  IF EXISTS (SELECT FROM pg_catalog.pg_roles r WHERE r.rolname='paper_runner'
      AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls))
     OR EXISTS (SELECT FROM pg_catalog.pg_roles r WHERE r.rolname='neon_superuser'
                AND pg_catalog.pg_has_role('paper_runner',r.oid,'MEMBER')) THEN
    RAISE EXCEPTION 'Runtime role must not have elevated privileges';
  END IF;
END $$;
CREATE SCHEMA IF NOT EXISTS paper_runtime;
REVOKE ALL ON SCHEMA paper_runtime FROM PUBLIC;
CREATE TABLE IF NOT EXISTS paper_runtime.streams (
  stream text PRIMARY KEY CHECK (stream IN ('trial','verification','storage-test')),
  start_day date NOT NULL,
  head_version bigint NOT NULL DEFAULT 0 CHECK (head_version >= 0)
);
CREATE TABLE IF NOT EXISTS paper_runtime.snapshot_versions (
  stream text NOT NULL REFERENCES paper_runtime.streams(stream),
  version bigint NOT NULL,
  payload bytea NOT NULL CHECK (octet_length(payload) BETWEEN 1 AND 1048576),
  digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
  raw_digest text NOT NULL CHECK (raw_digest ~ '^[0-9a-f]{64}$'),
  report_markdown text CHECK (octet_length(report_markdown) <= 262144),
  heartbeat jsonb CHECK (octet_length(heartbeat::text) <= 65536),
  saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY(stream,version)
);
CREATE OR REPLACE FUNCTION paper_runtime.put_snapshot(
  p_stream text,p_start date,p_expected bigint,p_payload bytea,p_digest text,p_raw_digest text,
  p_report text,p_heartbeat jsonb
) RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE old_version bigint; actual_start date; next_version bigint;
BEGIN
  IF p_expected IS NULL OR p_start IS NULL OR p_stream IS NULL OR p_payload IS NULL
     OR p_digest IS NULL OR p_raw_digest IS NULL
     OR p_expected < 0 OR p_stream NOT IN ('trial','verification','storage-test') THEN
    RAISE EXCEPTION 'Invalid stream or version';
  END IF;
  -- Only an explicit expected=0 initialization can create a stream. Never reset one.
  IF p_expected=0 THEN
    INSERT INTO paper_runtime.streams(stream,start_day) VALUES(p_stream,p_start)
      ON CONFLICT DO NOTHING;
  END IF;
  SELECT head_version,start_day INTO old_version,actual_start
    FROM paper_runtime.streams WHERE stream=p_stream FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Snapshot stream not initialized'; END IF;
  IF actual_start<>p_start THEN RAISE EXCEPTION 'Persisted start changed'; END IF;
  IF old_version<>p_expected THEN
    RAISE EXCEPTION USING ERRCODE='40001', MESSAGE='Stale snapshot writer';
  END IF;
  IF encode(sha256(p_payload),'hex')<>p_digest THEN RAISE EXCEPTION 'Invalid snapshot checksum'; END IF;
  next_version:=old_version+1;
  INSERT INTO paper_runtime.snapshot_versions(stream,version,payload,digest,raw_digest,report_markdown,heartbeat)
    VALUES(p_stream,next_version,p_payload,p_digest,p_raw_digest,p_report,p_heartbeat);
  UPDATE paper_runtime.streams SET head_version=next_version WHERE stream=p_stream;
  -- A rolling 64 immutable versions per stream. Latest SQLite retains the full trial ledger.
  DELETE FROM paper_runtime.snapshot_versions WHERE stream=p_stream AND version<=next_version-64;
  RETURN next_version;
END $$;
CREATE OR REPLACE FUNCTION paper_runtime.read_snapshot(p_stream text)
RETURNS TABLE(version bigint,start_day date,payload bytea,digest text,raw_digest text,
              report_markdown text,heartbeat jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
  SELECT v.version,s.start_day,v.payload,v.digest,v.raw_digest,v.report_markdown,v.heartbeat
  FROM paper_runtime.streams s JOIN paper_runtime.snapshot_versions v
    ON v.stream=s.stream AND v.version=s.head_version WHERE s.stream=p_stream
$$;
CREATE OR REPLACE VIEW paper_runtime.final_reports AS
  SELECT v.stream,v.version,v.saved_at,v.report_markdown
  FROM paper_runtime.snapshot_versions v JOIN paper_runtime.streams s
    ON s.stream=v.stream AND s.head_version=v.version WHERE v.report_markdown IS NOT NULL;
REVOKE ALL ON ALL TABLES IN SCHEMA paper_runtime FROM PUBLIC,paper_runner;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA paper_runtime FROM PUBLIC,paper_runner;
GRANT USAGE ON SCHEMA paper_runtime TO paper_runner;
GRANT EXECUTE ON FUNCTION paper_runtime.put_snapshot(text,date,bigint,bytea,text,text,text,jsonb) TO paper_runner;
GRANT EXECUTE ON FUNCTION paper_runtime.read_snapshot(text) TO paper_runner;
GRANT SELECT ON paper_runtime.final_reports TO paper_runner;
ALTER ROLE paper_runner SET statement_timeout='15s';
ALTER ROLE paper_runner SET lock_timeout='5s';
ALTER ROLE paper_runner SET idle_in_transaction_session_timeout='15s';
COMMIT;

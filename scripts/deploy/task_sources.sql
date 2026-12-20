\set ON_ERROR_STOP on
-- PostgreSQL maintenance only. Stop writers before downgrading and run with
-- psql -v expand=1 -v apply=1 -f scripts/deploy/task_sources.sql to restore direct edges.
-- Compact with -v apply=1 alone. Omit the apply variable for a dry run in either direction.
BEGIN;
SET LOCAL lock_timeout = '5s';
LOCK TABLE content_provenance_refs IN SHARE ROW EXCLUSIVE MODE;

CREATE TEMP VIEW expanded AS
SELECT r.owner_type, r.owner_id, coalesce(m.source_type, r.source_type) AS source_type,
       coalesce(m.source_id, r.source_id) AS source_id, r.created_at
FROM content_provenance_refs r
LEFT JOIN content_provenance_refs m ON r.source_type = 'task_source_set'
    AND m.owner_type = 'task_source_set' AND m.owner_id = r.source_id
WHERE r.owner_type <> 'task_source_set';

CREATE TEMP TABLE original ON COMMIT DROP AS
SELECT owner_type, owner_id, source_type, source_id FROM expanded;
SELECT count(*) AS rows_before FROM content_provenance_refs;

\if :{?expand}
INSERT INTO content_provenance_refs (id, owner_type, owner_id, source_type, source_id, created_at)
SELECT gen_random_uuid(), r.owner_type, r.owner_id, m.source_type, m.source_id, r.created_at
FROM content_provenance_refs r JOIN content_provenance_refs m ON m.owner_id = r.source_id
WHERE r.source_type = 'task_source_set' AND m.owner_type = 'task_source_set'
ON CONFLICT DO NOTHING;
DELETE FROM content_provenance_refs WHERE 'task_source_set' IN (owner_type, source_type);
\else
-- Canonical ASCII tuple array, matching durable_sources.share_sources.
CREATE TEMP TABLE pointers ON COMMIT DROP AS
WITH bundles AS (
    SELECT owner_type, owner_id, min(created_at) AS created_at,
        left(encode(sha256(convert_to('[' || string_agg(
            replace(json_build_array(source_type,source_id)::text, ', ', ','), ',' ORDER BY source_type COLLATE "C", source_id COLLATE "C"
        ) || ']', 'UTF8')), 'hex'), 36) AS key
    FROM content_provenance_refs
    WHERE owner_type IN ('agent_task_event','agent_run','agent_action','agent_task_checkpoint','task_artifact','task_evidence')
    GROUP BY owner_type, owner_id
    HAVING count(*) > 1 AND bool_and(source_type IN ('event','turn_record','memory_record')
                                      AND source_id ~ '^[A-Za-z0-9_.:-]+$')
)
SELECT * FROM bundles WHERE key IN (SELECT key FROM bundles GROUP BY key HAVING count(*) > 1);

INSERT INTO content_provenance_refs (id, owner_type, owner_id, source_type, source_id, created_at)
SELECT gen_random_uuid(), 'task_source_set', p.key, r.source_type, r.source_id, min(r.created_at)
FROM content_provenance_refs r JOIN pointers p USING (owner_type, owner_id)
GROUP BY p.key, r.source_type, r.source_id
ON CONFLICT DO NOTHING;
DELETE FROM content_provenance_refs r USING pointers p
WHERE r.owner_type = p.owner_type AND r.owner_id = p.owner_id;
INSERT INTO content_provenance_refs (id, owner_type, owner_id, source_type, source_id, created_at)
SELECT gen_random_uuid(), owner_type, owner_id, 'task_source_set', key, created_at FROM pointers;
\endif

CREATE TEMP TABLE restored ON COMMIT DROP AS
SELECT owner_type, owner_id, source_type, source_id FROM expanded;
DO $$
BEGIN
    IF EXISTS ((TABLE original EXCEPT ALL TABLE restored) UNION ALL (TABLE restored EXCEPT ALL TABLE original)) THEN
        RAISE EXCEPTION 'Provenance changed';
    END IF;
END $$;
SELECT count(*) AS rows_after FROM content_provenance_refs;
DROP VIEW expanded;
\if :{?apply}
COMMIT;
\else
ROLLBACK;
\endif

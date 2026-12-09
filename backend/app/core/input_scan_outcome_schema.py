"""任务结算事实与失效序号同事务提交。"""

from sqlalchemy import text


def install_outcome_capture(conn):
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_tasks_input_parent
        ON tasks ((task_metadata->>'parent_task_id'))
    """))
    conn.execute(text("""
        CREATE OR REPLACE FUNCTION input_scan_invalidate_outcomes() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            before_task text;
            after_task text;
            before_parent text;
            after_parent text;
            before_scan text;
            after_scan text;
        BEGIN
            IF TG_TABLE_NAME = 'input_scan_candidates' THEN
                IF TG_OP <> 'INSERT' AND OLD.task_id IS NOT NULL THEN before_scan := OLD.scan_id; END IF;
                IF TG_OP <> 'DELETE' AND NEW.task_id IS NOT NULL THEN after_scan := NEW.scan_id; END IF;
                IF before_scan IS NULL AND after_scan IS NULL THEN RETURN NULL; END IF;
            ELSIF TG_TABLE_NAME = 'tasks' THEN
                IF TG_OP <> 'INSERT' THEN
                    before_task := OLD.id;
                    before_parent := OLD.task_metadata->>'parent_task_id';
                    before_scan := OLD.task_metadata->>'scan_id';
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    after_task := NEW.id;
                    after_parent := NEW.task_metadata->>'parent_task_id';
                    after_scan := NEW.task_metadata->>'scan_id';
                END IF;
            ELSE
                IF TG_OP <> 'INSERT' THEN before_task := OLD.task_id; END IF;
                IF TG_OP <> 'DELETE' THEN after_task := NEW.task_id; END IF;
                IF before_task IS NULL AND after_task IS NULL THEN RETURN NULL; END IF;
            END IF;

            WITH RECURSIVE ancestors(id) AS (
                SELECT id FROM unnest(ARRAY[before_task, after_task, before_parent, after_parent]) AS seed(id)
                WHERE id IS NOT NULL
                UNION
                SELECT t.task_metadata->>'parent_task_id' FROM tasks t JOIN ancestors a ON a.id=t.id
                WHERE t.task_metadata->>'parent_task_id' IS NOT NULL
            ), affected(scan_id) AS (
                SELECT before_scan UNION SELECT after_scan
                UNION SELECT c.scan_id FROM ancestors a JOIN input_scan_candidates c ON c.task_id=a.id
            )
            INSERT INTO input_scan_outcome_states (scan_id, version)
            SELECT r.id, 1 FROM affected a JOIN input_scan_runs r ON r.id=a.scan_id ORDER BY r.id
            ON CONFLICT (scan_id) DO UPDATE SET version=input_scan_outcome_states.version+1;
            RETURN NULL;
        END $$
    """))
    triggers = {
        "tasks": (
            "status, task_metadata",
            "OLD.status IS DISTINCT FROM NEW.status OR "
            "(OLD.task_metadata->>'parent_task_id') IS DISTINCT FROM (NEW.task_metadata->>'parent_task_id') OR "
            "(OLD.task_metadata->>'scan_id') IS DISTINCT FROM (NEW.task_metadata->>'scan_id') OR "
            "(OLD.task_metadata->'multi_rj_dispatch_failures') IS DISTINCT FROM "
            "(NEW.task_metadata->'multi_rj_dispatch_failures')",
        ),
        "input_scan_candidates": ("scan_id, task_id", "(OLD.scan_id, OLD.task_id) IS DISTINCT FROM (NEW.scan_id, NEW.task_id)"),
        "conflict_works": ("task_id, status", "(OLD.task_id, OLD.status) IS DISTINCT FROM (NEW.task_id, NEW.status)"),
        "deferred_archive_jobs": ("task_id, status", "(OLD.task_id, OLD.status) IS DISTINCT FROM (NEW.task_id, NEW.status)"),
    }
    for table, (columns, condition) in triggers.items():
        for suffix, event in (
            ("write", "INSERT OR DELETE"), ("update", f"UPDATE OF {columns}"),
        ):
            name = f"input_scan_outcome_{suffix}"
            when = f"WHEN ({condition})" if suffix == "update" else ""
            conn.execute(text(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgname='{name}' AND tgrelid='{table}'::regclass) THEN
                        CREATE TRIGGER {name} AFTER {event} ON {table}
                        FOR EACH ROW {when} EXECUTE FUNCTION input_scan_invalidate_outcomes();
                    END IF;
                END $$
            """))

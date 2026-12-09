"""发布代际退出保留窗口时登记清理键。"""

from sqlalchemy import text


def install_retirement_capture(conn):
    conn.execute(text("""
        CREATE OR REPLACE FUNCTION circle_completion_capture_retirement() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            keep_active text;
            keep_previous text;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                keep_active := NEW.active_generation;
                keep_previous := NEW.previous_snapshot->>'generation';
            END IF;
            INSERT INTO circle_completion_retired_generations (circle_id, generation)
            SELECT OLD.circle_id, generation
            FROM unnest(ARRAY[OLD.active_generation, OLD.previous_snapshot->>'generation']) AS g(generation)
            WHERE generation IS NOT NULL
              AND generation IS DISTINCT FROM keep_active AND generation IS DISTINCT FROM keep_previous
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END $$
    """))
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgname='circle_completion_capture_retirement'
                           AND tgrelid='circle_completion_heads'::regclass) THEN
                CREATE TRIGGER circle_completion_capture_retirement
                    AFTER UPDATE OF active_generation, previous_snapshot OR DELETE ON circle_completion_heads
                    FOR EACH ROW EXECUTE FUNCTION circle_completion_capture_retirement();
                INSERT INTO circle_completion_retired_generations (circle_id, generation)
                SELECT DISTINCT w.circle_id, w.generation FROM circle_completion_work_states w
                LEFT JOIN circle_completion_heads h USING (circle_id)
                WHERE w.generation IS DISTINCT FROM h.active_generation
                  AND w.generation IS DISTINCT FROM h.previous_snapshot->>'generation'
                ON CONFLICT DO NOTHING;
            END IF;
        END $$
    """))

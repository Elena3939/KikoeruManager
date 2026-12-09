"""登记社团退休代际和输入扫描任务结算版本。"""

from alembic import op

revision = "20261203_0002_read_workload"
down_revision = "20261201_0001_index_scope"
branch_labels = None
depends_on = None


def upgrade():
    from app.core.circle_completion_retirement import install_retirement_capture
    from app.core.input_scan_outcome_schema import install_outcome_capture
    from app.models.database import CircleCompletionRetiredGeneration, InputScanOutcomeState

    conn = op.get_bind()
    CircleCompletionRetiredGeneration.__table__.create(conn, checkfirst=True)
    InputScanOutcomeState.__table__.create(conn, checkfirst=True)
    install_retirement_capture(conn)
    install_outcome_capture(conn)


def downgrade():
    for table in ("tasks", "input_scan_candidates", "conflict_works", "deferred_archive_jobs"):
        op.execute(f"DROP TRIGGER IF EXISTS input_scan_outcome_update ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS input_scan_outcome_write ON {table}")
    op.execute("DROP FUNCTION IF EXISTS input_scan_invalidate_outcomes()")
    op.execute("DROP INDEX IF EXISTS ix_tasks_input_parent")
    op.execute("DROP TRIGGER IF EXISTS circle_completion_capture_retirement ON circle_completion_heads")
    op.execute("DROP FUNCTION IF EXISTS circle_completion_capture_retirement()")
    op.drop_table("input_scan_outcome_states")
    op.drop_table("circle_completion_retired_generations")

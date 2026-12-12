"""解压历史的任务身份、批次统计和耗时口径回归。"""
from datetime import datetime

import pytest

from app.api import routes
from app.core.activity_log_aggregator import merge_activity_rows_from_dicts
from app.core.activity_log_lite import build_lite_item
from app.core.activity_log_batch_list import list_batch_lite
from app.core.activity_log_rollup_service import ActivityLogRollupService
from app.models.database import ActivityLog
from app.core.activity_log_outcomes import project_related_events, is_duplicate_result


def _row(log_id, task_id, *, action="task_finished", status="success", at="2026-10-19T10:10:00", **detail):
    return dict(id=log_id, task_id=task_id, category="auto_import", action=action,
                status=status, summary="完成，耗时 60 秒", created_at=at,
                source_path=f"/archives/{task_id}.zip", batch_id="batch-1",
                session_key="session-12345678", parent_id=None,
                detail={"batch_id": "batch-1", "session_id": "session-12345678", **detail})


def _batch(**detail):
    return _row("parent", "batch-1", action="batch_start", at="2026-10-19T10:00:00",
                created_count=2, archive_count=2, **detail)


def _save(db, rows):
    for row in rows:
        payload = dict(row)
        payload["created_at"] = datetime.fromisoformat(payload["created_at"])
        db.add(ActivityLog(**payload))
    db.flush()


def test_retry_updates_parent_time_and_status_across_pages(db_session):
    parent = _batch()
    parent["detail"]["created_count"] = 1
    parent["detail"]["archive_count"] = 1
    other = _row("other", "other", at="2026-10-19T11:00:00")
    other.update(category="pipeline_rename", batch_id=None, detail={})
    _save(db_session, [
        parent, _row("failure", "task-1", status="failed"),
        other, _row("retry", "task-1", at="2026-10-20T12:00:00"),
    ])
    first = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=1)["items"][0]
    second = list_batch_lite(db_session, db_session.query(ActivityLog), page=2, limit=1)["items"][0]
    assert first["id"] == "parent"
    assert first["status"] == "success"
    assert first["created_at"] == datetime(2026, 10, 19, 10)
    assert first["latest_activity_at"] == "2026-10-20T12:00:00"
    assert second["id"] == "other"
    assert second["latest_activity_at"] == "2026-10-19T11:00:00"
    detail = routes.get_activity_log_detail("parent", db=db_session)["row"]
    assert detail["status"] == first["status"]
    assert detail["latest_activity_at"] == first["latest_activity_at"]


def test_search_uses_latest_result_time_without_side_events(db_session):
    _save(db_session, [
        _batch(), _row("old", "task-1", status="failed"),
        _row("retry", "task-1", at="2026-10-20T12:00:00"),
        _row("side", "task-1", action="archive_queued", at="2026-10-21T12:00:00"),
    ])
    result = list_batch_lite(
        db_session, db_session.query(ActivityLog).filter(ActivityLog.id == "old"),
        page=1, limit=1, searching=True,
    )
    assert result["items"][0]["latest_activity_at"] == "2026-10-20T12:00:00"


def test_conflict_retry_projection_updates_original_and_new_batch(db_session):
    from app.core.conflict_retry_activity import sync_retry_parent

    parent = _batch(schema_version=2, scan_id="scan", producer_closed=True,
                    scan_closed=True, execution_status="failed")
    parent["detail"]["created_count"] = 1
    retry_parent = _row("retry-parent", "retry-batch", action="batch_start",
                        mode="conflict_retry_batch", created_count=1, requested_count=1)
    retry_parent.update(batch_id="retry-batch")
    retry_parent["detail"].update(batch_id="retry-batch", session_id="retry-batch")
    result = _row("retry-result", "new-task", at="2026-10-20T12:00:00",
                  mode="conflict_retry_item")
    result.update(batch_id="retry-batch")
    result["detail"].update(batch_id="retry-batch", session_id="retry-batch")
    projection = _row("projection", "task-1", at="2026-10-20T12:00:00", retry_projection=True)
    _save(db_session, [parent, _row("failure", "task-1", status="failed"),
                       retry_parent, result, projection])
    sync_retry_parent(db_session, [projection])
    db_session.flush()
    actual_parent = db_session.query(ActivityLog).filter_by(id="parent").one()
    assert actual_parent.status == "success"
    assert actual_parent.detail["execution_status"] == "success"
    items = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20, status="success")["items"]
    assert {item["id"] for item in items} == {"parent", "retry-parent"}
    for item in items:
        assert item["child_total_count"] == 1
        detail = routes.get_activity_log_detail(item["id"], db=db_session)["row"]
        assert detail["status"] == item["status"]


def test_retry_submission_failure_matches_sql_filter(db_session):
    parent = _batch(mode="conflict_retry_batch", submission_failed_count=1)
    parent["detail"]["created_count"] = 1
    _save(db_session, [parent, _row("success", "task-1")])
    result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20, status="partial_success")
    assert result["total"] == 1
    assert result["items"][0]["status"] == "partial_success"
    assert "提交失败 1 个" in result["items"][0]["summary"]


def test_duplicate_exclusion_is_not_a_failed_or_unfinished_archive():
    duplicate = _row("duplicate", "task-2", status="waiting")
    duplicate["summary"] = "重复作品，请在问题作品页面处理"
    parent = merge_activity_rows_from_dicts([_batch(), _row("ok", "task-1"), duplicate])[0]
    assert parent["status"] == "success"
    assert parent["outcome_label"] == "含重复排除"
    assert parent["detail"]["extract_completed_count"] == 1
    assert parent["detail"]["duplicate_child_count"] == 1
    assert parent["detail"]["failed_child_count"] == 0
    assert "重复排除 1 个" in parent["summary"]
    assert build_lite_item(parent)["outcome_label"] == "含重复排除"


def test_real_failure_takes_priority_over_duplicate_evidence():
    duplicate = _row("duplicate", "task-2", status="partial_success",
                     source_mode="linked_translation_archive_existing_subtitle_conflict")
    failed = _row("failed", "task-1", status="failed", business_outcome="duplicate")
    failed["summary"] = "重复作品重新解压失败"
    parent = merge_activity_rows_from_dicts([_batch(), failed, duplicate])[0]
    assert parent["status"] == "partial_success"
    assert parent["detail"]["duplicate_child_count"] == 1
    assert parent["detail"]["failed_child_count"] == 1
    assert parent["outcome_label"] == "部分解压成功，含重复排除"
    assert not is_duplicate_result(failed)


def test_generic_problem_marker_does_not_imply_duplicate():
    row = _row("problem", "task-1", status="partial_success", linked_subtitle_problem={"handled": True})
    row["summary"] = "已加入问题作品列表"
    assert not is_duplicate_result(row)


def test_extract_failures_awaiting_manual_are_failed_in_batch_and_filters(db_session):
    rows = [_batch()]
    for index in range(2):
        row = _row(f"failed-{index}", f"task-{index}", status="waiting")
        row["summary"] = "解压失败，已加入问题作品列表"
        rows.append(row)
        lite = build_lite_item(dict(row))
        assert lite["result_status"] == "failed"
        assert lite["outcome_label"] == "失败"
    _save(db_session, rows)
    result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20, status="failed")
    assert result["total"] == 1
    item = result["items"][0]
    assert item["result_status"] == "failed"
    assert item["child_failed_count"] == 2
    assert "失败 2 个" in item["summary"]
    assert list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20, status="incomplete")["total"] == 0
    detail = routes.get_activity_log_detail("parent", db=db_session)["row"]
    assert detail["result_status"] == "failed"
    groups = {group["key"]: group["count"] for group in detail["detail"]["related_event_groups"]}
    assert groups["failed"] == 2
    assert "pending" not in groups


def test_waiting_failure_mixed_with_duplicate_is_partial_success():
    failed = _row("failed", "task-1", status="waiting", business_outcome="failed")
    duplicate = _row("duplicate", "task-2", status="waiting")
    duplicate["summary"] = "重复作品，请在问题作品页面处理"
    parent = merge_activity_rows_from_dicts([_batch(), failed, duplicate])[0]
    assert parent["result_status"] == "partial_success"
    assert parent["detail"]["failed_child_count"] == 1
    assert parent["detail"]["duplicate_child_count"] == 1


def test_waiting_manual_without_failure_evidence_remains_pending():
    row = _row("pending", "task-1", status="waiting")
    row["summary"] = "已加入问题作品列表"
    assert build_lite_item(row)["result_status"] == "waiting"
    assert build_lite_item(row)["outcome"] == "pending"


def test_subtitle_handoff_is_separate_from_completed_imports():
    pending = _row("pending", "task-2", source_mode="linked_translation_archive_pending")
    parent = merge_activity_rows_from_dicts([_batch(), _row("ok", "task-1"), pending])[0]
    assert parent["status"] == "success"
    assert parent["detail"]["extract_completed_count"] == 1
    assert parent["detail"]["subtitle_pending_count"] == 1
    assert "待字幕补配 1 个" in parent["summary"]
    project_related_events(parent)
    groups = {group["key"]: group["count"] for group in parent["detail"]["related_event_groups"]}
    assert groups["pending"] == groups["subtitle"] == 1
    assert build_lite_item(pending)["outcome_label"] == "待字幕补配"


def test_resolved_duplicate_is_not_still_classified_as_waiting_duplicate():
    row = _row("resolved", "task-1", business_outcome="duplicate", conflict_resolution_action="KEEP_NEW")
    row["summary"] = "重复作品已保留新版"
    assert not is_duplicate_result(row)


def test_related_filters_are_backend_classified_without_copying_payload():
    duplicate = _row("duplicate", "task-2", status="partial_success",
                     source_mode="linked_translation_archive_existing_subtitle_conflict")
    subtitle = dict(id="subtitle", category="subtitle_import", status="success", detail={})
    failed = _row("failed", "task-3", status="failed")
    duplicate["detail"]["child_rows"] = [subtitle]
    parent = {"id": "root", "detail": {"child_rows": [duplicate, failed]}}
    project_related_events(parent)
    groups = {group["key"]: group for group in parent["detail"]["related_event_groups"]}
    assert groups["all"]["count"] == 3
    assert groups["duplicate"]["count"] == 1
    assert groups["failed"]["count"] == 1
    assert groups["success"]["count"] == 1
    assert groups["subtitle"]["count"] == 2
    node = parent
    for key in groups["duplicate"]["paths"][0]:
        node = node[key]
    assert node is duplicate
    assert node["outcome_label"] == "重复待处理"


def test_duplicate_batch_sql_filter_matches_list_and_detail(db_session):
    rows = [_batch(), _row("one", "task-1"),
            _row("two", "task-2", status="partial_success",
                 source_mode="linked_translation_archive_existing_subtitle_conflict")]
    _save(db_session, rows)
    result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20, status="success")
    assert result["total"] == 1
    item = result["items"][0]
    assert item["outcome_label"] == "含重复排除"
    assert item["detail"]["duplicate_child_count"] == 1
    assert list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20, status="partial_success")["total"] == 0
    detail = routes.get_activity_log_detail("parent", db=db_session)["row"]
    assert detail["result_status"] == item["result_status"]
    assert detail["outcome_label"] == item["outcome_label"]
    groups = {group["key"]: group["count"] for group in detail["detail"]["related_event_groups"]}
    assert groups["duplicate"] == groups["success"] == 1


def test_parallel_batch_uses_wall_clock_and_ignores_side_events_and_duplicate_results():
    rows = [_batch(),
            _row("failed", "task-1", status="failed", at="2026-10-19T10:05:00", archive_size_bytes=100),
            _row("ok", "task-1", archive_size_bytes=100, extract_output_bytes=200, duration_ms=60000),
            _row("other", "task-2", archive_size_bytes=300, extract_output_bytes=400, duration_ms=120000),
            _row("queue", "task-1", action="archive_queued", archive_size_bytes=100)]
    parent = next(row for row in merge_activity_rows_from_dicts(rows) if row["id"] == "parent")
    detail = parent["detail"]
    assert detail["result_task_count"] == 2
    assert detail["extract_completed_count"] == 2
    assert detail["failed_child_count"] == 0
    assert detail["aggregate_archive_size_bytes"] == 400
    assert detail["aggregate_extract_output_bytes"] == 600
    assert detail["batch_duration_ms"] == 120000
    assert {row["id"] for row in detail["child_rows"]} == {"failed", "ok", "other"}


def test_synthetic_batch_infers_start_from_finish_minus_duration():
    rows = [_row("one", "task-1", duration_ms=120000),
            _row("two", "task-2", at="2026-10-19T10:11:00", duration_ms=60000)]
    parent = merge_activity_rows_from_dicts(rows)[0]
    assert parent["detail"]["batch_duration_ms"] == 180000


def test_batch_duration_includes_failed_attempts_and_excludes_manual_wait(db_session):
    rows = [
        _batch(),
        _row("failure", "task-1", status="failed", at="2026-10-19T10:02:00",
             task_started_at="2026-10-19T10:00:00", duration_ms=120000),
        _row("parallel", "task-2", at="2026-10-19T10:03:00", duration_ms=120000),
        _row("queued", "task-1", action="task_finished_incomplete", status="incomplete",
             at="2026-10-19T12:00:00", task_started_at="2026-10-19T10:00:00"),
        _row("retry", "task-1", at="2026-10-19T12:01:00", retry_projection=True,
             task_started_at="2026-10-19T10:00:00", duration_ms=60000),
    ]
    parent = next(row for row in merge_activity_rows_from_dicts(rows) if row["id"] == "parent")
    assert parent["detail"]["batch_duration_ms"] == 240000
    assert "耗时 4 分 0 秒" in parent["summary"]
    _save(db_session, rows)
    listing = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=20)
    listed = next(item for item in listing["items"] if item["id"] == "parent")
    detail = routes.get_activity_log_detail("parent", db=db_session)["row"]
    assert listed["detail"]["batch_duration_ms"] == detail["detail"]["batch_duration_ms"] == 240000


def test_batch_duration_uses_boundaries_when_legacy_duration_is_missing():
    rows = [_batch(), _row("one", "task-1", task_started_at="2026-10-19T10:09:00"),
            _row("two", "task-2", duration_ms=0)]
    parent = next(row for row in merge_activity_rows_from_dicts(rows) if row["id"] == "parent")
    assert parent["detail"]["batch_duration_ms"] == 60000


def test_batch_with_unfinished_tasks_stays_incomplete():
    parent = merge_activity_rows_from_dicts([_batch(), _row("one", "task-1")])[0]
    assert parent["status"] == "incomplete"
    assert merge_activity_rows_from_dicts([_batch()])[0]["status"] == "incomplete"


def test_single_archive_detail_and_children_do_not_expand_siblings(db_session):
    _save(db_session, [_batch(), _row("one", "task-1"), _row("two", "task-2"),
                       _row("queue", "task-1", action="archive_queued")])
    item = routes.get_activity_log_detail("one", db=db_session)["row"]
    assert item["id"] == "one"
    assert "child_total_count" not in item
    assert "解压耗时未记录" in item["summary"]
    assert not item.get("detail", {}).get("child_rows")
    assert routes.get_activity_log_children("one", db=db_session)["items"] == []
    batch = routes.get_activity_log_detail("parent", db=db_session)["row"]
    assert {row["id"] for row in batch["detail"]["child_rows"]} == {"one", "two"}
    assert batch["child_success_count"] == 2


def test_import_lite_ignores_stale_event_rollup_and_matches_detail(db_session):
    _save(db_session, [_batch(), _row("one", "task-1", status="failed"),
                       _row("queue", "task-1", action="archive_queued")])
    item = build_lite_item(_batch())
    routes._enrich_lite_items_with_batch_summary([item], db_session)
    assert item["child_total_count"] == 1
    assert item["child_failed_count"] == 1
    assert item["child_success_count"] == 0
    assert item["status"] == routes.get_activity_log_detail("parent", db=db_session)["row"]["status"]


def test_explicit_different_batch_cannot_be_absorbed_by_manifest():
    parent = _batch(created_tasks=[{"task_id": "task-1"}])
    other = _row("one", "task-1")
    other["batch_id"] = other["detail"]["batch_id"] = "other-batch"
    rows = merge_activity_rows_from_dicts([parent, other])
    assert not next(row for row in rows if row["id"] == "parent").get("detail", {}).get("child_rows")


def test_persisted_rollup_counts_latest_task_results(db_session):
    _save(db_session, [_batch(),
                      _row("old", "task-1", status="failed", at="2026-10-19T10:05:00"),
                      _row("one", "task-1"), _row("two", "task-2"),
                      _row("queue", "task-1", action="archive_queued")])
    rollup = ActivityLogRollupService().rebuild_one(db_session, rollup_type="batch", group_value="batch-1")
    assert rollup.parent_log_id == "parent"
    assert rollup.child_count == 2
    assert rollup.success_count == 2
    assert rollup.failed_count == 0


def test_multi_rj_archive_keeps_identity_summary_and_real_children(db_session):
    parent = _row("package", "package-task", multi_rj_subtask_count=2)
    parent["batch_id"] = parent["detail"]["batch_id"] = "package-task"
    children = [_row("child-one", "child-task-1"), _row("child-two", "child-task-2")]
    for child in children:
        child["category"] = "process_existing"
        child["batch_id"] = child["detail"]["batch_id"] = "package-task"
        child["detail"].update(parent_task_id="package-task", source_action="multi_rj_extract_subtask")
    _save(db_session, [parent, *children, _row("unrelated", "other-task")])
    item = routes.get_activity_log_detail("package", db=db_session)["row"]
    assert item["id"] == "package"
    assert item["summary"] == "完成，解压耗时未记录"
    assert {row["id"] for row in item["detail"]["child_rows"]} == {"child-one", "child-two"}


def test_lite_pages_batches_instead_of_packages_and_returns_aggregate_chips(db_session):
    other = _row("third", "task-3", at="2026-10-19T11:00:00", archive_size_bytes=1024)
    other["batch_id"] = other["detail"]["batch_id"] = "batch-2"
    _save(db_session, [_batch(), _row("one", "task-1", archive_size_bytes=1024),
                      _row("two", "task-2", archive_size_bytes=2048), other])
    query = db_session.query(ActivityLog)
    first = list_batch_lite(db_session, query, page=1, limit=1)
    second = list_batch_lite(db_session, query, page=2, limit=1)
    assert first["total"] == second["total"] == 2
    assert first["items"][0]["id"] == "synthetic-import-batch:auto_import:batch-2"
    item = second["items"][0]
    assert item["id"] == "parent"
    assert item["detail"]["aggregate_archive_size_bytes"] == 3072
    assert item["child_total_count"] == 2
    assert {chip["label"]: chip["value"] for chip in item["chips"]}["压缩包总大小"] == "3.0 KB"
    assert not item["source_path"] and not item["rjcode"]
    assert "child_rows" not in item["detail"]


def test_search_hit_on_package_returns_whole_batch_not_partial_statistics(db_session):
    _save(db_session, [_batch(), _row("one", "task-1", archive_size_bytes=100),
                      _row("two", "task-2", archive_size_bytes=300)])
    query = db_session.query(ActivityLog).filter(ActivityLog.id == "one")
    result = list_batch_lite(db_session, query, page=1, limit=50, searching=True)
    assert result["total"] == 1
    assert result["items"][0]["id"] == "parent"
    assert result["items"][0]["detail"]["aggregate_archive_size_bytes"] == 400


def test_status_filter_applies_to_batch_after_latest_retry_results(db_session):
    _save(db_session, [_batch(), _row("old", "task-1", status="failed", at="2026-10-19T10:05:00"),
                      _row("one", "task-1"), _row("two", "task-2", status="failed")])
    query = db_session.query(ActivityLog)
    result = list_batch_lite(db_session, query, page=1, limit=50, status="partial_success")
    assert result["total"] == 1
    assert result["items"][0]["status"] == "partial_success"
    assert result["items"][0]["child_total_count"] == 2
    assert list_batch_lite(db_session, query, page=1, limit=50, status="failed")["total"] == 0


def test_synthetic_batch_details_and_children_work_without_batch_start(db_session):
    rows = [_row("one", "task-1", duration_ms=1000), _row("two", "task-2", duration_ms=2000)]
    # 索引列中的批次标识也是事实源，不能只信旧 JSON。
    for row in rows:
        row["detail"].pop("batch_id")
    _save(db_session, rows)
    result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=50)
    item = result["items"][0]
    detail = routes.get_activity_log_detail(item["id"], db=db_session)["row"]
    assert detail["detail"]["result_task_count"] == 2
    assert {row["id"] for row in detail["detail"]["child_rows"]} == {"one", "two"}
    assert routes.get_activity_log_children(item["id"], db=db_session)["total"] == 2


def test_lite_route_aggregates_imports_without_changing_other_categories(db_session):
    from app.core.activity_log_writer import get_activity_log_query_cache

    other = _row("download", "download-task")
    other["category"] = "http_download"
    _save(db_session, [_batch(), _row("one", "task-1"), _row("two", "task-2"), other])
    get_activity_log_query_cache().invalidate()
    result = routes.list_activity_logs(lite=True, db=db_session)
    assert result["total"] == 2
    assert {row["id"] for row in result["items"]} == {"parent", "download"}


def _asmr_row(log_id, session_id, *, action="task_finished", status="success", **detail):
    row = _row(log_id, session_id or log_id, action=action, status=status, **detail)
    row.update(category="asmr_sync", batch_id=None, session_key=session_id)
    row["detail"].update(batch_id=None, session_id=session_id)
    return row


@pytest.mark.parametrize("mode", ["download", "upload"])
@pytest.mark.parametrize("action,status", [
    ("session_completed", "success"), ("session_partial_failed", "partial_success"),
])
@pytest.mark.parametrize("lifecycle", ["task_finished", "task_finished_incomplete"])
def test_asmr_lite_hides_paired_finish_before_count_and_paging(
    db_session, mode, action, status, lifecycle,
):
    from app.core.activity_log_writer import get_activity_log_query_cache

    terminal = _asmr_row("terminal", "asmr-session", action=action, status=status,
                         success_count=2, failed_count=int(status == "partial_success"),
                         upload_mode=mode, uploaded_count=2 if mode == "upload" else 0)
    terminal["created_at"] = "2026-10-19T11:00:00"
    _save(db_session, [terminal, _asmr_row("finish", "asmr-session", action=lifecycle, status=status),
                       _asmr_row("standalone", "another-session")])
    get_activity_log_query_cache().invalidate()
    first = routes.list_activity_logs(lite=True, limit=1, page=1, db=db_session)
    second = routes.list_activity_logs(lite=True, limit=1, page=2, db=db_session)
    assert first["total"] == second["total"] == 2
    assert [item["id"] for item in first["items"]] == ["terminal"]
    assert [item["id"] for item in second["items"]] == ["standalone"]
    filtered = routes.list_activity_logs(lite=True, status=status, session_key="asmr-session", db=db_session)
    assert filtered["total"] == 1
    assert [item["id"] for item in filtered["items"]] == ["terminal"]
    events = routes.list_activity_logs(lite=True, show_subactions=True, session_key="asmr-session", db=db_session)
    assert events["total"] == 2
    assert {item["id"] for item in events["items"]} == {"terminal", "finish"}
    assert db_session.query(ActivityLog).count() == 3


@pytest.mark.parametrize("session_id", [None, "", "unpaired-session"])
def test_asmr_lite_keeps_finish_without_matching_terminal(db_session, session_id):
    from app.core.activity_log_writer import get_activity_log_query_cache

    _save(db_session, [_asmr_row("finish", session_id, status="failed"),
                       _asmr_row("terminal", "another-session", action="session_completed")])
    get_activity_log_query_cache().invalidate()
    result = routes.list_activity_logs(lite=True, db=db_session)
    assert result["total"] == 2
    assert {item["id"] for item in result["items"]} == {"finish", "terminal"}


def test_asmr_lite_search_counts_only_visible_results(db_session, monkeypatch):
    from app.core.activity_log_writer import get_activity_log_query_cache

    _save(db_session, [_asmr_row("finish", "same-session"),
                       _asmr_row("terminal", "same-session", action="session_completed")])
    monkeypatch.setattr(routes, "_run_activity_log_id_search",
                        lambda *_args: (["finish", "terminal"], "postgresql_pg_trgm"))
    get_activity_log_query_cache().invalidate()
    result = routes.list_activity_logs(lite=True, q="完成", limit=1, db=db_session)
    assert result["total"] == 1
    assert [item["id"] for item in result["items"]] == ["terminal"]
    assert routes.list_activity_logs(lite=True, q="完成", limit=1, page=2, db=db_session)["items"] == []


def test_asmr_lite_does_not_match_terminal_from_another_category(db_session):
    from app.core.activity_log_writer import get_activity_log_query_cache

    terminal = _asmr_row("terminal", "same-session", action="session_completed")
    terminal["category"] = "http_download"
    _save(db_session, [terminal, _asmr_row("finish", "same-session")])
    get_activity_log_query_cache().invalidate()
    result = routes.list_activity_logs(lite=True, db=db_session)
    assert result["total"] == 2
    assert {item["id"] for item in result["items"]} == {"finish", "terminal"}


def test_multi_rj_directories_are_not_another_archive_batch_in_lite_list(db_session):
    parent = _row("package", "package-task", multi_rj_subtask_count=2)
    parent["batch_id"] = parent["detail"]["batch_id"] = "package-task"
    children = [_row("child-one", "child-task-1"), _row("child-two", "child-task-2")]
    for child in children:
        child["category"] = "process_existing"
        child["batch_id"] = child["detail"]["batch_id"] = "package-task"
        child["detail"].update(parent_task_id="package-task", source_action="multi_rj_extract_subtask")
    _save(db_session, [parent, *children])
    result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=50)
    assert result["total"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == "package"


def test_large_batch_is_complete_and_list_never_selects_full_detail(db_session):
    import json
    from sqlalchemy import event

    parent = _batch()
    parent["detail"].update(created_count=600, archive_count=650, requested_count=650)
    rows = [_row(f"log-{index}", f"task-{index}", archive_size_bytes=100,
                 file_tree_items=[{"path": "长路径" * 100}]) for index in range(600)]
    _save(db_session, [parent, *rows])
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    connection = db_session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=50)
    finally:
        event.remove(connection, "before_cursor_execute", record)
    item = result["items"][0]
    assert result["total"] == 1
    assert item["child_total_count"] == 600
    assert item["detail"]["participating_archive_count"] == 600
    assert item["detail"]["aggregate_archive_size_bytes"] == 60000
    assert len(statements) == 3  # 分组总数、当页分组、当页紧凑统计；没有逐包查询。
    assert not any("activity_logs.detail AS" in sql for sql in statements)
    assert len(json.dumps(result, ensure_ascii=False, default=str)) < 3000
    detail = routes.get_activity_log_detail("parent", db=db_session)["row"]["detail"]
    assert detail["result_task_count"] == 600  # 详情不能再截断在旧的 500 行。


def test_multi_rj_package_in_shared_batch_does_not_replace_batch_root(db_session):
    _save(db_session, [
        _row("multi", "multi-task", multi_rj_subtask_count=2, archive_size_bytes=100),
        _row("normal", "normal-task", archive_size_bytes=300),
    ])
    result = list_batch_lite(db_session, db_session.query(ActivityLog), page=1, limit=50)
    assert result["total"] == 1
    item = result["items"][0]
    assert item["id"] == "synthetic-import-batch:auto_import:batch-1"
    assert item["detail"]["participating_archive_count"] == 2
    assert item["detail"]["aggregate_archive_size_bytes"] == 400

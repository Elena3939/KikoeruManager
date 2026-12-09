"""库存索引 mutation 账本与后台物化的 PostgreSQL 集成测试。"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

import app.core.library_index.mutation_service as mutation_module
import app.core.library_index.snapshot_store as snapshot_store_module
import app.core.library_manager as library_manager_module
from app.core.library_index.materializer_db import (
    _materializer_connect_args,
    dispose_materializer_engine,
    get_materializer_engine,
)
from app.core.library_index.mutation_service import LibraryIndexMutationService
from app.core.library_index.snapshot_store import SnapshotStore
from app.core.library_index.types import IndexEntry
from app.models.database import (
    LibraryIndexEntry,
    LibraryIndexGeneration,
    LibraryIndexMutationEffect,
    LibraryIndexMutationLedger,
    LibraryIndexMutationOperation,
    LibraryIndexPendingMask,
    LibraryIndexStatus,
    get_local_now,
    library_index_name_sort_key,
)
from tests.postgres_test_utils import truncate_all_tables


class _FakeRedis:
    def __init__(self) -> None:
        self.hints: list[tuple[str, int, str]] = []

    def publish_library_index_mutation_hint_sync(
        self,
        library_id: str,
        accepted_seq: int,
        operation_id: str,
    ) -> None:
        self.hints.append((library_id, accepted_seq, operation_id))


class _FakeBudget:
    @contextmanager
    def acquire_sync(self, _resource: str, *, reason: str = ""):
        del reason
        yield


@pytest.fixture
def mutation_env(db_engine, monkeypatch):
    truncate_all_tables(db_engine)
    session_factory = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=db_engine,
    )
    redis = _FakeRedis()
    budget = _FakeBudget()
    store = SnapshotStore(session_factory=session_factory)

    monkeypatch.setattr(mutation_module, "SessionLocal", session_factory)
    monkeypatch.setattr(mutation_module, "get_redis_service", lambda: redis)
    monkeypatch.setattr(mutation_module, "get_resource_budget_service", lambda: budget)
    monkeypatch.setattr(mutation_module, "get_snapshot_store", lambda: store)
    monkeypatch.setattr(
        snapshot_store_module,
        "get_resource_budget_service",
        lambda: budget,
    )

    service = LibraryIndexMutationService(fast_path_enabled=False)
    broadcasts: list[tuple[set[str], str]] = []
    monkeypatch.setattr(
        service,
        "_broadcast_libraries",
        lambda library_ids, reason: broadcasts.append((set(library_ids), reason)),
    )
    env = SimpleNamespace(
        Session=session_factory,
        service=service,
        redis=redis,
        store=store,
        broadcasts=broadcasts,
    )
    yield env
    truncate_all_tables(db_engine)


def _seed_entry(
    env,
    library_id: str,
    relative_path: str,
    *,
    entry_type: str = "file",
    size: int = 10,
    materialized_seq: int = 0,
    rjcode: str | None = None,
) -> None:
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter(
            LibraryIndexStatus.library_id == library_id
        ).first()
        if status is None:
            db.add(LibraryIndexStatus(
                library_id=library_id,
                status="ready",
                watcher_mode="disabled",
                accepted_seq=materialized_seq,
                materialized_seq=materialized_seq,
                state_revision=0,
                view_revision=0,
                active_generation=1,
                materializer_epoch=0,
                catchup_state="idle",
                updated_at=int(time.time() * 1000),
            ))
        name = relative_path.rsplit("/", 1)[-1] if relative_path else library_id
        db.add(LibraryIndexEntry(
            library_id=library_id,
            generation=1,
            materialized_seq=materialized_seq,
            entry_type=entry_type,
            relative_path=relative_path,
            absolute_path=f"/library/{library_id}/{relative_path}",
            name=name,
            name_sort_key=library_index_name_sort_key(name),
            rjcode=rjcode,
            parent_path=(
                relative_path.rsplit("/", 1)[0]
                if "/" in relative_path
                else ""
            ),
            size=size,
            file_count=0,
            mtime=1,
            depth=relative_path.count("/") + 1 if relative_path else 0,
            indexed_at=1,
        ))
        db.commit()
    finally:
        db.close()


def _prepare_and_finalize(
    service: LibraryIndexMutationService,
    *,
    library_id: str,
    idempotency_key: str,
    effect: dict,
):
    prepared = service.prepare(
        kind="test_mutation",
        effects_by_library={library_id: [effect]},
        idempotency_key=idempotency_key,
    )
    result = service.finalize(
        prepared.operation_id,
        actual_effects_by_library={library_id: [effect]},
        actual_result={"ok": True},
    )
    return prepared, result


def test_committed_move_search_projects_cross_library_chain_without_materializing(mutation_env):
    env = mutation_env
    _seed_entry(env, "a", "old/RJ00000001", entry_type="dir")
    _seed_entry(env, "a", "old/RJ00000001/track.wav")
    _seed_entry(env, "c", "ready/other.wav")

    def move(source, source_path, target, target_path):
        effects = {
            source: [{
                "kind": "move", "relative_path": source_path, "scope": "subtree",
                "target_library_id": target, "target_path": target_path,
            }],
            target: [{"kind": "reconcile", "relative_path": target_path, "scope": "subtree"}],
        }
        prepared = env.service.prepare(
            kind="move", effects_by_library=effects, idempotency_key=f"{source}:{source_path}",
        )
        return env.service.finalize(prepared.operation_id, actual_effects_by_library=effects, actual_result={
            "path_changes": [{
                "source_library_id": source, "source_path": source_path,
                "target_library_id": target, "target_path": target_path, "scope": "subtree",
            }],
        })

    def search(library_id, parent, keyword):
        return env.store.search_live_entries(
            library_id, f"/library/{library_id}", parent, keyword, exact=False, entry_type="file",
        )

    first = move("a", "old/RJ00000001", "b", "new/RJ00000002")
    assert first["path_changes"][0]["source_seq"] == first["path_changes"][0]["target_seq"] == 1
    assert env.store.has_live_directory_change("b", "new/RJ00000002")
    assert not search("a", "", "track.wav")
    assert [row.relative_path for row in search("b", "new", "RJ00000002")] == ["new/RJ00000002/track.wav"]
    move("b", "new/RJ00000002", "c", "ready/RJ00000003")
    assert not search("b", "", "track.wav")
    assert [row.relative_path for row in search("c", "ready", ".wav")] == [
        "ready/RJ00000003/track.wav", "ready/other.wav",
    ]


def test_prepare_creates_immediate_mask_and_enforces_idempotency(mutation_env):
    env = mutation_env
    library_id = "prepare-lib"
    effect = {
        "kind": "delete",
        "relative_path": "folder",
        "scope": "subtree",
    }
    _seed_entry(env, library_id, "folder", entry_type="dir")
    _seed_entry(env, library_id, "folder/old.txt")

    assert env.store.get_entry(library_id, "folder/old.txt") is not None
    prepared = env.service.prepare(
        kind="delete",
        effects_by_library={library_id: [effect]},
        idempotency_key="prepare-key",
    )

    db = env.Session()
    try:
        operation = db.query(LibraryIndexMutationOperation).one()
        mask = db.query(LibraryIndexPendingMask).one()
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert operation.state == "prepared"
        assert mask.operation_id == prepared.operation_id
        assert mask.ledger_seq is None
        assert mask.relative_path == "folder"
        assert mask.scope == "subtree"
        assert status.accepted_seq == 0
        assert status.materialized_seq == 0
        assert status.catchup_state == "prepared"
        assert status.view_revision == 1
    finally:
        db.close()

    assert env.store.get_entry(library_id, "folder") is None
    assert env.store.get_entry(library_id, "folder/old.txt") is None
    assert env.service.should_suppress_watcher(library_id, "folder/old.txt") is True

    replay = env.service.prepare(
        kind="delete",
        effects_by_library={library_id: [effect]},
        idempotency_key="prepare-key",
    )
    assert replay.replayed is True
    assert replay.operation_id == prepared.operation_id

    with pytest.raises(ValueError, match="Idempotency-Key"):
        env.service.prepare(
            kind="delete",
            effects_by_library={
                library_id: [{
                    "kind": "delete",
                    "relative_path": "other",
                    "scope": "exact",
                }]
            },
            idempotency_key="prepare-key",
        )


def test_recovery_rolls_back_prepared_before_filesystem_start(mutation_env):
    env = mutation_env
    library_id = "prepared-before-fs"
    prepared = env.service.prepare(
        kind="delete",
        effects_by_library={
            library_id: [{
                "kind": "delete",
                "relative_path": "untouched.txt",
                "scope": "exact",
            }]
        },
        idempotency_key="prepared-before-fs-key",
    )

    env.service._recover_candidate({
        "operation_id": prepared.operation_id,
        "state": "prepared",
        "filesystem_started_at": None,
        "planned_scopes": [{
            "library_id": library_id,
            "kind": "delete",
            "relative_path": "untouched.txt",
            "scope": "exact",
        }],
    })

    db = env.Session()
    try:
        operation = db.query(LibraryIndexMutationOperation).filter_by(
            operation_id=prepared.operation_id
        ).one()
        assert operation.state == "failed"
        assert db.query(LibraryIndexMutationLedger).filter_by(
            operation_id=prepared.operation_id
        ).count() == 0
        assert db.query(LibraryIndexPendingMask).filter_by(
            operation_id=prepared.operation_id
        ).count() == 0
    finally:
        db.close()


def test_recovery_reconciles_prepared_after_filesystem_start(mutation_env):
    env = mutation_env
    library_id = "prepared-after-fs"
    prepared = env.service.prepare(
        kind="delete",
        effects_by_library={
            library_id: [{
                "kind": "delete",
                "relative_path": "maybe-gone.txt",
                "scope": "exact",
            }]
        },
        idempotency_key="prepared-after-fs-key",
    )
    started = env.service.mark_filesystem_started(prepared.operation_id)
    assert started["filesystem_started_at"] is not None

    env.service._recover_candidate({
        "operation_id": prepared.operation_id,
        "state": "prepared",
        "filesystem_started_at": get_local_now(),
        "planned_scopes": [{
            "library_id": library_id,
            "kind": "delete",
            "relative_path": "maybe-gone.txt",
            "scope": "exact",
        }],
    })

    db = env.Session()
    try:
        operation = db.query(LibraryIndexMutationOperation).filter_by(
            operation_id=prepared.operation_id
        ).one()
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            operation_id=prepared.operation_id
        ).one()
        effect = db.query(LibraryIndexMutationEffect).filter_by(
            ledger_id=ledger.id
        ).one()
        assert operation.state == "committed"
        assert effect.kind == "reconcile"
        assert effect.relative_path == "maybe-gone.txt"
    finally:
        db.close()


def test_finalize_assigns_per_library_sequences_and_is_replay_safe(mutation_env):
    env = mutation_env
    first_effects = {
        "library-a": [{
            "kind": "move",
            "relative_path": "source-a",
            "scope": "subtree",
            "target_library_id": "library-b",
            "target_path": "target-a",
        }],
        "library-b": [{
            "kind": "reconcile",
            "relative_path": "target-a",
            "scope": "subtree",
        }],
    }
    prepared = env.service.prepare(
        kind="cross_library_move",
        effects_by_library=first_effects,
        idempotency_key="cross-library-key",
    )
    first = env.service.finalize(
        prepared.operation_id,
        actual_effects_by_library=first_effects,
        actual_result={"moved": True},
    )

    second_prepared, second = _prepare_and_finalize(
        env.service,
        library_id="library-a",
        idempotency_key="library-a-second",
        effect={
            "kind": "delete",
            "relative_path": "next.txt",
            "scope": "exact",
        },
    )
    replay = env.service.finalize(
        prepared.operation_id,
        actual_effects_by_library={
            "library-a": [{
                "kind": "delete",
                "relative_path": "must-not-be-added",
                "scope": "exact",
            }]
        },
        actual_result={"moved": False},
    )

    assert replay == first
    assert first["operation_state"] == "committed"
    assert second["operation_id"] == second_prepared.operation_id
    assert sorted(
        (fence["library_id"], fence["accepted_seq"])
        for fence in first["index_fences"]
    ) == [("library-a", 1), ("library-b", 1)]
    assert second["index_fences"][0]["accepted_seq"] == 2

    db = env.Session()
    try:
        ledgers = db.query(LibraryIndexMutationLedger).order_by(
            LibraryIndexMutationLedger.library_id,
            LibraryIndexMutationLedger.seq,
        ).all()
        assert [(row.library_id, row.seq) for row in ledgers] == [
            ("library-a", 1),
            ("library-a", 2),
            ("library-b", 1),
        ]
        assert db.query(LibraryIndexMutationLedger).filter_by(
            operation_id=prepared.operation_id
        ).count() == 2
        assert db.query(LibraryIndexMutationEffect).filter_by(
            operation_id=prepared.operation_id
        ).count() == 2
        masks = db.query(LibraryIndexPendingMask).order_by(
            LibraryIndexPendingMask.library_id,
            LibraryIndexPendingMask.ledger_seq,
        ).all()
        assert [(row.library_id, row.ledger_seq) for row in masks] == [
            ("library-a", 1),
            ("library-a", 2),
            ("library-b", 1),
        ]
    finally:
        db.close()

    assert len(env.redis.hints) == 3


def test_concurrent_finalize_keeps_a_gapless_per_library_sequence(mutation_env):
    env = mutation_env
    library_id = "concurrent-lib"
    operations: list[str] = []
    for index in range(8):
        prepared = env.service.prepare(
            kind="delete",
            effects_by_library={
                library_id: [{
                    "kind": "delete",
                    "relative_path": f"file-{index}.txt",
                    "scope": "exact",
                }]
            },
            idempotency_key=f"concurrent-key-{index}",
        )
        operations.append(prepared.operation_id)

    def finalize(index: int):
        return env.service.finalize(
            operations[index],
            actual_effects_by_library={
                library_id: [{
                    "kind": "delete",
                    "relative_path": f"file-{index}.txt",
                    "scope": "exact",
                }]
            },
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(finalize, range(len(operations))))

    assert sorted(
        result["index_fences"][0]["accepted_seq"]
        for result in results
    ) == list(range(1, len(operations) + 1))
    db = env.Session()
    try:
        assert [
            row.seq
            for row in db.query(LibraryIndexMutationLedger).filter_by(
                library_id=library_id
            ).order_by(LibraryIndexMutationLedger.seq).all()
        ] == list(range(1, len(operations) + 1))
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert status.accepted_seq == len(operations)
        assert status.materialized_seq == 0
    finally:
        db.close()


def test_delete_materialization_removes_mask_and_duplicate_delivery_is_noop(
    mutation_env,
):
    env = mutation_env
    library_id = "delete-lib"
    _seed_entry(env, library_id, "folder", entry_type="dir")
    _seed_entry(env, library_id, "folder/child.txt")
    prepared, _result = _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="delete-materialize",
        effect={
            "kind": "delete",
            "relative_path": "folder",
            "scope": "subtree",
        },
    )

    assert env.service._process_next(library_id) is True
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            operation_id=prepared.operation_id
        ).one()
        applied_at = ledger.applied_at
        assert status.accepted_seq == 1
        assert status.materialized_seq == 1
        assert status.catchup_state == "idle"
        assert applied_at is not None
        assert db.query(LibraryIndexEntry).filter_by(library_id=library_id).count() == 0
        assert db.query(LibraryIndexPendingMask).filter_by(
            library_id=library_id
        ).count() == 0
    finally:
        db.close()

    assert env.service._process_next(library_id) is False
    db = env.Session()
    try:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            operation_id=prepared.operation_id
        ).one()
        assert ledger.applied_at == applied_at
        assert ledger.attempt_count == 0
    finally:
        db.close()


@pytest.mark.parametrize("heartbeat_after_commit", [False, True])
def test_reconcile_materializes_current_filesystem_state(
    mutation_env, monkeypatch, tmp_path, heartbeat_after_commit
):
    env = mutation_env
    library_id = "reconcile-lib"
    root = tmp_path / "library"
    target = root / "incoming"
    target.mkdir(parents=True)
    (target / "current.txt").write_bytes(b"current-content")

    _seed_entry(env, library_id, "incoming", entry_type="dir")
    _seed_entry(env, library_id, "incoming/current.txt", size=1)
    _seed_entry(env, library_id, "incoming/stale.txt", size=99)

    manager = SimpleNamespace(
        get_library_definition=lambda requested_id: SimpleNamespace(
            id=requested_id,
            type="local",
            root_path=str(root),
        )
    )
    monkeypatch.setattr(library_manager_module, "get_library_manager", lambda: manager)

    _prepared, _result = _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="reconcile-materialize",
        effect={
            "kind": "reconcile",
            "relative_path": "incoming",
            "scope": "subtree",
        },
    )
    assert env.store.get_entry(library_id, "incoming/current.txt") is None

    if heartbeat_after_commit:
        heartbeat_checked = threading.Event()
        original_renew = env.service._renew_materializer_lease
        original_reconcile = env.service._reconcile_path

        def tracked_renew(*args, **kwargs):
            result = original_renew(*args, **kwargs)
            heartbeat_checked.set()
            return result

        def reconcile_then_wait(*args, **kwargs):
            result = original_reconcile(*args, **kwargs)
            heartbeat_checked.clear()
            assert heartbeat_checked.wait(2)
            time.sleep(0.05)
            return result

        monkeypatch.setattr(mutation_module, "HEARTBEAT_SECONDS", 0.02)
        monkeypatch.setattr(env.service, "_renew_materializer_lease", tracked_renew)
        monkeypatch.setattr(env.service, "_reconcile_path", reconcile_then_wait)

    assert env.service._process_next(library_id) is True
    current = env.store.get_entry(library_id, "incoming/current.txt")
    assert current is not None
    assert current.size == len(b"current-content")
    assert current.generation == 1
    assert current.materialized_seq == 1
    assert env.store.get_entry(library_id, "incoming/stale.txt") is None

    db = env.Session()
    try:
        assert db.query(LibraryIndexPendingMask).filter_by(
            library_id=library_id
        ).count() == 0
        assert db.query(LibraryIndexEntry).filter_by(
            library_id=library_id,
            relative_path="incoming/stale.txt",
        ).count() == 0
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert status.materialized_seq == 1
        assert status.total_entries == 2
        assert status.total_size_bytes == len(b"current-content")
        assert status.catchup_error is None
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            library_id=library_id, seq=1
        ).one()
        assert ledger.applied_at is not None
        assert ledger.attempt_count == 0
        assert ledger.error is None
        assert ledger.next_retry_at is None
    finally:
        db.close()


@pytest.mark.parametrize(
    "changed_field,changed_value",
    [
        (None, None),
        ("materializer_owner", "another-worker"),
        ("materializer_epoch", 999),
        ("active_generation", 999),
        ("materialized_seq", 3),
    ],
)
def test_completed_heartbeat_still_checks_fence(
    mutation_env, changed_field, changed_value
):
    env = mutation_env
    library_id = "completed-heartbeat-lib"
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="completed-heartbeat",
        effect={"kind": "delete", "relative_path": "gone.txt", "scope": "exact"},
    )
    assert env.service._process_next(library_id) is True
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        epoch = status.materializer_epoch
        generation = status.active_generation
        if changed_field:
            setattr(status, changed_field, changed_value)
            db.commit()
    finally:
        db.close()

    assert env.service._renew_materializer_lease(
        library_id, epoch=epoch, generation=generation, expected_seq=1
    ) is (changed_field is None)


def test_failure_after_commit_does_not_poison_applied_ledger(mutation_env):
    env = mutation_env
    library_id = "completed-failure-lib"
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="completed-failure",
        effect={"kind": "delete", "relative_path": "gone.txt", "scope": "exact"},
    )
    assert env.service._process_next(library_id) is True
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        ledger = db.query(LibraryIndexMutationLedger).filter_by(library_id=library_id).one()
        epoch = status.materializer_epoch
        ledger_id = ledger.id
    finally:
        db.close()

    env.service._record_failure(
        library_id, 1, ledger_id, epoch, RuntimeError("提交后的异常")
    )
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        ledger = db.query(LibraryIndexMutationLedger).filter_by(id=ledger_id).one()
        assert status.catchup_state == "idle"
        assert status.catchup_error is None
        assert ledger.applied_at is not None
        assert ledger.attempt_count == 0
        assert ledger.error is None
        assert ledger.next_retry_at is None
    finally:
        db.close()


def test_targeted_reconcile_uses_unnest_without_temp_table(mutation_env):
    env = mutation_env
    library_id = "targeted-reconcile-lib"
    _seed_entry(env, library_id, "incoming", entry_type="dir", materialized_seq=7)
    _seed_entry(env, library_id, "incoming/current.txt", size=11, materialized_seq=7)
    _seed_entry(env, library_id, "incoming/stale.txt", size=99, materialized_seq=3)

    statements: list[str] = []

    def capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(env.store.bind_engine, "before_cursor_execute", capture_sql)
    try:
        result = env.store.reconcile_entries(
            library_id,
            [
                IndexEntry(
                    library_id=library_id,
                    generation=1,
                    materialized_seq=9,
                    entry_type="dir",
                    relative_path="incoming",
                    absolute_path=f"/library/{library_id}/incoming",
                    name="incoming",
                    parent_path="",
                    size=0,
                    file_count=1,
                    mtime=1,
                    depth=1,
                    indexed_at=9,
                ),
                IndexEntry(
                    library_id=library_id,
                    generation=1,
                    materialized_seq=9,
                    entry_type="file",
                    relative_path="incoming/current.txt",
                    absolute_path=f"/library/{library_id}/incoming/current.txt",
                    name="current.txt",
                    parent_path="incoming",
                    size=11,
                    file_count=0,
                    mtime=1,
                    depth=2,
                    indexed_at=9,
                ),
            ],
            generation=1,
            relative_path="incoming",
            scope="subtree",
        )
    finally:
        event.remove(env.store.bind_engine, "before_cursor_execute", capture_sql)

    assert result["scanned"] == 2
    assert result["deleted"] == 1
    assert not any("CREATE TEMP TABLE" in statement for statement in statements)
    assert not any("ANALYZE library_index_rebuild_stage" in statement for statement in statements)
    assert env.store.get_entry(library_id, "incoming/stale.txt") is None
    current = env.store.get_entry(library_id, "incoming/current.txt")
    assert current is not None
    assert current.materialized_seq == 7
    assert current.indexed_at == 1


def test_reconcile_staging_handles_220k_entries_with_fixed_bind_count(mutation_env):
    env = mutation_env
    library_id = "large-reconcile-lib"
    _seed_entry(env, library_id, "", entry_type="dir")
    _seed_entry(env, library_id, "stale.txt")
    observed_bind_counts: list[int] = []

    def capture_bind_count(_conn, _cursor, statement, parameters, _context, _executemany):
        if "library_index_rebuild_stage" not in statement or not parameters:
            return
        if isinstance(parameters, dict):
            observed_bind_counts.append(len(parameters))
        elif isinstance(parameters, (list, tuple)):
            observed_bind_counts.append(len(parameters))

    event.listen(env.store.bind_engine, "before_cursor_execute", capture_bind_count)
    try:
        now = int(time.time() * 1000)
        with env.store.create_rebuild_writer(library_id, chunk_size=500) as writer:
            for start in range(0, 220_001, 500):
                batch = []
                for index in range(start, min(start + 500, 220_001)):
                    relative_path = f"bulk/file-{index:06d}.txt"
                    batch.append(IndexEntry(
                        library_id=library_id,
                        generation=1,
                        materialized_seq=1,
                        entry_type="file",
                        relative_path=relative_path,
                        absolute_path=f"/library/{library_id}/{relative_path}",
                        name=f"file-{index:06d}.txt",
                        parent_path="bulk",
                        size=1,
                        file_count=0,
                        mtime=now,
                        depth=2,
                        indexed_at=now,
                    ))
                writer.stage(batch)
            result = writer.finish_subtree_atomic(
                generation=1,
                relative_path="",
                scope="subtree",
                before_commit=lambda _conn: None,
            )
    finally:
        event.remove(env.store.bind_engine, "before_cursor_execute", capture_bind_count)

    assert result["staged"] == 220_001
    assert result["deleted"] == 2
    assert observed_bind_counts
    assert max(observed_bind_counts) <= 15

    db = env.Session()
    try:
        assert db.query(LibraryIndexEntry).filter_by(
            library_id=library_id,
            generation=1,
        ).count() == 220_001
    finally:
        db.close()



def test_fast_path_timeout_rolls_back_and_persists_backoff(mutation_env, monkeypatch):
    env = mutation_env
    env.service._fast_path_enabled = True
    library_id = "fast-timeout-backoff"
    _seed_entry(env, library_id, "keep.txt")
    _prepare_and_finalize(env.service, library_id=library_id,
                          idempotency_key="fast-timeout-backoff",
                          effect={"kind": "delete", "relative_path": "keep.txt", "scope": "exact"})
    original = env.service._apply_fast_effect_in_session

    def timeout_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(env.service, "_apply_fast_effect_in_session", timeout_after_write)
    assert env.service._process_next(library_id) is False
    with env.Session() as db:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(library_id=library_id).one()
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert ledger.attempt_count == 1
        assert ledger.next_retry_at is not None
        assert status.catchup_state == "retrying"
        assert status.materialized_seq == 0
        assert db.query(LibraryIndexEntry).filter_by(library_id=library_id).count() == 1
        assert db.query(LibraryIndexPendingMask).filter_by(library_id=library_id).count() == 1
    assert env.service._process_next(library_id) is False
    with env.Session() as db:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(library_id=library_id).one()
        assert ledger.attempt_count == 1
        ledger.next_retry_at = None
        db.commit()
    monkeypatch.setattr(env.service, "_apply_fast_effect_in_session", original)
    env.service._last_fast_path_pause_until = 0
    env.service._fast_path_last_duration_ms = 0
    assert env.service._process_next(library_id) is True
    with env.Session() as db:
        assert db.query(LibraryIndexEntry).filter_by(library_id=library_id).count() == 0
        assert db.query(LibraryIndexPendingMask).filter_by(library_id=library_id).count() == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_api_subtree_rename_reconciles_on_first_attempt(
    mutation_env, monkeypatch, tmp_path, legacy,
):
    env = mutation_env
    env.service._fast_path_enabled = True
    library_id = "rename-reconcile"
    target = tmp_path / "RJ01688618"
    target.mkdir()
    (target / "new.txt").write_bytes(b"published")
    (target / "later.txt").write_bytes(b"later")
    monkeypatch.setattr(library_manager_module, "get_library_manager", lambda: SimpleNamespace(
        get_library_definition=lambda _: SimpleNamespace(type="local", root_path=str(tmp_path)),
    ))
    _seed_entry(env, library_id, "RJ01688618[]", entry_type="dir")
    _seed_entry(env, library_id, "RJ01688618[]/old.txt")
    _seed_entry(env, library_id, "RJ01688618[]-sibling.txt")
    source_effect = (
        {"kind": "move", "relative_path": "RJ01688618[]", "scope": "subtree",
         "target_library_id": library_id, "target_path": "RJ01688618"}
        if legacy else
        {"kind": "reconcile", "relative_path": "RJ01688618[]", "scope": "subtree",
         "payload": {"rename_source": True}}
    )
    effects = {library_id: [
        source_effect,
        {"kind": "reconcile", "relative_path": "RJ01688618", "scope": "subtree"},
    ]}
    prepared = env.service.prepare(kind="batch_api_rename", effects_by_library=effects,
                                   idempotency_key="rename-reconcile")
    env.service.finalize(prepared.operation_id, actual_effects_by_library=effects)
    _prepare_and_finalize(env.service, library_id=library_id, idempotency_key="after-move",
                          effect={"kind": "delete", "relative_path": "RJ01688618/later.txt", "scope": "exact"})
    def reject_fast_path(*args, **kwargs):
        pytest.fail("目录改名第一次物化就应核对路径，不应调用批量改名 SQL")

    with monkeypatch.context() as patch:
        patch.setattr(env.service, "_apply_fast_path_batch", reject_fast_path)
        assert env.service._process_next(library_id) is True
        assert env.service._fast_path_timeout_count == 0
    assert env.service._process_next(library_id) is True
    with env.Session() as db:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert status.materialized_seq == status.accepted_seq == 2
        assert status.blocked_seq is None
        paths = {row.relative_path for row in db.query(LibraryIndexEntry).filter_by(library_id=library_id)}
        assert paths == {"RJ01688618", "RJ01688618/new.txt", "RJ01688618[]-sibling.txt"}
        ledger = db.query(LibraryIndexMutationLedger).filter_by(library_id=library_id, seq=1).one()
        assert ledger.attempt_count == 0


def test_temporary_database_timeout_does_not_increment_ledger_attempt(
    mutation_env,
    monkeypatch,
):
    env = mutation_env
    library_id = "temporary-timeout-lib"
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="temporary-timeout-key",
        effect={
            "kind": "delete",
            "relative_path": "missing.txt",
            "scope": "exact",
        },
    )
    original_apply = env.service._apply_effect
    monkeypatch.setattr(
        env.service,
        "_apply_effect",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("canceling statement due to statement timeout")
        ),
    )

    assert env.service._process_next(library_id) is False
    db = env.Session()
    try:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            library_id=library_id,
            seq=1,
        ).one()
        status = db.query(LibraryIndexStatus).filter_by(
            library_id=library_id,
        ).one()
        assert ledger.attempt_count == 0
        assert ledger.next_retry_at is None
        assert status.blocked_seq is None
        assert status.materialized_seq == 0
    finally:
        db.close()

    monkeypatch.setattr(env.service, "_apply_effect", original_apply)
    assert env.service._process_next(library_id) is True


def test_poison_event_blocks_after_ten_attempts_and_retry_can_complete(
    mutation_env,
    monkeypatch,
):
    env = mutation_env
    library_id = "retry-lib"
    _prepared, _result = _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="retry-key",
        effect={
            "kind": "delete",
            "relative_path": "missing.txt",
            "scope": "exact",
        },
    )

    original_apply = env.service._apply_effect
    should_fail = {"value": True}

    def controlled_apply(*args, **kwargs):
        if should_fail["value"]:
            raise RuntimeError("poison effect")
        return original_apply(*args, **kwargs)

    monkeypatch.setattr(env.service, "_apply_effect", controlled_apply)
    for attempt in range(1, 11):
        assert env.service._process_next(library_id) is False
        db = env.Session()
        try:
            ledger = db.query(LibraryIndexMutationLedger).filter_by(
                library_id=library_id,
                seq=1,
            ).one()
            status = db.query(LibraryIndexStatus).filter_by(
                library_id=library_id
            ).one()
            assert ledger.attempt_count == attempt
            if attempt < 10:
                assert ledger.next_retry_at is not None
                assert status.catchup_state == "retrying"
                ledger.next_retry_at = None
                db.commit()
            else:
                assert ledger.next_retry_at is None
                assert status.blocked_seq == 1
                assert status.catchup_state == "blocked"
        finally:
            db.close()

    assert env.service._claim_next(library_id) is None
    with pytest.raises(ValueError, match="blocked_seq 已变化"):
        env.service.retry_blocked(library_id, expected_blocked_seq=287)
    db = env.Session()
    try:
        still_blocked = db.query(LibraryIndexStatus).filter_by(
            library_id=library_id
        ).one()
        assert still_blocked.blocked_seq == 1
    finally:
        db.close()

    retry_status = env.service.retry_blocked(library_id, expected_blocked_seq=1)
    assert retry_status["blocked_seq"] is None
    assert retry_status["catchup_state"] == "catching_up"
    should_fail["value"] = False
    assert env.service._process_next(library_id) is True

    db = env.Session()
    try:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            library_id=library_id,
            seq=1,
        ).one()
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert ledger.attempt_count == 0
        assert ledger.applied_at is not None
        assert status.materialized_seq == 1
        assert status.blocked_seq is None
        assert status.catchup_error is None
    finally:
        db.close()


def test_postgres_lease_and_epoch_fence_stale_worker(mutation_env, monkeypatch):
    env = mutation_env
    library_id = "fencing-lib"
    _prepared, _result = _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="fencing-key",
        effect={
            "kind": "delete",
            "relative_path": "gone.txt",
            "scope": "exact",
        },
    )
    stale_worker = env.service
    current_worker = LibraryIndexMutationService()
    monkeypatch.setattr(current_worker, "_broadcast_libraries", lambda *_args: None)

    stale_claim = stale_worker._claim_next(library_id)
    assert stale_claim is not None
    stale_epoch, generation = stale_claim
    assert current_worker._claim_next(library_id) is None

    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        status.materializer_lease_until = get_local_now() - timedelta(seconds=1)
        db.commit()
    finally:
        db.close()

    current_claim = current_worker._claim_next(library_id)
    assert current_claim is not None
    current_epoch, current_generation = current_claim
    assert current_epoch > stale_epoch
    assert current_generation == generation

    db = env.Session()
    try:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(
            library_id=library_id,
            seq=1,
        ).one()
        ledger_id = ledger.id
    finally:
        db.close()

    with pytest.raises(RuntimeError, match="fencing"):
        stale_worker._complete_seq(
            library_id,
            1,
            ledger_id,
            stale_epoch,
            generation,
            [],
        )

    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        ledger = db.query(LibraryIndexMutationLedger).filter_by(id=ledger_id).one()
        assert status.materializer_owner == current_worker._consumer_name
        assert status.materializer_epoch == current_epoch
        assert status.materialized_seq == 0
        assert ledger.applied_at is None
    finally:
        db.close()

    assert current_worker._process_next(library_id) is True
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert status.materialized_seq == 1
    finally:
        db.close()


def test_long_effect_renews_postgres_lease_during_processing(mutation_env, monkeypatch):
    env = mutation_env
    library_id = "heartbeat-lib"
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="heartbeat-key",
        effect={"kind": "delete", "relative_path": "gone.txt", "scope": "exact"},
    )
    renewals = []
    original_renew = env.service._renew_materializer_lease

    def tracked_renew(*args, **kwargs):
        renewals.append(time.monotonic())
        return original_renew(*args, **kwargs)

    def slow_effect(*_args, **_kwargs):
        time.sleep(0.09)

    monkeypatch.setattr(mutation_module, "HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr(env.service, "_renew_materializer_lease", tracked_renew)
    monkeypatch.setattr(env.service, "_apply_effect", slow_effect)

    assert env.service._process_next(library_id) is True
    assert len(renewals) >= 2
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(library_id=library_id).one()
        assert status.materialized_seq == 1
    finally:
        db.close()


def test_cleanup_applied_ledger_skips_building_generation_without_blocking_others(mutation_env):
    env = mutation_env
    old_applied_at = get_local_now() - timedelta(days=8)
    db = env.Session()
    try:
        for suffix, library_id in (("protected", "cleanup-protected"), ("free", "cleanup-free")):
            operation = LibraryIndexMutationOperation(
                operation_id=f"cleanup-{suffix}-operation",
                idempotency_key=f"cleanup-{suffix}-key",
                request_fingerprint=f"cleanup-{suffix}-fingerprint",
                kind="delete",
                state="committed",
                planned_scopes=[],
                actual_result={},
            )
            db.add(operation)
            db.flush()
            db.add(LibraryIndexMutationLedger(
                operation_id=operation.operation_id,
                library_id=library_id,
                seq=1,
                kind="delete",
                payload={},
                applied_at=old_applied_at,
            ))
        db.add(LibraryIndexGeneration(
            library_id="cleanup-protected",
            generation=2,
            state="building",
            build_base_seq=0,
            reconciled_seq=0,
        ))
        db.commit()
    finally:
        db.close()


def test_redis_wake_failure_does_not_change_committed_mutation_result(mutation_env, monkeypatch):
    env = mutation_env
    prepared = env.service.prepare(
        kind="delete",
        effects_by_library={
            "redis-down-lib": [
                {"kind": "delete", "relative_path": "gone.txt", "scope": "exact"},
            ],
        },
        idempotency_key="redis-down-key",
    )

    def fail_publish(*_args, **_kwargs):
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(env.redis, "publish_library_index_mutation_hint_sync", fail_publish)
    result = env.service.finalize(
        prepared.operation_id,
        actual_effects_by_library={
            "redis-down-lib": [
                {"kind": "delete", "relative_path": "gone.txt", "scope": "exact"},
            ],
        },
        actual_result={"message": "deleted"},
    )

    assert result["operation_state"] == "committed"
    db = env.Session()
    try:
        operation = db.query(LibraryIndexMutationOperation).filter_by(
            operation_id=prepared.operation_id,
        ).one()
        status = db.query(LibraryIndexStatus).filter_by(library_id="redis-down-lib").one()
        assert operation.state == "committed"
        assert status.accepted_seq == 1
        assert status.materialized_seq == 0
    finally:
        db.close()

    assert env.service.cleanup_applied_ledger(chunk_size=1) == 0
    db = env.Session()
    try:
        remaining = {
            row.library_id
            for row in db.query(LibraryIndexMutationLedger).all()
        }
        assert remaining == {"redis-down-lib"}
    finally:
        db.close()


def test_fast_path_unchanged_upsert_keeps_original_row_watermark(mutation_env):
    env = mutation_env
    env.service._fast_path_enabled = True
    library_id = "fast-upsert-unchanged"
    relative_path = "RJ123456/file.txt"
    _seed_entry(
        env,
        library_id,
        relative_path,
        size=10,
        rjcode="RJ123456",
    )
    effect = {
        "kind": "upsert",
        "relative_path": relative_path,
        "scope": "exact",
        "payload": {
            "entry_snapshot": {
                "entry_type": "file",
                "relative_path": relative_path,
                "absolute_path": f"/library/{library_id}/{relative_path}",
                "name": "file.txt",
                "rjcode": "RJ123456",
                "parent_path": "RJ123456",
                "size": 10,
                "file_count": 0,
                "mtime": 1,
                "depth": 2,
                "indexed_at": 999999,
            },
        },
    }
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="fast-upsert-unchanged",
        effect=effect,
    )

    assert env.service._process_next(library_id) is True
    db = env.Session()
    try:
        row = db.query(LibraryIndexEntry).filter_by(
            library_id=library_id,
            relative_path=relative_path,
        ).one()
        status = db.query(LibraryIndexStatus).filter_by(
            library_id=library_id,
        ).one()
        assert row.materialized_seq == 0
        assert row.indexed_at == 1
        assert status.materialized_seq == 1
    finally:
        db.close()


def test_fast_path_delete_treats_percent_underscore_and_unicode_literally(
    mutation_env,
):
    env = mutation_env
    env.service._fast_path_enabled = True
    library_id = "fast-special-path"
    target = "作品_%/你好_100%"
    _seed_entry(env, library_id, target, entry_type="dir")
    _seed_entry(env, library_id, f"{target}/目标_.txt")
    _seed_entry(env, library_id, "作品_%/你好_100%0/保留.txt")
    effect = {
        "kind": "delete",
        "relative_path": target,
        "scope": "subtree",
    }
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="fast-special-path-delete",
        effect=effect,
    )

    assert env.service._process_next(library_id) is True
    db = env.Session()
    try:
        paths = {
            row[0]
            for row in db.query(LibraryIndexEntry.relative_path).filter_by(
                library_id=library_id,
            ).all()
        }
        assert target not in paths
        assert f"{target}/目标_.txt" not in paths
        assert "作品_%/你好_100%0/保留.txt" in paths
    finally:
        db.close()


@pytest.mark.parametrize("count,row_budget,first_checkpoint", [(60, 5000, 49), (4, 3, 1)])
def test_circle_grouping_large_batch_checkpoints_without_scanning(
    mutation_env, monkeypatch, tmp_path, count, row_budget, first_checkpoint,
):
    env = mutation_env
    env.service._fast_path_enabled = True
    library_id = "circle-group-chunks"
    effects = []
    monkeypatch.setattr(mutation_module, "FAST_PATH_MAX_ROWS", row_budget)
    for n in range(count):
        source, target = f"old{n}", f"circle/new{n}"
        _seed_entry(env, library_id, source, entry_type="dir")
        _seed_entry(env, library_id, f"{source}/audio.wav")
        effects.extend([
            {"kind": "move", "relative_path": source, "scope": "subtree",
             "target_library_id": library_id, "target_path": target,
             "payload": {"old_absolute_path": str(tmp_path / source), "new_absolute_path": str(tmp_path / target)}},
            {"kind": "reconcile", "relative_path": target, "scope": "subtree"},
        ])

    def fail_scan(*args, **kwargs):
        raise AssertionError("大批量纯移动不能退化成文件树扫描")

    monkeypatch.setattr(mutation_module.LocalScanner, "scan_subtree", fail_scan)
    prepared = env.service.prepare(kind="auto_circle_group", effects_by_library={library_id: effects},
                                   idempotency_key="circle-large-batch")
    env.service.finalize(prepared.operation_id, actual_effects_by_library={library_id: effects})
    assert env.service._process_next(library_id)
    db = env.Session()
    try:
        ledger = db.query(LibraryIndexMutationLedger).filter_by(operation_id=prepared.operation_id).one()
        assert ledger.payload["fast_path_effect_no"] == first_checkpoint
        assert ledger.applied_at is None
        assert db.query(LibraryIndexStatus).filter_by(library_id=library_id).one().materialized_seq == 0
        assert db.query(LibraryIndexPendingMask).filter_by(operation_id=prepared.operation_id).count() > 0
    finally:
        db.close()
    for _ in range(count):
        if not env.service._process_next(library_id):
            break
    db = env.Session()
    try:
        paths = {p[0] for p in db.query(LibraryIndexEntry.relative_path).filter_by(library_id=library_id).all()}
        assert paths == {p for n in range(count) for p in (f"circle/new{n}", f"circle/new{n}/audio.wav")}
        assert db.query(LibraryIndexPendingMask).filter_by(operation_id=prepared.operation_id).count() == 0
        assert db.query(LibraryIndexStatus).filter_by(library_id=library_id).one().materialized_seq == 1
    finally:
        db.close()


def test_circle_grouping_real_database_and_filesystem(mutation_env, monkeypatch, tmp_path):
    from unittest.mock import Mock
    from app.api.routes import _parse_circle_name_from_folder
    from app.core.library_circle_grouping import group_local_folders

    env = mutation_env
    env.service._fast_path_enabled = True
    library = library_manager_module.LibraryDefinition(id="circle-e2e", name="分类集成", type="local", path=str(tmp_path))
    manager = object.__new__(library_manager_module.LibraryManager)
    manager._stats_cache = {library.id: {"status": "completed", "scan_mode": "manual_persisted", "folder_count": 100}}
    manager._persist_stats = Mock()
    manager._invalidate_local_browse_caches = Mock()
    manager._append_stats_log = Mock()
    paths = []
    for n in range(100):
        name = f"[社团{n % 5}][RJ{123456 + n}]作品"
        source = tmp_path / name
        source.mkdir()
        (source / "audio.wav").write_bytes(b"audio")
        paths.append(str(source))
        _seed_entry(env, library.id, name, entry_type="dir")
        _seed_entry(env, library.id, f"{name}/audio.wav")
    db = env.Session()
    try:
        for row in db.query(LibraryIndexEntry).filter_by(library_id=library.id).all():
            row.absolute_path = str(tmp_path / row.relative_path)
        db.commit()
    finally:
        db.close()

    def fail_scan(*args, **kwargs):
        raise AssertionError("完整索引下普通分类不应扫描目录树")

    monkeypatch.setattr(mutation_module.LocalScanner, "scan_subtree", fail_scan)
    engine = env.Session.kw["bind"]
    commits = []
    record_commit = lambda conn: commits.append(1)
    event.listen(engine, "commit", record_commit)
    try:
        started = time.perf_counter()
        result = group_local_folders(manager, library, paths, _parse_circle_name_from_folder, env.service)
        request_ms = (time.perf_counter() - started) * 1000
        assert len(commits) == 3
        assert result["success_count"] == 100 and result["failed_count"] == 0
        manager._persist_stats.assert_called_once()
        manager._invalidate_local_browse_caches.assert_called_once()
        started = time.perf_counter()
        chunks = 0
        while env.service._process_next(library.id):
            chunks += 1
            assert chunks < 20
        index_ms = (time.perf_counter() - started) * 1000
        print(f"real_postgresql items=100 request_ms={request_ms:.2f} index_ms={index_ms:.2f} chunks={chunks} request_commits=3")
        assert chunks == 5
    finally:
        event.remove(engine, "commit", record_commit)
    db = env.Session()
    try:
        rows = db.query(LibraryIndexEntry).filter_by(library_id=library.id).all()
        assert len(rows) == 205
        assert all(row.relative_path.startswith("社团") for row in rows)
        assert all(row.absolute_path == str(tmp_path / row.relative_path) for row in rows)
        assert manager._stats_cache[library.id]["folder_count"] == 5
        assert db.query(LibraryIndexStatus).filter_by(library_id=library.id).one().materialized_seq == 1
    finally:
        db.close()


def test_fast_path_same_library_move_skips_reconcile_and_scanner(
    mutation_env,
    monkeypatch,
    tmp_path,
):
    env = mutation_env
    env.service._fast_path_enabled = True
    library_id = "fast-same-move"
    root = tmp_path / library_id
    root.mkdir()
    _seed_entry(env, library_id, "old", entry_type="dir")
    _seed_entry(env, library_id, "old/child.txt")
    manager = SimpleNamespace(
        get_library_definition=lambda requested_id: SimpleNamespace(
            id=requested_id,
            type="local",
            root_path=str(root),
        )
    )
    monkeypatch.setattr(library_manager_module, "get_library_manager", lambda: manager)

    def fail_scan(*_args, **_kwargs):
        raise AssertionError("同库 move fast-path 不应调用扫描器")

    monkeypatch.setattr(mutation_module.LocalScanner, "scan_subtree", fail_scan)
    effects = [
        {
            "kind": "move",
            "relative_path": "old",
            "scope": "subtree",
            "target_library_id": library_id,
            "target_path": "new",
            "payload": {
                "old_absolute_path": str(root / "old"),
                "new_absolute_path": str(root / "new"),
            },
        },
        {
            "kind": "move_target",
            "relative_path": "new",
            "scope": "subtree",
        },
    ]
    prepared = env.service.prepare(
        kind="same_library_move",
        effects_by_library={library_id: effects},
        idempotency_key="fast-same-library-move",
    )
    env.service.finalize(
        prepared.operation_id,
        actual_effects_by_library={library_id: effects},
    )

    assert env.service._process_next(library_id) is True
    db = env.Session()
    try:
        paths = {
            row[0]
            for row in db.query(LibraryIndexEntry.relative_path).filter_by(
                library_id=library_id,
            ).all()
        }
        assert paths == {"new", "new/child.txt"}
        assert db.query(LibraryIndexPendingMask).filter_by(
            library_id=library_id,
        ).count() == 0
    finally:
        db.close()


@pytest.mark.parametrize("configured", [None, "1", "0"])
def test_materializer_fast_path_configuration(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("KIKOERUMANAGER_LIBRARY_INDEX_FAST_PATH", raising=False)
    else:
        monkeypatch.setenv("KIKOERUMANAGER_LIBRARY_INDEX_FAST_PATH", configured)
    assert LibraryIndexMutationService()._fast_path_enabled is (configured != "0")
    assert LibraryIndexMutationService(fast_path_enabled=False)._fast_path_enabled is False
    assert LibraryIndexMutationService(fast_path_enabled=True)._fast_path_enabled is True


def test_nested_directory_move_keeps_siblings_visible_without_scanning(
    mutation_env, monkeypatch, tmp_path,
):
    env = mutation_env
    monkeypatch.delenv("KIKOERUMANAGER_LIBRARY_INDEX_FAST_PATH", raising=False)
    env.service._fast_path_enabled = LibraryIndexMutationService()._fast_path_enabled
    library_id = "nested-move"
    root = tmp_path / library_id
    source = "circle/RJ00000001/source"
    target = "other/RJ00000002/source"
    sibling = "circle/RJ00000001/sibling"
    for path in (source, target.rsplit("/", 1)[0], sibling):
        _seed_entry(env, library_id, path, entry_type="dir")
    _seed_entry(env, library_id, source + "/track.wav")
    _seed_entry(env, library_id, sibling + "/keep.wav")
    manager = SimpleNamespace(
        get_library_definition=lambda requested_id: SimpleNamespace(
            id=requested_id, type="local", root_path=str(root),
        ),
    )
    monkeypatch.setattr(library_manager_module, "get_library_manager", lambda: manager)

    def fail_scan(*_args, **_kwargs):
        raise AssertionError("跨父目录移动不应重新扫描作品或社团")

    monkeypatch.setattr(mutation_module.LocalScanner, "scan_subtree", fail_scan)
    effects = [
        {
            "kind": "move", "relative_path": source, "scope": "subtree",
            "target_library_id": library_id, "target_path": target,
            "payload": {
                "old_absolute_path": f"/library/{library_id}/{source}",
                "new_absolute_path": f"/library/{library_id}/{target}",
            },
        },
        {"kind": "reconcile", "relative_path": target, "scope": "subtree"},
    ]
    prepared = env.service.prepare(
        kind="move", effects_by_library={library_id: effects},
        idempotency_key="nested-move-preserves-siblings",
    )
    env.service.finalize(
        prepared.operation_id, actual_effects_by_library={library_id: effects},
    )
    page = env.store.list_children_page(library_id, "circle/RJ00000001")
    assert [entry.relative_path for entry in page["entries"]] == [sibling]
    assert env.store.get_entry(library_id, sibling + "/keep.wav") is not None

    assert env.service._process_next(library_id) is True
    assert env.store.get_entry(library_id, source) is None
    assert env.store.get_entry(library_id, target + "/track.wav") is not None
    assert env.store.get_entry(library_id, sibling + "/keep.wav") is not None


@pytest.mark.parametrize("timeout_first", [False, True])
def test_fast_path_cross_library_move_advances_both_ledgers_atomically(
    mutation_env,
    monkeypatch,
    tmp_path,
    timeout_first,
):
    env = mutation_env
    env.service._fast_path_enabled = True
    source_id = "fast-cross-source"
    target_id = "fast-cross-target"
    source_root = tmp_path / source_id
    target_root = tmp_path / target_id
    source_root.mkdir()
    target_root.mkdir()
    _seed_entry(env, source_id, "old", entry_type="dir")
    _seed_entry(env, source_id, "old/child.txt")
    _seed_entry(env, target_id, "keep.txt")
    roots = {source_id: source_root, target_id: target_root}
    manager = SimpleNamespace(
        get_library_definition=lambda requested_id: SimpleNamespace(
            id=requested_id,
            type="local",
            root_path=str(roots[requested_id]),
        )
    )
    monkeypatch.setattr(library_manager_module, "get_library_manager", lambda: manager)
    effects = {
        source_id: [{
            "kind": "move",
            "relative_path": "old",
            "scope": "subtree",
            "target_library_id": target_id,
            "target_path": "new",
            "payload": {
                "old_absolute_path": str(source_root / "old"),
                "new_absolute_path": str(target_root / "new"),
            },
        }],
        target_id: [{
            "kind": "move_target",
            "relative_path": "new",
            "scope": "subtree",
        }],
    }
    prepared = env.service.prepare(
        kind="cross_library_move",
        effects_by_library=effects,
        idempotency_key="fast-cross-library-move",
    )
    env.service.finalize(
        prepared.operation_id,
        actual_effects_by_library=effects,
    )

    if timeout_first:
        original = mutation_module.SnapshotStore._move_subtree_between_libraries_in_session

        def timeout_after_move(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("canceling statement due to statement timeout")

        monkeypatch.setattr(mutation_module.SnapshotStore, "_move_subtree_between_libraries_in_session", timeout_after_move)
        assert env.service._process_next(source_id) is False
        with env.Session() as db:
            ledgers = db.query(LibraryIndexMutationLedger).filter_by(operation_id=prepared.operation_id).all()
            assert len(ledgers) == 2
            assert all(row.attempt_count == 1 and row.next_retry_at is not None for row in ledgers)
            assert db.query(LibraryIndexEntry).filter_by(library_id=source_id).count() == 2
            assert db.query(LibraryIndexEntry).filter_by(library_id=target_id).count() == 1
            for row in ledgers:
                row.next_retry_at = None
            db.commit()
        monkeypatch.setattr(mutation_module.SnapshotStore, "_move_subtree_between_libraries_in_session", original)
        env.service._last_fast_path_pause_until = 0
        env.service._fast_path_last_duration_ms = 0

    assert env.service._process_next(source_id) is True
    db = env.Session()
    try:
        statuses = {
            row.library_id: row
            for row in db.query(LibraryIndexStatus).filter(
                LibraryIndexStatus.library_id.in_([source_id, target_id])
            ).all()
        }
        assert statuses[source_id].materialized_seq == 1
        assert statuses[target_id].materialized_seq == 1
        assert db.query(LibraryIndexMutationLedger).filter_by(
            operation_id=prepared.operation_id,
            applied_at=None,
        ).count() == 0
        assert db.query(LibraryIndexPendingMask).filter(
            LibraryIndexPendingMask.library_id.in_([source_id, target_id])
        ).count() == 0
        source_paths = {
            row[0]
            for row in db.query(LibraryIndexEntry.relative_path).filter_by(
                library_id=source_id,
            ).all()
        }
        target_paths = {
            row[0]
            for row in db.query(LibraryIndexEntry.relative_path).filter_by(
                library_id=target_id,
            ).all()
        }
        assert source_paths == set()
        assert target_paths == {"keep.txt", "new", "new/child.txt"}
    finally:
        db.close()


def test_fast_path_over_budget_uses_chunked_slow_delete(
    mutation_env,
    monkeypatch,
    db_engine,
):
    env = mutation_env
    env.service._fast_path_enabled = True
    monkeypatch.setattr(mutation_module, "FAST_PATH_MAX_ROWS", 2)
    monkeypatch.setattr(env.service, "_should_pause_fast_path", lambda: False)
    library_id = "fast-chunked-delete"
    _seed_entry(env, library_id, "folder", entry_type="dir")
    for index in range(4):
        _seed_entry(env, library_id, f"folder/file-{index}.txt")
    effect = {
        "kind": "delete",
        "relative_path": "folder",
        "scope": "subtree",
    }
    _prepare_and_finalize(
        env.service,
        library_id=library_id,
        idempotency_key="fast-chunked-delete",
        effect=effect,
    )
    delete_batches = []

    def capture_delete(_conn, _cursor, statement, parameters, _context, _many):
        normalized = " ".join(str(statement).lower().split())
        if normalized.startswith("delete from library_index_entries"):
            delete_batches.append(parameters)

    event.listen(db_engine, "before_cursor_execute", capture_delete)
    try:
        assert env.service._process_next(library_id) is True
    finally:
        event.remove(db_engine, "before_cursor_execute", capture_delete)

    assert len(delete_batches) == 3
    db = env.Session()
    try:
        status = db.query(LibraryIndexStatus).filter_by(
            library_id=library_id,
        ).one()
        assert status.materialized_seq == 1
        assert status.total_entries == 0
        assert db.query(LibraryIndexEntry).filter_by(
            library_id=library_id,
        ).count() == 0
        assert db.query(LibraryIndexPendingMask).filter_by(
            library_id=library_id,
        ).count() == 0
    finally:
        db.close()


def test_materializer_engine_is_single_connection_and_inherits_sslmode():
    dispose_materializer_engine()
    engine = get_materializer_engine()
    try:
        connect_args = _materializer_connect_args()
        assert engine.pool.size() == 1
        assert engine.pool._max_overflow == 0
        assert engine.pool.timeout() == 1
        assert connect_args["connect_timeout"] == 1
        assert connect_args["application_name"] == (
            "kikoerumanager-library-index-materializer"
        )
        assert connect_args.get("sslmode") == "prefer"
    finally:
        dispose_materializer_engine()

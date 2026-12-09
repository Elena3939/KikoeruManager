"""把已提交的库存路径变更应用到仍在追赶的索引。"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace

from sqlalchemy import and_, exists, or_
from sqlalchemy.orm import aliased

from ...models.database import (
    LibraryIndexEntry, LibraryIndexMutationLedger, LibraryIndexMutationOperation,
    LibraryIndexStatus,
)
from ._helpers import extract_rjcode
from .types import IndexEntry


@dataclass(frozen=True, slots=True)
class PathChange:
    source_library_id: str
    source_path: str
    source_seq: int
    scope: str
    target_library_id: str | None = None
    target_path: str | None = None
    target_seq: int | None = None
    operation_id: str = ""

    def covers(self, path: str, root: str) -> bool:
        return path == root or (self.scope == "subtree" and path.startswith(root + "/"))


def project_entry(entry: IndexEntry, changes: list[PathChange], roots: dict[str, str]) -> IndexEntry | None:
    library_id, path = entry.library_id, entry.relative_path
    seq = entry.materialized_seq
    changed = False
    for change in changes:
        if library_id == change.source_library_id and seq < change.source_seq and change.covers(
            path, change.source_path,
        ):
            if not change.target_library_id or not change.target_path:
                return None
            library_id = change.target_library_id
            path = change.target_path + path[len(change.source_path):]
            seq = change.target_seq or 0
            changed = True
        elif (
            library_id == change.target_library_id and change.target_seq is not None
            and seq < change.target_seq and change.target_path and change.covers(path, change.target_path)
        ):
            # 覆盖移动时，目标索引里的旧对象不能继续出现。
            return None
    if not changed:
        return None
    parent, _, name = path.rpartition("/")
    root = roots.get(library_id)
    if root is None:
        return None
    absolute = os.path.join(root, *path.split("/"))
    return replace(
        entry, library_id=library_id, relative_path=path, absolute_path=absolute,
        name=name, parent_path=parent, depth=path.count("/") + 1,
        rjcode=extract_rjcode(name) or extract_rjcode(path) or extract_rjcode(absolute),
        materialized_seq=seq,
    )


def pending_changes(db, library_id: str) -> list[PathChange]:
    ledger = LibraryIndexMutationLedger
    other = aliased(ledger)
    operation = LibraryIndexMutationOperation
    pending = exists().where(other.operation_id == ledger.operation_id, other.applied_at.is_(None))
    kinds = ("move", "rename")
    if db.query(ledger.id).filter(
        ledger.library_id == library_id, ledger.kind.in_(kinds),
        or_(ledger.applied_at.is_(None), pending),
    ).first() is None:
        return []
    pending_ids = db.query(ledger.operation_id).filter(
        ledger.applied_at.is_(None), ledger.kind.in_(kinds),
    )
    rows = db.query(operation.actual_result).filter(
        operation.operation_id.in_(pending_ids), operation.state == "committed",
    ).order_by(operation.finalized_at, operation.operation_id)
    return [
        PathChange(**change)
        for (result,) in rows
        for change in (result or {}).get("path_changes", [])
    ]


def source_rows(db, changes: list[PathChange], row_to_entry) -> list[IndexEntry]:
    filters = []
    entry = LibraryIndexEntry
    status = LibraryIndexStatus
    for change in changes:
        if not change.target_library_id:
            continue
        root = change.source_path
        scope = entry.relative_path == root
        if change.scope == "subtree":
            scope = or_(scope, and_(entry.relative_path >= root + "/", entry.relative_path < root + "0"))
        filters.append(and_(entry.library_id == change.source_library_id, scope, entry.materialized_seq < change.source_seq))
    if not filters:
        return []
    return [
        row_to_entry(row) for row in db.query(entry).join(status, status.library_id == entry.library_id).filter(
            entry.generation == status.active_generation, entry.materialized_seq <= status.materialized_seq,
            or_(*filters),
        )
    ]


def projected_entries(db, library_id, root, changes, row_to_entry):
    """只读变更源范围；同一路径在索引交接期只取最新的对象。"""
    reachable = {library_id}
    for change in reversed(changes):
        if change.target_library_id in reachable:
            reachable.add(change.source_library_id)
    roots = {library_id: root}
    result: dict[str, IndexEntry] = {}
    for entry in source_rows(db, [c for c in changes if c.source_library_id in reachable], row_to_entry):
        candidate = project_entry(entry, changes, roots)
        if candidate is None:
            continue
        previous = result.get(candidate.relative_path)
        if previous is None or previous.materialized_seq < candidate.materialized_seq:
            result[candidate.relative_path] = candidate
    return result


def affects_directory(changes: list[PathChange], library_id: str, parent: str) -> bool:
    for change in changes:
        for lid, path in (
            (change.source_library_id, change.source_path),
            (change.target_library_id, change.target_path),
        ):
            if lid == library_id and path is not None and (
                path.rpartition("/")[0] == parent or change.covers(parent, path)
            ):
                return True
    return False

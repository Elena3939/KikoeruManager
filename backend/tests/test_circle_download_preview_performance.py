from unittest.mock import AsyncMock

import pytest

from app.core.asmr_resource_service import ASMRResourceService, ASMRSourceMissingError, ASMRSourceUnavailableError


@pytest.mark.asyncio
async def test_confirmed_asmr_miss_is_cached_but_upstream_error_is_retried(monkeypatch):
    service = ASMRResourceService()
    fetch = AsyncMock(side_effect=[
        ASMRSourceMissingError('未收录'),
        ASMRSourceUnavailableError('源站不可用'),
        ({'title': '作品'}, []),
    ])
    monkeypatch.setattr(service, '_fetch_remote_source_payload', fetch)
    with pytest.raises(ASMRSourceMissingError):
        await service._get_remote_source_payload('RJ123456')
    with pytest.raises(ASMRSourceMissingError):
        await service._get_remote_source_payload('RJ123456')
    fetch.assert_awaited_once()

    with pytest.raises(ASMRSourceUnavailableError):
        await service._get_remote_source_payload('RJ123457')
    assert await service._get_remote_source_payload('RJ123457') == ({'title': '作品'}, [])
    assert fetch.await_count == 3


def test_resource_catalog_reads_existing_rows_once_per_work(monkeypatch, db_session):
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from app.core import asmr_resource_service
    from app.models.database import ASMRResourceRecord

    connection = db_session.connection()
    monkeypatch.setattr(asmr_resource_service, 'SessionLocal', lambda: Session(bind=connection))
    service = ASMRResourceService()
    resources = [dict(relative_path=f'audio/{index}.wav', file_name=f'{index}.wav') for index in range(80)]
    service._upsert_resource_records('RJ123456', {}, resources)
    selects = []

    def record_select(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('SELECT') and 'asmr_resource_records' in statement:
            selects.append(statement)

    event.listen(connection, 'before_cursor_execute', record_select)
    try:
        service._upsert_resource_records('RJ123456', {}, [dict(row, size_bytes=123) for row in resources])
    finally:
        event.remove(connection, 'before_cursor_execute', record_select)

    rows = db_session.query(ASMRResourceRecord).filter_by(rjcode='RJ123456').all()
    assert len(selects) == 1
    assert len(rows) == 80
    assert all(row.size_bytes == 123 for row in rows)

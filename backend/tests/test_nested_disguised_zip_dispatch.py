"""嵌套伪装 ZIP 分卷的真实解压回归。"""
import io
import os
import struct
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.extract_service import ExtractService
from app.core.task_engine import Task, TaskType


@pytest.mark.asyncio
@pytest.mark.parametrize("tail_first", [False, True])
@pytest.mark.parametrize("tail_suffix", ["zﾉｾｳ\uf8f1ip", "zip"])
async def test_nested_scan_extracts_disguised_zip_group_once(
    tmp_path, monkeypatch, tail_first, tail_suffix,
):
    extract_service = ExtractService()
    extract_service.config.storage.temp_path = str(tmp_path)
    output_path = tmp_path / "probe-output"
    output_path.mkdir()
    main_volume = output_path / f"RJ01719148.{tail_suffix}"
    first_volume = output_path / "RJ01719148.zﾉｾｳ\uf8f101"
    inner = io.BytesIO()
    audio = b"audio payload" * 500
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("audio.wav", audio)
    wrapper = io.BytesIO()
    with zipfile.ZipFile(wrapper, "w") as archive:
        archive.writestr("RJ01719148.z删除ip", inner.getvalue())

    # 首卷保留分卷标记和文件头；尾卷从数据中间开始，仅保存后半段和中央目录。
    data = bytearray(wrapper.getvalue())
    split = 2048
    eocd = len(data) - 22
    central_offset = struct.unpack_from("<L", data, eocd + 16)[0]
    struct.pack_into("<L", data, central_offset + 42, 4)
    struct.pack_into("<HH", data, eocd + 4, 1, 1)
    struct.pack_into("<L", data, eocd + 16, central_offset - split)
    parts = [(first_volume, b"PK\x07\x08" + data[:split]), (main_volume, data[split:])]
    for path, contents in reversed(parts) if tail_first else parts:
        path.write_bytes(contents)

    task = Task(
        task_type=TaskType.EXTRACT,
        source_path=str(tmp_path / "RJ01719148.zip"),
        metadata={},
    )

    # Windows 不保证按创建顺序枚举，显式覆盖两种扫描顺序。
    original_walk = os.walk

    def walk(path, *args, **kwargs):
        for root, dirs, files in original_walk(path, *args, **kwargs):
            if Path(root) == output_path:
                prioritized = [item[0].name for item in (parts[::-1] if tail_first else parts)]
                files = [name for name in prioritized if name in files] + [
                    name for name in files if name not in prioritized
                ]
            yield root, dirs, files

    monkeypatch.setattr(os, "walk", walk)
    with patch.object(
        extract_service,
        "_try_extract_nested_direct",
        wraps=extract_service._try_extract_nested_direct,
    ) as extract_mock:
        result = await extract_service._extract_nested_archives(str(output_path), task)

    assert result == 2
    calls = [Path(call.args[0]) for call in extract_mock.await_args_list]
    assert calls[0] == main_volume
    assert len(calls) == 2
    assert not task.task_metadata.get("nested_incomplete")
    assert not task.task_metadata.get("nested_archive_failures")
    assert not main_volume.exists()
    assert not first_volume.exists()
    assert [path.read_bytes() for path in output_path.rglob("audio.wav")] == [audio]

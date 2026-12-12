from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.core.linked_subtitle_import_service import LinkedSubtitleImportService
from app.core.rj_subtitle_service import RJSubtitleService
from app.core.task_engine import Task, TaskType


def test_stage_dedupes_audio_extensions_only_when_bytes_match(tmp_path):
    service = object.__new__(LinkedSubtitleImportService)
    service.subtitle_service = RJSubtitleService()
    subtitles = []
    for folder, name, content in [
        ("通常/MP3", "轨道.mp3.vtt", "WEBVTT\n\n00:00.000 --> 00:01.000\n文本"),
        ("通常/WAV", "轨道.wav.vtt", "WEBVTT\n\n00:00.000 --> 00:01.000\n文本"),
        ("无音效/WAV", "轨道.wav.vtt", "WEBVTT\n\n00:00.100 --> 00:01.100\n文本"),
    ]:
        path = tmp_path / folder / name
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
        subtitles.append({"name": name, "path": str(path), "relative_path": f"{folder}/{name}"})

    result = service._prepare_workbench_stage_subtitles(subtitles)

    assert len(result["subtitles"]) == 2
    assert result["content_deduped_count"] == 1
    assert result["content_deduped_files"][0]["reason"] == "identical_bytes"
    assert {item["relative_path"] for item in result["subtitles"]} == {
        "通常/MP3/轨道.vtt", "无音效/WAV/轨道.vtt",
    }
    assert all(Path(item["path"]).exists() for item in subtitles)


def test_prune_workbench_copies_merges_identical_bytes_across_names(tmp_path):
    service = object.__new__(LinkedSubtitleImportService)
    service.subtitle_service = RJSubtitleService()
    contents = {
        "轨道.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\ntext",
        "轨道_2.vtt": b"WEBVTT\n\n00:00.100 --> 00:01.100\ntext",
        "轨道_3.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\ntext",
        "轨道_4.vtt": b"WEBVTT\n\n00:00.100 --> 00:01.100\ntext",
        "独立_2.vtt": b"same",
        "独立_3.vtt": b"same",
        "其他.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\ntext",
        "说明.txt": b"same",
    }
    for name, content in contents.items():
        (tmp_path / name).write_bytes(content)

    removed = service._prune_identical_workbench_copies(str(tmp_path))

    assert {Path(item["dropped_path"]).name for item in removed} == {
        "轨道_3.vtt", "轨道_4.vtt", "独立_3.vtt", "轨道.vtt",
    }
    assert {path.name for path in tmp_path.iterdir()} == set(contents) - {
        "轨道_3.vtt", "轨道_4.vtt", "独立_3.vtt", "轨道.vtt",
    }
    assert service._prune_identical_workbench_copies(str(tmp_path)) == []


@pytest.mark.asyncio
async def test_finalize_removes_identical_copies_before_publish(tmp_path):
    service = object.__new__(LinkedSubtitleImportService)
    service.subtitle_service = RJSubtitleService()
    subtitle_dir = tmp_path / "subtitles"
    subtitle_dir.mkdir()
    (subtitle_dir / "轨道.vtt").write_bytes(b"WEBVTT\nsame")
    (subtitle_dir / "轨道_2.vtt").write_bytes(b"WEBVTT\nsame")
    service._publish_workbench_to_target = AsyncMock(return_value="/target/subtitles")
    service._wait_for_published_subtitles = AsyncMock(return_value=[{"name": "轨道.vtt"}])
    task = Task(
        task_type=TaskType.RJ_SUBTITLE_FETCH,
        source_path=str(tmp_path),
        metadata={
            "source_mode": "linked_translation_archive_import",
            "target_library_id": "local",
            "target_folder_path": "/target",
            "subtitle_dir": str(subtitle_dir),
            "linked_workbench_root_dir": str(tmp_path),
        },
    )

    result = await service.finalize_manual_match_task(task)

    assert result["expected_file_count"] == 1
    assert not (subtitle_dir / "轨道_2.vtt").exists()
    assert len(task.task_metadata["identical_subtitle_copies_removed"]) == 1
    service._wait_for_published_subtitles.assert_awaited_once_with(
        library_id="local", subtitle_dir="/target/subtitles", expected_count=1,
    )


def test_stage_copy_and_pairing_preserve_scene_paths(tmp_path):
    service = object.__new__(LinkedSubtitleImportService)
    service.subtitle_service = RJSubtitleService()
    source = tmp_path / "source"
    for folder, content in [("场景1", b"first"), ("场景2", b"second"), ("场景3", b"first")]:
        path = source / folder / "音轨1.vtt"
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
    prepared = service._prepare_workbench_stage_subtitles(
        service._scan_source_subtitles(str(source)),
    )
    copied = service._copy_source_subtitles_to_workspace(
        prepared["subtitles"], destination_dir=str(tmp_path / "workbench"),
    )
    assert {item["relative_path"] for item in copied} == {
        "场景1/音轨1.vtt", "场景2/音轨1.vtt",
    }
    assert {Path(item["path"]).read_bytes() for item in copied} == {b"first", b"second"}
    groups = service.subtitle_service._group_subtitles(copied)
    assert len(groups) == 2
    assert {group["base_name"] for group in groups} == {"场景1/音轨1", "场景2/音轨1"}
    matched = service.subtitle_service.match_subtitles_to_audio(
        ["/audio/音轨1.wav", "/audio/音轨2.wav"], copied, enable_metadata_match=False,
    )
    assert len(matched["matches"]) == 2
    assert {item["subtitle_path"] for item in matched["matches"]} == {item["path"] for item in copied}


def test_clean_name_collision_uses_source_directories(tmp_path):
    service = object.__new__(LinkedSubtitleImportService)
    service.subtitle_service = RJSubtitleService()
    for name, content in [("音轨.mp3.vtt", b"mp3"), ("音轨.wav.vtt", b"wav")]:
        (tmp_path / name).write_bytes(content)
    result = service._prepare_workbench_stage_subtitles(service._scan_source_subtitles(str(tmp_path)))
    assert {item["relative_path"] for item in result["subtitles"]} == {
        "音轨.mp3/音轨.vtt", "音轨.wav/音轨.vtt",
    }
    copied = service._copy_source_subtitles_to_workspace(
        result["subtitles"], destination_dir=str(tmp_path / "output"),
    )
    assert len(service.subtitle_service._group_subtitles(copied)) == 2


@pytest.mark.parametrize("relative_path", ["../escape.vtt", "/escape.vtt", "C:/escape.vtt", r"..\escape.vtt"])
def test_copy_rejects_paths_outside_workbench(tmp_path, relative_path):
    service = object.__new__(LinkedSubtitleImportService)
    source = tmp_path / "source.vtt"
    source.write_bytes(b"text")
    with pytest.raises(ValueError, match="相对路径无效"):
        service._copy_source_subtitles_to_workspace(
            [{"path": str(source), "relative_path": relative_path}],
            destination_dir=str(tmp_path / "workbench"),
        )


def test_grouping_keeps_numeric_suffix_and_audio_format_variants():
    service = RJSubtitleService()
    files = [
        {"path": f"/subtitles/{name}", "name": name}
        for name in ["轨道.vtt", "轨道_2.vtt", "轨道.mp3.vtt", "轨道.wav.vtt"]
    ]
    groups = service._group_subtitles(files)
    assert sum(len(group["files"]) for group in groups) == 4
    assert len({group["base_name"] for group in groups}) == 4


def test_copy_preserves_existing_destination_on_retry(tmp_path):
    service = object.__new__(LinkedSubtitleImportService)
    source = tmp_path / "source.vtt"
    source.write_bytes(b"new")
    destination = tmp_path / "workbench"
    destination.mkdir()
    target = destination / "track.vtt"
    target.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        service._copy_source_subtitles_to_workspace(
            [{"path": str(source), "relative_path": "track.vtt"}],
            destination_dir=str(destination),
        )
    assert target.read_bytes() == b"existing"

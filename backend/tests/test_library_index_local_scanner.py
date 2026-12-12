from __future__ import annotations

from app.core.library_index._helpers import should_skip_name
from app.core.library_index.local_scanner import LocalScanner
from app.core.library_manager import LibraryManager


def test_should_skip_name_keeps_underscore_resources_visible() -> None:
    assert should_skip_name("_096.png") is False
    assert should_skip_name("_bonus") is False
    assert should_skip_name(".DS_Store") is True
    assert should_skip_name("#recycle") is True
    assert should_skip_name("@eaDir") is True
    assert should_skip_name("__MACOSX") is True
    assert LibraryManager._should_skip_entry(None, "_096.png") is False


def test_local_scanner_indexes_underscore_files_and_counts_their_size(tmp_path) -> None:
    root = tmp_path / "library"
    work = root / "RJ01476998"
    work.mkdir(parents=True)
    (work / "_096.png").write_bytes(b"underscore-resource")
    (work / "normal.png").write_bytes(b"normal")
    (work / ".DS_Store").write_bytes(b"hidden")

    entries = list(LocalScanner().scan("local-library", str(root)))
    by_path = {entry.relative_path: entry for entry in entries}

    assert "RJ01476998/_096.png" in by_path
    assert "RJ01476998/normal.png" in by_path
    assert "RJ01476998/.DS_Store" not in by_path
    assert by_path["RJ01476998"].file_count == 2
    assert by_path["RJ01476998"].size == len(b"underscore-resource") + len(b"normal")


def test_local_scanner_ignores_move_artifacts_but_keeps_similar_names(tmp_path) -> None:
    token = "1234567890abcdef1234567890abcdef"
    staged = tmp_path / f"RJ01476998.kikoerumanager-move-{token}.part"
    backup = tmp_path / f"RJ01476998.kikoerumanager-backup-{token}"
    for path in (staged, backup):
        path.mkdir()
        (path / "file.txt").touch()
    legitimate = f"RJ01476998.kikoerumanager-move-{token}.part.txt"
    (tmp_path / legitimate).touch()
    entries = LocalScanner().scan("local-library", str(tmp_path))
    assert {entry.relative_path for entry in entries if entry.relative_path} == {legitimate}


def test_local_scanner_excludes_download_temporary_files_and_counts_parent_stats(tmp_path) -> None:
    root = tmp_path / "library"
    root.mkdir()
    (root / "track.part").write_bytes(b"partial")
    (root / "track.aria2").write_bytes(b"control")
    (root / "track.part1.rar").write_bytes(b"volume")
    part_directory = root / "release.part"
    part_directory.mkdir()
    (part_directory / "track.zip").write_bytes(b"complete")

    rows = list(LocalScanner().scan("library", str(root)))
    by_path = {row.relative_path: row for row in rows}

    assert set(by_path) == {"", "track.part1.rar", "release.part", "release.part/track.zip"}
    assert by_path[""].size == len(b"volumecomplete")
    assert by_path[""].file_count == 2
    assert by_path["release.part"].size == len(b"complete")
    assert by_path["release.part"].file_count == 1

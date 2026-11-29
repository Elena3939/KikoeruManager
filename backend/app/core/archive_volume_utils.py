"""压缩包分卷组识别与大小统计工具。"""

import os
import re
import struct
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence


def normalize_part_volume_filename(filename: str) -> str:
    """仅调整 RAR 分卷密码提示的位置，不改动磁盘文件或丢弃提示。"""
    match = re.fullmatch(
        r"(?P<base>.+)\.part(?P<index>\d+)"
        r"(?P<inner>\([^()\\/]+\))?\.(?P<ext>rar)"
        r"(?P<outer>\([^()\\/]+\))?",
        filename,
        re.IGNORECASE,
    )
    if not match:
        return filename
    inner, outer = match.group("inner", "outer")
    if not (inner or outer) or (inner and outer and inner != outer):
        return filename
    hint = inner or outer
    base = match.group("base")
    if not base.endswith(hint):
        base += hint
    return f"{base}.part{match.group('index')}.{match.group('ext')}"


@dataclass(frozen=True)
class ArchiveVolumeGroup:
    """同一压缩包的分卷集合，volumes[0] 约定为首卷/主卷。"""

    base_name: str
    volumes: List[str]
    volume_type: str

    @property
    def main_path(self) -> str:
        return self.volumes[0] if self.volumes else ""

    @property
    def main_filename(self) -> str:
        return os.path.basename(self.main_path)


def sort_archive_volumes(paths: Iterable[str]) -> List[str]:
    """把同组分卷按主卷优先、编号升序排序。"""

    def key(path: str):
        name = normalize_part_volume_filename(os.path.basename(path)).lower()

        match = re.search(r"\.part(\d+)\.(rar|zip|7z|exe)$", name, re.IGNORECASE)
        if match:
            return (0, int(match.group(1)), name)

        match = re.search(r"\.part(\d+)$", name, re.IGNORECASE)
        if match:
            return (1, int(match.group(1)), name)

        match = re.search(r"\.7z\.(\d{3})$", name, re.IGNORECASE)
        if match:
            return (2, int(match.group(1)), name)

        if name.endswith(".7z"):
            return (2, 0, name)

        if name.endswith(".exe"):
            return (3, 0, name)

        match = re.search(r"\.e(\d{2})$", name, re.IGNORECASE)
        if match:
            return (4, int(match.group(1)), name)

        if name.endswith(".zip"):
            return (5, 0, name)

        match = re.search(r"\.z(\d{2})$", name, re.IGNORECASE)
        if match:
            return (6, int(match.group(1)), name)

        if name.endswith(".rar"):
            return (7, 0, name)

        match = re.search(r"\.r(\d{2})$", name, re.IGNORECASE)
        if match:
            return (8, int(match.group(1)), name)

        match = re.search(r"\.zip\.(\d{3})$", name, re.IGNORECASE)
        if match:
            return (9, int(match.group(1)), name)

        match = re.search(r"\.(\d{3})$", name, re.IGNORECASE)
        if match:
            return (10, int(match.group(1)), name)

        return (99, 0, name)

    return sorted(dict.fromkeys(paths), key=key)


def is_confirmed_zip_tail(
    path: str,
    directory: str,
    base_name: str,
    *,
    expected_volume_count: Optional[int] = None,
) -> bool:
    """校验 ZIP 尾卷的中央目录位置、磁盘编号和卷数。"""
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 65557))
            tail = stream.read(65557)
            offset = tail.rfind(b"PK\x05\x06")
            if offset < 0 or len(tail) - offset < 22:
                return False
            _, disk, cd_disk, entries, total, cd_size, cd_offset, comment = struct.unpack_from(
                "<4s4H2LH", tail, offset,
            )
            if offset + 22 + comment != len(tail):
                return False
            directory_end = size - len(tail) + offset
            locator_pos = directory_end - 20
            if locator_pos >= 0:
                stream.seek(locator_pos)
                locator = stream.read(20)
            else:
                locator = b""
            if locator[:4] == b"PK\x06\x07":
                _, record_disk, record_pos, disk_count = struct.unpack("<4sLQL", locator)
                if record_pos + 56 > locator_pos:
                    return False
                stream.seek(record_pos)
                record = stream.read(56)
                if len(record) != 56:
                    return False
                signature, record_size, _, _, disk64, cd_disk64, entries64, total64, cd_size64, cd_offset64 = struct.unpack(
                    "<4sQ2H2L4Q", record,
                )
                # ZIP64 记录及定位器必须完整衔接，不能把任意间隙当成合法尾记录。
                if (signature != b"PK\x06\x06" or record_size < 44
                        or record_pos + 12 + record_size != locator_pos
                        or record_disk != disk64 or disk_count != disk64 + 1):
                    return False
                classic = (disk, cd_disk, entries, total, cd_size, cd_offset)
                extended = (disk64, cd_disk64, entries64, total64, cd_size64, cd_offset64)
                sentinels = (0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
                if any(old != sentinel and old != new
                       for old, new, sentinel in zip(classic, extended, sentinels)):
                    return False
                disk, cd_disk, entries, total, cd_size, cd_offset = extended
                directory_end = record_pos
            if not (0 < disk < 99 and disk == cd_disk and entries == total and total > 0):
                return False
            if cd_offset + cd_size != directory_end:
                return False
            stream.seek(cd_offset)
            if stream.read(4) != b"PK\x01\x02":
                return False
        if expected_volume_count is not None:
            return expected_volume_count == disk + 1
        indices = sorted(
            int(match.group(1)) for name in os.listdir(directory)
            if (match := re.fullmatch(rf"{re.escape(base_name)}\.z(\d{{2}})", name, re.IGNORECASE))
        )
        return indices == list(range(1, disk + 1))
    except (OSError, struct.error):
        return False


def _detect_zip_exe_tail(
    directory: str, base: str, siblings: Sequence[str],
) -> Optional[ArchiveVolumeGroup]:
    """识别同名标准 .zNN 与被改名为 .exe 的 ZIP 尾卷。"""
    pattern = re.compile(rf"{re.escape(base)}\.(exe|z\d{{2}}|zip|zi-p?)", re.IGNORECASE)
    parts: dict[int, str] = {}
    tail = None
    for name in siblings:
        match = pattern.fullmatch(name)
        if not match:
            continue
        suffix = match.group(1).lower()
        path = os.path.join(directory, name)
        if suffix == "exe":
            if tail is not None:
                return None
            tail = path
        elif suffix.startswith("z") and suffix[1:].isdigit():
            index = int(suffix[1:])
            if index in parts:
                return None
            parts[index] = path
        elif os.path.isfile(path):
            return None
    if not tail or not parts or sorted(parts) != list(range(1, len(parts) + 1)):
        return None
    ordered = [parts[index] for index in range(1, len(parts) + 1)]
    try:
        if not all(os.path.isfile(path) for path in ordered):
            return None
        with open(ordered[0], "rb") as stream:
            if stream.read(8) != b"PK\x07\x08PK\x03\x04":
                return None
    except OSError:
        return None
    if not is_confirmed_zip_tail(tail, directory, base, expected_volume_count=len(ordered) + 1):
        return None
    return ArchiveVolumeGroup(os.path.basename(tail)[:-4], [tail, *ordered], "zip_exe_tail")


def detect_archive_volume_group(
    file_path: str,
    sibling_names: Optional[Sequence[str]] = None,
) -> Optional[ArchiveVolumeGroup]:
    """从任意分卷成员定位整组分卷；单文件压缩包返回 None。"""

    directory = os.path.dirname(file_path)
    filename = normalize_part_volume_filename(os.path.basename(file_path))
    if sibling_names is None:
        try:
            siblings = os.listdir(directory)
        except OSError:
            return None
    else:
        siblings = list(sibling_names)

    # 保留目录中真实的大小写。Docker/Linux 的文件系统大小写敏感，不能靠
    # f"{base}.zip" 重新拼接路径，否则 Foo.ZIP + Foo.Z01 会漏掉主卷。
    sibling_by_casefold = {str(name).casefold(): str(name) for name in siblings}

    def existing(name: str) -> str:
        actual = sibling_by_casefold.get(str(name).casefold(), str(name))
        return os.path.join(directory, actual)

    def collect(pattern: str) -> List[str]:
        regex = re.compile(pattern, re.IGNORECASE)
        return [
            existing(name) for name in siblings
            if regex.fullmatch(normalize_part_volume_filename(name))
        ]

    match = re.fullmatch(r"(?P<base>.+)\.part\d+\.(?:rar|zip|7z|exe)", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = collect(rf"{re.escape(base)}\.part\d+\.(?:rar|zip|7z|exe)")
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "part")

    match = re.fullmatch(r"(?P<base>.+)\.part\d+", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = collect(rf"{re.escape(base)}\.part\d+")
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "part_no_ext")

    match = re.fullmatch(r"(?P<base>.+)\.7z\.\d{3}", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = collect(rf"{re.escape(base)}\.7z\.\d{{3}}")
        renamed_main = existing(f"{base}.7z")
        if os.path.isfile(renamed_main):
            volumes.append(renamed_main)
        if len(volumes) > 1:
            volume_type = (
                "7z_main_with_ext"
                if os.path.isfile(renamed_main)
                and not any(
                    os.path.basename(path).lower().endswith(".7z.001")
                    for path in volumes
                )
                else "7z"
            )
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), volume_type)

    # 某些下载器把真正的 .7z.001 首卷错误改名为 .7z，但后续卷仍保留
    # .7z.002、.7z.003。必须先把它们归为一组，交给解压层报告“缺少
    # 标准首卷”，不能让 .7z 被当成普通单体压缩包。
    match = re.fullmatch(r"(?P<base>.+)\.7z", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        main = existing(filename)
        volumes = [main] if os.path.isfile(main) else []
        volumes.extend(collect(rf"{re.escape(base)}\.7z\.\d{{3}}"))
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "7z_main_with_ext")

    match = re.fullmatch(r"(?P<base>.+)\.zip\.\d{3}", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = collect(rf"{re.escape(base)}\.zip\.\d{{3}}")
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "zip_numeric_remapped")

    match = re.fullmatch(r"(?P<base>.+)\.(exe|z\d{2})", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        tail_name = f"{base}.exe".casefold()
        if tail_name in sibling_by_casefold:
            group = _detect_zip_exe_tail(directory, base, siblings)
            if group:
                return group

    match = re.fullmatch(r"(?P<base>.+)\.(?:zip|z\d{2})", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = []
        zip_path = existing(f"{base}.zip")
        if os.path.isfile(zip_path):
            volumes.append(zip_path)
        volumes.extend(collect(rf"{re.escape(base)}\.z\d{{2}}"))
        if len(volumes) <= 1:
            volumes.extend(collect(rf"{re.escape(base)}\.\d{{3}}"))
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "zip_z")

    match = re.fullmatch(r"(?P<base>.+)\.(?:exe|e\d{2})", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = []
        exe_path = existing(f"{base}.exe")
        if os.path.isfile(exe_path):
            volumes.append(exe_path)
        volumes.extend(collect(rf"{re.escape(base)}\.e\d{{2}}"))
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "exe_e")

    match = re.fullmatch(r"(?P<base>.+)\.(?:rar|r\d{2})", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = []
        rar_path = existing(f"{base}.rar")
        if os.path.isfile(rar_path):
            volumes.append(rar_path)
        volumes.extend(collect(rf"{re.escape(base)}\.r\d{{2}}"))
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "rar_old")

    match = re.fullmatch(r"(?P<base>.+)\.\d{3}", filename, re.IGNORECASE)
    if match:
        base = match.group("base")
        volumes = []
        zip_path = existing(f"{base}.zip")
        if os.path.isfile(zip_path):
            volumes.append(zip_path)
        volumes.extend(collect(rf"{re.escape(base)}\.\d{{3}}"))
        if len(volumes) > 1:
            return ArchiveVolumeGroup(base, sort_archive_volumes(volumes), "numeric")

    return None


def get_archive_volume_paths(file_path: str) -> List[str]:
    """返回同组分卷路径；单文件返回自身。"""

    group = detect_archive_volume_group(file_path)
    return group.volumes if group else [file_path]


def archive_source_identity(file_path: str) -> Optional[dict]:
    """归档和所有已识别分卷共同决定缓存身份，增删或替换任一卷均失效。"""
    if not file_path:
        return None
    try:
        absolute_path = os.path.abspath(file_path)
        filename = normalize_part_volume_filename(os.path.basename(file_path))
        # 普通 7z、伪装媒体和可执行后端不需要枚举兄弟项；ZIP/RAR 等尾卷仍需跟踪增删。
        may_have_volumes = re.search(
            r"(?:\.part\d+(?:\.(?:rar|zip|7z|exe))?|\.(?:zip|rar|exe|[zer]\d{2}|\d{3}))$",
            filename, re.IGNORECASE,
        )
        paths = set(get_archive_volume_paths(absolute_path)) if may_have_volumes else set()
        paths.add(absolute_path)
        # 截断 ZIP 尾卷的格式判定仍由解压器负责，这里只跟踪同名兄弟卷变化。
        if file_path.lower().endswith(".zi"):
            base = os.path.basename(file_path)[:-3]
            directory = os.path.dirname(os.path.abspath(file_path))
            paths.update(
                os.path.join(directory, name) for name in os.listdir(directory)
                if re.fullmatch(rf"{re.escape(base)}\.z\d{{2}}", name, re.IGNORECASE)
            )
        members = []
        for path in sorted(paths):
            info = os.stat(path)
            members.append([path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])
        return {"members": members}
    except OSError:
        return None


def get_archive_total_size(file_path: str) -> int:
    """统计压缩包总大小，分卷包返回整组大小。"""

    total = 0
    for path in get_archive_volume_paths(file_path):
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total

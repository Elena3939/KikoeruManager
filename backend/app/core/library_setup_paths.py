"""库存配置用的目录导航，不依赖已创建的库存。"""

import os
from pathlib import Path, PureWindowsPath
import re
import threading

from .library_index._helpers import should_skip_name, should_skip_relative_path


PAGE_SIZE = 100
_WINDOWS_PICKER_LOCK = threading.Lock()
_EPHEMERAL_FILESYSTEMS = {
    "overlay", "aufs", "tmpfs", "ramfs", "proc", "sysfs", "devtmpfs", "devpts",
    "cgroup", "cgroup2", "mqueue", "securityfs", "debugfs", "tracefs", "pstore",
    "fusectl", "configfs", "squashfs",
}
_INTERNAL_DOCKER_MOUNTS = ("/app/config", "/app/data", "/app/postgres")


class SetupPathError(ValueError):
    pass


def _windows_drives() -> list[str]:
    if hasattr(os, "listdrives"):
        return sorted(os.listdrives())
    from ctypes import WinDLL

    mask = WinDLL("kernel32", use_last_error=True).GetLogicalDrives()
    if not mask:
        raise OSError("无法读取 Windows 盘符")
    return [f"{chr(65 + index)}:\\" for index in range(26) if mask & (1 << index)]


def _is_windows_drive_path(raw: str) -> bool:
    path = PureWindowsPath(raw)
    return path.is_absolute() and bool(re.fullmatch(r"[A-Za-z]:", path.drive))


def _local_path(raw: str, windows: bool) -> Path:
    if not raw or "\0" in raw:
        raise SetupPathError("请选择目录")
    if windows:
        if not _is_windows_drive_path(raw) or ":" in raw[2:]:
            raise SetupPathError("请输入带盘符的绝对路径，例如 D:\\Library")
    elif not raw.startswith("/"):
        raise SetupPathError("请输入从 / 开始的绝对路径")
    path = Path(raw).resolve(strict=True)
    if should_skip_relative_path(str(path)):
        raise SetupPathError("请选择业务目录，不能使用系统元数据或隐藏目录")
    if windows and not _is_windows_drive_path(str(path)):
        raise SetupPathError("请选择后端可用盘符下的目录")
    return path


def _unescape_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _is_internal_docker_mount(mountpoint: str) -> bool:
    return any(
        mountpoint == internal or mountpoint.startswith(internal + "/")
        for internal in _INTERNAL_DOCKER_MOUNTS
    )


def _is_container() -> bool:
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def _docker_persistent_mounts() -> list[Path]:
    if not _is_container():
        return []
    roots: set[Path] = set()
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as mountinfo:
            for line in mountinfo:
                left, separator, right = line.partition(" - ")
                if not separator:
                    continue
                fields = left.split()
                filesystem = right.split(maxsplit=1)[0].lower()
                mountpoint = _unescape_mount_path(fields[4])
                if (
                    mountpoint == "/"
                    or _is_internal_docker_mount(mountpoint)
                    or filesystem in _EPHEMERAL_FILESYSTEMS
                    or not os.path.isdir(mountpoint)
                ):
                    continue
                roots.add(Path(mountpoint).resolve(strict=True))
    except OSError as exc:
        raise SetupPathError("无法读取容器挂载目录，请检查 /proc/self/mountinfo") from exc
    return sorted(roots, key=lambda path: (len(path.parts), str(path)))


def _within_mount(path: Path, mounts: list[Path]) -> bool:
    return any(path == mount or mount in path.parents for mount in mounts)


def local_setup_paths(raw: str, offset: int, *, select: bool = False) -> dict:
    windows = os.name == "nt"
    platform = "windows" if windows else "linux"
    if windows and not raw and not select:
        return {
            "platform": platform, "path": "", "parent": None, "selectable": False,
            "folders": [{"name": drive, "path": drive} for drive in _windows_drives()],
            "next_offset": None,
        }

    in_container = not windows and _is_container()
    mounts = _docker_persistent_mounts() if in_container else []
    if in_container and not mounts:
        if select:
            raise SetupPathError("容器没有可用的持久化挂载目录，请先配置 Docker 卷")
        if raw:
            raise SetupPathError("容器没有可用的持久化挂载目录，请先配置 Docker 卷")
        return {
            "platform": platform, "path": "", "parent": None, "selectable": False,
            "folders": [], "next_offset": None,
        }
    if in_container and not raw and not select:
        return {
            "platform": platform, "path": "", "parent": None, "selectable": False,
            "folders": [{"name": str(mount), "path": str(mount)} for mount in mounts],
            "next_offset": None,
        }
    if in_container and not raw and select:
        raise SetupPathError("请从持久化挂载目录中选择库存位置")
    path = _local_path(raw if windows or select else raw or "/", windows)
    if in_container and not _within_mount(path, mounts):
        raise SetupPathError("Docker 库存必须位于已挂载的持久化目录内")
    if select and not windows and path == path.parent:
        raise SetupPathError("请选择具体库存目录")
    with os.scandir(path) as entries:
        if select:
            return {"platform": platform, "path": str(path)}
        names = sorted((item.name for item in entries
                        if not should_skip_name(item.name) and item.is_dir(follow_symlinks=False)),
                       key=lambda name: (name.casefold(), name))

    parent = str(path.parent) if path.parent != path else ("" if windows else None)
    if in_container:
        mount = max((root for root in mounts if root == path or root in path.parents), key=lambda root: len(root.parts))
        if path == mount:
            parent = None
        selectable = True
        folders = [{"name": str(root), "path": str(root)} for root in mounts] if not raw else [
            {"name": name, "path": str(path / name)} for name in names[offset:offset + PAGE_SIZE]
        ]
        next_offset = None if not raw or offset + PAGE_SIZE >= len(names) else offset + PAGE_SIZE
    else:
        selectable = windows or path != path.parent
        folders = [{"name": name, "path": str(path / name)} for name in names[offset:offset + PAGE_SIZE]]
        next_offset = offset + PAGE_SIZE if offset + PAGE_SIZE < len(names) else None
    return {
        "platform": platform, "path": str(path), "parent": parent,
        "selectable": selectable,
        "folders": folders,
        "next_offset": next_offset,
    }


def pick_windows_folder() -> str | None:
    if os.name != "nt":
        raise SetupPathError("系统文件夹选择器仅适用于 Windows 后端")
    if not _WINDOWS_PICKER_LOCK.acquire(blocking=False):
        raise SetupPathError("已有一个文件夹选择窗口打开")
    root = None
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        app_icon = Path(__file__).resolve().parents[2] / "folder_picker.ico"
        if app_icon.is_file():
            root.iconbitmap(default=str(app_icon))
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(parent=root, title="选择库存文件夹", mustexist=True)
        return str(Path(selected).resolve(strict=True)) if selected else None
    except SetupPathError:
        raise
    except Exception as exc:
        raise SetupPathError("无法打开 Windows 文件夹选择器") from exc
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        _WINDOWS_PICKER_LOCK.release()


def synology_setup_path(raw: str) -> str:
    if not raw:
        return "/"
    if not raw.startswith("/") or "\0" in raw:
        raise SetupPathError("请输入以 / 开头的群晖共享目录路径")
    parts = [part for part in raw.split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise SetupPathError("群晖路径不能包含 . 或 .. 目录")
    if should_skip_relative_path(raw):
        raise SetupPathError("请选择业务目录，不能使用系统元数据或隐藏目录")
    return "/" + "/".join(parts)

"""下载器控制目录和临时文件的公共识别规则。"""

import os


_CONTROL_DIRECTORIES = frozenset({
    ".aria2-rpc",
    ".baidu-netdisk-staging",
    ".google-drive-staging",
    ".mega-staging",
})
_ARIA2_SUFFIX = ".aria2"


def is_download_control_directory(name: str) -> bool:
    return name.lower() in _CONTROL_DIRECTORIES


def is_download_temporary_file_name(name: str) -> bool:
    return name.lower().endswith((".part", _ARIA2_SUFFIX))


def aria2_payload_path(path: str) -> str | None:
    """将 sidecar 路径映射到同目录下的准确文件名。"""
    name = os.path.basename(path)
    if len(name) > len(_ARIA2_SUFFIX) and name.lower().endswith(_ARIA2_SUFFIX):
        return path[:-len(_ARIA2_SUFFIX)]
    return None

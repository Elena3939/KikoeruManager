"""按 BaiduPCS-Go 文件任务编号解析上传，避免并发文件进度相互覆盖。"""
import math
import re
import time
from collections import Counter


PCS_USER_AGENT = "netdisk;P2SP;3.0.0.8;netdisk;11.12.3;ANG-AN00;android-android;10.0;JSbridge4.4.0;jointBridge;1.1.0;"
_SIZE = r"(\d+(?:\.\d+)?)\s*([KMGTPE]?i?B)"
_TERMINAL = {"completed", "skipped", "failed", "cancelled"}


def size_bytes(value, unit):
    power = {"B": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5, "E": 6}[unit.upper()[0]]
    return int(float(value) * 1024 ** power)


class BaiduUploadProgress:
    def __init__(self, rows):
        self.rows = rows
        self.paths = {row["source_path"].replace("\\", "/"): row for row in rows}
        self.tasks = {}
        self.active = {}
        self.counts = Counter(row["status"] for row in rows)
        self.total = sum(row["size"] for row in rows)
        self.transferred = sum(row.get("uploaded", 0) for row in rows)
        self.skipped_bytes = sum(row["size"] for row in rows if row["status"] == "skipped")
        self.changes = {row['id']: dict(row) for row in rows}
        self.last_emit = 0

    def update(self, row, **values):
        self.counts[row["status"]] -= 1
        self.transferred -= row.get("uploaded", 0)
        self.skipped_bytes -= row["size"] if row["status"] == "skipped" else 0
        row.update(values, snapshot_at_ms=time.time_ns() // 1_000_000)
        self.counts[row["status"]] += 1
        self.transferred += row.get("uploaded", 0)
        self.skipped_bytes += row["size"] if row["status"] == "skipped" else 0
        if row["status"] in _TERMINAL:
            row["speed_bytes_per_sec"] = 0
            self.active.pop(row["id"], None)
        else:
            self.active[row["id"]] = row
        self.changes[row["id"]] = dict(row)

    def consume(self, line):
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        match = re.match(r"\[([^\]]+)\]\s*(.*)", text)
        if not match:
            return None, False
        key, body = match.groups()
        if body.startswith(("加入上传队列: ", "准备上传: ")):
            path = body.split(": ", 1)[1].replace("\\", "/")
            row = self.paths.get(path)
            if row:
                self.tasks[key] = row
        row = self.tasks.get(key)
        if row is None:
            return None, False
        values = {}
        boundary = False
        if body.startswith("准备上传: "):
            values.update(status="uploading", phase="preparing", speed_bytes_per_sec=0)
            boundary = True
        if "上传文件成功" in body or "秒传成功" in body:
            values.update(status="completed", uploaded=row["size"], progress=100, phase="completed", failure_reason="")
            boundary = True
        elif "跳过" in body and ("已存在" in body or "未发生改变" in body):
            values.update(status="skipped", uploaded=0, progress=100, phase="skipped")
            boundary = True
        elif "重试" in body:
            retry = re.search(r"重试\s*(\d+)/(\d+)", body)
            values.update(status="uploading", phase="retrying", speed_bytes_per_sec=0)
            if retry:
                values["retry_count"] = int(retry[1])
        elif any(word in body for word in ("错误", "失败", "不可读", "无法上传", "超过剩余空间", "非法字符")):
            values.update(status="failed", phase="failed", failure_reason=body)
            boundary = True
        elif "计算" in body:
            values.update(status="uploading", phase="hashing", speed_bytes_per_sec=0)
        elif "开始上传" in body:
            values.update(status="uploading", phase="uploading")
        progress = re.search(_SIZE + r"\s*/\s*" + _SIZE, body, re.I)
        if progress:
            done = min(row["size"], size_bytes(progress[1], progress[2]))
            values.update(status="uploading", phase="uploading", uploaded=max(row.get("uploaded", 0), done))
            values["progress"] = min(99, int(values["uploaded"] * 100 / max(1, row["size"])))
        speed = re.search(_SIZE + r"\s*/s", body, re.I)
        if speed:
            values["speed_bytes_per_sec"] = size_bytes(speed[1], speed[2])
        if not values:
            return row, False
        self.update(row, **values)
        return row, boundary

    def snapshot(self, status="uploading", current=None):
        if not current or current.get("status") in _TERMINAL:
            current = next(iter(self.active.values()), {})
        running = status == "uploading"
        active = list(self.active.values()) if running else []
        speed = sum(row.get("speed_bytes_per_sec", 0) for row in active if row.get("phase") == "uploading")
        skipped_bytes = self.skipped_bytes
        remaining = max(0, self.total - self.transferred - skipped_bytes)
        phase = current.get("phase", "preparing") if running else status
        return {
            "status": status, "phase": phase, "stage": phase,
            "total_files": len(self.rows), "completed_files": self.counts["completed"],
            "failed_files": self.counts["failed"], "skipped_files": self.counts["skipped"],
            "active_file_count": len(active), "total_bytes": self.total,
            "transferred_bytes": self.transferred, "skipped_bytes": skipped_bytes,
            "speed_bytes_per_sec": speed, "backend_speed_bytes_per_sec": speed,
            "eta_seconds": math.ceil(remaining / speed) if speed > 0 and remaining > 0 else None,
            "current_file_name": current.get("name", "") if running else "",
            "current_relative_path": current.get("relative_path", "") if running else "",
            "current_file_total_bytes": current.get("size", 0),
            "current_file_uploaded_bytes": current.get("uploaded", 0),
            "retry_count": current.get("retry_count", 0),
            "snapshot_at_ms": time.time_ns() // 1_000_000,
            "speed_label": "百度网盘上传",
        }

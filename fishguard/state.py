"""检查点原子落盘与上游最新航迹库。

* :class:`Checkpoint` 只描述流游标(安全提交字节偏移 + 计数 + 最后帧),
  不携带坐标 —— 坐标的唯一权威来源是解析出的合法帧与
  ``latest_tracks.json`` 快照, 因此"回读陈旧检查点"绝不会把新坐标
  回滚成旧坐标。
* :class:`TrackStore` 按 ``msg_id`` 幂等去重(容忍检查点重叠续传导致的
  已读区段重发), 每艘船按 ``(ts, seq)`` 单调保留最新航迹。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .parser import Frame
from .protocol import TrackReport

CHECKPOINT_VERSION = 1


@dataclass(slots=True)
class Checkpoint:
    stream_id: str
    offset: int                       # 安全提交偏移(下一续读起点)
    bytes_total: int = 0              # 已喂入字节总数
    valid_frames: int = 0
    rejected_segments: int = 0
    last_msg_id: str | None = None
    last_seq: int | None = None
    updated_at: str = ""
    version: int = CHECKPOINT_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Checkpoint":
        return cls(
            stream_id=d["stream_id"],
            offset=int(d["offset"]),
            bytes_total=int(d.get("bytes_total", 0)),
            valid_frames=int(d.get("valid_frames", 0)),
            rejected_segments=int(d.get("rejected_segments", 0)),
            last_msg_id=d.get("last_msg_id"),
            last_seq=d.get("last_seq"),
            updated_at=d.get("updated_at", ""),
            version=int(d.get("version", CHECKPOINT_VERSION)),
        )


def _atomic_write_json(path: Path, payload: dict[str, Any], *, fsync: bool = True) -> None:
    """同目录临时文件 + fsync + 原子 replace, 崩溃不会留下半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        if fsync:
            # 目录项也落盘, 保证 replace  durable
            try:
                dfd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_checkpoint(path: str | Path, cp: Checkpoint) -> float:
    """落盘检查点, 返回耗时毫秒(供第三道硬关单独计时)。"""
    t0 = time.perf_counter()
    _atomic_write_json(Path(path), cp.to_dict())
    return (time.perf_counter() - t0) * 1000.0


def load_checkpoint(path: str | Path) -> Checkpoint:
    with open(path, "r", encoding="utf-8") as fh:
        return Checkpoint.from_dict(json.load(fh))


def report_to_dict(r: TrackReport) -> dict[str, Any]:
    return asdict(r)


def report_from_dict(d: dict[str, Any]) -> TrackReport:
    return TrackReport(
        seq=int(d["seq"]),
        msg_id=d["msg_id"],
        vessel_id=d["vessel_id"],
        vessel_name=d["vessel_name"],
        zone_name=d["zone_name"],
        sea_area=d["sea_area"],
        lat=float(d["lat"]),
        lon=float(d["lon"]),
        sog=float(d["sog"]),
        cog=float(d["cog"]),
        ts=int(d["ts"]),
    )


def save_latest_tracks(path: str | Path, store: "TrackStore") -> float:
    t0 = time.perf_counter()
    payload = {
        "version": CHECKPOINT_VERSION,
        "updated_at": _now_iso(),
        "vessels": {vid: report_to_dict(r) for vid, r in sorted(store.latest.items())},
        "timeline": list(store.timeline),
    }
    _atomic_write_json(Path(path), payload)
    return (time.perf_counter() - t0) * 1000.0


def load_latest_tracks(path: str | Path) -> dict[str, TrackReport]:
    """读取最新航迹快照 -> vessel_id -> TrackReport。"""
    with open(path, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    return {vid: report_from_dict(d) for vid, d in payload.get("vessels", {}).items()}


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TrackStore:
    """合法帧的幂等入库与每船最新航迹。"""

    def __init__(self) -> None:
        self.latest: dict[str, TrackReport] = {}
        self._seen_msg_ids: set[str] = set()
        self.timeline: list[str] = []  # 首次见到的 msg_id 顺序
        self.frame_count: int = 0

    def apply_frame(self, frame: Frame) -> bool:
        """摄入一帧; 重复 msg_id(重叠重传)返回 False 且不改状态。"""
        r = frame.report
        if r.msg_id in self._seen_msg_ids:
            return False
        self._seen_msg_ids.add(r.msg_id)
        self.timeline.append(r.msg_id)
        self.frame_count += 1
        cur = self.latest.get(r.vessel_id)
        if cur is None or (r.ts, r.seq) > (cur.ts, cur.seq):
            self.latest[r.vessel_id] = r
        return True

    def apply_events(self, events: list[object]) -> int:
        n = 0
        for ev in events:
            if isinstance(ev, Frame) and self.apply_frame(ev):
                n += 1
        return n

    def get(self, vessel_id: str) -> TrackReport | None:
        return self.latest.get(vessel_id)

    def require(self, vessel_id: str) -> TrackReport:
        r = self.latest.get(vessel_id)
        if r is None:
            raise KeyError(f"no legal track for vessel {vessel_id}")
        return r

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {vid: report_to_dict(r) for vid, r in sorted(self.latest.items())}

    @classmethod
    def from_snapshot(cls, vessels: dict[str, dict[str, Any]]) -> "TrackStore":
        store = cls()
        for vid, d in vessels.items():
            r = report_from_dict(d)
            store.latest[vid] = r
            store._seen_msg_ids.add(r.msg_id)
            store.timeline.append(r.msg_id)
            store.frame_count += 1
        return store

    @classmethod
    def from_reports(cls, vessels: dict[str, TrackReport]) -> "TrackStore":
        """从已反序列化的 ``vessel_id -> TrackReport`` 快照重建最新航迹库。"""
        store = cls()
        for vid, r in vessels.items():
            store.latest[vid] = r
            store._seen_msg_ids.add(r.msg_id)
            store.timeline.append(r.msg_id)
            store.frame_count += 1
        return store

    def checkpoint(self, stream_id: str, *, offset: int, bytes_total: int,
                  valid_frames: int, rejected_segments: int,
                  last_msg_id: str | None, last_seq: int | None,
                  updated_at: str | None = None) -> Checkpoint:
        return Checkpoint(
            stream_id=stream_id,
            offset=offset,
            bytes_total=bytes_total,
            valid_frames=valid_frames,
            rejected_segments=rejected_segments,
            last_msg_id=last_msg_id,
            last_seq=last_seq,
            updated_at=updated_at or _now_iso(),
        )

"""把解析器、航迹库与检查点串成可交付的流式处理管线。

提供:

* 多种分片计划(整段 / 单字节慢滴 / 定长 / 随机切口 / 指定切口),
  包括零长片 —— 用于证明任意切口下结果与整段直读一致;
* :func:`parse_stream` 一次跑完"喂片 -> flush -> 幂等入库 -> 检查点";
* :func:`resume_with_overlap` 模拟在任意偏移断链、借检查点续接,
  并允许链路重传已读区段(overlap), 由 ``msg_id`` 去重保证总账一致。
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .parser import (
    BlockPrescanParser,
    ByteStateMachineParser,
    Event,
    Frame,
    Rejected,
)
from .state import (
    Checkpoint,
    TrackStore,
    load_checkpoint,
    save_checkpoint,
    save_latest_tracks,
)

PARSERS = {
    "prescan": BlockPrescanParser,
    "block": BlockPrescanParser,
    "sm": ByteStateMachineParser,
    "state_machine": ByteStateMachineParser,
}


@dataclass
class ParseResult:
    data_len: int
    parser_name: str
    chunk_mode: str
    chunks: list[bytes]
    events: list[Event]
    frames: list[Frame]
    rejected: list[Rejected]
    store: TrackStore
    checkpoint: Checkpoint
    elapsed_ms: float
    stream_id: str

    def summary(self) -> dict[str, Any]:
        reasons: dict[str, int] = {}
        for r in self.rejected:
            reasons[r.reason] = reasons.get(r.reason, 0) + 1
        return {
            "stream_id": self.stream_id,
            "parser": self.parser_name,
            "chunk_mode": self.chunk_mode,
            "byte_len": self.data_len,
            "chunk_count": len(self.chunks),
            "zero_length_chunks": sum(1 for c in self.chunks if len(c) == 0),
            "accepted_frames": len(self.frames),
            "rejected_segments": len(self.rejected),
            "reject_reasons": reasons,
            "unique_vessels": len(self.store.latest),
            "elapsed_ms": round(self.elapsed_ms, 3),
            "checkpoint_offset": self.checkpoint.offset,
        }


def make_chunks(data: bytes, mode: str = "whole", *, seed: int = 1,
                fixed_size: int = 37, cuts: list[int] | None = None,
                include_empty: bool = False) -> list[bytes]:
    """按计划把连续字节流切成分片。

    mode: ``whole`` | ``byte`` | ``fixed`` | ``random`` | ``cuts``。
    ``include_empty`` 时在分片序列里插入零长片(模拟空段/空读)。
    """
    n = len(data)
    if mode == "whole":
        chunks = [data]
    elif mode == "byte":
        chunks = [data[i:i + 1] for i in range(n)]
    elif mode == "fixed":
        chunks = [data[i:i + fixed_size] for i in range(0, n, fixed_size)]
    elif mode == "random":
        rng = random.Random(seed)
        boundaries = {0, n}
        pos = 0
        while pos < n:
            pos += rng.randrange(1, max(2, fixed_size * 3))
            if pos < n:
                boundaries.add(pos)
        pts = sorted(boundaries)
        chunks = [data[pts[i]:pts[i + 1]] for i in range(len(pts) - 1)]
    elif mode == "cuts":
        pts = sorted({0, n, *(c for c in (cuts or []) if 0 < c < n)})
        chunks = [data[pts[i]:pts[i + 1]] for i in range(len(pts) - 1)]
    else:
        raise ValueError(f"unknown chunk mode {mode!r}")
    if include_empty:
        rng = random.Random(seed + 999)
        injected: list[bytes] = []
        for c in chunks:
            if rng.random() < 0.35:
                injected.append(b"")
            injected.append(c)
        injected.append(b"")
        chunks = injected
    return chunks


def feed_chunks(parser: Any, chunks: list[bytes]) -> list[Event]:
    events: list[Event] = []
    for ch in chunks:
        events.extend(parser.feed(ch))
    events.extend(parser.flush())
    return events


def build_checkpoint(parser: Any, stream_id: str, data_len: int,
                     frames: list[Frame], rejected: list[Rejected],
                     *, offset: int | None = None) -> Checkpoint:
    last = frames[-1].report if frames else None
    return Checkpoint(
        stream_id=stream_id,
        offset=parser.safe_offset() if offset is None else offset,
        bytes_total=parser.bytes_seen() if hasattr(parser, "bytes_seen") else data_len,
        valid_frames=parser.accepted,
        rejected_segments=parser.rejected,
        last_msg_id=last.msg_id if last else None,
        last_seq=last.seq if last else None,
    )


def parse_stream(data: bytes, *, parser: str = "prescan",
                 chunk_mode: str = "whole", seed: int = 1,
                 stream_id: str = "sat-stream",
                 cuts: list[int] | None = None,
                 include_empty: bool = False,
                 timed: bool = True) -> ParseResult:
    parser_cls = PARSERS[parser]
    p = parser_cls()
    chunks = make_chunks(data, chunk_mode, seed=seed, cuts=cuts,
                         include_empty=include_empty)
    t0 = time.perf_counter()
    events = feed_chunks(p, chunks)
    elapsed = (time.perf_counter() - t0) * 1000.0 if timed else 0.0
    frames = [e for e in events if isinstance(e, Frame)]
    rejected = [e for e in events if isinstance(e, Rejected)]
    store = TrackStore()
    store.apply_events(events)
    cp = build_checkpoint(p, stream_id, len(data), frames, rejected)
    return ParseResult(
        data_len=len(data), parser_name=parser_cls.name, chunk_mode=chunk_mode,
        chunks=chunks, events=events, frames=frames, rejected=rejected,
        store=store, checkpoint=cp, elapsed_ms=elapsed, stream_id=stream_id,
    )


def write_artifacts(result: ParseResult, workdir: str | Path,
                    *, write_jsonl: bool = True) -> dict[str, float]:
    """落盘 checkpoint / 最新航迹 / 帧与脏段 JSONL / 汇总报告; 返回各项耗时。"""
    wd = Path(workdir)
    wd.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float] = {}
    timings["checkpoint_save_ms"] = save_checkpoint(wd / "checkpoint.json",
                                                    result.checkpoint)
    timings["latest_tracks_save_ms"] = save_latest_tracks(
        wd / "latest_tracks.json", result.store)
    if write_jsonl:
        with open(wd / "frames.jsonl", "w", encoding="utf-8") as fh:
            for f in result.frames:
                fh.write(json.dumps(
                    {"start": f.start, "end": f.end,
                     "report": {k: getattr(f.report, k)
                                for k in f.report.__dataclass_fields__}},
                    ensure_ascii=False) + "\n")
        with open(wd / "rejected.jsonl", "w", encoding="utf-8") as fh:
            for r in result.rejected:
                fh.write(json.dumps(
                    {"start": r.start, "end": r.end, "reason": r.reason,
                     "detail": r.detail}, ensure_ascii=False) + "\n")
    with open(wd / "parse_report.json", "w", encoding="utf-8") as fh:
        json.dump({**result.summary(), "artifact_timings_ms": timings}, fh,
                  ensure_ascii=False, indent=2, sort_keys=True)
    return timings


@dataclass
class ResumeResult:
    cut: int                         # 首次断链时喂到的前缀长度
    checkpoint: Checkpoint           # 断链时取得的检查点
    resume_from: int                 # 实际续读起点(含 overlap 回退)
    prefix_events: list[Event]
    resume_events: list[Event]
    merged_store: TrackStore
    resume_checkpoint: Checkpoint


def resume_with_overlap(data: bytes, cut: int, *, overlap: int = 0,
                        parser: str = "prescan", seed: int = 1,
                        stream_id: str = "sat-stream",
                        resume_chunk_mode: str = "whole") -> ResumeResult:
    """模拟"喂到 ``cut`` 处断链 -> 取检查点 -> 从 ``cp.offset-overlap`` 续接"。

    首段前缀**不调用 flush**(在途半帧保持状态语义由检查点安全偏移覆盖);
    续段使用带 ``initial_offset`` 的新解析器, 保证事件绝对偏移不变;
    两段事件统一进 :class:`TrackStore` 按 msg_id 去重。
    """
    parser_cls = PARSERS[parser]

    # 1) 第一次连接: 只喂前缀, 不断言 flush
    p1 = parser_cls()
    prefix_chunks = make_chunks(data[:cut], "random", seed=seed) if cut > 0 else []
    prefix_events: list[Event] = []
    for ch in prefix_chunks:
        prefix_events.extend(p1.feed(ch))
    cp = build_checkpoint(p1, stream_id, cut,
                          [e for e in prefix_events if isinstance(e, Frame)],
                          [e for e in prefix_events if isinstance(e, Rejected)])

    # 2) 断链重连: 检查点偏移可能回退 overlap 字节(卫星重传已读区段)
    resume_from = max(0, cp.offset - overlap)
    p2 = parser_cls(initial_offset=resume_from)
    tail = data[resume_from:]
    resume_chunks = make_chunks(tail, resume_chunk_mode, seed=seed + 7)
    resume_events = feed_chunks(p2, resume_chunks)

    merged = TrackStore()
    merged.apply_events(prefix_events)
    merged.apply_events(resume_events)

    all_resume_frames = [e for e in resume_events if isinstance(e, Frame)]
    all_resume_rej = [e for e in resume_events if isinstance(e, Rejected)]
    cp2 = build_checkpoint(p2, stream_id, len(data), all_resume_frames,
                           all_resume_rej, offset=len(data))
    return ResumeResult(
        cut=cut, checkpoint=cp, resume_from=resume_from,
        prefix_events=prefix_events, resume_events=resume_events,
        merged_store=merged, resume_checkpoint=cp2,
    )


def load_upstream_bundle(workdir: str | Path) -> tuple[Checkpoint, TrackStore]:
    """拦截台启动时调取上游检查点与最新航迹快照。"""
    wd = Path(workdir)
    cp = load_checkpoint(wd / "checkpoint.json")
    from .state import load_latest_tracks
    vessels = load_latest_tracks(wd / "latest_tracks.json")
    return cp, TrackStore.from_reports(vessels)

"""第三道硬关 benchmark: 40,000 条掺噪含错校验报文单核时延 + 工作集。

计时口径(三者分开上报):

* ``parse_prescan_ms``   生产路径完整解析(预扫器 + 校验事件, 分块喂入、
                          随产随入库), 是对新生成语料的**首次**解析,
                          即 1600ms 红线对象;
* ``scan_ms``            块级预扫拆帧(``PrescanFramer`` 纯定界/重同步)的
                          分项耗时(另跑一遍扫描);
* ``verify_ms``          转义还原 + CRC16 + UTF-8 + schema 校验的分项耗时
                          (对扫描产物逐个校验);
* ``parse_sm_ms``        逐字节状态机方案的同流耗时(比选对照);
* ``checkpoint_save_ms`` / ``checkpoint_load_ms`` 状态落盘/回读(另行计时)。

内存用 ``resource.ru_maxrss``(Linux 峰值常驻, KiB -> MiB), 红线 160 MiB。
正确性附带校验: 生产路径按序解析出的每一帧(含坐标/汉字/转义还原)都与
生成器预期报告严格相等, 且两套解析器的合法帧序号与脏段原因分布一致。
"""

from __future__ import annotations

import json
import os
import resource
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .corpus import build_benchmark_corpus
from .parser import (
    BlockPrescanParser,
    ByteStateMachineParser,
    Frame,
    PrescanFramer,
    Rejected,
)
from .protocol import verify_inner
from .state import Checkpoint, TrackStore, load_checkpoint, save_checkpoint

BUDGET_MS = 1600.0
MEMORY_BUDGET_MIB = 160.0
BLOCK_BYTES = 65_536


def rss_peak_mib() -> float:
    # Linux: ru_maxrss 单位为 KiB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def pin_one_core() -> dict[str, Any]:
    info = {"cpu_count": os.cpu_count(), "affinity_before": None, "pinned": False}
    try:
        aff = sorted(os.sched_getaffinity(0))
        info["affinity_before"] = aff
        if len(aff) > 1:
            os.sched_setaffinity(0, {aff[0]})
            info["pinned"] = True
        info["affinity_after"] = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        info["affinity_after"] = None
    return info


def _iter_blocks(data: bytes, block: int = BLOCK_BYTES):
    for i in range(0, len(data), block):
        yield data[i:i + block]


@dataclass
class BenchReport:
    n_slots: int
    seed: int
    byte_len: int
    expected_valid: int
    accepted_prescan: int
    accepted_sm: int
    rejected_prescan: int
    kind_counts: dict[str, int]
    generate_ms: float
    scan_ms: float
    verify_ms: float
    parse_prescan_ms: float
    ingest_ms: float
    parse_sm_ms: float
    checkpoint_save_ms: float
    checkpoint_load_ms: float
    rss_peak_mib: float
    budget_ms: float
    memory_budget_mib: float
    time_budget_ok: bool
    memory_budget_ok: bool
    correctness_ok: bool
    parser_agreement_ok: bool
    core_info: dict[str, Any] = field(default_factory=dict)
    reject_reasons: dict[str, int] = field(default_factory=dict)
    first_mismatch: str | None = None

    def headline(self) -> str:
        return (
            f"40k 流 {self.byte_len/1e6:.2f} MiB | 合法 {self.accepted_prescan} "
            f"错脏 {self.rejected_prescan} | 完整解析 {self.parse_prescan_ms:.1f}ms "
            f"(红线 {self.budget_ms:.0f}) | 扫描分项 {self.scan_ms:.1f}ms "
            f"校验分项 {self.verify_ms:.1f}ms | 入库 {self.ingest_ms:.1f}ms "
            f"| 状态落盘 {self.checkpoint_save_ms:.2f}ms/回读 "
            f"{self.checkpoint_load_ms:.2f}ms | SM 方案 {self.parse_sm_ms:.1f}ms "
            f"| 峰值RSS {self.rss_peak_mib:.1f}MiB (红线 {self.memory_budget_mib:.0f})"
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_benchmark(n: int = 40_000, seed: int = 20261211, *,
                  workdir: str | Path | None = None,
                  run_state_machine: bool = True,
                  budget_ms: float = BUDGET_MS,
                  memory_budget_mib: float = MEMORY_BUDGET_MIB) -> BenchReport:
    core_info = pin_one_core()

    t0 = time.perf_counter()
    corpus = build_benchmark_corpus(n=n, seed=seed)
    generate_ms = (time.perf_counter() - t0) * 1000.0
    data = corpus.data

    # ---- 阶段 A(红线口径): 生产路径首次完整解析, 分块喂入、随产随入库 ----
    parser = BlockPrescanParser()
    store = TrackStore()
    got_ids: list[str] = []
    official_reject: dict[str, int] = {}
    first_mismatch: str | None = None
    accepted = 0
    parse_ns = 0
    ingest_ns = 0

    def consume(events) -> None:
        nonlocal accepted, first_mismatch, ingest_ns
        for ev in events:
            if isinstance(ev, Frame):
                t1 = time.perf_counter_ns()
                store.apply_frame(ev)
                ingest_ns += time.perf_counter_ns() - t1
                got_ids.append(ev.msg_id)
                if first_mismatch is None and accepted < len(corpus.expected):
                    if ev.report != corpus.expected[accepted]:
                        first_mismatch = (
                            f"frame#{accepted} {ev.msg_id} != expected "
                            f"{corpus.expected[accepted].msg_id}")
                accepted += 1
            elif isinstance(ev, Rejected):
                official_reject[ev.reason] = \
                    official_reject.get(ev.reason, 0) + 1

    for blk in _iter_blocks(data):
        t1 = time.perf_counter_ns()
        evs = parser.feed(blk)
        parse_ns += time.perf_counter_ns() - t1
        consume(evs)
    t1 = time.perf_counter_ns()
    evs = parser.flush()
    parse_ns += time.perf_counter_ns() - t1
    consume(evs)
    parse_prescan_ms = parse_ns / 1e6
    ingest_ms = ingest_ns / 1e6

    correctness_ok = (
        first_mismatch is None
        and accepted == len(corpus.expected)
        and got_ids == [r.msg_id for r in corpus.expected]
    )

    # ---- 阶段 B(分项): 纯扫描拆帧, 保留 frame span 的 inner 供阶段 C -------
    framer = PrescanFramer()
    frame_spans: list = []
    scan_dirty: dict[str, int] = {}
    t0 = time.perf_counter()
    for blk in _iter_blocks(data):
        for sp in framer.feed(blk):
            if sp.kind == "frame":
                frame_spans.append(sp)
            else:
                scan_dirty[sp.reason or "dirty"] = \
                    scan_dirty.get(sp.reason or "dirty", 0) + 1
    for sp in framer.flush():
        if sp.kind == "frame":
            frame_spans.append(sp)
        else:
            scan_dirty[sp.reason or "dirty"] = \
                scan_dirty.get(sp.reason or "dirty", 0) + 1
    scan_ms = (time.perf_counter() - t0) * 1000.0

    # ---- 阶段 C(分项): 对扫描产物做转义/CRC/解码/schema 校验 -------------
    verify_fail: dict[str, int] = {}
    t0 = time.perf_counter()
    for sp in frame_spans:
        _report, reason, _detail = verify_inner(sp.inner or b"", sp.start, sp.end)
        if _report is None:
            verify_fail[reason or "bad"] = verify_fail.get(reason or "bad", 0) + 1
    verify_ms = (time.perf_counter() - t0) * 1000.0
    del frame_spans  # 释放扫描产物, 压低峰值

    # ---- 阶段 D: 逐字节状态机同流对照(分块、仅留序号与原因计数) -----------
    sm_ids: list[str] = []
    sm_reject: dict[str, int] = {}
    sm_accepted = 0
    parse_sm_ms = 0.0
    agreement = True
    if run_state_machine:
        sm = ByteStateMachineParser()
        t0 = time.perf_counter()
        for blk in _iter_blocks(data):
            for ev in sm.feed(blk):
                if isinstance(ev, Frame):
                    sm_ids.append(ev.msg_id)
                    sm_accepted += 1
                else:
                    sm_reject[ev.reason] = sm_reject.get(ev.reason, 0) + 1
        for ev in sm.flush():
            if isinstance(ev, Frame):
                sm_ids.append(ev.msg_id)
                sm_accepted += 1
            else:
                sm_reject[ev.reason] = sm_reject.get(ev.reason, 0) + 1
        parse_sm_ms = (time.perf_counter() - t0) * 1000.0
        agreement = sm_ids == got_ids and sm_reject == official_reject

    # ---- 阶段 E: 检查点落盘 / 回读(单独计时) ------------------------------
    last_id = got_ids[-1] if got_ids else None
    last_seq = corpus.expected[-1].seq if corpus.expected else None
    cp = Checkpoint(
        stream_id=f"bench-{n}", offset=len(data), bytes_total=len(data),
        valid_frames=accepted, rejected_segments=sum(official_reject.values()),
        last_msg_id=last_id, last_seq=last_seq, updated_at="benchmark",
    )
    if workdir is not None:
        cp_path = Path(workdir) / "bench_checkpoint.json"
        cp_path.parent.mkdir(parents=True, exist_ok=True)
        cp_save_ms = save_checkpoint(cp_path, cp)
        t0 = time.perf_counter()
        load_checkpoint(cp_path)
        cp_load_ms = (time.perf_counter() - t0) * 1000.0
    else:
        with tempfile.TemporaryDirectory() as td:
            cp_save_ms = save_checkpoint(Path(td) / "cp.json", cp)
            t0 = time.perf_counter()
            load_checkpoint(Path(td) / "cp.json")
            cp_load_ms = (time.perf_counter() - t0) * 1000.0

    rss = rss_peak_mib()

    report = BenchReport(
        n_slots=n, seed=seed, byte_len=len(data),
        expected_valid=len(corpus.expected),
        accepted_prescan=accepted, accepted_sm=sm_accepted,
        rejected_prescan=sum(official_reject.values()),
        kind_counts=corpus.kind_counts,
        generate_ms=generate_ms, scan_ms=scan_ms, verify_ms=verify_ms,
        parse_prescan_ms=parse_prescan_ms, ingest_ms=ingest_ms,
        parse_sm_ms=parse_sm_ms,
        checkpoint_save_ms=cp_save_ms, checkpoint_load_ms=cp_load_ms,
        rss_peak_mib=rss, budget_ms=budget_ms, memory_budget_mib=memory_budget_mib,
        time_budget_ok=parse_prescan_ms < budget_ms,
        memory_budget_ok=rss < memory_budget_mib,
        correctness_ok=correctness_ok, parser_agreement_ok=agreement,
        core_info=core_info, reject_reasons=dict(sorted(official_reject.items())),
        first_mismatch=first_mismatch,
    )
    if workdir is not None:
        Path(workdir).mkdir(parents=True, exist_ok=True)
        with open(Path(workdir) / "benchmark_report.json", "w", encoding="utf-8") as fh:
            json.dump(report.to_dict(), fh, ensure_ascii=False, indent=2, sort_keys=True)
    return report

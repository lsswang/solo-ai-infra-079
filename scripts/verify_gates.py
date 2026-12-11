#!/usr/bin/env python3
"""三道硬关一键验收脚本(不依赖 pytest / 显卡, 仅标准库)。

用法:
    python scripts/verify_gates.py            # 跑全部三道关
    python scripts/verify_gates.py gate1      # 只跑第一关
    python scripts/verify_gates.py gate2      # 只跑第二关
    python scripts/verify_gates.py gate3      # 只跑第三关

产物写入 /workspace/run/ (指令单 SQLite、检查点、benchmark 报告等)。
任一硬关失败则进程退出码非 0。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fishguard.benchmark import run_benchmark  # noqa: E402
from fishguard.corpus import (  # noqa: E402
    build_benchmark_corpus,
    build_gate1_fixture,
    build_special_escape_stream,
)
from fishguard.legacy import legacy_parse_chunks  # noqa: E402
from fishguard.parser import (  # noqa: E402
    BlockPrescanParser,
    ByteStateMachineParser,
    Frame,
    events_equal,
    parse_all,
)
from fishguard.pipeline import (  # noqa: E402
    load_upstream_bundle,
    make_chunks,
    parse_stream,
    resume_with_overlap,
    write_artifacts,
)
from fishguard.scenario import (  # noqa: E402
    NEIGHBOR_AREA,
    NEIGHBOR_ID,
    TARGET_AREA,
    TARGET_ID,
    expand_fence,
    neighbor_report,
    red_fence,
    seed_quotas,
    target_crossing,
    target_legal,
)
from fishguard.state import Checkpoint, TrackStore, save_checkpoint  # noqa: E402
from fishguard.station import InterceptionStation  # noqa: E402
from fishguard.storage import Database, OrderLedger  # noqa: E402
from fishguard.protocol import encode_frame  # noqa: E402

RUN_DIR = ROOT / "run"


class GateReport:
    def __init__(self, name: str):
        self.name = name
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, bool(ok), detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" -- {detail}" if detail else ""))
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def _data(obj):
    return obj.data if hasattr(obj, "data") else obj


# ---------------------------------------------------------------- 第一关
def gate1() -> GateReport:
    print("\n" + "=" * 78)
    print("第一关: 任意切口/零长片/单字节流/坏帧伪头重同步/重叠续传 == 整段直读")
    print("=" * 78)
    rep = GateReport("gate1")
    fx = build_gate1_fixture()
    special = build_special_escape_stream()

    # 1.1 每个字节处两刀切开(两个分片), 两套解析器逐事件比对
    for label, data in (("gate1复现流", fx.data), ("转义+汉字流", special)):
        for cls_name, cls in (("预扫器", BlockPrescanParser), ("状态机", ByteStateMachineParser)):
            ref = parse_all(data, cls)
            mismatches = []
            for cut in range(1, len(data)):
                p = cls()
                ev = p.feed(data[:cut])
                ev += p.feed(data[cut:])
                ev += p.flush()
                if not events_equal(ev, ref):
                    mismatches.append(cut)
                    if len(mismatches) >= 5:
                        break
            rep.check(f"逐字节切口全等({label}/{cls_name}, {len(data)}字节)",
                      not mismatches,
                      "全部切口一致" if not mismatches else f"不一致切口 {mismatches}")

    # 1.2 单字节慢滴 + 零长空段
    for label, data in (("gate1", fx.data), ("special", special)):
        chunks: list[bytes] = []
        for i in range(len(data)):
            if i % 5 == 0:
                chunks.append(b"")
            chunks.append(data[i:i + 1])
        for cls_name, cls in (("预扫器", BlockPrescanParser), ("状态机", ByteStateMachineParser)):
            p = cls()
            ev = []
            for ch in chunks:
                ev.extend(p.feed(ch))
            ev.extend(p.flush())
            rep.check(f"单字节慢滴+零长片({label}/{cls_name})",
                      events_equal(ev, parse_all(data, cls)))

    # 1.3 4000 条掺噪语料的多种分片计划
    corpus = build_benchmark_corpus(n=4000, seed=2026)
    ref_p = parse_all(corpus.data, BlockPrescanParser)
    ref_s = parse_all(corpus.data, ByteStateMachineParser)
    plan_ok = True
    detail = []
    for mode in ("whole", "byte", "fixed", "random", "cuts"):
        kw = {"seed": 7, "fixed_size": 53, "include_empty": True}
        cuts = [len(corpus.data) // 3, len(corpus.data) // 2,
                fx.legacy_cut % max(1, len(corpus.data))] if mode == "cuts" else None
        chunks = make_chunks(corpus.data, mode, cuts=cuts, **kw)
        for cls, ref in ((BlockPrescanParser, ref_p), (ByteStateMachineParser, ref_s)):
            p = cls()
            ev = []
            for ch in chunks:
                ev.extend(p.feed(ch))
            ev.extend(p.flush())
            if not events_equal(ev, ref):
                plan_ok = False
                detail.append(f"{mode}/{cls.name}")
    rep.check("4000条掺噪流五种分片计划(含零长片)逐事件全等", plan_ok,
              "模式: whole/byte/fixed/random/cuts" if plan_ok else str(detail))
    rep.check("两套解析器在4000条流上完全互证", events_equal(ref_p, ref_s),
              f"合法 {len([e for e in ref_p if isinstance(e, Frame)])} 帧")

    # 1.4 检查点精确续接 + 重叠重传去重
    resume_ok = True
    rdetail = []
    for cut in (100, 200, fx.legacy_cut, fx.cross_start + 30, len(fx.data) - 1):
        r = resume_with_overlap(fx.data, cut, overlap=0)
        if not events_equal(r.prefix_events + r.resume_events, parse_all(fx.data)):
            resume_ok = False
            rdetail.append(f"exact@{cut}")
    for overlap in (0, 16, 4096):
        r = resume_with_overlap(corpus.data, len(corpus.data) // 2, overlap=overlap,
                                resume_chunk_mode="byte")
        ref = parse_stream(corpus.data)
        if r.merged_store.timeline != ref.store.timeline:
            resume_ok = False
            rdetail.append(f"overlap{overlap}")
    rep.check("检查点续接(精确)与重叠重传(幂等去重)总账吻合", resume_ok,
              "cut矩阵 + overlap 0/16/4096" if resume_ok else str(rdetail))

    # 1.5 复现旧脚本漏洞
    legacy = legacy_parse_chunks([fx.data[:fx.legacy_cut], fx.data[fx.legacy_cut:]])
    new = parse_stream(fx.data, chunk_mode="cuts", cuts=[fx.legacy_cut])
    cross_ok = (legacy.accepted_ids == []
                and [f.msg_id for f in new.frames] == ["M-CROSS-YZ3101-0001"]
                and new.frames[0].report.vessel_name == "浙岱渔0123")
    rep.check("旧按行丢块在汉字切口漏掉越界帧; 新解析器完整恢复船名与坐标",
              cross_ok,
              f"旧脚本接受 {legacy.count} 帧/丢弃 {legacy.dropped_pieces} 片; "
              f"新解析恢复越界帧 ({new.frames[0].report.lat},{new.frames[0].report.lon})")

    # 1.6 坏帧隔离清单(精确原因序列)
    reasons = [e.reason for e in parse_all(fx.data) if not isinstance(e, Frame)]
    rep.check("坏CRC/伪头/残帧仅隔离脏段且顺序重同步",
              reasons == ["bad_checksum", "bad_crc_tail", "embedded_sof",
                          "bad_checksum", "embedded_sof"],
              str(reasons))
    return rep


# ---------------------------------------------------------------- 第二关
def gate2() -> GateReport:
    print("\n" + "=" * 78)
    print("第二关: 渔政越界拦截台多轮验算 + 指令单只读防改")
    print("=" * 78)
    rep = GateReport("gate2")
    gdir = RUN_DIR / "gate2"
    if gdir.exists():
        shutil.rmtree(gdir)
    gdir.mkdir(parents=True)
    summary: dict = {"rounds": [], "orders": []}

    # ---- 数据库 A: 主剧情(越界翻盘 + 陈旧检查点回读 + 台账防改) ----------
    db_a = Database(str(gdir / "station.db"))
    db_a.upsert_fence(red_fence())
    seed_quotas(db_a)
    station = InterceptionStation(db_a, TrackStore())

    # 轮次 0: 合法水域 -> PASS 单 00001(冻结 29.80,122.20)
    station.store.apply_frame(Frame(0, 1, target_legal()))
    d0 = station.evaluate(TARGET_ID, at="2026-12-11T03:24:00Z")
    o0 = station.issue_order(TARGET_ID, at="2026-12-11T03:24:00Z")
    rep.check("R0 上游坐标合法且额度可用 -> 放行", d0.verdict == "PASS",
              f"{o0.order_no} {o0.verdict} ({o0.lat},{o0.lon})")
    summary["rounds"].append({"round": 0, "verdict": d0.verdict,
                             "order": o0.order_no, "lat": o0.lat, "lon": o0.lon})

    # 轮次 1: 上游新报文越过红线 -> 当即 INTERCEPT 单 00002
    station.store.apply_frame(Frame(100, 2, target_crossing()))
    d1 = station.evaluate(TARGET_ID, at="2026-12-11T03:25:00Z")
    o1 = station.issue_order(TARGET_ID, at="2026-12-11T03:25:00Z")
    flip_ok = d0.verdict == "PASS" and d1.verdict == "INTERCEPT" and \
        o1.fence_id == "F-ZS-RED" and (o1.lat, o1.lon) == (29.95, 122.35)
    rep.check("R1 新报文实船越界 -> 结论由放行翻盘为拦截", flip_ok,
              f"{o1.order_no} {o1.verdict} 命中 {o1.fence_id} "
              f"({o1.lat},{o1.lon})")
    summary["rounds"].append({"round": 1, "verdict": d1.verdict,
                             "order": o1.order_no, "lat": o1.lat, "lon": o1.lon,
                             "fence": o1.fence_id})

    # 轮次 2: 回读陈旧检查点(offset=0), 但最新航迹快照仍是越界点
    stream2 = encode_frame(target_legal(seq=100)) + encode_frame(target_crossing(seq=101))
    up = parse_stream(stream2, stream_id="two-round")
    updir = gdir / "upstream"
    write_artifacts(up, updir)
    stale = Checkpoint(stream_id="two-round", offset=0, bytes_total=len(stream2),
                       valid_frames=1, rejected_segments=0,
                       last_msg_id="M-LEGAL-YZ3101-0000", last_seq=100,
                       updated_at="stale")
    save_checkpoint(updir / "checkpoint.json", stale)
    cp_stale, store_bundle = load_upstream_bundle(updir)
    station.bind_upstream(store_bundle, checkpoint_offset=cp_stale.offset)
    d2 = station.evaluate(TARGET_ID, at="2026-12-11T03:26:00Z")
    o2 = station.issue_order(TARGET_ID, at="2026-12-11T03:26:00Z")
    stale_ok = cp_stale.offset == 0 and store_bundle.get(TARGET_ID).lat == 29.95 \
        and d2.verdict == "INTERCEPT" and o2.lat == 29.95
    rep.check("R2 回读陈旧检查点不回滚最新坐标 -> 仍判拦截", stale_ok,
              f"陈旧cp.offset=0; 快照坐标={store_bundle.get(TARGET_ID).lat}; "
              f"{o2.order_no} {o2.verdict}")
    summary["rounds"].append({"round": 2, "verdict": d2.verdict,
                             "order": o2.order_no, "checkpoint_offset": 0})

    # 按号调阅全部历史单: 坐标与裁定永远保留出单时快照
    ledger = OrderLedger(db_a)
    retrieved = {no: ledger.require(no) for no in (o0.order_no, o1.order_no, o2.order_no)}
    frozen_ok = (retrieved[o0.order_no].verdict == "PASS"
                 and retrieved[o0.order_no].lat == 29.80
                 and retrieved[o1.order_no].verdict == "INTERCEPT"
                 and retrieved[o1.order_no].lat == 29.95
                 and retrieved[o2.order_no].frame_id == "M-CROSS-YZ3101-0001")
    rep.check("历史指令单按号调阅且冻结出单坐标/裁定", frozen_ok,
              ", ".join(f"{no}={r.verdict}@({r.lat},{r.lon})"
                        for no, r in retrieved.items()))
    for r in retrieved.values():
        summary["orders"].append(r.to_dict())

    # 触发器防改防删
    trig_blocked = 0
    for sql in ("UPDATE orders SET verdict='PASS' WHERE order_no=?",
                "DELETE FROM orders WHERE order_no=?"):
        try:
            db_a.conn.execute(sql, (o1.order_no,))
            db_a.conn.commit()
        except sqlite3.DatabaseError:
            db_a.conn.rollback()
            trig_blocked += 1
    rep.check("SQL 触发器禁止 UPDATE/DELETE 指令单", trig_blocked == 2,
              f"拦截 {trig_blocked}/2 次直接篡改")
    chain = ledger.verify_chain()
    rep.check("指令单哈希链完整且触发器在位", chain.ok and chain.triggers_present,
              f"orders={chain.count}")

    # 拖库删触发器改坐标 -> 哈希链检出
    tampered = gdir / "tampered.db"
    shutil.copy(gdir / "station.db", tampered)
    raw = sqlite3.connect(str(tampered))
    raw.execute("DROP TRIGGER orders_no_update")
    raw.execute("UPDATE orders SET lat=99.9 WHERE order_no=?", (o1.order_no,))
    raw.commit()
    raw.close()
    db_t = Database(str(tampered))
    chain_t = OrderLedger(db_t).verify_chain()
    rep.check("副本被特权篡改后哈希链断链可检出", not chain_t.ok,
              chain_t.errors[0] if chain_t.errors else "")
    db_t.close()
    db_a.close()

    # ---- 数据库 B: 坐标合法, 仅临时扩划围栏 -> 拦截 -----------------------
    db_b = Database(str(gdir / "fence_only.db"))
    seed_quotas(db_b)
    st_b = InterceptionStation(db_b, TrackStore())
    st_b.store.apply_frame(Frame(0, 1, target_legal()))
    d_b0 = st_b.evaluate(TARGET_ID, at="2026-12-11T04:00:00Z")
    o_b0 = st_b.issue_order(TARGET_ID, at="2026-12-11T04:00:00Z")
    db_b.upsert_fence(expand_fence())
    d_b1 = st_b.evaluate(TARGET_ID, at="2026-12-11T04:05:00Z")
    o_b1 = st_b.issue_order(TARGET_ID, at="2026-12-11T04:05:00Z")
    fence_ok = (d_b0.verdict == "PASS" and d_b1.verdict == "INTERCEPT"
                and d_b1.fence_id == "F-ZS-EXPAND" and o_b1.lat == 29.80)
    rep.check("单独临时扩划禁渔围栏: 合法坐标船仍被拦截(坐标未变)", fence_ok,
              f"{o_b0.order_no} PASS -> {o_b1.order_no} INTERCEPT "
              f"({o_b1.lat},{o_b1.lon}) 命中 {d_b1.fence_id}")
    summary["orders"].extend([o_b0.to_dict(), o_b1.to_dict()])
    db_b.close()

    # ---- 数据库 C: 仅耗光额度 -> HOLD; 邻船(相邻开放海区/额度充裕)PASS ---
    db_c = Database(str(gdir / "quota_only.db"))
    db_c.upsert_quota(TARGET_AREA, 2, 2)
    db_c.upsert_quota(NEIGHBOR_AREA, 8, 1)
    st_c = InterceptionStation(db_c, TrackStore())
    st_c.store.apply_frame(Frame(0, 1, target_legal()))
    st_c.store.apply_frame(Frame(2, 3, neighbor_report()))
    d_t = st_c.evaluate(TARGET_ID, at="2026-12-11T05:00:00Z")
    o_t = st_c.issue_order(TARGET_ID, at="2026-12-11T05:00:00Z")
    d_n = st_c.evaluate(NEIGHBOR_ID, at="2026-12-11T05:00:30Z")
    o_n = st_c.issue_order(NEIGHBOR_ID, at="2026-12-11T05:00:30Z")
    quota_ok = (d_t.verdict == "HOLD" and o_t.verdict == "HOLD"
                and d_n.verdict == "PASS" and o_n.verdict == "PASS"
                and o_n.lat == 28.65)
    rep.check("耗光目标海区额度 -> 目标船暂缓; 邻区充裕邻船顺利获批", quota_ok,
              f"目标 {o_t.order_no} {o_t.verdict} ({d_t.quota['quota_used']}/"
              f"{d_t.quota['quota_total']}); 邻船 {o_n.order_no} {o_n.verdict}")
    db_c.upsert_quota("ECS-ZS", 2, 0)
    restored = st_c.evaluate(TARGET_ID).verdict
    rep.check("额度恢复后目标船回到放行(判定可逆)", restored == "PASS", restored)
    summary["orders"].extend([o_t.to_dict(), o_n.to_dict()])
    db_c.close()

    with open(gdir / "gate2_report.json", "w", encoding="utf-8") as fh:
        json.dump({"gate": "gate2", "ok": rep.ok, "summary": summary,
                   "checks": [{"name": n, "ok": ok, "detail": d}
                              for n, ok, d in rep.checks]},
                  fh, ensure_ascii=False, indent=2, sort_keys=True)
    print(f"  第二关产物: {gdir}")
    return rep


# ---------------------------------------------------------------- 第三关
def gate3() -> GateReport:
    print("\n" + "=" * 78)
    print("第三关: 40,000 条掺噪含错校验报文 / 单核 / 1600ms / 160MiB")
    print("=" * 78)
    rep = GateReport("gate3")
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    report = run_benchmark(n=40_000, seed=20261211, workdir=RUN_DIR)
    print("  " + report.headline())
    print(f"  阶段明细(ms): 生成 {report.generate_ms:.1f} | 扫描拆帧 "
          f"{report.scan_ms:.1f} | 校验 {report.verify_ms:.1f} | "
          f"完整解析 {report.parse_prescan_ms:.1f} | 入库 {report.ingest_ms:.1f} | "
          f"状态落盘 {report.checkpoint_save_ms:.2f} | 状态回读 "
          f"{report.checkpoint_load_ms:.2f} | 状态机对照 {report.parse_sm_ms:.1f}")
    print(f"  脏段分布: {json.dumps(report.reject_reasons, ensure_ascii=False)}")
    rep.check("逐条结果与生成器预期严格一致(坐标/汉字/转义)",
              report.correctness_ok, report.first_mismatch or "31147 合法帧全吻合")
    rep.check("预扫器与逐字节状态机结果互证", report.parser_agreement_ok)
    rep.check(f"单核完整解析 < {report.budget_ms:.0f}ms",
              report.time_budget_ok, f"{report.parse_prescan_ms:.1f} ms")
    rep.check(f"峰值工作集 < {report.memory_budget_mib:.0f} MiB",
              report.memory_budget_ok, f"{report.rss_peak_mib:.1f} MiB")
    rep.check("检查点落盘单独计时且为毫秒级",
              report.checkpoint_save_ms < 100,
              f"{report.checkpoint_save_ms:.2f} ms")
    return rep


def main(argv: list[str]) -> int:
    which = argv[1:] or ["all"]
    which = [w for w in which if w in ("gate1", "gate2", "gate3", "all")] or ["all"]
    reps: list[GateReport] = []
    t_start = time.perf_counter()
    if "all" in which or "gate1" in which:
        reps.append(gate1())
    if "all" in which or "gate2" in which:
        reps.append(gate2())
    if "all" in which or "gate3" in which:
        reps.append(gate3())
    elapsed = time.perf_counter() - t_start
    print("\n" + "=" * 78)
    for r in reps:
        passed = sum(1 for _, ok, _ in r.checks if ok)
        print(f"{r.name}: {passed}/{len(r.checks)} 项检查通过 -> "
              f"{'硬关达标 ✅' if r.ok else '硬关未达标 ❌'}")
    print(f"总验收耗时 {elapsed:.1f}s; 产物目录 {RUN_DIR}")
    print("=" * 78)
    return 0 if all(r.ok for r in reps) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

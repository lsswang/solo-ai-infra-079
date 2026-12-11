"""fishguard 命令行: 解析报文流 / 跑 benchmark / 管理围栏额度 / 拦截台出单调单。

示例:
    python -m fishguard.cli parse --input stream.bin --out run/
    python -m fishguard.cli bench --n 40000 --out run/
    python -m fishguard.cli fence add --db station.db --id F1 --name 红线 \
        --area ECS-ZS --polygon "29.88,122.28;29.88,122.42;30.02,122.42;30.02,122.28"
    python -m fishguard.cli quota set --db station.db --area ECS-ZS --total 3 --used 0
    python -m fishguard.cli run --input stream.bin --db station.db --out run/
    python -m fishguard.cli order get --db station.db --no ORD-20261211-00001
    python -m fishguard.cli order verify --db station.db
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .benchmark import run_benchmark
from .fence import bbox_fence, polygon_fence
from .pipeline import parse_stream, write_artifacts
from .station import InterceptionStation
from .storage import Database


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def _cmd_parse(args: argparse.Namespace) -> int:
    data = Path(args.input).read_bytes()
    cuts = None
    if args.cuts:
        cuts = [int(x) for x in args.cuts.split(",") if x]
    result = parse_stream(
        data, parser=args.parser, chunk_mode=args.chunk, seed=args.seed,
        stream_id=args.stream_id, cuts=cuts, include_empty=args.empty,
    )
    timings = write_artifacts(result, args.out)
    print(f"[parse] parser={result.parser_name} chunk={result.chunk_mode} "
          f"bytes={result.data_len} chunks={len(result.chunks)}")
    print(f"[parse] 合法帧 {len(result.frames)} | 隔离脏段 {len(result.rejected)} "
          f"| 耗时 {result.elapsed_ms:.2f} ms")
    reasons: dict[str, int] = {}
    for r in result.rejected:
        reasons[r.reason] = reasons.get(r.reason, 0) + 1
    if reasons:
        print(f"[parse] 脏段原因分布: {json.dumps(reasons, ensure_ascii=False)}")
    print(f"[parse] 最新航迹船只 {len(result.store.latest)} | 检查点偏移 "
          f"{result.checkpoint.offset}")
    print(f"[parse] 状态落盘耗时: checkpoint {timings['checkpoint_save_ms']:.3f}ms "
          f"latest {timings['latest_tracks_save_ms']:.3f}ms")
    print(f"[parse] 产物目录: {Path(args.out).resolve()}")
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    report = run_benchmark(
        n=args.n, seed=args.seed, workdir=args.out or None,
        run_state_machine=not args.no_sm,
        budget_ms=args.budget_ms, memory_budget_mib=args.memory_mib,
    )
    print(report.headline())
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    ok = report.time_budget_ok and report.memory_budget_ok and \
        report.correctness_ok and report.parser_agreement_ok
    print("[bench] " + ("PASS 三道硬关之第三道达标" if ok else "FAIL 未达标"))
    return 0 if ok else 2


def _cmd_fence_add(args: argparse.Namespace) -> int:
    with Database(args.db) as db:
        if args.bbox:
            vals = [float(x) for x in args.bbox.split(",")]
            if len(vals) != 4:
                print("bbox 必须是 lat_min,lat_max,lon_min,lon_max 四个值", file=sys.stderr)
                return 2
            fence = bbox_fence(args.id, args.name, args.area, *vals,
                               active=not args.disabled, note=args.note or "")
        else:
            pts = []
            for chunk in args.polygon.split(";"):
                pair = [float(x) for x in chunk.split(",")]
                if len(pair) != 2:
                    print("polygon 每个点必须是 lat,lon", file=sys.stderr)
                    return 2
                pts.append((pair[0], pair[1]))
            if len(pts) < 3:
                print("polygon 围栏至少需要 3 个点(用 ; 分隔)", file=sys.stderr)
                return 2
            fence = polygon_fence(args.id, args.name, args.area, pts,
                                  active=not args.disabled, note=args.note or "")
        db.upsert_fence(fence)
        print(f"[fence] upsert {args.id} ({fence.geom_kind}, "
              f"active={fence.active}) in {args.db}")
    return 0


def _cmd_fence_list(args: argparse.Namespace) -> int:
    with Database(args.db) as db:
        fences = db.list_fences(active_only=args.active)
        if not fences:
            print("[fence] (无围栏)")
        for f in fences:
            print(f"{f.fence_id:16s} {f.sea_area:12s} {f.geom_kind:8s} "
                  f"active={int(f.active)} {f.name}")
    return 0


def _cmd_quota_set(args: argparse.Namespace) -> int:
    with Database(args.db) as db:
        q = db.upsert_quota(args.area, args.total, args.used)
        print(f"[quota] {q['sea_area']} total={q['quota_total']} "
              f"used={q['quota_used']} available={q['available']}")
    return 0


def _cmd_quota_list(args: argparse.Namespace) -> int:
    with Database(args.db) as db:
        qs = db.list_quotas()
        if not qs:
            print("[quota] (未配置海区额度)")
        for q in qs:
            print(f"{q['sea_area']:12s} total={q['quota_total']:<4d} "
                  f"used={q['quota_used']:<4d} available={q['available']}")
    return 0


def _cmd_order_get(args: argparse.Namespace) -> int:
    from .storage import OrderLedger
    with Database(args.db) as db:
        order = OrderLedger(db).get(args.no)
        if order is None:
            print(f"[order] 单号 {args.no} 不存在", file=sys.stderr)
            return 3
        _print_json(order.to_dict())
    return 0


def _cmd_order_list(args: argparse.Namespace) -> int:
    from .storage import OrderLedger
    with Database(args.db) as db:
        orders = OrderLedger(db).list_orders(args.vessel or None)
        if not orders:
            print("[order] (暂无指令单)")
        for o in orders:
            verdict = f"{o.verdict:>9s}"
            print(f"{o.order_no} | {o.issued_at} | {o.vessel_id:8s} {o.vessel_name} "
                  f"| ({o.lat:+.6f},{o.lon:+.6f}) | {verdict} | {o.reason[:60]}")
    return 0


def _cmd_order_verify(args: argparse.Namespace) -> int:
    from .storage import OrderLedger
    with Database(args.db) as db:
        report = OrderLedger(db).verify_chain()
        print(f"[ledger] orders={report.count} triggers_present="
              f"{report.triggers_present} chain_ok={report.ok}")
        for err in report.errors:
            print("  ERROR:", err, file=sys.stderr)
        return 0 if report.ok else 4


def _cmd_run(args: argparse.Namespace) -> int:
    data = Path(args.input).read_bytes()
    cuts = [int(x) for x in args.cuts.split(",") if x] if args.cuts else None
    result = parse_stream(
        data, parser=args.parser, chunk_mode=args.chunk, seed=args.seed,
        stream_id=args.stream_id, include_empty=args.empty, cuts=cuts)
    timings = write_artifacts(result, args.out) if args.out else {}
    with Database(args.db) as db:
        if args.seed_scenario:
            from .scenario import red_fence, seed_quotas
            db.upsert_fence(red_fence())
            seed_quotas(db)
        station = InterceptionStation(db, result.store,
                                      checkpoint_offset=result.checkpoint.offset)
        ids = [args.only] if args.only else sorted(result.store.latest)
        rows = station.run_round(ids, issue=not args.no_issue)
        print(f"[station] 解析 {len(result.frames)} 帧 / {len(result.store.latest)} 船; "
              f"检查点 offset={result.checkpoint.offset}")
        print("-" * 100)
        for d, order in rows:
            no = order.order_no if order else "(未出单)"
            print(f"{d.vessel_id:8s} {d.vessel_name:10s} {d.sea_area:10s} "
                  f"({d.lat:+.6f},{d.lon:+.6f}) -> {d.verdict:9s} 单号 {no}")
            print(f"           依据: {d.reason}")
        print("-" * 100)
        chain = station.ledger.verify_chain()
        print(f"[ledger] 指令单 {chain.count} 张, 哈希链校验={'OK' if chain.ok else 'BROKEN'}")
        if timings:
            print(f"[state] checkpoint 落盘 {timings['checkpoint_save_ms']:.3f}ms; "
                  f"latest 快照 {timings['latest_tracks_save_ms']:.3f}ms; "
                  f"产物 {Path(args.out).resolve()}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from .web import serve
    serve(args.db, host=args.host, port=args.port, upstream_dir=args.upstream or None)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="fishguard", description="远洋渔船卫星报文抗噪流式解析 + 渔政越界拦截台")
    ap.add_argument("--version", action="version", version=f"fishguard {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("parse", help="解析报文文件并写出帧/检查点/最新航迹")
    p.add_argument("--input", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--parser", choices=["prescan", "sm"], default="prescan")
    p.add_argument("--chunk", choices=["whole", "byte", "fixed", "random", "cuts"],
                   default="whole")
    p.add_argument("--cuts", default="", help="逗号分隔切口(仅 chunk=cuts)")
    p.add_argument("--fixed-size", type=int, default=37)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--stream-id", default="sat-stream")
    p.add_argument("--empty", action="store_true", help="注入零长片")
    p.set_defaults(func=_cmd_parse)

    p = sub.add_parser("bench", help="40k 报文时延/内存硬关")
    p.add_argument("--n", type=int, default=40_000)
    p.add_argument("--seed", type=int, default=20261211)
    p.add_argument("--out", default="run")
    p.add_argument("--no-sm", action="store_true")
    p.add_argument("--budget-ms", type=float, default=1600.0)
    p.add_argument("--memory-mib", type=float, default=160.0)
    p.set_defaults(func=_cmd_bench)

    p = sub.add_parser("fence", help="临时禁渔围栏管理")
    fsub = p.add_subparsers(dest="fence_cmd", required=True)
    fa = fsub.add_parser("add")
    fa.add_argument("--db", required=True)
    fa.add_argument("--id", required=True)
    fa.add_argument("--name", required=True)
    fa.add_argument("--area", required=True)
    fa.add_argument("--bbox", default="", help="lat_min,lat_max,lon_min,lon_max")
    fa.add_argument("--polygon", default="", help="lat,lon;lat,lon;...")
    fa.add_argument("--note", default="")
    fa.add_argument("--disabled", action="store_true")
    fa.set_defaults(func=_cmd_fence_add)
    fl = fsub.add_parser("list")
    fl.add_argument("--db", required=True)
    fl.add_argument("--active", action="store_true")
    fl.set_defaults(func=_cmd_fence_list)

    p = sub.add_parser("quota", help="海区巡逻艇执勤额度管理")
    qsub = p.add_subparsers(dest="quota_cmd", required=True)
    qs = qsub.add_parser("set")
    qs.add_argument("--db", required=True)
    qs.add_argument("--area", required=True)
    qs.add_argument("--total", type=int, required=True)
    qs.add_argument("--used", type=int, default=0)
    qs.set_defaults(func=_cmd_quota_set)
    ql = qsub.add_parser("list")
    ql.add_argument("--db", required=True)
    ql.set_defaults(func=_cmd_quota_list)

    p = sub.add_parser("run", help="解析 -> 最新航迹 -> 拦截台判定出单")
    p.add_argument("--input", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--out", default="")
    p.add_argument("--parser", choices=["prescan", "sm"], default="prescan")
    p.add_argument("--chunk", choices=["whole", "byte", "fixed", "random", "cuts"],
                   default="whole")
    p.add_argument("--cuts", default="", help="逗号分隔切口(仅 chunk=cuts)")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--stream-id", default="sat-stream")
    p.add_argument("--empty", action="store_true")
    p.add_argument("--only", default="", help="只处理指定 vessel_id")
    p.add_argument("--no-issue", action="store_true")
    p.add_argument("--seed-scenario", action="store_true",
                   help="写入演示红线围栏与默认额度")
    p.set_defaults(func=_cmd_run)

    p = sub.add_parser("order", help="指令单调阅/台账校验")
    osub = p.add_subparsers(dest="order_cmd", required=True)
    og = osub.add_parser("get")
    og.add_argument("--db", required=True)
    og.add_argument("--no", required=True)
    og.set_defaults(func=_cmd_order_get)
    ol = osub.add_parser("list")
    ol.add_argument("--db", required=True)
    ol.add_argument("--vessel", default="")
    ol.set_defaults(func=_cmd_order_list)
    ov = osub.add_parser("verify")
    ov.add_argument("--db", required=True)
    ov.set_defaults(func=_cmd_order_verify)

    p = sub.add_parser("serve", help="启动只读值班看板(标准库 HTTP)")
    p.add_argument("--db", required=True)
    p.add_argument("--upstream", default="", help="上游产物目录(含 checkpoint/latest_tracks)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=_cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

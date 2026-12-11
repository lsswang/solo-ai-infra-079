#!/usr/bin/env python3
"""生成可直接喂给 CLI 的演示报文流(确定性, 无需网络/显卡)。

产物:
    run/demo_gate1_stream.bin  第一关复现流(坏帧群 + 汉字切口 + 越界好帧, 587B)
                                配合 `cli run --seed-scenario` 可直接看到拦截翻盘;
    run/demo_40k_stream.bin    40,000 槽位掺噪含错校验大流(约 5.4 MiB),
                                供 `cli parse` / 自行计时。

用法: python3 scripts/make_demo_data.py [--n 40000] [--out run]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fishguard.corpus import build_benchmark_corpus, build_gate1_fixture  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 fishguard 演示报文流")
    ap.add_argument("--n", type=int, default=40_000)
    ap.add_argument("--out", default=str(ROOT / "run"))
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    gate1 = build_gate1_fixture()
    p1 = out / "demo_gate1_stream.bin"
    p1.write_bytes(gate1.data)
    print(f"[demo] 第一关复现流 {len(gate1.data)} bytes -> {p1}")
    print(f"[demo] 越界帧偏移 start={gate1.cross_start} "
          f"旧脚本切口 legacy_cut={gate1.legacy_cut}")

    big = build_benchmark_corpus(n=args.n)
    p2 = out / "demo_40k_stream.bin"
    p2.write_bytes(big.data)
    print(f"[demo] {args.n} 槽位掺噪流 {len(big.data)} bytes "
          f"(合法 {big.valid_count}) -> {p2}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

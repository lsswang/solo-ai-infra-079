"""第三道硬关: 40,000 条掺噪含错校验报文, 单核完整解析 < 1600ms,
峰值工作集 < 160 MiB, 且逐条结果与生成器预期严格一致、两解析器互证。"""

import pytest

from fishguard.benchmark import MEMORY_BUDGET_MIB, BUDGET_MS, run_benchmark


def test_benchmark_40k_meets_time_memory_correctness(tmp_path):
    report = run_benchmark(n=40_000, seed=20261211, workdir=tmp_path)
    assert report.n_slots == 40_000
    assert report.correctness_ok, report.first_mismatch
    assert report.parser_agreement_ok
    assert report.accepted_prescan == report.expected_valid
    assert report.accepted_sm == report.expected_valid
    assert report.accepted_prescan > 30_000          # 绝大多数为合法帧
    assert report.rejected_prescan > 5_000           # 确有大量掺噪/错校验
    assert report.time_budget_ok, (
        f"parse {report.parse_prescan_ms:.1f}ms >= {BUDGET_MS}ms")
    assert report.parse_prescan_ms < BUDGET_MS
    assert report.memory_budget_ok, (
        f"RSS {report.rss_peak_mib:.1f}MiB >= {MEMORY_BUDGET_MIB}MiB")
    assert report.rss_peak_mib < MEMORY_BUDGET_MIB
    # 状态落盘本身应是毫秒级, 单独计时口径已在报告中给出
    assert report.checkpoint_save_ms < 100
    assert (tmp_path / "benchmark_report.json").exists()
    print("\n" + report.headline())


def test_benchmark_small_smoke(tmp_path):
    report = run_benchmark(n=300, seed=1, workdir=tmp_path,
                           budget_ms=5000, memory_budget_mib=256)
    assert report.correctness_ok
    assert report.parser_agreement_ok
    assert report.time_budget_ok and report.memory_budget_ok

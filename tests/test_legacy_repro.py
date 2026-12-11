"""第一关漏洞复现: 旧"按换行/分片拆片、失败整块丢弃、无跨片重组"脚本,
在把越界帧切在汉字字节中间的两个分片上必然漏掉该帧; 新流式解析器恢复后,
拦截台随即把结论从"无航迹"翻为 INTERCEPT。"""

import sqlite3

import pytest

from fishguard.corpus import build_gate1_fixture
from fishguard.legacy import LegacyLineChunkParser, legacy_parse_chunks
from fishguard.parser import Frame
from fishguard.pipeline import parse_stream
from fishguard.scenario import TARGET_ID, red_fence, seed_quotas
from fishguard.station import InterceptionStation, UnknownVessel
from fishguard.storage import Database, OrderLedger


def test_legacy_line_chunk_discard_misses_crossing_frame():
    fx = build_gate1_fixture()
    cut = fx.legacy_cut
    # 链路在 cross 船名"岱"字 UTF-8 首字节之后一刀劈开, 只交付两个分片
    chunks = [fx.data[:cut], fx.data[cut:]]

    legacy = legacy_parse_chunks(chunks)
    assert legacy.accepted_ids == []           # 旧脚本一片好帧都拼不出来
    assert "M-CROSS-YZ3101-0001" not in legacy.accepted_ids
    assert legacy.dropped_pieces >= 2          # 报错/半帧片被整块丢弃

    # 同样两个分片喂给新的流式解析器(指定切口计划), 越界帧分毫不差恢复
    result = parse_stream(fx.data, parser="prescan", chunk_mode="cuts",
                          cuts=[cut], stream_id="gate1-repro")
    ids = [f.msg_id for f in result.frames]
    assert ids == ["M-CROSS-YZ3101-0001"]
    cross = result.frames[0].report
    assert cross.vessel_id == TARGET_ID
    assert (cross.lat, cross.lon) == (29.95, 122.35)
    assert cross.vessel_name == "浙岱渔0123"  # 跨块切碎的船名被完整重组


def test_legacy_whole_line_vs_chunk_cut_contrast():
    """对照锁定漏洞边界: 整段按行读时独占一行的好帧尚能被旧脚本碰到;
    一旦链路在帧内任意切开(上一测试的两个分片), 无跨片重组的旧逻辑必漏。"""
    fx = build_gate1_fixture()
    whole = legacy_parse_chunks([fx.data])
    assert whole.accepted_ids == ["M-CROSS-YZ3101-0001"]
    cut = fx.legacy_cut
    chunked = legacy_parse_chunks([fx.data[:cut], fx.data[cut:]])
    assert chunked.accepted_ids == []


def test_end_to_end_repro_station_misses_vs_new_intercepts(tmp_path):
    fx = build_gate1_fixture()
    cut = fx.legacy_cut

    # --- 旧链路产物: 拦截台拿不到目标船航迹 ---
    legacy = legacy_parse_chunks([fx.data[:cut], fx.data[cut:]])
    db_old = Database(str(tmp_path / "old.db"))
    db_old.upsert_fence(red_fence())
    seed_quotas(db_old)
    station_old = InterceptionStation(db_old)  # 空航迹库
    with pytest.raises(UnknownVessel):
        station_old.evaluate(TARGET_ID)
    db_old.close()

    # --- 新链路产物: 解析 -> 入库 -> 拦截台立即 INTERCEPT 并出单 ---
    result = parse_stream(fx.data, chunk_mode="cuts", cuts=[cut])
    db_new = Database(str(tmp_path / "new.db"))
    db_new.upsert_fence(red_fence())
    seed_quotas(db_new)
    station_new = InterceptionStation(db_new, result.store,
                                      checkpoint_offset=result.checkpoint.offset)
    decision = station_new.evaluate(TARGET_ID)
    assert decision.verdict == "INTERCEPT"
    assert decision.fence_id == "F-ZS-RED"
    order = station_new.issue_order(TARGET_ID, at="2026-12-11T03:25:00Z")
    assert order.verdict == "INTERCEPT"
    assert (order.lat, order.lon) == (29.95, 122.35)
    assert order.frame_id == "M-CROSS-YZ3101-0001"

    # 台账可按号调阅且哈希链完整; 旧库没有任何指令单
    assert OrderLedger(db_new).verify_chain().ok
    assert OrderLedger(db_new).get(order.order_no).order_no == order.order_no
    db_new.close()

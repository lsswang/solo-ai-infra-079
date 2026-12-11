"""检查点续接: 精确续接事件全等、重叠重传幂等去重、陈旧检查点不回滚航迹。"""

import pytest

from fishguard.corpus import build_benchmark_corpus, build_gate1_fixture
from fishguard.parser import Frame, events_equal, parse_all
from fishguard.pipeline import (
    load_upstream_bundle,
    parse_stream,
    resume_with_overlap,
    write_artifacts,
)
from fishguard.state import (
    Checkpoint,
    TrackStore,
    load_checkpoint,
    save_checkpoint,
)
from fishguard.scenario import TARGET_ID, red_fence, seed_quotas, target_crossing, target_legal
from fishguard.station import InterceptionStation
from fishguard.storage import Database


def test_checkpoint_json_atomic_roundtrip(tmp_path):
    cp = Checkpoint(stream_id="s1", offset=1234, bytes_total=5000,
                    valid_frames=40, rejected_segments=7,
                    last_msg_id="M-9", last_seq=9, updated_at="t")
    p = tmp_path / "cp.json"
    ms = save_checkpoint(p, cp)
    assert ms >= 0
    again = load_checkpoint(p)
    assert again == cp
    # 原子写不应留下临时文件
    assert list(tmp_path.glob(".cp.json.*.tmp")) == []


def test_exact_resume_no_overlap_events_match_full_read():
    fx = build_gate1_fixture()
    ref = parse_all(fx.data)
    for cut in (100, 200, fx.legacy_cut, fx.cross_start + 30, len(fx.data) - 1):
        r = resume_with_overlap(fx.data, cut, overlap=0, parser="prescan")
        assert events_equal(r.prefix_events + r.resume_events, ref), f"cut={cut}"
        # 检查点偏移不得越过断链时已安全定型的位置
        assert r.checkpoint.offset <= cut


@pytest.mark.parametrize("overlap", [0, 1, 16, 4096])
def test_overlap_retransmit_dedup_matches_direct_timeline(overlap):
    corpus = build_benchmark_corpus(n=2000, seed=123)
    ref = parse_stream(corpus.data, chunk_mode="random", seed=5)
    cut = len(corpus.data) // 2
    r = resume_with_overlap(corpus.data, cut, overlap=overlap,
                            parser="prescan", resume_chunk_mode="byte")
    assert r.merged_store.timeline == ref.store.timeline
    # 每艘船最新坐标与整段直读一致
    for vid, rep in ref.store.latest.items():
        assert r.merged_store.latest[vid] == rep


def test_artifact_bundle_and_stale_checkpoint_never_rolls_back(tmp_path):
    """上游产物里 checkpoint.json 被回读成陈旧游标(offset=0),
    但 latest_tracks.json 仍是最新越界航迹; 拦截台必须按新坐标判 INTERCEPT。"""
    import os
    # 构造"合法帧 + 越界帧"两帧流
    from fishguard.protocol import encode_frame
    stream = encode_frame(target_legal(seq=100)) + encode_frame(target_crossing(seq=101))
    result = parse_stream(stream, stream_id="two-round")
    wd = tmp_path / "upstream"
    write_artifacts(result, wd)
    newest = load_checkpoint(wd / "checkpoint.json")
    assert newest.offset == len(stream)
    assert result.store.get(TARGET_ID).lat == 29.95

    # 模拟回读到一份陈旧检查点(早期游标), 但航迹快照是新的
    stale = Checkpoint(stream_id="two-round", offset=0, bytes_total=len(stream),
                       valid_frames=1, rejected_segments=0,
                       last_msg_id="M-LEGAL-YZ3101-0000", last_seq=100,
                       updated_at="old")
    save_checkpoint(wd / "checkpoint.json", stale)

    cp, store = load_upstream_bundle(wd)
    assert cp.offset == 0  # 确实是陈旧检查点
    assert store.get(TARGET_ID).msg_id == "M-CROSS-YZ3101-0001"
    assert store.get(TARGET_ID).lat == 29.95

    db = Database(str(tmp_path / "station.db"))
    db.upsert_fence(red_fence())
    seed_quotas(db)
    station = InterceptionStation(db, store, checkpoint_offset=cp.offset)
    d = station.evaluate(TARGET_ID)
    assert d.verdict == "INTERCEPT"
    order = station.issue_order(TARGET_ID, at="2026-12-11T03:26:00Z")
    assert order.verdict == "INTERCEPT" and order.lat == 29.95
    db.close()


def test_replayed_overlap_frames_are_idempotent():
    """同一批已读帧重放(同 msg_id)不产生重复航迹、不回退最新状态。"""
    store = TrackStore()
    legal = target_legal()
    cross = target_crossing()
    store.apply_frame(Frame(0, 1, legal))
    assert store.latest[TARGET_ID].lat == 29.80
    store.apply_frame(Frame(10, 2, cross))
    assert store.latest[TARGET_ID].lat == 29.95
    # 重传已读区段: 两帧再来一遍(相同 msg_id)
    assert store.apply_frame(Frame(0, 1, legal)) is False
    assert store.apply_frame(Frame(10, 2, cross)) is False
    assert len(store.timeline) == 2
    assert store.latest[TARGET_ID].lat == 29.95  # 陈旧重放不能翻盘

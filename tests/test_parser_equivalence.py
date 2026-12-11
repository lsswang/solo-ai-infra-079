"""第一关核心: 任意切口/零长片/单字节慢滴/伪头重同步下,
流式解析结果必须与"整段一次读入"逐事件严格一致; 两套解析器互证。"""

import pytest

from fishguard.corpus import (
    build_benchmark_corpus,
    build_gate1_fixture,
    build_special_escape_stream,
)
from fishguard.parser import (
    BlockPrescanParser,
    ByteStateMachineParser,
    Frame,
    Rejected,
    events_equal,
    parse_all,
)
from fishguard.pipeline import feed_chunks, make_chunks

PARSERS = [BlockPrescanParser, ByteStateMachineParser]


def run_chunked(data, cls, chunks):
    p = cls()
    return feed_chunks(p, chunks)


@pytest.mark.parametrize("cls", PARSERS)
def test_whole_read_is_reference(cls):
    fx = build_gate1_fixture()
    events = parse_all(fx.data, cls)
    frames = [e for e in events if isinstance(e, Frame)]
    assert [f.report.msg_id for f in frames] == ["M-CROSS-YZ3101-0001"]
    cross = frames[0].report
    assert (cross.vessel_id, cross.lat, cross.lon) == ("YZ-3101", 29.95, 122.35)


def _stream_data(builder):
    obj = builder()
    return obj.data if hasattr(obj, "data") else obj


@pytest.mark.parametrize("cls", PARSERS)
@pytest.mark.parametrize("stream_builder", [build_gate1_fixture,
                                            build_special_escape_stream])
def test_exhaustive_every_byte_cut_two_chunks(cls, stream_builder):
    data = _stream_data(stream_builder)
    ref = parse_all(data, cls)
    for cut in range(1, len(data)):
        chunks = [data[:cut], data[cut:]]
        got = run_chunked(data, cls, chunks)
        assert events_equal(got, ref), f"{cls.__name__} mismatch at cut={cut}"


@pytest.mark.parametrize("cls", PARSERS)
def test_one_byte_drip_with_zero_length_chunks(cls):
    for builder in (build_gate1_fixture, build_special_escape_stream):
        data = _stream_data(builder)
        ref = parse_all(data, cls)
        chunks: list[bytes] = []
        for i in range(len(data)):
            if i % 5 == 0:
                chunks.append(b"")          # 零长空段
            if i % 13 == 0:
                chunks.append(b"")          # 再来一个空读
            chunks.append(data[i:i + 1])    # 单字节慢滴
        got = run_chunked(data, cls, chunks)
        assert events_equal(got, ref)


@pytest.mark.parametrize("mode", ["whole", "byte", "fixed", "random"])
@pytest.mark.parametrize("seed", [1, 2, 3, 20261211])
def test_chunk_plans_on_large_noisy_corpus(mode, seed):
    corpus = build_benchmark_corpus(n=1500, seed=seed)
    ref_p = parse_all(corpus.data, BlockPrescanParser)
    ref_s = parse_all(corpus.data, ByteStateMachineParser)
    chunks = make_chunks(corpus.data, mode, seed=seed, fixed_size=31,
                         include_empty=(mode == "random"))
    assert events_equal(run_chunked(corpus.data, BlockPrescanParser, chunks), ref_p)
    assert events_equal(run_chunked(corpus.data, ByteStateMachineParser, chunks), ref_s)


def test_two_parsers_event_for_event_agree_on_all_fixtures():
    streams = [build_gate1_fixture().data, build_special_escape_stream()]
    streams.append(build_benchmark_corpus(n=2000, seed=99).data)
    for data in streams:
        assert events_equal(parse_all(data, BlockPrescanParser),
                            parse_all(data, ByteStateMachineParser))


def test_gate1_dirty_segments_isolated_with_exact_reasons():
    fx = build_gate1_fixture()
    events = parse_all(fx.data, BlockPrescanParser)
    rejected = [e for e in events if isinstance(e, Rejected)]
    # 坏 CRC 完整帧 / 非 HEX 尾 / 两处伪起帧重同步 / 残帧被新 SOF 救回
    reasons = [r.reason for r in rejected]
    assert reasons == [
        "bad_checksum",      # decoy_bad(CRC 被改)
        "bad_crc_tail",      # fake_pseudo 的 ZZZZ 尾
        "embedded_sof",      # half_like 第一段被正文裸 SOF 切断
        "bad_checksum",      # half_like 第二段伪头帧
        "embedded_sof",      # trunc_part 残帧被 cross 的 SOF 切断
    ]
    # 每个脏段都不允许携带任何 Frame; 两处 embedded_sof 脏段必须结束在
    # cross 帧 SOF 之前(残帧/伪头被隔离, 没有连累好帧)
    frames = [e for e in events if isinstance(e, Frame)]
    assert len(frames) == 1
    assert frames[0].start == fx.cross_start
    assert frames[0].report.lat == 29.95 and frames[0].report.lon == 122.35
    for r in rejected:
        if r.reason == "embedded_sof":
            assert r.end <= frames[0].start


def test_embedded_sof_after_truncated_half_resyncs_to_next_good():
    """手工最小流: 好帧A + 无EOF残帧(内含垃圾) + 好帧B, 必须只出 A/B。"""
    from fishguard.protocol import TrackReport, encode_frame
    a = TrackReport(1, "A", "V1", "船甲", "渔区甲", "EA", 1.0, 2.0, 1, 1, 100)
    b = TrackReport(2, "B", "V2", "船乙", "渔区乙", "EB", 3.0, 4.0, 2, 2, 101)
    stream = encode_frame(a) + b"\x02FGP1|half|no-eof" + encode_frame(b)
    events = parse_all(stream, BlockPrescanParser)
    ids = [e.report.msg_id for e in events if isinstance(e, Frame)]
    assert ids == ["A", "B"]
    rej = [e for e in events if isinstance(e, Rejected)]
    assert any(r.reason == "embedded_sof" for r in rej)
    # 状态机同样结论
    events_sm = parse_all(stream, ByteStateMachineParser)
    assert [e.report.msg_id for e in events_sm if isinstance(e, Frame)] == ["A", "B"]


def test_stray_markers_and_empty_input():
    assert parse_all(b"", BlockPrescanParser) == []
    assert parse_all(b"\x03\x03\x0a\x00noise", BlockPrescanParser) == []
    p = BlockPrescanParser()
    assert p.feed(b"") == [] and p.feed(b"") == []
    assert p.flush() == []


def test_dense_fake_headers_do_not_swallow_real_frames():
    """密集伪起帧(每个都带裸 SOF 与坏尾)夹一个真帧, 真帧必须析出。"""
    from fishguard.protocol import TrackReport, encode_frame
    good = TrackReport(7, "GOOD-1", "YZ-3101", "浙岱渔0123", "舟山3号",
                       "ECS-ZS", 29.95, 122.35, 12, 87, 1796959440)
    parts = []
    for i in range(200):
        parts.append(b"\x02FAKE%d" % i + b"\x02PSEUDO%d" % i + b"BADCRC\x03")
    parts.append(encode_frame(good))
    data = b"".join(parts)
    for cls in PARSERS:
        events = parse_all(data, cls)
        frames = [e for e in events if isinstance(e, Frame)]
        assert [f.msg_id for f in frames] == ["GOOD-1"], cls.__name__
        assert len([e for e in events if isinstance(e, Rejected)]) >= 200

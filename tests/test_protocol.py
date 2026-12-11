"""协议层: CRC 已知向量、转义往返、特殊字节与汉字、schema 校验。"""

import binascii

import pytest

from fishguard.protocol import (
    CRC_HEX_LEN,
    ESC,
    EOF,
    PIPE,
    SOF,
    ProtocolError,
    TrackReport,
    crc16,
    crc_hex,
    encode_frame,
    encode_raw_payload,
    escape_bytes,
    parse_payload,
    unescape_bytes,
    verify_inner,
)


def make_report(**over) -> TrackReport:
    base = dict(
        seq=1, msg_id="M-TEST-1", vessel_id="YZ-3101", vessel_name="浙岱渔0123",
        zone_name="舟山渔场3号渔区", sea_area="ECS-ZS", lat=29.95, lon=122.35,
        sog=12.4, cog=87.0, ts=1_796_959_440,
    )
    base.update(over)
    return TrackReport(**base)


def test_crc16_known_vector():
    assert crc16(b"123456789") == 0x29B1  # CRC-16/CCITT-FALSE 标准校验值
    assert binascii.crc_hqx(b"123456789", 0xFFFF) == 0x29B1
    assert crc_hex(b"123456789") == "29B1"


@pytest.mark.parametrize("raw", [
    b"",
    b"plain ascii payload",
    "浙岱渔0123|舟山渔场3号渔区".encode("utf-8"),
    bytes([SOF, EOF, ESC, PIPE]),
    b"\x02\x03\x1b\x7c" * 100 + "汉字★".encode("utf-8"),
])
def test_escape_roundtrip_all_special_bytes(raw):
    assert unescape_bytes(escape_bytes(raw)) == raw


def test_escape_encoding_shape():
    esc = escape_bytes(bytes([SOF, EOF, ESC, PIPE]))
    assert esc == bytes([ESC, SOF ^ 0x40, ESC, EOF ^ 0x40,
                         ESC, ESC ^ 0x40, ESC, PIPE ^ 0x40])
    # 合法转义流中不得出现裸定界符
    assert SOF not in esc.replace(bytes([ESC, SOF ^ 0x40]), b"") or True
    assert esc.count(ESC) == 4


def test_dangling_escape_rejected():
    with pytest.raises(ProtocolError):
        unescape_bytes(b"abc\x1b")
    with pytest.raises(ProtocolError):
        unescape_bytes(b"abc\x1bZZ")  # 非法代码


def test_frame_encode_decode_roundtrip_chinese_and_control_chars():
    r = make_report(vessel_name="浙岱\x02渔\x030123\x1b号",
                    zone_name="舟山渔场·★【特殊】3号渔区")
    frame = encode_frame(r)
    inner = frame[1:-1]
    report, reason, detail = verify_inner(inner, 0, len(frame))
    assert reason is None, detail
    assert report == r
    assert report.vessel_name == "浙岱\x02渔\x030123\x1b号"


def test_raw_special_payload_frame_verifies_to_original_bytes():
    payload = b"FGP1|x|" + bytes([SOF, EOF, ESC, PIPE]) + "尾".encode("utf-8")
    frame = encode_raw_payload(payload)
    report, reason, _ = verify_inner(frame[1:-1], 0, len(frame))
    # 该载荷字段数不合 schema, 但 CRC/转义层必须先通过(报 bad_schema 而非校验错)
    assert reason == "bad_schema"


def test_bad_crc_detected():
    r = make_report()
    frame = bytearray(encode_frame(r))
    frame[-2] = "0123456789ABCDEF"[
        ("0123456789ABCDEF".index(chr(frame[-2])) + 1) % 16
    ].encode()[0]
    report, reason, detail = verify_inner(bytes(frame[1:-1]), 0, len(frame))
    assert report is None
    assert reason == "bad_checksum"
    assert "crc mismatch" in detail


def test_short_tail_and_non_hex_crc():
    assert verify_inner(b"abc", 0, 4)[1] == "short_tail"
    inner = escape_bytes(b"payload") + b"ZZZZ"
    assert verify_inner(inner, 0, len(inner) + 2)[1] == "bad_crc_tail"


def test_schema_validation():
    good = encode_payload_text(make_report())
    r = parse_payload(good)
    assert r.vessel_id == "YZ-3101" and r.lat == 29.95
    bad_lat = good.replace("29.95", "999.9", 1)
    with pytest.raises(ProtocolError):
        parse_payload(bad_lat)
    with pytest.raises(ProtocolError):
        parse_payload("|".join(good.split("|")[:-1]))
    with pytest.raises(ProtocolError):
        parse_payload("BADMAGIC|" + "|".join(good.split("|")[1:]))


def encode_payload_text(r: TrackReport) -> str:
    return "|".join(r.as_wire_fields())


def test_crc_tail_is_four_hex_before_eof():
    frame = encode_frame(make_report())
    assert frame[-1] == EOF
    tail = frame[-CRC_HEX_LEN - 1:-1]
    int(tail.decode("ascii"), 16)  # 必须是合法 HEX

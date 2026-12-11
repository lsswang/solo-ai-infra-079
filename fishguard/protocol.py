"""卫星报文线协议: 起止符包裹 + 字节转义 + CRC16 校验尾.

帧的线上字节布局::

    SOF  ESCAPE(payload_utf8)  CRC16(payload)  EOF

* ``SOF = 0x02`` (STX) 帧起始符, ``EOF = 0x03`` (ETX) 帧结束符;
* 载荷是 UTF-8 文本, 字段以 ``|`` 分隔, 内含汉字渔区名;
* 凡出现在载荷中的链路特殊字节 ``SOF / EOF / ESC / '|'`` 一律做
  SLIP 风格字节填充: 先写转义引导 ``ESC = 0x1B``, 再写
  ``special ^ 0x40`` 得到的代码字节;
* 校验尾为 **未转义载荷** 的 CRC-16/CCITT-FALSE, 4 位大写 HEX,
  紧贴 EOF 之前(即 inner 的最后 4 字节)。

因为合法帧的载荷里不可能出现裸 SOF, 所以解析器在帧内再次遇到裸 SOF
时, 可断定它是"半截残帧之后的下一帧起始"或"正文里的伪起帧字节",
据此隔离脏段并立即在新 SOF 上重新同步。
"""

from __future__ import annotations

import binascii
from dataclasses import dataclass
from typing import Iterable

# ---- 链路定界与转义常量 -------------------------------------------------
SOF: int = 0x02
EOF: int = 0x03
ESC: int = 0x1B
PIPE: int = 0x7C

SOF_BYTES: bytes = bytes([SOF])
EOF_BYTES: bytes = bytes([EOF])
ESC_BYTES: bytes = bytes([ESC])

#: 需要字节填充保护的特殊字节 -> 转义代码(第二字节)
ESCAPE_CODE: dict[int, int] = {
    SOF: SOF ^ 0x40,    # 0x02 -> 'B' (0x42)
    EOF: EOF ^ 0x40,    # 0x03 -> 'C' (0x43)
    ESC: ESC ^ 0x40,    # 0x1B -> '[' (0x5B)
    PIPE: PIPE ^ 0x40,  # 0x7C -> '<' (0x3C)
}
#: 转义代码 -> 还原字节
UNESCAPE_CODE: dict[int, int] = {code: raw for raw, code in ESCAPE_CODE.items()}

CRC_HEX_LEN: int = 4
#: 单帧 inner(转义载荷 + 4 字节 CRC)的硬性上限, 防止异常流撑爆缓冲
MAX_FRAME_INNER: int = 4096

PROTO_MAGIC: str = "FGP1"
FIELD_COUNT: int = 12  # magic, seq, msg_id, vessel_id, vessel_name, zone_name,
#                       sea_area, lat, lon, sog, cog, ts


class ProtocolError(ValueError):
    """协议层错误(转义非法 / CRC 不符 / 文本或字段不合规)。"""


@dataclass(frozen=True, slots=True)
class TrackReport:
    """一条有效航迹报文(解码后的业务对象)。"""

    seq: int
    msg_id: str
    vessel_id: str
    vessel_name: str
    zone_name: str
    sea_area: str
    lat: float
    lon: float
    sog: float
    cog: float
    ts: int

    def as_wire_fields(self) -> list[str]:
        return [
            PROTO_MAGIC,
            str(self.seq),
            self.msg_id,
            self.vessel_id,
            self.vessel_name,
            self.zone_name,
            self.sea_area,
            _fmt_num(self.lat),
            _fmt_num(self.lon),
            _fmt_num(self.sog),
            _fmt_num(self.cog),
            str(self.ts),
        ]


def _fmt_num(value: float) -> str:
    # str() 给出最短往返表示, 保证编解码后浮点严格相等
    return str(float(value))


# ---- 转义 / 校验 ---------------------------------------------------------
def escape_bytes(raw: bytes) -> bytes:
    """对载荷字节做字节填充。"""
    out = bytearray()
    for b in raw:
        code = ESCAPE_CODE.get(b)
        if code is not None:
            out.append(ESC)
            out.append(code)
        else:
            out.append(b)
    return bytes(out)


def unescape_bytes(escaped: bytes) -> bytes:
    """还原字节填充; 遇到悬挂 ESC 或非法转义代码抛 :class:`ProtocolError`。"""
    out = bytearray()
    i = 0
    n = len(escaped)
    while i < n:
        b = escaped[i]
        if b == ESC:
            if i + 1 >= n:
                raise ProtocolError("dangling escape sequence at end of frame")
            code = escaped[i + 1]
            raw = UNESCAPE_CODE.get(code)
            if raw is None:
                raise ProtocolError(f"invalid escape code 0x{code:02X}")
            out.append(raw)
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def crc16(payload: bytes, init: int = 0xFFFF) -> int:
    """CRC-16/CCITT-FALSE(poly 0x1021, init 0xFFFF)。

    直接使用 ``binascii.crc_hqx``(C 实现), 4 万帧规模下校验阶段足够快;
    已知向量 ``crc_hqx(b'123456789', 0xFFFF) == 0x29B1``。
    """
    return binascii.crc_hqx(payload, init) & 0xFFFF


def crc_hex(payload: bytes) -> str:
    return f"{crc16(payload):04X}"


# ---- 报文编解码 ----------------------------------------------------------
def encode_payload(report: TrackReport) -> bytes:
    """业务对象 -> 未转义 UTF-8 载荷(字段以 ``|`` 分隔)。"""
    return "|".join(report.as_wire_fields()).encode("utf-8")


def encode_frame(report: TrackReport) -> bytes:
    """业务对象 -> 完整线上帧(SOF + 转义载荷 + CRC + EOF)。"""
    payload = encode_payload(report)
    inner = escape_bytes(payload) + crc_hex(payload).encode("ascii")
    return SOF_BYTES + inner + EOF_BYTES


def encode_raw_payload(payload: bytes) -> bytes:
    """对任意原始载荷字节组帧(测试转义/坏字节时使用)。"""
    inner = escape_bytes(payload) + crc_hex(payload).encode("ascii")
    return SOF_BYTES + inner + EOF_BYTES


def parse_payload(text: str) -> TrackReport:
    """解析未转义载荷文本并做基础schema校验; 不合规抛 :class:`ProtocolError`。"""
    fields = text.split("|")
    if len(fields) != FIELD_COUNT:
        raise ProtocolError(f"field count {len(fields)} != {FIELD_COUNT}")
    magic, seq_s, msg_id, vessel_id, vessel_name, zone_name, sea_area, \
        lat_s, lon_s, sog_s, cog_s, ts_s = fields
    if magic != PROTO_MAGIC:
        raise ProtocolError(f"bad protocol magic {magic!r}")
    if not msg_id or any(c in msg_id for c in ("\x00", "\n", "\r")):
        raise ProtocolError("bad msg_id")
    if not vessel_id or not vessel_name or not zone_name or not sea_area:
        raise ProtocolError("empty identity/zone/area field")
    try:
        seq = int(seq_s)
        ts = int(ts_s)
        lat = float(lat_s)
        lon = float(lon_s)
        sog = float(sog_s)
        cog = float(cog_s)
    except ValueError as exc:
        raise ProtocolError(f"non-numeric field: {exc}") from exc
    if seq < 0:
        raise ProtocolError("negative seq")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ProtocolError(f"coordinate out of range lat={lat} lon={lon}")
    if not (0.0 <= sog <= 200.0):
        raise ProtocolError(f"sog out of range: {sog}")
    if not (0.0 <= cog <= 360.0):
        raise ProtocolError(f"cog out of range: {cog}")
    if ts < 0:
        raise ProtocolError("bad timestamp")
    return TrackReport(
        seq=seq,
        msg_id=msg_id,
        vessel_id=vessel_id,
        vessel_name=vessel_name,
        zone_name=zone_name,
        sea_area=sea_area,
        lat=lat,
        lon=lon,
        sog=sog,
        cog=cog,
        ts=ts,
    )


def verify_inner(inner: bytes, start: int, end: int):
    """校验一个完整候选帧的 inner(SOF 与 EOF 之间的字节)。

    返回 :class:`~fishguard.parser.Frame` 或
    :class:`~fishguard.parser.Rejected`。放在 protocol 层会与 parser
    形成循环依赖, 因此这里只做纯协议校验并返回 ``(report, None)`` 或
    ``(None, reason, detail)``; parser 负责包装事件。
    """
    if len(inner) < CRC_HEX_LEN:
        return None, "short_tail", f"inner length {len(inner)} < 4"
    crc_field = inner[-CRC_HEX_LEN:]
    try:
        expected_crc = int(crc_field.decode("ascii"), 16)
    except (UnicodeDecodeError, ValueError):
        return None, "bad_crc_tail", f"crc tail {crc_field!r} is not HEX"
    escaped_payload = inner[:-CRC_HEX_LEN]
    try:
        payload = unescape_bytes(escaped_payload)
    except ProtocolError as exc:
        return None, "bad_escape", str(exc)
    actual_crc = crc16(payload)
    if actual_crc != expected_crc:
        return None, "bad_checksum", (
            f"crc mismatch: tail={expected_crc:04X} actual={actual_crc:04X}"
        )
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, "bad_utf8", str(exc)
    try:
        report = parse_payload(text)
    except ProtocolError as exc:
        return None, "bad_schema", str(exc)
    return report, None, ""


def ensure_markers(blocks: Iterable[bytes]) -> bytes:
    """把若干分片拼成连续字节(测试辅助)。"""
    return b"".join(blocks)

"""确定性掺噪报文流生成器。

生成的流里包含:

* 大量合法帧(含汉字渔区名、``★·【】`` 等 UTF-8 符号与被转义的特殊字节);
* 错校验帧(CRC 尾被改)、截断半帧(切口常落在转义序列/汉字 UTF-8 中间)、
  正文夹带裸伪起帧字节的伪造段、结构完整但乱码的帧、随机噪点与换行;
* :func:`build_gate1_fixture` 是三道硬关第一关的专用复现流:
  坏帧 + 伪头 + 残帧之后紧跟"闯入禁渔线"的合法越界帧, 并给出一个
  正好切在汉字字节中间的旧脚本切口。

所有随机数都来自固定种子的 ``random.Random``, 可无限次严格复现。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .parser import Frame
from .protocol import (
    EOF_BYTES,
    SOF_BYTES,
    TrackReport,
    encode_frame,
)

TS_BASE = 1_796_959_440  # 2026-12-11T03:24:00Z

#: 基准船队(8 艘 / 4 个海区)
FLEET: list[dict[str, str]] = [
    {"vessel_id": "YZ-3101", "vessel_name": "浙岱渔0123",
     "zone_name": "舟山渔场3号渔区", "sea_area": "ECS-ZS",
     "lat": "29.850000", "lon": "122.250000"},
    {"vessel_id": "YZ-3102", "vessel_name": "浙岱渔0124",
     "zone_name": "舟山渔场5号渔区", "sea_area": "ECS-ZS",
     "lat": "29.920000", "lon": "122.100000"},
    {"vessel_id": "TZ-5607", "vessel_name": "浙台渔5607",
     "zone_name": "台州渔场2号渔区", "sea_area": "ECS-TZ",
     "lat": "28.650000", "lon": "121.600000"},
    {"vessel_id": "TZ-5608", "vessel_name": "浙台渔5608",
     "zone_name": "台州渔场7号渔区", "sea_area": "ECS-TZ",
     "lat": "28.720000", "lon": "121.850000"},
    {"vessel_id": "NH-2201", "vessel_name": "苏连云港2201",
     "zone_name": "连东渔场1号渔区", "sea_area": "YELLOW-LYG",
     "lat": "34.750000", "lon": "119.450000"},
    {"vessel_id": "NH-2202", "vessel_name": "苏连云港2202",
     "zone_name": "连东渔场4号渔区", "sea_area": "YELLOW-LYG",
     "lat": "34.900000", "lon": "119.700000"},
    {"vessel_id": "HN-8801", "vessel_name": "琼儋州渔8801",
     "zone_name": "北部湾渔场12号渔区", "sea_area": "SCS-BB",
     "lat": "19.750000", "lon": "108.450000"},
    {"vessel_id": "HN-8802", "vessel_name": "琼儋州渔8802",
     "zone_name": "北部湾渔场15号渔区", "sea_area": "SCS-BB",
     "lat": "19.820000", "lon": "108.620000"},
]

NAME_EXTRA = ["", "·精锐", "★", "【示范】", "·02", "★★"]


def make_report(seq: int, spec: dict[str, str], *, lat: float | None = None,
                lon: float | None = None, ts: int | None = None,
                msg_id: str | None = None, name_suffix: str = "") -> TrackReport:
    return TrackReport(
        seq=seq,
        msg_id=msg_id or f"M{TS_BASE % 10_000_000:07d}-{seq:06d}",
        vessel_id=spec["vessel_id"],
        vessel_name=spec["vessel_name"] + name_suffix,
        zone_name=spec["zone_name"],
        sea_area=spec["sea_area"],
        lat=float(spec["lat"]) if lat is None else lat,
        lon=float(spec["lon"]) if lon is None else lon,
        sog=round(8.0 + (seq % 9) * 0.7, 1),
        cog=float((seq * 37) % 360),
        ts=TS_BASE + seq * 30 if ts is None else ts,
    )


@dataclass
class Corpus:
    data: bytes
    expected: list[TrackReport]
    seed: int
    n_slots: int
    kind_counts: dict[str, int] = field(default_factory=dict)

    @property
    def valid_count(self) -> int:
        return len(self.expected)


def _noise_prefix(rng: random.Random) -> bytes:
    """不含定界符的链路噪点(空白/标点/换行/字母数字)。"""
    alphabet = b" \t\r\n.,;-_/=+abcdefghijklmnopqrstuvwxyz0123456789#@"
    n = rng.randrange(0, 7)
    return bytes(rng.choice(alphabet) for _ in range(n))


def _corrupt_crc(frame: bytes, rng: random.Random) -> bytes:
    # 帧尾布局: ... CRC4(下标 -5..-2) + EOF(-1); 改掉一个 CRC 字符
    buf = bytearray(frame)
    pos = rng.choice([-5, -4, -3, -2])
    old = chr(buf[pos])
    choices = "0123456789ABCDEF".replace(old, "")
    buf[pos] = ord(rng.choice(choices))
    return bytes(buf)


def _truncate(frame: bytes, rng: random.Random) -> bytes:
    # 优先在汉字 UTF-8 或转义序列附近下刀; 否则随机切
    candidates = []
    for needle in ("浙".encode(), "渔".encode(), "舟".encode(), b"\x1b<", b"\x1bB"):
        start = 0
        while True:
            idx = frame.find(needle, start)
            if idx < 0:
                break
            candidates.append(idx + rng.randrange(1, max(2, len(needle))))
            start = idx + 1
    if candidates and rng.random() < 0.8:
        cut = rng.choice(candidates)
    else:
        cut = rng.randrange(2, len(frame) - 2)
    return frame[: max(1, min(cut, len(frame) - 2))]


def _fake_segment(rng: random.Random, seq: int) -> bytes:
    """伪起帧段: 形似帧但 CRC 错, 且正文可能夹带裸 SOF。"""
    ts = TS_BASE + seq * 30
    head = (
        SOF_BYTES
        + f"FGP1|{seq:06d}|FAKE-{seq:06d}|伪船{rng.randrange(99):02d}|"
        f"假渔区{rng.randrange(20)}|ECS-ZS|29.9{rng.randrange(99):02d}|"
        f"122.3{rng.randrange(99):02d}|1|90|{ts}|".encode("utf-8")
    )
    tail_crc = f"{rng.randrange(0x10000):04X}".encode("ascii") + EOF_BYTES
    if rng.random() < 0.6:
        # 正文夹带一个裸伪起帧字节(后面还跟着一个似是而非的头)
        inner_fake2 = (
            f"FGP1|{seq + 900000:06d}|PSUDO-{seq}|伪头|噪区|ECS-TZ|"
            f"28.7|121.8|2|120|{ts}|DEAD".encode("utf-8")
            + f"{rng.randrange(0x10000):04X}".encode("ascii")
        )
        return head + b"\x02" + inner_fake2 + EOF_BYTES
    return head + tail_crc


def _garbage_frame(rng: random.Random) -> bytes:
    body = bytes(rng.choice(b"ABCDEFGHJKLMNPQRSTUVWXYZ0123456789|*-_/ ")
                  for _ in range(rng.randrange(6, 40)))
    crc = f"{rng.randrange(0x10000):04X}".encode("ascii")
    return SOF_BYTES + body + crc + EOF_BYTES


def _pure_noise(rng: random.Random) -> bytes:
    n = rng.randrange(1, 26)
    out = bytearray()
    for _ in range(n):
        roll = rng.random()
        if roll < 0.12:
            out.append(rng.choice([0x02, 0x03, 0x1B]))  # 夹杂链路标记
        else:
            out.append(rng.randrange(0x20, 0x7F))
    if rng.random() < 0.3:
        out.append(0x0A)  # 换行噪点
    return bytes(out)


def build_benchmark_corpus(n: int = 40_000, seed: int = 20261211) -> Corpus:
    """生成 n 个报文槽位的掺噪流(约 78% 为合法帧)。"""
    rng = random.Random(seed)
    pieces: list[bytes] = []
    expected: list[TrackReport] = []
    counts: dict[str, int] = {}
    weights = [
        ("valid", 78),
        ("bad_crc", 8),
        ("truncated", 5),
        ("fake_sof", 4),
        ("garbage_frame", 3),
        ("pure_noise", 2),
    ]
    kinds = [k for k, w in weights for _ in range(w)]
    for seq in range(n):
        kind = rng.choice(kinds)
        counts[kind] = counts.get(kind, 0) + 1
        spec = FLEET[seq % len(FLEET)]
        name_suffix = NAME_EXTRA[rng.randrange(len(NAME_EXTRA))] if rng.random() < 0.25 else ""
        # 坐标在基准点附近小幅抖动, 保持在各自海区
        lat = round(float(spec["lat"]) + rng.uniform(-0.04, 0.04), 6)
        lon = round(float(spec["lon"]) + rng.uniform(-0.04, 0.04), 6)
        report = make_report(seq, spec, lat=lat, lon=lon, name_suffix=name_suffix)
        prefix = _noise_prefix(rng)
        if kind == "valid":
            pieces.append(prefix + encode_frame(report))
            expected.append(report)
        elif kind == "bad_crc":
            pieces.append(prefix + _corrupt_crc(encode_frame(report), rng))
        elif kind == "truncated":
            pieces.append(prefix + _truncate(encode_frame(report), rng))
        elif kind == "fake_sof":
            pieces.append(prefix + _fake_segment(rng, seq))
        elif kind == "garbage_frame":
            pieces.append(prefix + _garbage_frame(rng))
        else:
            pieces.append(prefix + _pure_noise(rng))
    # 末尾再补一段无 EOF 残帧, 考验 flush 截断登记
    tail_report = make_report(n, FLEET[0])
    pieces.append(_truncate(encode_frame(tail_report), rng))
    counts["tail_truncated"] = 1
    data = b"".join(pieces)
    return Corpus(data=data, expected=expected, seed=seed, n_slots=n, kind_counts=counts)


# ---------------------------------------------------------------------------
# 第一关专用复现流
# ---------------------------------------------------------------------------
def cross_report() -> TrackReport:
    """实船越界报文: 坐标落在演示禁渔红线多边形内。"""
    return TrackReport(
        seq=101,
        msg_id="M-CROSS-YZ3101-0001",
        vessel_id="YZ-3101",
        vessel_name="浙岱渔0123",
        zone_name="舟山渔场3号渔区",
        sea_area="ECS-ZS",
        lat=29.95,
        lon=122.35,
        sog=12.4,
        cog=87.0,
        ts=TS_BASE,
    )


def legal_report() -> TrackReport:
    """同一艘船在合法水域的基线报文。"""
    return TrackReport(
        seq=100,
        msg_id="M-LEGAL-YZ3101-0000",
        vessel_id="YZ-3101",
        vessel_name="浙岱渔0123",
        zone_name="舟山渔场3号渔区",
        sea_area="ECS-ZS",
        lat=29.80,
        lon=122.20,
        sog=10.2,
        cog=90.0,
        ts=TS_BASE - 60,
    )


@dataclass
class Gate1Fixture:
    data: bytes
    cross: TrackReport
    cross_start: int          # CROSS 帧 SOF 在整流中的偏移
    legacy_cut: int           # 旧脚本切口: 切在 cross 船名汉字字节中间
    pieces: dict[str, tuple[int, int]]


def build_gate1_fixture() -> Gate1Fixture:
    """构造"坏帧群 -> 换行 -> 越界好帧 -> 尾噪"的确定性复现流。"""
    cross = cross_report()
    cross_frame = encode_frame(cross)

    decoy_bad_report = TrackReport(
        seq=90, msg_id="M-BAD-YZ9999-0001", vessel_id="YZ-9999",
        vessel_name="浙岱渔9999", zone_name="坏天气渔区", sea_area="ECS-ZS",
        lat=29.91, lon=122.31, sog=9.0, cog=10.0, ts=TS_BASE - 120,
    )
    decoy_bad = _corrupt_crc(encode_frame(decoy_bad_report), random.Random(7))

    fake_pseudo = (
        SOF_BYTES
        + b"FGP1|009|FAKE-0001|\xe4\xbc\xaa\xe8\x88\xb9\xe7\x94\xb2|"
        + "假渔区".encode("utf-8")
        + b"|ECS-ZS|29.91|122.31|1|90|" + str(TS_BASE).encode() + b"|ZZZZ"
        + EOF_BYTES
    )
    half_like = (
        SOF_BYTES
        + b"FGP1|010|FAKE-0002|\xe4\xbc\xaa\xe8\x88\xb9\xe4\xb9\x99|"
        + b"\xe5\x81\x87\xe6\xae\xb5|ECS-ZS|29.92|122.32|1|90|"
        + str(TS_BASE).encode() + b"1234"
        + SOF_BYTES
        + b"FGP1|011|PSUDO-0003|\xe4\xbc\xaa\xe8\x88\xb9\xe4\xb8\x99|"
        + b"\xe4\xbc\xaa\xe5\xa4\xb4|ECS-TZ|28.70|121.80|2|120|"
        + str(TS_BASE).encode() + b"9999"
        + EOF_BYTES
    )
    decoy_trunc = encode_frame(TrackReport(
        seq=91, msg_id="M-HALF-YZ9998-0001", vessel_id="YZ-9998",
        vessel_name="浙岱渔9998", zone_name="截断渔区", sea_area="ECS-ZS",
        lat=29.93, lon=122.33, sog=8.0, cog=200.0, ts=TS_BASE - 90,
    ))
    # 把截断切口放在船名"浙"字的第 1 个 UTF-8 字节之后
    zhe = "浙".encode("utf-8")
    zhe_idx = decoy_trunc.find(zhe)
    trunc_part = decoy_trunc[: zhe_idx + 1]

    banner = b"GATE1-SATELLITE-LINK-NOISE\n"
    pre_cross_nl = b"\n"
    trailing = b"\r\n@@END-OF-TRANSMISSION-NOISE@@"

    parts = [banner, decoy_bad, fake_pseudo, half_like, trunc_part,
             pre_cross_nl, cross_frame, trailing]
    offsets: dict[str, tuple[int, int]] = {}
    cursor = 0
    for name, part in zip(
        ["banner", "decoy_bad", "fake_pseudo", "half_like", "trunc_part",
         "pre_cross_nl", "cross_frame", "trailing"], parts
    ):
        offsets[name] = (cursor, cursor + len(part))
        cursor += len(part)
    data = b"".join(parts)

    cross_start = offsets["cross_frame"][0]
    # 旧脚本切口: cross 帧内船名"岱"字(浙岱渔0123)首字节之后, 劈碎汉字
    dai = "岱".encode("utf-8")
    dai_rel = cross_frame.find(dai)
    legacy_cut = cross_start + dai_rel + 1
    return Gate1Fixture(data=data, cross=cross, cross_start=cross_start,
                        legacy_cut=legacy_cut, pieces=offsets)


def build_special_escape_stream() -> bytes:
    """含全部转义特殊字节(SOF/EOF/ESC)与汉字/符号的小流, 供逐切口互证。"""
    special = TrackReport(
        seq=202, msg_id="M-SPECIAL-0001", vessel_id="YZ-3199",
        vessel_name="浙岱\x02渔\x030123\x1b号",
        zone_name="舟山渔场·★【特殊】3号",
        sea_area="ECS-ZS", lat=29.99, lon=122.40, sog=11.1, cog=45.0, ts=TS_BASE,
    )
    normal = cross_report()
    return (
        b"PRE-NOISE\n"
        + encode_frame(special)
        + b"||random|noise|\x02\x03\x1b"
        + encode_frame(normal)
        + b"TAIL-NOISE"
    )

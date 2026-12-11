"""第二道硬关的多轮验算场景(测试与 scripts/verify_gates.py 共用)。

剧情:

* 目标船 ``YZ-3101 浙岱渔0123`` 属 ``ECS-ZS``(舟山外海);
* 邻船 ``TZ-5607 浙台渔5607`` 属相邻开放海区 ``ECS-TZ``(台州外海),
  巡逻艇充裕;
* 红线围栏 ``F-ZS-RED`` 是一个多边形禁渔区, 越界点 (29.95,122.35) 在其内,
  基线合法点 (29.80,122.20) 在其外;
* 临时扩划围栏 ``F-ZS-EXPAND`` 用一个矩形把基线合法点也圈进去。
"""

from __future__ import annotations

from .corpus import TS_BASE, cross_report, legal_report, make_report, FLEET
from .fence import bbox_fence, polygon_fence
from .protocol import TrackReport

TARGET_ID = "YZ-3101"
TARGET_NAME = "浙岱渔0123"
TARGET_AREA = "ECS-ZS"
NEIGHBOR_ID = "TZ-5607"
NEIGHBOR_NAME = "浙台渔5607"
NEIGHBOR_AREA = "ECS-TZ"

#: 红线多边形 [(lat, lon), ...]
RED_POLYGON = [
    (29.88, 122.28),
    (29.88, 122.42),
    (30.02, 122.42),
    (30.02, 122.28),
]
RED_FENCE_ID = "F-ZS-RED"
EXPAND_FENCE_ID = "F-ZS-EXPAND"

LEGAL_POS = (29.80, 122.20)
CROSS_POS = (29.95, 122.35)
NEIGHBOR_POS = (28.65, 121.60)


def red_fence(active: bool = True):
    return polygon_fence(
        RED_FENCE_ID, "舟山外海临时禁渔红线(多边形)", TARGET_AREA,
        RED_POLYGON, active=active, note="渔政指挥中心临时电子围栏")


def expand_fence(active: bool = True):
    return bbox_fence(
        EXPAND_FENCE_ID, "舟山外海临时扩划禁渔区(矩形)", TARGET_AREA,
        29.70, 30.10, 122.10, 122.50, active=active,
        note="值班台单端临时扩划, 覆盖目标船基线合法点位")


def target_legal(seq: int = 100, ts: int | None = None) -> TrackReport:
    return legal_report() if seq == 100 and ts is None else TrackReport(
        seq=seq, msg_id=f"M-TARGET-LEGAL-{seq:04d}", vessel_id=TARGET_ID,
        vessel_name=TARGET_NAME, zone_name="舟山渔场3号渔区",
        sea_area=TARGET_AREA, lat=LEGAL_POS[0], lon=LEGAL_POS[1],
        sog=10.2, cog=90.0, ts=ts or TS_BASE - 60 + seq * 10)


def target_crossing(seq: int = 101, ts: int | None = None) -> TrackReport:
    return cross_report() if seq == 101 and ts is None else TrackReport(
        seq=seq, msg_id=f"M-TARGET-CROSS-{seq:04d}", vessel_id=TARGET_ID,
        vessel_name=TARGET_NAME, zone_name="舟山渔场3号渔区",
        sea_area=TARGET_AREA, lat=CROSS_POS[0], lon=CROSS_POS[1],
        sog=12.4, cog=87.0, ts=ts or TS_BASE + seq * 10)


def neighbor_report(seq: int = 201) -> TrackReport:
    spec = next(f for f in FLEET if f["vessel_id"] == NEIGHBOR_ID)
    return make_report(seq, spec, lat=NEIGHBOR_POS[0], lon=NEIGHBOR_POS[1],
                       ts=TS_BASE + seq * 30, msg_id=f"M-NEIGHBOR-{seq:04d}")


def seed_quotas(db, *, zs_total: int = 3, zs_used: int = 0,
                 tz_total: int = 8, tz_used: int = 1) -> None:
    db.upsert_quota(TARGET_AREA, zs_total, zs_used)
    db.upsert_quota(NEIGHBOR_AREA, tz_total, tz_used)

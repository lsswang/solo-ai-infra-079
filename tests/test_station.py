"""第二道硬关: 拦截台多轮验算 —— 实船越界翻盘 / 单独扩围栏 /
单独耗光巡逻额度 / 邻船对照 / 陈旧检查点(见 test_checkpoint_resume)。"""

import pytest

from fishguard.parser import Frame
from fishguard.scenario import (
    EXPAND_FENCE_ID,
    NEIGHBOR_AREA,
    NEIGHBOR_ID,
    TARGET_AREA,
    TARGET_ID,
    expand_fence,
    neighbor_report,
    red_fence,
    seed_quotas,
    target_crossing,
    target_legal,
)
from fishguard.state import TrackStore
from fishguard.station import (
    VERDICT_HOLD,
    VERDICT_INTERCEPT,
    VERDICT_PASS,
    InterceptionStation,
    UnknownVessel,
)
from fishguard.storage import Database


@pytest.fixture
def db():
    d = Database(":memory:")
    yield d
    d.close()


def _store_with(*reports) -> TrackStore:
    store = TrackStore()
    for i, r in enumerate(reports):
        store.apply_frame(Frame(i * 10, i, r))
    return store


def test_real_crossing_flips_pass_to_intercept(db):
    db.upsert_fence(red_fence())
    seed_quotas(db)
    store = _store_with(target_legal())
    station = InterceptionStation(db, store)

    d0 = station.evaluate(TARGET_ID)
    assert d0.verdict == VERDICT_PASS
    o0 = station.issue_order(TARGET_ID, at="2026-12-11T03:24:00Z")
    assert o0.verdict == VERDICT_PASS and o0.lat == 29.80

    # 上游新报文: 越过红线 -> 结论当即翻盘
    store.apply_frame(Frame(1, 1, target_crossing()))
    d1 = station.evaluate(TARGET_ID)
    assert d1.verdict == VERDICT_INTERCEPT
    assert d1.fence_id == "F-ZS-RED"
    o1 = station.issue_order(TARGET_ID, at="2026-12-11T03:25:00Z")
    assert o1.verdict == VERDICT_INTERCEPT and (o1.lat, o1.lon) == (29.95, 122.35)
    assert o1.frame_id == "M-CROSS-YZ3101-0001"
    # 旧单仍冻结在放行时的合法坐标与裁定
    assert o0.verdict == VERDICT_PASS and o0.lat == 29.80


def test_fence_expansion_alone_blocks_legal_vessel(db):
    """坐标不变(始终合法), 仅值班台临时扩划围栏 -> 照样拦截。"""
    seed_quotas(db)  # 额度充裕, 排除额度因素
    store = _store_with(target_legal())
    station = InterceptionStation(db, store)

    assert station.evaluate(TARGET_ID).verdict == VERDICT_PASS
    o_before = station.issue_order(TARGET_ID, at="2026-12-11T04:00:00Z")
    assert o_before.verdict == VERDICT_PASS

    db.upsert_fence(expand_fence())  # 单端调整: 新增临时扩划围栏
    d_after = station.evaluate(TARGET_ID)
    assert d_after.verdict == VERDICT_INTERCEPT
    assert d_after.fence_id == EXPAND_FENCE_ID
    o_after = station.issue_order(TARGET_ID, at="2026-12-11T04:05:00Z")
    assert o_after.verdict == VERDICT_INTERCEPT
    # 出单坐标仍是那个"原本合法"的点位 —— 证明翻盘来自围栏调整而非新坐标
    assert (o_after.lat, o_after.lon) == (29.80, 122.20)
    assert o_after.decision["fence_hits"][0]["fence_id"] == EXPAND_FENCE_ID


def test_quota_exhaustion_holds_target_but_neighbor_passes(db):
    """坐标合法且无围栏; 仅耗光目标海区额度 -> HOLD;
    相邻开放海区、额度充裕的邻船依旧 PASS。"""
    db.upsert_quota(TARGET_AREA, quota_total=2, quota_used=2)   # 耗光
    db.upsert_quota(NEIGHBOR_AREA, quota_total=8, quota_used=1)  # 充裕
    store = _store_with(target_legal(), neighbor_report())
    station = InterceptionStation(db, store)

    dt = station.evaluate(TARGET_ID)
    assert dt.verdict == VERDICT_HOLD
    assert dt.quota["available"] == 0
    ot = station.issue_order(TARGET_ID, at="2026-12-11T05:00:00Z")
    assert ot.verdict == VERDICT_HOLD and ot.fence_id is None

    dn = station.evaluate(NEIGHBOR_ID)
    assert dn.verdict == VERDICT_PASS
    on = station.issue_order(NEIGHBOR_ID, at="2026-12-11T05:00:30Z")
    assert on.verdict == VERDICT_PASS
    assert (on.lat, on.lon) == (28.65, 121.60)

    # 额度恢复后目标船立即恢复放行(对照可逆性)
    db.upsert_quota(TARGET_AREA, 2, 0)
    assert station.evaluate(TARGET_ID).verdict == VERDICT_PASS


def test_fence_hit_dominates_quota_shortage(db):
    """越界成立时即使额度为 0 也必须出拦截指令(围栏判定优先)。"""
    db.upsert_fence(red_fence())
    db.upsert_quota(TARGET_AREA, 1, 1)
    store = _store_with(target_crossing())
    station = InterceptionStation(db, store)
    d = station.evaluate(TARGET_ID)
    assert d.verdict == VERDICT_INTERCEPT


def test_unknown_vessel_raises(db):
    station = InterceptionStation(db, TrackStore())
    with pytest.raises(UnknownVessel):
        station.evaluate("NO-SUCH-SHIP")


def test_fence_deactivation_releases_vessel(db):
    db.upsert_fence(red_fence())
    seed_quotas(db)
    store = _store_with(target_crossing())
    station = InterceptionStation(db, store)
    assert station.evaluate(TARGET_ID).verdict == VERDICT_INTERCEPT
    db.set_fence_active("F-ZS-RED", False)
    assert station.evaluate(TARGET_ID).verdict == VERDICT_PASS


def test_run_round_issues_orders_for_all_latest(db):
    db.upsert_fence(red_fence())
    seed_quotas(db)
    store = _store_with(target_legal(), target_crossing(), neighbor_report())
    # 同一船两条航迹 -> 库内只保留最新(cross)
    station = InterceptionStation(db, store)
    rows = station.run_round()
    verdicts = {d.vessel_id: d.verdict for d, _ in rows}
    assert verdicts == {TARGET_ID: VERDICT_INTERCEPT, NEIGHBOR_ID: VERDICT_PASS}
    assert all(order is not None for _, order in rows)
    assert station.ledger.verify_chain().ok

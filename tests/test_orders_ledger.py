"""指令单台账: 按号永久调阅、出单坐标/裁定冻结、SQL 触发器防改防删、
哈希链防篡改(含拖库删触发器后的检出)。"""

import shutil
import sqlite3

import pytest

from fishguard.scenario import target_crossing, target_legal
from fishguard.storage import Database, OrderLedger


@pytest.fixture
def ledger():
    db = Database(":memory:")
    yield OrderLedger(db)
    db.close()


def _issue(ledger, report, verdict="PASS", at="2026-12-11T03:24:00Z", **kw):
    decision = {"vessel_id": report.vessel_id, "verdict": verdict,
                "lat": report.lat, "lon": report.lon}
    return ledger.issue(report=report, verdict=verdict,
                        reason=f"test {verdict}", decision=decision,
                        issued_at=at, **kw)


def test_order_numbers_monotonic_and_retrievable_by_no(ledger):
    o1 = _issue(ledger, target_legal())
    o2 = _issue(ledger, target_crossing(), verdict="INTERCEPT",
                at="2026-12-11T03:25:00Z", fence_id="F-ZS-RED",
                quota={"sea_area": "ECS-ZS", "quota_total": 3, "quota_used": 0,
                       "available": 3})
    assert o1.order_no == "ORD-20261211-00001"
    assert o2.order_no == "ORD-20261211-00002"
    got = ledger.require(o2.order_no)
    assert got is not None and got.order_no == o2.order_no
    assert ledger.get("ORD-NOPE-99999") is None
    with pytest.raises(KeyError):
        ledger.require("ORD-NOPE-99999")


def test_order_freezes_coordinates_and_verdict_at_issuance(ledger):
    o_legal = _issue(ledger, target_legal(), at="2026-12-11T03:24:00Z")
    o_cross = _issue(ledger, target_crossing(), verdict="INTERCEPT",
                     at="2026-12-11T03:25:00Z", fence_id="F-ZS-RED")
    # 即便业务后续翻盘, 旧单按号调阅仍是出单当时的坐标与裁定
    old = ledger.require(o_legal.order_no)
    assert old.verdict == "PASS" and (old.lat, old.lon) == (29.80, 122.20)
    assert old.frame_id == "M-LEGAL-YZ3101-0000"
    assert old.track_snapshot["lat"] == 29.80
    assert old.track_snapshot["msg_id"] == "M-LEGAL-YZ3101-0000"
    new = ledger.require(o_cross.order_no)
    assert new.verdict == "INTERCEPT" and (new.lat, new.lon) == (29.95, 122.35)
    assert new.fence_id == "F-ZS-RED"
    assert new.decision["verdict"] == "INTERCEPT"
    # 列表可按船过滤且顺序稳定
    assert [o.order_no for o in ledger.list_orders("YZ-3101")] == [
        o_legal.order_no, o_cross.order_no]
    assert len(ledger.list_orders("OTHER")) == 0


def test_triggers_block_update_and_delete(ledger):
    o = _issue(ledger, target_crossing(), verdict="INTERCEPT")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        ledger.conn.execute("UPDATE orders SET verdict='PASS' WHERE order_no=?",
                            (o.order_no,))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        ledger.conn.execute("DELETE FROM orders WHERE order_no=?", (o.order_no,))
    ledger.conn.rollback()
    # 数据原样
    again = ledger.require(o.order_no)
    assert again.verdict == "INTERCEPT" and again.lat == 29.95
    assert ledger.verify_chain().ok


def test_hash_chain_verifies(ledger):
    for i in range(5):
        r = target_legal(seq=100 + i) if i == 0 else target_crossing(seq=101 + i)
        _issue(ledger, r, verdict="PASS" if i == 0 else "INTERCEPT",
               at=f"2026-12-11T03:{24 + i:02d}:00Z")
    report = ledger.verify_chain()
    assert report.ok and report.count == 5 and report.triggers_present


def test_tampered_copy_detected_after_trigger_drop(tmp_path):
    db_path = tmp_path / "ledger.db"
    db = Database(str(db_path))
    led = OrderLedger(db)
    o1 = _issue(led, target_legal())
    o2 = _issue(led, target_crossing(), verdict="INTERCEPT", fence_id="F-ZS-RED")
    assert led.verify_chain().ok
    db.close()

    # 攻击者直接操作库文件: 复制一份、删触发器、改坐标
    copy_path = tmp_path / "tampered.db"
    shutil.copy(db_path, copy_path)
    raw = sqlite3.connect(str(copy_path))
    raw.execute("DROP TRIGGER orders_no_update")
    raw.execute("UPDATE orders SET lat=99.9, verdict='PASS' WHERE order_no=?",
                (o2.order_no,))
    raw.commit()
    raw.close()

    db2 = Database(str(copy_path))  # 建表脚本会补建触发器, 但篡改已落盘
    report = OrderLedger(db2).verify_chain()
    assert not report.ok
    assert any("row_hash mismatch" in e for e in report.errors)
    db2.close()

    # 原始库仍完好且防改
    db3 = Database(str(db_path))
    assert OrderLedger(db3).verify_chain().ok
    db3.close()


def test_invalid_verdict_rejected(ledger):
    with pytest.raises(ValueError):
        ledger.issue(report=target_legal(), verdict="MAYBE", reason="x",
                     decision={})

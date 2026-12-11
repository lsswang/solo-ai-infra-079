"""渔政拦截台 SQLite 持久层。

三张业务表:

* ``fences``     临时电子禁渔围栏(可由值班台临时扩划/停用);
* ``area_quota`` 各海区巡逻艇执勤额度(总额度 / 已占用);
* ``orders``     指令单 —— **只追加、不可改、不可删**, 由触发器强制,
  并带 SHA-256 哈希链(每单固化出单时刻的坐标与完整裁定输入),
  按单号永久调阅。

触发器是第一道防改线; 哈希链是第二道(即使有人直接拖库改文件,
:meth:`OrderLedger.verify_chain` 也能检出断链)。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .fence import Fence
from .state import report_from_dict, report_to_dict
from .protocol import TrackReport

GENESIS_HASH = "0" * 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fences (
    fence_id    TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    sea_area    TEXT NOT NULL,
    geom_kind   TEXT NOT NULL CHECK (geom_kind IN ('bbox','polygon')),
    coords_json TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS area_quota (
    sea_area    TEXT PRIMARY KEY,
    quota_total INTEGER NOT NULL CHECK (quota_total >= 0),
    quota_used  INTEGER NOT NULL DEFAULT 0 CHECK (quota_used >= 0),
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    order_no            TEXT PRIMARY KEY,
    seq                 INTEGER NOT NULL UNIQUE,
    issued_at           TEXT NOT NULL,
    vessel_id           TEXT NOT NULL,
    vessel_name         TEXT NOT NULL,
    sea_area            TEXT NOT NULL,
    zone_name           TEXT NOT NULL,
    lat                 REAL NOT NULL,
    lon                 REAL NOT NULL,
    ts                  INTEGER NOT NULL,
    frame_id            TEXT NOT NULL,
    verdict             TEXT NOT NULL CHECK (verdict IN ('PASS','INTERCEPT','HOLD')),
    reason              TEXT NOT NULL,
    fence_id            TEXT,
    quota_total         INTEGER,
    quota_used          INTEGER,
    track_snapshot_json TEXT NOT NULL,
    decision_json       TEXT NOT NULL,
    prev_hash           TEXT NOT NULL,
    row_hash            TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS orders_no_update
BEFORE UPDATE ON orders
BEGIN
    SELECT RAISE(ABORT, 'orders are append-only: UPDATE forbidden');
END;
CREATE TRIGGER IF NOT EXISTS orders_no_delete
BEFORE DELETE ON orders
BEGIN
    SELECT RAISE(ABORT, 'orders are append-only: DELETE forbidden');
END;
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class OrderRecord:
    order_no: str
    seq: int
    issued_at: str
    vessel_id: str
    vessel_name: str
    sea_area: str
    zone_name: str
    lat: float
    lon: float
    ts: int
    frame_id: str
    verdict: str
    reason: str
    fence_id: str | None
    quota_total: int | None
    quota_used: int | None
    track_snapshot: dict[str, Any]
    decision: dict[str, Any]
    prev_hash: str
    row_hash: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "OrderRecord":
        return cls(
            order_no=row["order_no"], seq=row["seq"], issued_at=row["issued_at"],
            vessel_id=row["vessel_id"], vessel_name=row["vessel_name"],
            sea_area=row["sea_area"], zone_name=row["zone_name"],
            lat=row["lat"], lon=row["lon"], ts=row["ts"], frame_id=row["frame_id"],
            verdict=row["verdict"], reason=row["reason"], fence_id=row["fence_id"],
            quota_total=row["quota_total"], quota_used=row["quota_used"],
            track_snapshot=json.loads(row["track_snapshot_json"]),
            decision=json.loads(row["decision_json"]),
            prev_hash=row["prev_hash"], row_hash=row["row_hash"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_no": self.order_no, "seq": self.seq, "issued_at": self.issued_at,
            "vessel_id": self.vessel_id, "vessel_name": self.vessel_name,
            "sea_area": self.sea_area, "zone_name": self.zone_name,
            "lat": self.lat, "lon": self.lon, "ts": self.ts,
            "frame_id": self.frame_id, "verdict": self.verdict,
            "reason": self.reason, "fence_id": self.fence_id,
            "quota_total": self.quota_total, "quota_used": self.quota_used,
            "track_snapshot": self.track_snapshot, "decision": self.decision,
            "prev_hash": self.prev_hash, "row_hash": self.row_hash,
        }


@dataclass(slots=True)
class ChainReport:
    ok: bool
    count: int
    triggers_present: bool
    errors: list[str] = field(default_factory=list)


class Database:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: 只读 Web 看板的线程化 HTTP 处理器会共用连接;
        # 所有跨线程访问由 self.lock 串行化。
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 围栏 -------------------------------------------------------------
    def upsert_fence(self, fence: Fence, *, created_at: str | None = None) -> None:
        self.conn.execute(
            """INSERT INTO fences(fence_id,name,sea_area,geom_kind,coords_json,
                                  active,created_at,note)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(fence_id) DO UPDATE SET
                 name=excluded.name, sea_area=excluded.sea_area,
                 geom_kind=excluded.geom_kind, coords_json=excluded.coords_json,
                 active=excluded.active, note=excluded.note""",
            (fence.fence_id, fence.name, fence.sea_area, fence.geom_kind,
             fence.to_coords_json(), 1 if fence.active else 0,
             created_at or now_iso(), fence.note),
        )
        self.conn.commit()

    def get_fence(self, fence_id: str) -> Fence | None:
        row = self.conn.execute("SELECT * FROM fences WHERE fence_id=?",
                                (fence_id,)).fetchone()
        return Fence.from_row(row) if row else None

    def list_fences(self, active_only: bool = False) -> list[Fence]:
        sql = "SELECT * FROM fences"
        if active_only:
            sql += " WHERE active=1"
        sql += " ORDER BY fence_id"
        return [Fence.from_row(r) for r in self.conn.execute(sql).fetchall()]

    def set_fence_active(self, fence_id: str, active: bool) -> None:
        cur = self.conn.execute("UPDATE fences SET active=? WHERE fence_id=?",
                                (1 if active else 0, fence_id))
        self.conn.commit()
        if cur.rowcount == 0:
            raise KeyError(f"fence {fence_id} not found")

    def delete_fence(self, fence_id: str) -> None:
        self.conn.execute("DELETE FROM fences WHERE fence_id=?", (fence_id,))
        self.conn.commit()

    # ---- 海区巡逻额度 -----------------------------------------------------
    def upsert_quota(self, sea_area: str, quota_total: int, quota_used: int = 0,
                     *, updated_at: str | None = None) -> dict[str, Any]:
        self.conn.execute(
            """INSERT INTO area_quota(sea_area,quota_total,quota_used,updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(sea_area) DO UPDATE SET
                 quota_total=excluded.quota_total,
                 quota_used=excluded.quota_used,
                 updated_at=excluded.updated_at""",
            (sea_area, quota_total, quota_used, updated_at or now_iso()),
        )
        self.conn.commit()
        return self.get_quota(sea_area)  # type: ignore[return-value]

    def get_quota(self, sea_area: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM area_quota WHERE sea_area=?",
                               (sea_area,)).fetchone()
        if row is None:
            return None
        total, used = row["quota_total"], row["quota_used"]
        return {"sea_area": sea_area, "quota_total": total, "quota_used": used,
                "available": total - used, "updated_at": row["updated_at"]}

    def list_quotas(self) -> list[dict[str, Any]]:
        out = []
        for row in self.conn.execute("SELECT * FROM area_quota ORDER BY sea_area"):
            q = dict(row)
            q["available"] = q["quota_total"] - q["quota_used"]
            out.append(q)
        return out


def _canonical_blob(values: dict[str, Any]) -> str:
    return json.dumps(values, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


class OrderLedger:
    """指令单追加台账 + 哈希链校验。"""

    def __init__(self, db: Database):
        self.db = db
        self.conn = db.conn

    def _next_seq(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='order_seq'").fetchone()
        if row is None:
            self.conn.execute("INSERT INTO meta(key,value) VALUES('order_seq','0')")
            seq = 1
        else:
            seq = int(row["value"]) + 1
        self.conn.execute("UPDATE meta SET value=? WHERE key='order_seq'", (str(seq),))
        return seq

    def _last_hash(self) -> str:
        row = self.conn.execute(
            "SELECT row_hash FROM orders ORDER BY seq DESC LIMIT 1").fetchone()
        return row["row_hash"] if row else GENESIS_HASH

    def issue(self, *, report: TrackReport, verdict: str, reason: str,
              decision: dict[str, Any], fence_id: str | None = None,
              quota: dict[str, Any] | None = None,
              issued_at: str | None = None) -> OrderRecord:
        if verdict not in ("PASS", "INTERCEPT", "HOLD"):
            raise ValueError(f"bad verdict {verdict!r}")
        ts_iso = issued_at or now_iso()
        seq = self._next_seq()
        order_no = f"ORD-{ts_iso[:10].replace('-', '')}-{seq:05d}"
        prev_hash = self._last_hash()
        quota_total = quota["quota_total"] if quota else None
        quota_used = quota["quota_used"] if quota else None
        track_json = json.dumps(report_to_dict(report), ensure_ascii=False,
                                sort_keys=True)
        decision_json = json.dumps(decision, ensure_ascii=False, sort_keys=True)
        row_values = {
            "order_no": order_no, "seq": seq, "issued_at": ts_iso,
            "vessel_id": report.vessel_id, "vessel_name": report.vessel_name,
            "sea_area": report.sea_area, "zone_name": report.zone_name,
            "lat": report.lat, "lon": report.lon, "ts": report.ts,
            "frame_id": report.msg_id, "verdict": verdict, "reason": reason,
            "fence_id": fence_id, "quota_total": quota_total,
            "quota_used": quota_used,
            "track_snapshot_json": track_json,
            "decision_json": decision_json,
            "prev_hash": prev_hash,
        }
        row_hash = hashlib.sha256(
            (prev_hash + "\n" + _canonical_blob(row_values)).encode("utf-8")
        ).hexdigest()
        self.conn.execute(
            """INSERT INTO orders(order_no,seq,issued_at,vessel_id,vessel_name,
                  sea_area,zone_name,lat,lon,ts,frame_id,verdict,reason,fence_id,
                  quota_total,quota_used,track_snapshot_json,decision_json,
                  prev_hash,row_hash)
               VALUES(:order_no,:seq,:issued_at,:vessel_id,:vessel_name,
                  :sea_area,:zone_name,:lat,:lon,:ts,:frame_id,:verdict,:reason,
                  :fence_id,:quota_total,:quota_used,
                  :track_snapshot_json,:decision_json,:prev_hash,:row_hash)""",
            {**row_values, "row_hash": row_hash},
        )
        self.conn.commit()
        return self.get(order_no)  # type: ignore[return-value]

    def get(self, order_no: str) -> OrderRecord | None:
        row = self.conn.execute("SELECT * FROM orders WHERE order_no=?",
                                (order_no,)).fetchone()
        return OrderRecord.from_row(row) if row else None

    def require(self, order_no: str) -> OrderRecord:
        rec = self.get(order_no)
        if rec is None:
            raise KeyError(f"order {order_no} not found")
        return rec

    def list_orders(self, vessel_id: str | None = None) -> list[OrderRecord]:
        if vessel_id:
            rows = self.conn.execute(
                "SELECT * FROM orders WHERE vessel_id=? ORDER BY seq", (vessel_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM orders ORDER BY seq").fetchall()
        return [OrderRecord.from_row(r) for r in rows]

    def verify_chain(self) -> ChainReport:
        errors: list[str] = []
        triggers = {
            r["name"] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        triggers_present = {"orders_no_update", "orders_no_delete"} <= triggers
        if not triggers_present:
            errors.append("append-only triggers missing")
        rows = self.conn.execute("SELECT * FROM orders ORDER BY seq").fetchall()
        prev = GENESIS_HASH
        for row in rows:
            if row["prev_hash"] != prev:
                errors.append(f"{row['order_no']}: prev_hash linkage broken")
            # 与 issue() 完全一致: 对除 row_hash 外的全部列(含 prev_hash)
            # 做规范化 JSON, 再以前一单行哈希为链前缀。
            values = {k: row[k] for k in row.keys() if k != "row_hash"}
            calc = hashlib.sha256(
                (row["prev_hash"] + "\n" + _canonical_blob(values)).encode("utf-8")
            ).hexdigest()
            if calc != row["row_hash"]:
                errors.append(f"{row['order_no']}: row_hash mismatch "
                              f"(stored {row['row_hash'][:12]} != calc {calc[:12]})")
            prev = row["row_hash"]
        return ChainReport(ok=not errors, count=len(rows),
                           triggers_present=triggers_present, errors=errors)

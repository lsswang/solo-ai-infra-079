"""渔政越界拦截台。

调取上游最新合法航迹(:class:`~fishguard.state.TrackStore`)与检查点,
核对库内临时电子禁渔围栏与各海区巡逻艇执勤额度, 出具三类裁定:

* ``INTERCEPT`` 拦截 —— 最新坐标落入任一**启用中**的临时禁渔围栏
  (实船越界或值班台临时扩划围栏都会触发, 围栏判定优先于额度);
* ``HOLD`` 暂缓 —— 坐标仍在合法水域, 但所属海区巡逻艇执勤额度已耗尽;
* ``PASS`` 放行 —— 合法水域且额度可用(或该海区未配置额度约束)。

每次裁定随即通过 :class:`~fishguard.storage.OrderLedger` 落一张
只追加指令单, 永久冻结出单时刻的坐标与全部判定输入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .fence import Fence
from .state import TrackStore
from .storage import Database, OrderRecord, OrderLedger, now_iso
from .protocol import TrackReport

VERDICT_PASS = "PASS"
VERDICT_INTERCEPT = "INTERCEPT"
VERDICT_HOLD = "HOLD"


@dataclass(slots=True)
class Decision:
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
    fence_hits: list[dict[str, Any]] = field(default_factory=list)
    fence_id: str | None = None
    quota: dict[str, Any] | None = None
    decided_at: str = ""
    checkpoint_offset: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "vessel_id": self.vessel_id,
            "vessel_name": self.vessel_name,
            "sea_area": self.sea_area,
            "zone_name": self.zone_name,
            "lat": self.lat,
            "lon": self.lon,
            "ts": self.ts,
            "frame_id": self.frame_id,
            "verdict": self.verdict,
            "reason": self.reason,
            "fence_hits": self.fence_hits,
            "fence_id": self.fence_id,
            "quota": self.quota,
            "decided_at": self.decided_at,
            "checkpoint_offset": self.checkpoint_offset,
        }


class UnknownVessel(KeyError):
    """上游最新航迹库中没有该船的合法航迹。"""


class InterceptionStation:
    def __init__(self, db: Database, store: TrackStore | None = None,
                 *, checkpoint_offset: int | None = None):
        self.db = db
        self.store = store or TrackStore()
        self.ledger = OrderLedger(db)
        self.checkpoint_offset = checkpoint_offset

    def bind_upstream(self, store: TrackStore,
                      checkpoint_offset: int | None = None) -> None:
        self.store = store
        if checkpoint_offset is not None:
            self.checkpoint_offset = checkpoint_offset

    # ---- 核心判定(纯读, 不落单) -----------------------------------------
    def evaluate(self, vessel_id: str, *, at: str | None = None) -> Decision:
        report = self.store.get(vessel_id)
        if report is None:
            raise UnknownVessel(vessel_id)
        return self._decide(report, at=at)

    def evaluate_report(self, report: TrackReport, *, at: str | None = None) -> Decision:
        return self._decide(report, at=at)

    def _decide(self, r: TrackReport, *, at: str | None) -> Decision:
        ts_iso = at or now_iso()
        fences = self.db.list_fences(active_only=True)
        hits: list[tuple[Fence, bool]] = []
        hit_dicts: list[dict[str, Any]] = []
        for f in fences:
            if f.contains(r.lat, r.lon):
                hits.append((f, True))
                hit_dicts.append({
                    "fence_id": f.fence_id,
                    "name": f.name,
                    "sea_area": f.sea_area,
                    "geom_kind": f.geom_kind,
                    "note": f.note,
                    "matched_at": [r.lat, r.lon],
                })
        quota = self.db.get_quota(r.sea_area)

        if hit_dicts:
            primary = hit_dicts[0]
            verdict = VERDICT_INTERCEPT
            reason = (f"最新航迹({r.lat:.6f},{r.lon:.6f})落入临时禁渔围栏 "
                      f"{primary['fence_id']}《{primary['name']}》, 越界成立, 立即拦截")
            fence_id = primary["fence_id"]
        elif quota is not None and quota["quota_used"] >= quota["quota_total"]:
            verdict = VERDICT_HOLD
            reason = (f"坐标({r.lat:.6f},{r.lon:.6f})处于合法水域, 但所属海区 "
                      f"{r.sea_area} 巡逻艇执勤额度已耗尽 "
                      f"({quota['quota_used']}/{quota['quota_total']}), 暂缓放行待派艇")
            fence_id = None
        else:
            if quota is not None:
                qtxt = f"额度可用 {quota['available']}/{quota['quota_total']}"
            else:
                qtxt = "该海区未配置巡逻额度约束"
            verdict = VERDICT_PASS
            reason = (f"坐标({r.lat:.6f},{r.lon:.6f})位于合法水域, {qtxt}, 准予通行")
            fence_id = None

        return Decision(
            vessel_id=r.vessel_id, vessel_name=r.vessel_name,
            sea_area=r.sea_area, zone_name=r.zone_name,
            lat=r.lat, lon=r.lon, ts=r.ts, frame_id=r.msg_id,
            verdict=verdict, reason=reason, fence_hits=hit_dicts,
            fence_id=fence_id, quota=quota, decided_at=ts_iso,
            checkpoint_offset=self.checkpoint_offset,
        )

    def evaluate_all(self) -> list[Decision]:
        return [self.evaluate(vid) for vid in sorted(self.store.latest)]

    # ---- 判定 + 出单(固化) ----------------------------------------------
    def issue_order(self, vessel_id: str, *, at: str | None = None) -> OrderRecord:
        decision = self.evaluate(vessel_id, at=at)
        report = self.store.require(vessel_id)
        return self.ledger.issue(
            report=report, verdict=decision.verdict, reason=decision.reason,
            decision=decision.to_dict(), fence_id=decision.fence_id,
            quota=decision.quota, issued_at=decision.decided_at,
        )

    def issue_for_report(self, report: TrackReport, *, at: str | None = None) -> OrderRecord:
        """对给定航迹直接判定并出单(多轮验算中喂入"上游新报文"时使用)。"""
        decision = self.evaluate_report(report, at=at)
        return self.ledger.issue(
            report=report, verdict=decision.verdict, reason=decision.reason,
            decision=decision.to_dict(), fence_id=decision.fence_id,
            quota=decision.quota, issued_at=decision.decided_at,
        )

    def run_round(self, vessel_ids: list[str] | None = None, *,
                  issue: bool = True, at: str | None = None
                  ) -> list[tuple[Decision, OrderRecord | None]]:
        """对指定船只(默认全部最新航迹)跑一轮判定; ``issue=True`` 时逐船出单。"""
        ids = vessel_ids or sorted(self.store.latest)
        out: list[tuple[Decision, OrderRecord | None]] = []
        for vid in ids:
            d = self.evaluate(vid, at=at)
            order = self.ledger.issue(
                report=self.store.require(vid),
                verdict=d.verdict, reason=d.reason, decision=d.to_dict(),
                fence_id=d.fence_id, quota=d.quota, issued_at=d.decided_at,
            ) if issue else None
            out.append((d, order))
        return out

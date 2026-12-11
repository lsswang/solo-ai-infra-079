"""临时电子禁渔围栏几何判定(仅用常规处理器, 无显卡依赖)。

围栏支持两种几何:

* ``bbox``: 经纬度矩形 ``[lat_min, lat_max, lon_min, lon_max]``;
* ``polygon``: 任意经纬度多边形(射线法点包含, 边界算内)。

坐标顺序统一为 ``(lat, lon)``; 判定与经纬度方向无关。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Sequence


def point_in_polygon(lat: float, lon: float,
                      polygon: Sequence[tuple[float, float]]) -> bool:
    """射线法判断点是否在多边形内; 落在边上视为在内。"""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i]   # yi=lat, xi=lon
        yj, xj = polygon[j]
        # 点在线段上(共线且在包围盒内) -> 边界算内
        cross = (xi - xj) * (lat - yj) - (yi - yj) * (lon - xj)
        if cross == 0.0 and min(yj, yi) <= lat <= max(yj, yi) \
                and min(xj, xi) <= lon <= max(xj, xi):
            return True
        intersect = ((yi > lat) != (yj > lat))
        if intersect:
            x_cross = xj + (lat - yj) * (xi - xj) / (yi - yj)
            if lon < x_cross:
                inside = not inside
        j = i
    return inside


@dataclass(frozen=True, slots=True)
class Fence:
    fence_id: str
    name: str
    sea_area: str
    geom_kind: str                      # 'bbox' | 'polygon'
    coords: tuple[float, ...]          # bbox: 4 元组; polygon: 展开的 lat,lon,...
    active: bool = True
    note: str = ""

    def contains(self, lat: float, lon: float) -> bool:
        if not self.active:
            return False
        if self.geom_kind == "bbox":
            lat_min, lat_max, lon_min, lon_max = self.coords
            return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max
        pts = [(self.coords[i], self.coords[i + 1])
               for i in range(0, len(self.coords), 2)]
        return point_in_polygon(lat, lon, pts)

    def to_coords_json(self) -> str:
        if self.geom_kind == "bbox":
            return json.dumps(list(self.coords), separators=(",", ":"))
        return json.dumps([list(p) for p in
                           zip(self.coords[0::2], self.coords[1::2])],
                          separators=(",", ":"))

    @classmethod
    def from_row(cls, row) -> "Fence":
        raw = json.loads(row["coords_json"])
        if row["geom_kind"] == "bbox":
            coords = tuple(float(v) for v in raw)
        else:
            coords = tuple(float(v) for pt in raw for v in pt)
        return cls(
            fence_id=row["fence_id"],
            name=row["name"],
            sea_area=row["sea_area"],
            geom_kind=row["geom_kind"],
            coords=coords,
            active=bool(row["active"]),
            note=row["note"] or "",
        )


def bbox_fence(fence_id: str, name: str, sea_area: str,
               lat_min: float, lat_max: float, lon_min: float, lon_max: float,
               *, active: bool = True, note: str = "") -> Fence:
    return Fence(fence_id, name, sea_area, "bbox",
                 (lat_min, lat_max, lon_min, lon_max), active, note)


def polygon_fence(fence_id: str, name: str, sea_area: str,
                  points: Sequence[tuple[float, float]],
                  *, active: bool = True, note: str = "") -> Fence:
    coords = tuple(v for pt in points for v in pt)
    return Fence(fence_id, name, sea_area, "polygon", coords, active, note)

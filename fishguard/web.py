"""渔政越界拦截台 —— 仅用标准库 ``http.server`` 的只读值班控制台。

启动::

    python -m fishguard.cli serve --db run/gate2/station.db \
        --upstream run/gate2/upstream --port 8080

提供:

* ``GET /``                 中文值班看板(最新航迹 / 围栏 / 额度 / 指令单 / 链状态);
* ``GET /api/state``        上述全部状态的 JSON;
* ``GET /api/orders/<no>``  按单号调阅冻结指令单;
* ``GET /api/health``       健康检查。

控制台只读: 判定与出单仍由 CLI / 管线 / 测试驱动的 :class:`InterceptionStation`
完成并落 SQLite, Web 层不提供任何改写入口。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .pipeline import load_upstream_bundle
from .state import TrackStore
from .storage import Database, OrderLedger

_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>渔政越界拦截台</title>
<style>
  :root { --bg:#0b1622; --panel:#14263a; --line:#27435f; --txt:#dcebf7;
          --muted:#8fb3cf; --ok:#2ecc71; --warn:#f39c12; --bad:#e74c3c; --accent:#38bdf8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"Noto Sans CJK SC","Microsoft YaHei",sans-serif;
         background:var(--bg); color:var(--txt); }
  header { padding:18px 28px; border-bottom:1px solid var(--line);
           display:flex; align-items:baseline; gap:16px; flex-wrap:wrap; }
  header h1 { font-size:22px; margin:0; letter-spacing:2px; }
  header .sub { color:var(--muted); font-size:13px; }
  header button { margin-left:auto; background:var(--accent); color:#062235;
         border:0; border-radius:6px; padding:7px 16px; font-size:13px; cursor:pointer; }
  main { padding:20px 28px; display:grid; grid-template-columns:1fr 1fr; gap:18px; }
  .panel { background:var(--panel); border:1px solid var(--line); border-radius:10px;
           padding:16px 18px; overflow:auto; }
  .panel.wide { grid-column:1 / -1; }
  .panel h2 { font-size:15px; margin:0 0 12px; color:var(--accent); letter-spacing:1px; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line);
           white-space:nowrap; }
  th { color:var(--muted); font-weight:600; }
  .badge { padding:2px 10px; border-radius:999px; font-size:12px; font-weight:700; }
  .PASS { background:rgba(46,204,113,.18); color:var(--ok); }
  .INTERCEPT { background:rgba(231,76,60,.2); color:var(--bad); }
  .HOLD { background:rgba(243,156,18,.2); color:var(--warn); }
  .ok { color:var(--ok); } .bad { color:var(--bad); } .muted { color:var(--muted); }
  #flash { font-size:12px; color:var(--muted); }
  @media (max-width: 900px) { main { grid-template-columns:1fr; } }
</style>
</head>
<body>
<header>
  <h1>🛰️ 渔政越界拦截台</h1>
  <span class="sub">远洋渔船卫星报文 · 抗噪流式解析 · 电子禁渔围栏 / 巡逻额度核验</span>
  <span id="flash"></span>
  <button onclick="refresh()">刷新</button>
</header>
<main>
  <section class="panel wide">
    <h2>上游最新合法航迹与裁定</h2>
    <table id="vessels"><thead><tr>
      <th>渔船编号</th><th>船名</th><th>渔区</th><th>海区</th>
      <th>纬度</th><th>经度</th><th>最新帧</th><th>当前裁定</th>
    </tr></thead><tbody></tbody></table>
  </section>
  <section class="panel">
    <h2>临时电子禁渔围栏</h2>
    <table id="fences"><thead><tr><th>编号</th><th>名称</th><th>海区</th>
      <th>几何</th><th>状态</th></tr></thead><tbody></tbody></table>
  </section>
  <section class="panel">
    <h2>海区巡逻艇执勤额度</h2>
    <table id="quotas"><thead><tr><th>海区</th><th>总额度</th><th>已占用</th>
      <th>可用</th></tr></thead><tbody></tbody></table>
    <h2 style="margin-top:18px">台账哈希链</h2>
    <div id="chain" class="muted">—</div>
  </section>
  <section class="panel wide">
    <h2>最新指令单(按号永久调阅)</h2>
    <table id="orders"><thead><tr>
      <th>单号</th><th>出单时间(UTC)</th><th>渔船</th><th>坐标</th>
      <th>裁定</th><th>命中围栏/额度</th><th>调阅</th>
    </tr></thead><tbody></tbody></table>
  </section>
</main>
<script>
const fmt = (x, n=6) => (x === null || x === undefined) ? "—" : Number(x).toFixed(n);
function badge(v){ return `<span class="badge ${v}">${v==="PASS"?"放行":v==="INTERCEPT"?"拦截":"暂缓"} ${v}</span>`; }
async function refresh(){
  try {
    const r = await fetch("/api/state", {cache:"no-store"});
    const s = await r.json();
    const latestVerdict = {};
    (s.orders||[]).forEach(o => { latestVerdict[o.vessel_id] = o.verdict; });
    document.querySelector("#vessels tbody").innerHTML = (s.vessels||[]).map(v => `
      <tr><td>${v.vessel_id}</td><td>${v.vessel_name}</td><td>${v.zone_name}</td>
      <td>${v.sea_area}</td><td>${fmt(v.lat)}</td><td>${fmt(v.lon)}</td>
      <td class="muted">${v.msg_id}</td>
      <td>${latestVerdict[v.vessel_id] ? badge(latestVerdict[v.vessel_id]) : '<span class="muted">未出单</span>'}</td></tr>`).join("")
      || '<tr><td colspan="8" class="muted">暂无上游航迹</td></tr>';
    document.querySelector("#fences tbody").innerHTML = (s.fences||[]).map(f => `
      <tr><td>${f.fence_id}</td><td>${f.name}</td><td>${f.sea_area}</td>
      <td>${f.geom_kind}</td><td>${f.active ? '<span class="ok">启用</span>' : '<span class="muted">停用</span>'}</td></tr>`).join("")
      || '<tr><td colspan="5" class="muted">无围栏</td></tr>';
    document.querySelector("#quotas tbody").innerHTML = (s.quotas||[]).map(q => `
      <tr><td>${q.sea_area}</td><td>${q.quota_total}</td><td>${q.quota_used}</td>
      <td class="${q.available<=0?'bad':'ok'}">${q.available}</td></tr>`).join("")
      || '<tr><td colspan="4" class="muted">未配置</td></tr>';
    const c = s.chain || {};
    document.getElementById("chain").innerHTML =
      `指令单 ${c.count||0} 张 · 触发器 ${c.triggers_present?'<span class="ok">在位</span>':'<span class="bad">缺失</span>'} · `
      + (c.ok ? '<span class="ok">哈希链校验通过</span>' : '<span class="bad">断链: '+((c.errors||[]).join("; "))+'</span>');
    document.querySelector("#orders tbody").innerHTML = (s.orders||[]).slice().reverse().map(o => `
      <tr><td>${o.order_no}</td><td>${o.issued_at}</td><td>${o.vessel_id} ${o.vessel_name}</td>
      <td>${fmt(o.lat)},${fmt(o.lon)}</td><td>${badge(o.verdict)}</td>
      <td>${o.fence_id||(o.quota?('额度 '+o.quota.quota_used+'/'+o.quota.quota_total):'—')}</td>
      <td><a href="/api/orders/${encodeURIComponent(o.order_no)}" target="_blank">JSON</a></td></tr>`).join("")
      || '<tr><td colspan="7" class="muted">暂无指令单</td></tr>';
    document.getElementById("flash").textContent = "最近刷新 " + new Date().toISOString().slice(11,19) + "Z";
  } catch(e) { document.getElementById("flash").textContent = "刷新失败: " + e; }
}
refresh(); setInterval(refresh, 3000);
</script>
</body>
</html>
"""


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, db_path: str | Path, upstream_dir: str | Path | None = None):
        super().__init__(addr, _ConsoleHandler)
        self.db = Database(db_path)
        self.ledger = OrderLedger(self.db)
        self.checkpoint = None
        if upstream_dir and Path(upstream_dir).exists():
            self.checkpoint, self.store = load_upstream_bundle(upstream_dir)
        else:
            self.store = TrackStore()
            # 没有上游快照时, 用每船最新指令单里冻结的航迹兜底展示
            for o in self.ledger.list_orders():
                from .state import report_from_dict
                r = report_from_dict(o.track_snapshot)
                if o.vessel_id not in self.store.latest or (r.ts, r.seq) > (
                        self.store.latest[o.vessel_id].ts,
                        self.store.latest[o.vessel_id].seq):
                    self.store.latest[o.vessel_id] = r
                    self._seen(r.msg_id)

    def _seen(self, msg_id: str) -> None:
        self.store._seen_msg_ids.add(msg_id)


class _ConsoleHandler(BaseHTTPRequestHandler):
    server: ConsoleServer

    def log_message(self, fmt, *args):  # 静默常规访问日志
        return

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            self._send_html(_DASHBOARD_HTML)
            return
        if path == "/api/health":
            self._send_json({"ok": True, "service": "fishguard-console"})
            return
        if path == "/api/state":
            with self.server.db.lock:
                payload = self.server.state_payload()
            self._send_json(payload)
            return
        if path.startswith("/api/orders/"):
            no = path[len("/api/orders/"):]
            with self.server.db.lock:
                order = self.server.ledger.get(no)
            if order is None:
                self._send_json({"error": f"order {no} not found"}, 404)
            else:
                self._send_json(order.to_dict())
            return
        self._send_json({"error": "not found"}, 404)


# 给 ConsoleServer 补状态组装方法(避免处理器文件过长)
def _state_payload(self: ConsoleServer) -> dict:
    chain = self.ledger.verify_chain()
    return {
        "checkpoint": self.checkpoint.to_dict() if self.checkpoint else None,
        "vessels": [
            {k: getattr(r, k) for k in r.__dataclass_fields__}
            for _, r in sorted(self.store.latest.items())
        ],
        "fences": [
            {"fence_id": f.fence_id, "name": f.name, "sea_area": f.sea_area,
             "geom_kind": f.geom_kind, "active": f.active, "note": f.note}
            for f in self.db.list_fences()
        ],
        "quotas": self.db.list_quotas(),
        "orders": [o.to_dict() for o in self.ledger.list_orders()],
        "chain": {"ok": chain.ok, "count": chain.count,
                  "triggers_present": chain.triggers_present,
                  "errors": chain.errors},
    }


ConsoleServer.state_payload = _state_payload  # type: ignore[attr-defined]


def serve(db_path: str | Path, *, host: str = "127.0.0.1", port: int = 8080,
          upstream_dir: str | Path | None = None) -> ConsoleServer:
    server = ConsoleServer((host, port), db_path, upstream_dir)
    actual_port = server.server_address[1]
    print(f"[console] 渔政越界拦截台值班看板: http://{host}:{actual_port}/")
    print(f"[console] 数据库 {Path(db_path).resolve()}"
          + (f" | 上游产物 {Path(upstream_dir).resolve()}" if upstream_dir else ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.db.close()
    return server

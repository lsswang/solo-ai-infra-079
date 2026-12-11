"""只读 Web 值班看板冒烟: 起在随机端口, 校验 HTML 与 JSON API。"""

import json
import threading
import urllib.error
import urllib.request

import pytest

from fishguard.parser import Frame
from fishguard.pipeline import parse_stream, write_artifacts
from fishguard.scenario import (
    NEIGHBOR_ID,
    TARGET_ID,
    neighbor_report,
    red_fence,
    seed_quotas,
    target_crossing,
    target_legal,
)
from fishguard.state import TrackStore
from fishguard.station import InterceptionStation
from fishguard.storage import Database
from fishguard.web import ConsoleServer


@pytest.fixture
def server(tmp_path):
    db_path = tmp_path / "console.db"
    db = Database(str(db_path))
    db.upsert_fence(red_fence())
    seed_quotas(db)
    store = TrackStore()
    station = InterceptionStation(db, store)
    store.apply_frame(Frame(0, 1, target_legal()))
    station.issue_order(TARGET_ID, at="2026-12-11T03:24:00Z")
    store.apply_frame(Frame(100, 2, target_crossing()))
    station.issue_order(TARGET_ID, at="2026-12-11T03:25:00Z")
    store.apply_frame(Frame(200, 3, neighbor_report()))
    station.issue_order(NEIGHBOR_ID, at="2026-12-11T03:25:30Z")

    # 上游产物目录(两帧流)供看板读取检查点/最新航迹
    from fishguard.protocol import encode_frame
    stream = encode_frame(target_legal()) + encode_frame(target_crossing())
    up = parse_stream(stream, stream_id="web")
    updir = tmp_path / "upstream"
    write_artifacts(up, updir)

    srv = ConsoleServer(("127.0.0.1", 0), str(db_path), str(updir))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    srv.db.close()
    db.close()


def _get(url: str):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


def test_dashboard_html_and_health(server):
    port = server.server_address[1]
    status, html = _get(f"http://127.0.0.1:{port}/")
    assert status == 200 and "渔政越界拦截台" in html
    status, body = _get(f"http://127.0.0.1:{port}/api/health")
    assert status == 200 and json.loads(body)["ok"] is True


def test_api_state_contents(server):
    port = server.server_address[1]
    _, body = _get(f"http://127.0.0.1:{port}/api/state")
    state = json.loads(body)
    assert state["chain"]["ok"] and state["chain"]["count"] == 3
    assert len(state["fences"]) == 1 and state["fences"][0]["fence_id"] == "F-ZS-RED"
    areas = {q["sea_area"]: q for q in state["quotas"]}
    assert areas["ECS-ZS"]["available"] == 3
    # 上游快照里目标船最新为越界点
    target = next(v for v in state["vessels"] if v["vessel_id"] == TARGET_ID)
    assert target["lat"] == 29.95 and target["msg_id"] == "M-CROSS-YZ3101-0001"
    verdicts = {o["vessel_id"]: o["verdict"] for o in state["orders"]}
    assert verdicts[TARGET_ID] == "INTERCEPT"
    assert verdicts[NEIGHBOR_ID] == "PASS"


def test_api_order_lookup_and_404(server):
    port = server.server_address[1]
    state = json.loads(_get(f"http://127.0.0.1:{port}/api/state")[1])
    no = state["orders"][1]["order_no"]  # 第二张(越界拦截)
    status, body = _get(f"http://127.0.0.1:{port}/api/orders/{no}")
    assert status == 200
    order = json.loads(body)
    assert order["order_no"] == no and order["verdict"] == "INTERCEPT"
    assert order["lat"] == 29.95
    try:
        _get(f"http://127.0.0.1:{port}/api/orders/ORD-NOPE-00000")
        assert False, "expected 404"
    except urllib.error.HTTPError as e:
        assert e.code == 404

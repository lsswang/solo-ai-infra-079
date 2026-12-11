"""CLI 端到端冒烟: parse / run(含 --seed-scenario) / order 调阅与验链。"""

from fishguard.cli import main
from fishguard.corpus import build_gate1_fixture
from fishguard.storage import Database, OrderLedger


def test_cli_parse_byte_drip_with_empty_chunks(tmp_path, capsys):
    data = build_gate1_fixture().data
    inp = tmp_path / "stream.bin"
    inp.write_bytes(data)
    out = tmp_path / "parsed"
    rc = main(["parse", "--input", str(inp), "--out", str(out),
               "--parser", "prescan", "--chunk", "byte", "--empty"])
    assert rc == 0
    assert (out / "checkpoint.json").exists()
    assert (out / "latest_tracks.json").exists()
    assert (out / "frames.jsonl").exists()
    lines = (out / "frames.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "M-CROSS-YZ3101-0001" in lines[0]
    captured = capsys.readouterr().out
    assert "合法帧 1" in captured


def test_cli_run_station_issues_intercept_and_order_verify(tmp_path, capsys):
    fx = build_gate1_fixture()
    inp = tmp_path / "stream.bin"
    inp.write_bytes(fx.data)
    out = tmp_path / "run"
    dbp = tmp_path / "station.db"

    rc = main(["run", "--input", str(inp), "--db", str(dbp), "--out", str(out),
               "--chunk", "cuts", "--cuts", str(fx.legacy_cut),
               "--seed-scenario", "--stream-id", "cli-gate1"])
    assert rc == 0
    out_txt = capsys.readouterr().out
    assert "YZ-3101" in out_txt and "INTERCEPT" in out_txt
    assert "F-ZS-RED" in out_txt  # 判定依据中打印命中围栏号
    with Database(str(dbp)) as db:
        orders = OrderLedger(db).list_orders("YZ-3101")
        assert len(orders) == 1
        o = orders[0]
        assert o.verdict == "INTERCEPT" and o.lat == 29.95
        assert OrderLedger(db).verify_chain().ok

    rc = main(["order", "get", "--db", str(dbp), "--no", o.order_no])
    assert rc == 0
    assert "M-CROSS-YZ3101-0001" in capsys.readouterr().out

    rc = main(["order", "verify", "--db", str(dbp)])
    assert rc == 0
    assert "chain_ok=True" in capsys.readouterr().out

    rc = main(["order", "get", "--db", str(dbp), "--no", "ORD-00000-99999"])
    assert rc == 3


def test_cli_fence_and_quota_admin(tmp_path):
    dbp = tmp_path / "admin.db"
    rc = main(["fence", "add", "--db", str(dbp), "--id", "F1", "--name", "红线",
               "--area", "ECS-ZS",
               "--polygon", "29.88,122.28;29.88,122.42;30.02,122.42;30.02,122.28"])
    assert rc == 0
    rc = main(["quota", "set", "--db", str(dbp), "--area", "ECS-ZS",
               "--total", "3", "--used", "1"])
    assert rc == 0
    with Database(str(dbp)) as db:
        assert db.get_fence("F1").contains(29.95, 122.35)
        assert db.get_quota("ECS-ZS")["available"] == 2

"""ropeyard-02 失败测乙 · 破断检台页「假绿」核查。

事故盯点：结批戳与合格章错位。破断检台页把未结批机次的卷盘
与已结批卷盘无差别列为正式可写，等于在 UI 上把未结批标成齐套可写。

本测钉两端：
  1. 服务端 desk 数据必须带机次结批态（run_closed / formal_writable），
     未结批卷盘 formal_writable 必须为假；
  2. 破断检台页源码必须按该门禁用显式「未结批·禁正式」标记，
     禁止只改破断检台减字糊弄。
"""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import app  # noqa: E402
from backend import proof_svc, reel_svc, twist_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PROOF_PAGE = ROOT / "frontend" / "js" / "views" / "proof_desk.js"


@pytest.fixture()
def open_gate(monkeypatch):
    db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    db_file.close()
    conn = bootstrap(Path(db_file.name))
    tag = f"F02M-{uuid.uuid4().hex[:8]}"
    run = twist_svc.open_run(
        conn,
        f"RUN-{tag}",
        machine_id=1,
        lot_id=1,
        target_tpi=12.5,
        spool_ids=[1],
        actor="tester",
    )
    reel = reel_svc.create_reel(
        conn,
        f"REEL-{tag}",
        run_id=int(run["id"]),
        length_m=500.0,
        diameter_mm=16.0,
        actor="tester",
        require_closed=False,
    )
    conn.commit()
    import app as app_mod

    monkeypatch.setattr(app_mod, "_conn", conn)
    yield conn, int(run["id"]), int(reel["id"])
    conn.close()


def test_desk_payload_marks_open_run_reel_not_writable(open_gate):
    """desk 出口契约：未结批卷盘不得被标成正式可写。"""
    conn, run_id, reel_id = open_gate
    data = proof_svc.desk(conn)
    assert "reel_gates" in data, "desk 必须下发逐卷盘结批门禁字段 reel_gates"
    gates = {int(g["reel_id"]): g for g in data["reel_gates"]}
    assert reel_id in gates
    gate = gates[reel_id]
    assert gate["run_id"] == run_id
    assert int(gate["run_closed"]) == 0
    assert gate["formal_writable"] is False

    # 结批后闸门转绿
    twist_svc.add_reading(conn, run_id, 12.4, 120.0, "tester")
    twist_svc.add_reading(conn, run_id, 12.6, 122.0, "tester")
    twist_svc.close_run(conn, run_id, "tester")
    conn.commit()
    gates2 = {int(g["reel_id"]): g for g in proof_svc.desk(conn)["reel_gates"]}
    assert int(gates2[reel_id]["run_closed"]) == 1
    assert gates2[reel_id]["formal_writable"] is True


def test_proof_desk_api_exposes_gate(open_gate):
    """HTTP /api/proof/desk 必须把门禁带给页面。"""
    with TestClient(app) as client:
        token = client.post(
            "/api/login", json={"username": "foreman", "password": "rope-demo"}
        ).json()["token"]
        r = client.get("/api/proof/desk", headers={"X-Token": token})
        assert r.status_code == 200
        data = r.json()["data"]
        assert "reel_gates" in data
        by_reel = {int(g["reel_id"]): g for g in data["reel_gates"]}
        # 种子卷盘 4 属于未结批机次 2，必须红灯
        assert by_reel[4]["formal_writable"] is False
        assert int(by_reel[4]["run_closed"]) == 0
        # 种子卷盘 1 已结批但已有正式检定：同卷盘只许一笔，红灯且 has_formal
        assert by_reel[1]["formal_writable"] is False
        assert by_reel[1]["has_formal"] is True
        # 种子卷盘 2 属于已结批机次 1 且尚无正式检定：唯一应绿灯的齐套卷盘
        assert by_reel[2]["formal_writable"] is True
        assert int(by_reel[2]["run_closed"]) == 1


def test_proof_desk_page_renders_closed_gate():
    """破断检台页源码：正式模式下未结批卷盘必须显式标禁，不允许静默可选。"""
    src = PROOF_PAGE.read_text(encoding="utf-8")
    # 必须消费门禁字段
    assert "formal_writable" in src, "页面未使用 formal_writable 门禁"
    # 必须出现未结批禁正的显式中文标记（结批戳与合格章分窗）
    assert "未结批" in src and "禁" in src
    # 正式提交按钮在未结批时应被禁用或拦截，而非任何卷盘都能提交正式检
    assert ":disabled" in src or "disabled" in src

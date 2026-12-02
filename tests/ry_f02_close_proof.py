"""ropeyard-02 失败测甲 · 落库裁定（路径甲钉死）。

夹具「未结批机次却落正式合格章」：
  未结批机次上的任何正式破断检写口都必须整笔拒绝，
  且拒绝发生在同一数据库事务内——正式检定区保持零新增行、
  卷盘状态与审计台账均不得留下半写痕迹。

能力主链钉：机次未结批禁出具正式破断检。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app import app  # noqa: E402
from backend import proof_svc, reel_svc, twist_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402


def _make_open_run_with_reel() -> tuple[object, int, int, str]:
    """每测独立临时库：造一笔未结批机次及其卷盘，永不结批。"""
    tag = f"F02A-{uuid.uuid4().hex[:8]}"
    import tempfile
    from pathlib import Path

    db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    db_file.close()
    conn = bootstrap(Path(db_file.name))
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
        require_closed=False,  # 未结批允许先建卷盘（影子流程需要）
    )
    conn.commit()
    return conn, int(run["id"]), int(reel["id"]), db_file.name


@pytest.fixture()
def open_gate(monkeypatch):
    conn, run_id, reel_id, db_path = _make_open_run_with_reel()
    # 让 app 的全局连接指向本测独立库，避免串库与库锁
    import app as app_mod

    monkeypatch.setattr(app_mod, "_conn", conn)
    yield conn, run_id, reel_id
    conn.close()


def _formal_rows(conn, reel_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM proof_tests WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()["c"]


def test_service_refuses_formal_proof_on_open_run(open_gate):
    """服务层直证：未结批机次不得写出 formal 检定行。"""
    conn, _run_id, reel_id = open_gate
    before = _formal_rows(conn, reel_id)
    with pytest.raises(RuleError) as ei:
        proof_svc.create_formal(
            conn,
            "PRF-F02-DIRTY",
            reel_id,
            break_kn=46.0,
            elongation_pct=11.0,
            actor="tester",
        )
    assert "未结批" in str(ei.value)
    conn.rollback()
    assert _formal_rows(conn, reel_id) == before == 0


def test_api_refuses_and_leaves_zero_formal_rows(open_gate):
    """HTTP 层复现事故夹具：未结批却盖正式合格章 → 400 且正式区零新增。"""
    conn, _run_id, reel_id = open_gate
    with TestClient(app) as client:
        token = client.post(
            "/api/login", json={"username": "foreman", "password": "rope-demo"}
        ).json()["token"]
        h = {"X-Token": token}
        r = client.post(
            "/api/proof/tests",
            headers=h,
            json={
                "test_code": "PRF-F02-DIRTY-HTTP",
                "reel_id": reel_id,
                "break_kn": 46.0,
                "elongation_pct": 11.0,
                "mode": "formal",
            },
        )
        assert r.status_code == 400
        assert "未结批" in r.json()["error"]

    # 正式检定区零新增行
    assert _formal_rows(conn, reel_id) == 0
    # 卷盘不得被半写成已检状态
    reel = reel_svc.get_reel(conn, reel_id)
    assert reel["status"] == "待检"
    # 审计台账不得留下 proof_formal 半写痕迹
    leaks = conn.execute(
        "SELECT COUNT(*) AS c FROM audit_log WHERE action='proof_formal' AND entity=?",
        ("PRF-F02-DIRTY-HTTP",),
    ).fetchone()["c"]
    assert leaks == 0


def test_shadow_promotion_blocked_while_run_open(open_gate):
    """乙路影子草案在未结批时不得升正；升正失败同样零正式行。"""
    conn, _run_id, reel_id = open_gate
    shadow = proof_svc.create_shadow(
        conn,
        "PRF-F02-SHADOW",
        reel_id,
        break_kn=46.0,
        elongation_pct=11.0,
        actor="tester",
    )
    conn.commit()
    with pytest.raises(RuleError):
        proof_svc.promote_shadow(conn, int(shadow["id"]), "tester")
    conn.rollback()
    assert _formal_rows(conn, reel_id) == 0
    still_shadow = proof_svc.get_test(conn, int(shadow["id"]))
    assert int(still_shadow["is_shadow"]) == 1


def test_formal_allowed_after_close_still_one_transaction(open_gate):
    """结批之后同事务正式检可落库；对照证明门禁只认结批戳。"""
    conn, run_id, reel_id = open_gate
    twist_svc.add_reading(conn, run_id, 12.4, 120.0, "tester")
    twist_svc.add_reading(conn, run_id, 12.6, 122.0, "tester")
    twist_svc.close_run(conn, run_id, "tester")
    conn.commit()

    item = proof_svc.create_formal(
        conn,
        "PRF-F02-AFTER-CLOSE",
        reel_id,
        break_kn=46.0,
        elongation_pct=11.0,
        actor="tester",
    )
    conn.commit()
    assert int(item["is_shadow"]) == 0
    assert _formal_rows(conn, reel_id) == 1
    assert reel_svc.get_reel(conn, reel_id)["status"] == "已检合格"

"""ropeyard-02 争用失败测 · 结批/检定互斥（无令牌双落必须红灯）。

场景：同一机次上，结批事务与正式破断检定事务并发抢入。
正确性口径（钉死路径甲）：结批校验与正式检定落表互斥——
  - 结批先到：检定可成，且全程只允许一笔正式行；
  - 检定在结批戳落下前到：必须整笔拒绝，正式区零新增；
不允许两条事务在无互斥令牌的情况下双双落库（无令牌双落）。

每个线程持有独立数据库连接（真实并发形态），互斥只允许由
yard_locks 机次锁这一道令牌保证；屏障把 check/act 窗口钉死。
"""
from __future__ import annotations

import tempfile
import threading
import uuid
from pathlib import Path

import pytest

from backend import proof_svc, reel_svc, twist_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402


@pytest.fixture()
def race_gate():
    db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    db_file.close()
    path = Path(db_file.name)
    setup = bootstrap(path)
    tag = f"F02R-{uuid.uuid4().hex[:8]}"
    run = twist_svc.open_run(
        setup,
        f"RUN-{tag}",
        machine_id=1,
        lot_id=1,
        target_tpi=12.5,
        spool_ids=[1],
        actor="tester",
    )
    reel = reel_svc.create_reel(
        setup,
        f"REEL-{tag}",
        run_id=int(run["id"]),
        length_m=500.0,
        diameter_mm=16.0,
        actor="tester",
        require_closed=False,
    )
    twist_svc.add_reading(setup, int(run["id"]), 12.4, 120.0, "tester")
    twist_svc.add_reading(setup, int(run["id"]), 12.6, 122.0, "tester")
    setup.commit()
    yield path, int(run["id"]), int(reel["id"])
    setup.close()


def _formal_count(conn, reel_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM proof_tests WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()["c"]


def test_close_and_formal_proof_are_mutex(race_gate):
    path, run_id, reel_id = race_gate
    checked = threading.Barrier(2)
    proceed = threading.Barrier(2)
    errors: list[str] = []

    real_get_run = twist_svc.get_run

    def racing_get_run(c, rid):
        row = real_get_run(c, rid)
        if int(rid) == run_id and row is not None and not int(row["closed"]):
            try:
                checked.wait(timeout=5)
                proceed.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
        return row

    proof_conn = connect(path)
    close_conn = connect(path)
    proof_svc.twist_svc.get_run = racing_get_run  # type: ignore[assignment]

    def proof_worker():
        try:
            proof_svc.create_formal(
                proof_conn,
                "PRF-F02-RACE",
                reel_id,
                break_kn=46.0,
                elongation_pct=11.0,
                actor="tester",
            )
            proof_conn.commit()
        except RuleError as e:
            proof_conn.rollback()
            errors.append(str(e))
        except Exception as e:  # pragma: no cover - 防御性记录
            proof_conn.rollback()
            errors.append(repr(e))
        finally:
            proof_svc.twist_svc.get_run = real_get_run  # type: ignore[assignment]
            proof_conn.close()

    def close_worker():
        try:
            checked.wait(timeout=5)
            twist_svc.close_run(close_conn, run_id, "tester")
            close_conn.commit()
        except Exception:
            close_conn.rollback()
        finally:
            try:
                proceed.abort()
            except threading.BrokenBarrierError:
                pass
            close_conn.close()

    t_proof = threading.Thread(target=proof_worker)
    t_close = threading.Thread(target=close_worker)
    t_proof.start()
    t_close.start()
    t_proof.join(timeout=10)
    t_close.join(timeout=10)
    assert not t_proof.is_alive()

    check = connect(path)
    try:
        closed = int(twist_svc.get_run(check, run_id)["closed"])
        formal_n = _formal_count(check, reel_id)
    finally:
        check.close()

    # 互斥裁定：正式检定区至多一笔；零笔必须伴随明确业务拒绝，
    # 有笔必须是结批之后的唯一正式行。绝不容许无令牌双落/半写。
    assert formal_n <= 1
    if formal_n == 0:
        assert errors, "零正式行时必须伴随明确的业务拒绝"
        assert any("未结批" in e or "锁" in e for e in errors)
    else:
        assert closed == 1


def test_concurrent_double_formal_never_double_writes(race_gate):
    """两笔正式检定各持独立连接并发抢同一卷盘：无令牌双落必须红灯。"""
    path, run_id, reel_id = race_gate
    setup = connect(path)
    twist_svc.close_run(setup, run_id, "tester")
    setup.commit()
    setup.close()

    outcomes: list[str] = []
    start = threading.Barrier(2)

    def worker(code: str):
        conn = connect(path)
        try:
            start.wait(timeout=5)
            proof_svc.create_formal(conn, code, reel_id, 46.0, 11.0, actor="tester")
            conn.commit()
            outcomes.append("ok")
        except RuleError:
            conn.rollback()
            outcomes.append("reject")
        except Exception as e:  # pragma: no cover - 暴露非预期异常
            conn.rollback()
            outcomes.append(f"error:{e!r}")
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=("PRF-F02-DUP-1",))
    t2 = threading.Thread(target=worker, args=("PRF-F02-DUP-2",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    check = connect(path)
    try:
        formal_n = _formal_count(check, reel_id)
    finally:
        check.close()
    assert sorted(outcomes) == ["ok", "reject"], outcomes
    assert formal_n == 1

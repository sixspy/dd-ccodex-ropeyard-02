"""破断拉力检定：路径甲钉死——未结批整笔拒写正式检定。

写口裁定（只此一路，禁止第三路/半写）：
  - create_formal：机次结批校验与正式检定落表在同一数据库事务内，
    互斥令牌（yard_locks 机次锁）内二次复核结批态，拒绝时正式检定区零新增；
  - create_shadow/promote_shadow：影子草案只进影子区，升正时同锁复核结批，
    未结批合格章永远进不了正式检定区（结批戳与检定号分窗）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend import audit_svc, locks_svc, reel_svc, twist_svc
from backend.db import row_dict, rows_dict
from backend.rules import (
    RuleError,
    assert_reel_belongs_run,
    assert_run_closed_for_proof,
    grade_from_break,
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_tests(conn: sqlite3.Connection, include_shadow: bool = True) -> list[dict]:
    if include_shadow:
        return rows_dict(conn.execute("SELECT * FROM proof_tests ORDER BY id DESC").fetchall())
    return rows_dict(
        conn.execute("SELECT * FROM proof_tests WHERE is_shadow=0 ORDER BY id DESC").fetchall()
    )


def get_test(conn: sqlite3.Connection, test_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM proof_tests WHERE id=?", (test_id,)).fetchone())


def _reel(conn: sqlite3.Connection, reel_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM reels WHERE id=?", (reel_id,)).fetchone())


def reel_gates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """逐卷盘结批门禁：页面据此把未结批卷盘标成「禁正式」，不得放齐套假绿。"""
    reels = reel_svc.list_reels(conn)
    gates: list[dict[str, Any]] = []
    for reel in reels:
        run = twist_svc.get_run(conn, int(reel["run_id"]))
        closed = int(run["closed"]) if run else 0
        formal = conn.execute(
            "SELECT id FROM proof_tests WHERE reel_id=? AND is_shadow=0",
            (int(reel["id"]),),
        ).fetchone()
        gates.append(
            {
                "reel_id": int(reel["id"]),
                "reel_code": reel["reel_code"],
                "run_id": int(reel["run_id"]),
                "run_closed": closed,
                # 结批且无正式检时才允许写正式；未结批一律红灯
                "formal_writable": closed == 1 and formal is None,
                "has_formal": formal is not None,
            }
        )
    return gates


def create_formal(
    conn: sqlite3.Connection,
    test_code: str,
    reel_id: int,
    break_kn: float,
    elongation_pct: float,
    actor: str,
) -> dict:
    """路径甲：结批校验与正式检定落表同一事务；未结批整笔拒绝、零新增行。"""
    reel = _reel(conn, reel_id)
    if not reel:
        raise RuleError("卷盘不存在")
    if break_kn <= 0 or elongation_pct < 0:
        raise RuleError("检定数值无效")
    run_id = int(reel["run_id"])
    key = locks_svc.run_lock_key(run_id)
    # 先拿互斥令牌，再在锁内复核结批态，关闭 check-outside-lock 的竞态窗口
    locks_svc.acquire(conn, key, actor, "正式破断检定")
    try:
        run = twist_svc.get_run(conn, run_id)
        assert_run_closed_for_proof(run)
        assert_reel_belongs_run(reel, run_id)
        existing = conn.execute(
            "SELECT id FROM proof_tests WHERE reel_id=? AND is_shadow=0",
            (reel_id,),
        ).fetchone()
        if existing:
            raise RuleError("该卷盘已有正式检定")
        grade = grade_from_break(float(break_kn), float(elongation_pct))
        conn.execute(
            "INSERT INTO proof_tests(test_code,reel_id,run_id,break_kn,elongation_pct,grade,status,is_shadow,created_at,operator) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                test_code.strip(),
                reel_id,
                run_id,
                float(break_kn),
                float(elongation_pct),
                grade,
                "正式",
                0,
                _now(),
                actor,
            ),
        )
        status = "已检合格" if grade != "不合格" else "已检不合格"
        conn.execute("UPDATE reels SET status=? WHERE id=?", (status, reel_id))
        tid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
        audit_svc.write(
            conn,
            actor,
            "proof_formal",
            test_code,
            f"reel={reel_id} grade={grade} kn={break_kn}",
        )
    except Exception:
        # 半写兜底：任一步失败都回滚本事务内全部改动，正式检定区保持零新增
        conn.rollback()
        raise
    finally:
        locks_svc.release(conn, key, actor)
    return get_test(conn, tid)  # type: ignore[return-value]


def create_shadow(
    conn: sqlite3.Connection,
    test_code: str,
    reel_id: int,
    break_kn: float,
    elongation_pct: float,
    actor: str,
) -> dict:
    """路径乙影子段：未结批只许落影子草案（is_shadow=1），绝不写正式区。"""
    reel = _reel(conn, reel_id)
    if not reel:
        raise RuleError("卷盘不存在")
    if break_kn <= 0 or elongation_pct < 0:
        raise RuleError("检定数值无效")
    grade = grade_from_break(float(break_kn), float(elongation_pct))
    try:
        conn.execute(
            "INSERT INTO proof_tests(test_code,reel_id,run_id,break_kn,elongation_pct,grade,status,is_shadow,created_at,operator) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                test_code.strip(),
                reel_id,
                int(reel["run_id"]),
                float(break_kn),
                float(elongation_pct),
                grade,
                "影子",
                1,
                _now(),
                actor,
            ),
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("检定号已存在") from e
    tid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    audit_svc.write(conn, actor, "proof_shadow", test_code, f"reel={reel_id}")
    return get_test(conn, tid)  # type: ignore[return-value]


def promote_shadow(conn: sqlite3.Connection, test_id: int, actor: str) -> dict:
    """影子升正：同一机次锁内复核结批后原子改为正式并更新卷盘状态。"""
    test = get_test(conn, test_id)
    if not test or not int(test["is_shadow"]):
        raise RuleError("不是影子检定")
    run_id = int(test["run_id"])
    key = locks_svc.run_lock_key(run_id)
    locks_svc.acquire(conn, key, actor, "影子检定升正")
    try:
        run = twist_svc.get_run(conn, run_id)
        assert_run_closed_for_proof(run)
        formal = conn.execute(
            "SELECT id FROM proof_tests WHERE reel_id=? AND is_shadow=0",
            (test["reel_id"],),
        ).fetchone()
        if formal:
            raise RuleError("卷盘已有正式检定，影子不得升正")
        conn.execute(
            "UPDATE proof_tests SET is_shadow=0, status=? WHERE id=?",
            ("正式", test_id),
        )
        status = "已检合格" if test["grade"] != "不合格" else "已检不合格"
        conn.execute("UPDATE reels SET status=? WHERE id=?", (status, test["reel_id"]))
        audit_svc.write(conn, actor, "proof_promote", test["test_code"], f"grade={test['grade']}")
    except Exception:
        conn.rollback()
        raise
    finally:
        locks_svc.release(conn, key, actor)
    return get_test(conn, test_id)  # type: ignore[return-value]


def desk(conn: sqlite3.Connection) -> dict[str, Any]:
    tests = list_tests(conn)
    return {
        "formal": [t for t in tests if not int(t["is_shadow"])],
        "shadow": [t for t in tests if int(t["is_shadow"])],
        "fail_count": sum(1 for t in tests if t["grade"] == "不合格" and not int(t["is_shadow"])),
        "reel_gates": reel_gates(conn),
    }

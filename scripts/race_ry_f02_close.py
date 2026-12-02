"""并发双请求脚本 · ropeyard-02 结批/正式破断检互斥实证。

用法：
  python -I scripts/race_ry_f02_close.py

独立临时库 + 两条线程，并发对同一未结批机次发起：
  T1 正式破断检定（在通过未结批观察后、抢锁落表前用屏障悬停）
  T2 机次结批（在 T1 悬停窗口内落下结批戳）
裁定：正式检定区零新增（红灯整笔拒绝）或结批后唯一一笔，
     绝不容许无令牌双落；退出码非 0 即互斥失守。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import proof_svc, reel_svc, twist_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402


def main() -> int:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.environ["ROPEYARD_DB"] = tmp.name
    db_path = Path(tmp.name)

    setup_conn = bootstrap(db_path)
    run = twist_svc.open_run(
        setup_conn,
        "RUN-RACE-F02",
        machine_id=1,
        lot_id=1,
        target_tpi=12.5,
        spool_ids=[1],
        actor="racer",
    )
    reel = reel_svc.create_reel(
        setup_conn,
        "REEL-RACE-F02",
        run_id=int(run["id"]),
        length_m=500.0,
        diameter_mm=16.0,
        actor="racer",
        require_closed=False,
    )
    twist_svc.add_reading(setup_conn, int(run["id"]), 12.4, 120.0, "racer")
    twist_svc.add_reading(setup_conn, int(run["id"]), 12.6, 122.0, "racer")
    setup_conn.commit()
    run_id, reel_id = int(run["id"]), int(reel["id"])

    proof_conn = connect(db_path)
    close_conn = connect(db_path)
    checked = threading.Barrier(2)
    proceed = threading.Barrier(2)
    result: dict[str, str] = {}

    real_get_run = twist_svc.get_run

    def racing_get_run(c, rid):
        row = real_get_run(c, rid)
        if int(rid) == run_id and row is not None and not int(row["closed"]):
            # 通过结批校验后、抢锁落表前悬停，等结批戳落下
            try:
                checked.wait(timeout=5)
                proceed.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
        return row

    proof_svc.twist_svc.get_run = racing_get_run  # type: ignore[assignment]

    def proof_worker() -> None:
        try:
            proof_svc.create_formal(
                proof_conn,
                "PRF-RACE-F02",
                reel_id,
                break_kn=46.0,
                elongation_pct=11.0,
                actor="racer",
            )
            proof_conn.commit()
            result["proof"] = "written"
        except RuleError as e:
            proof_conn.rollback()
            result["proof"] = f"rejected:{e}"
        except Exception as e:  # pragma: no cover - 诊断输出
            proof_conn.rollback()
            result["proof"] = f"error:{e!r}"

    def close_worker() -> None:
        try:
            checked.wait(timeout=5)
            twist_svc.close_run(close_conn, run_id, "racer")
            close_conn.commit()
            result["close"] = "closed"
        except Exception as e:  # SQLite 写锁竞争等：记录后照样放行，交由裁定段判
            close_conn.rollback()
            result["close"] = f"blocked:{e!r}"
        finally:
            try:
                proceed.abort()
            except threading.BrokenBarrierError:
                pass

    t1 = threading.Thread(target=proof_worker, name="formal-proof")
    t2 = threading.Thread(target=close_worker, name="close-run")
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    formal_n = setup_conn.execute(
        "SELECT COUNT(*) AS c FROM proof_tests WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()["c"]
    closed = int(twist_svc.get_run(setup_conn, run_id)["closed"])

    print(f"[race] close={result.get('close')!r} proof={result.get('proof')!r}")
    print(f"[race] run_closed={closed} formal_rows={formal_n}")

    ok = formal_n <= 1 and (
        formal_n == 0 or (closed == 1 and result.get("proof") == "written")
    )

    # 第二段：结批后两笔正式检并发抢同一卷盘，验证同卷盘只许一笔正式行
    dup: list[str] = []
    start = threading.Barrier(2)
    if closed == 0:  # 若上段结批被写锁挡住，这里补结批
        try:
            twist_svc.close_run(setup_conn, run_id, "racer")
            setup_conn.commit()
            closed = 1
        except Exception as e:
            print(f"[race] 补结批失败: {e!r}")

    def dup_worker(code: str) -> None:
        c = connect(db_path)
        try:
            start.wait(timeout=5)
            proof_svc.create_formal(c, code, reel_id, 46.0, 11.0, actor="racer")
            c.commit()
            dup.append("ok")
        except RuleError:
            c.rollback()
            dup.append("reject")
        finally:
            c.close()

    d1 = threading.Thread(target=dup_worker, args=("PRF-RACE-DUP-1",))
    d2 = threading.Thread(target=dup_worker, args=("PRF-RACE-DUP-2",))
    d1.start()
    d2.start()
    d1.join(timeout=10)
    d2.join(timeout=10)
    total_formal = setup_conn.execute(
        "SELECT COUNT(*) AS c FROM proof_tests WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()["c"]
    print(f"[race] double-formal outcomes={sorted(dup)} total_formal={total_formal}")
    ok = ok and sorted(dup) == ["ok", "reject"] and total_formal <= 1

    if ok:
        print("[race] PASS: 结批/检定互斥成立，无令牌双落被挡")
        return 0
    print("[race] FAIL: 互斥失守，正式检定区出现非法双落/半写")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

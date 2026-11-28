"""委托算力。"""
from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, begin_immediate, connect, row_to_dict, rows_to_list
from locks import ensure_revocation_lock_free, revoke_lock_key
from snapshots_svc import sync_draft_snapshot_rows

router = APIRouter(prefix="/api/power", tags=["power"])

_EPS = 1e-9


class DelegateIn(BaseModel):
    address: str
    display_name: str
    voting_power: float = Field(gt=0)
    note: str = ""


class DelegationIn(BaseModel):
    code: str
    from_address: str
    to_address: str
    amount: float = Field(gt=0)
    note: str = ""


@router.get("/delegates")
def list_delegates(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM delegates ORDER BY voting_power DESC").fetchall())


@router.post("/delegates")
def upsert_delegate(body: DelegateIn, user=Depends(require_roles("admin"))):
    with connect() as conn:
        existing = conn.execute(
            "SELECT * FROM delegates WHERE address=?", (body.address,)
        ).fetchone()
        now = time.time()
        if existing:
            conn.execute(
                "UPDATE delegates SET display_name=?, voting_power=?, status='active', note=? WHERE id=?",
                (body.display_name, body.voting_power, body.note, existing["id"]),
            )
            audit(conn, user["username"], "delegate.update", body.address, str(body.voting_power))
        else:
            conn.execute(
                "INSERT INTO delegates(address,display_name,voting_power,status,joined_at,note) "
                "VALUES(?,?,?,?,?,?)",
                (body.address, body.display_name, body.voting_power, "active", now, body.note),
            )
            audit(conn, user["username"], "delegate.create", body.address, str(body.voting_power))
        conn.commit()
        return row_to_dict(
            conn.execute("SELECT * FROM delegates WHERE address=?", (body.address,)).fetchone()
        )


@router.get("/delegations")
def list_delegations(user=Depends(current_user)):
    with connect() as conn:
        delegations = rows_to_list(conn.execute("SELECT * FROM delegations ORDER BY id DESC").fetchall())
        delegates = {
            d["address"]: d["voting_power"]
            for d in conn.execute("SELECT address, voting_power FROM delegates").fetchall()
        }
        revoke_evidence = _revoke_evidence_map(conn)
        for dlg in delegations:
            state = _rollback_state(conn, dlg, delegates, revoke_evidence.get(dlg["code"]))
            dlg["rollback_state"] = state["rollback_state"]
            dlg["rollback_verified"] = state["verified"]
        return delegations


def _revoke_evidence_map(conn) -> dict:
    """取每笔委托最近一次撤销审计的结构化回退凭证。"""
    rows = conn.execute(
        "SELECT target, detail FROM audit_logs WHERE action='delegation.revoke' ORDER BY id DESC"
    ).fetchall()
    evidence: dict[str, dict] = {}
    for row in rows:
        if row["target"] in evidence:
            continue
        try:
            payload = json.loads(row["detail"])
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            evidence[row["target"]] = payload
    return evidence


def _rollback_state(conn, dlg: dict, power_now: dict, evidence: dict | None) -> dict:
    """跨表账实判定：状态 revoked 不等于已回退，单边漂移不得假绿。"""
    src = dlg["from_address"]
    dst = dlg["to_address"]
    amount = float(dlg["amount"])
    base = {
        "code": dlg["code"],
        "status": dlg["status"],
        "src_address": src,
        "dst_address": dst,
        "expected_src_added": amount,
        "expected_dst_deducted": amount,
        "src_power_now": power_now.get(src),
        "dst_power_now": power_now.get(dst),
    }
    if dlg["status"] != "revoked":
        return {**base, "rollback_state": "not_rolled_back", "verified": False}
    if not evidence:
        # 历史撤销单无结构化凭证：可视为已回退但不可复核，不亮绿
        return {**base, "rollback_state": "rolled_back", "verified": False}
    src_added = float(evidence.get("src_added", 0.0))
    dst_deducted = float(evidence.get("dst_deducted", 0.0))
    if abs(src_added - amount) > _EPS or abs(dst_deducted - amount) > _EPS:
        return {**base, "rollback_state": "drift", "verified": False}
    src_now = float(evidence.get("src_power_after"))
    dst_now = float(evidence.get("dst_power_after"))
    if (
        power_now.get(src) is None
        or power_now.get(dst) is None
        or abs(float(power_now[src]) - src_now) > _EPS
        or abs(float(power_now[dst]) - dst_now) > _EPS
    ):
        # 撤销后又发生单边/双边漂移：账实分叉
        return {**base, "rollback_state": "drift", "verified": False}
    return {**base, "rollback_state": "rolled_back", "verified": True}


@router.get("/delegations/{code}/rollback")
def rollback_register(code: str, user=Depends(current_user)):
    """回退册：只核源址/目标址差额双栏，作为委托算力页的防假绿依据。"""
    with connect() as conn:
        dlg = conn.execute("SELECT * FROM delegations WHERE code=?", (code,)).fetchone()
        if not dlg:
            raise HTTPException(404, "委托单不存在")
        delegates = {
            d["address"]: d["voting_power"]
            for d in conn.execute("SELECT address, voting_power FROM delegates").fetchall()
        }
        evidence = _revoke_evidence_map(conn).get(code)
        return _rollback_state(conn, row_to_dict(dlg), delegates, evidence)


@router.post("/delegations")
def create_delegation(body: DelegationIn, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        src = conn.execute("SELECT * FROM delegates WHERE address=?", (body.from_address,)).fetchone()
        if not src or src["status"] != "active":
            raise HTTPException(404, "委托方不存在或已停用")
        if body.amount > src["voting_power"]:
            raise HTTPException(409, "委托数量超过可用算力")
        if conn.execute("SELECT 1 FROM delegations WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "委托单号已存在")
        dst = conn.execute("SELECT * FROM delegates WHERE address=?", (body.to_address,)).fetchone()
        if not dst:
            raise HTTPException(404, "接收方地址未登记")
        conn.execute(
            "UPDATE delegates SET voting_power=voting_power-? WHERE id=?",
            (body.amount, src["id"]),
        )
        conn.execute(
            "UPDATE delegates SET voting_power=voting_power+? WHERE id=?",
            (body.amount, dst["id"]),
        )
        conn.execute(
            "INSERT INTO delegations(code,from_address,to_address,amount,status,created_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (body.code, body.from_address, body.to_address, body.amount, "active", time.time(), body.note),
        )
        audit(conn, user["username"], "delegation.create", body.code, f"{body.amount}")
        conn.commit()
        return row_to_dict(
            conn.execute("SELECT * FROM delegations WHERE code=?", (body.code,)).fetchone()
        )


@router.post("/delegations/{code}/revoke")
def revoke_delegation(code: str, user=Depends(require_roles("admin", "delegate"))):
    holder = user["username"]
    # 撤销回退互斥（争用单独成段）：单连接 BEGIN IMMEDIATE，取写锁即序列化并发撤销。
    # 锁行、双边回退、委托翻牌、草稿同账、审计同处一个事务；任一步失败整笔回滚，
    # 委托正式仍 active、算力零增。锁行随成功提交短暂保留，使并发败方在互斥检查处被拒，
    # 响应组装后于 finally 清除，正常路径不得残留。
    conn = connect()
    lock_committed = False
    try:
        begin_immediate(conn)
        # 已持有全库写锁：若同委托撤销锁仍在（含胜方刚提交的），败方在此 409、正式零写入
        ensure_revocation_lock_free(conn, code)
        conn.execute(
            "INSERT INTO resource_locks(resource_key,holder,reason,created_at) VALUES(?,?,?,?)",
            (revoke_lock_key(code), holder, "撤销回退互斥", time.time()),
        )
        try:
            # 锁内重读，杜绝拿锁前状态已被改写
            row = conn.execute(
                "SELECT * FROM delegations WHERE code=?", (code,)
            ).fetchone()
            if not row:
                raise HTTPException(404, "委托单不存在")
            if row["status"] != "active":
                raise HTTPException(409, "委托单不可撤销")
            src = conn.execute(
                "SELECT * FROM delegates WHERE address=?", (row["from_address"],)
            ).fetchone()
            dst = conn.execute(
                "SELECT * FROM delegates WHERE address=?", (row["to_address"],)
            ).fetchone()
            if not src or not dst:
                raise HTTPException(409, "委托地址缺失")
            if dst["voting_power"] < row["amount"]:
                raise HTTPException(409, "接收方算力不足以回退")

            amount = float(row["amount"])
            # 甲路径：同一事务内双边回退（接收方减、源地址加）并置 revoked
            conn.execute(
                "UPDATE delegates SET voting_power=voting_power-? WHERE id=?",
                (amount, dst["id"]),
            )
            conn.execute(
                "UPDATE delegates SET voting_power=voting_power+? WHERE id=?",
                (amount, src["id"]),
            )
            conn.execute(
                "UPDATE delegations SET status='revoked' WHERE id=?", (row["id"],)
            )
            # 草稿快照须与算力册同账：同事务同步受影响地址的草稿行
            sync_draft_snapshot_rows(conn, (src["address"], dst["address"]))

            src_after = conn.execute(
                "SELECT voting_power FROM delegates WHERE id=?", (src["id"],)
            ).fetchone()["voting_power"]
            dst_after = conn.execute(
                "SELECT voting_power FROM delegates WHERE id=?", (dst["id"],)
            ).fetchone()["voting_power"]
            evidence = {
                "kind": "delegation_revoke_rollback",
                "src_address": src["address"],
                "dst_address": dst["address"],
                "src_added": amount,
                "dst_deducted": amount,
                "src_power_after": src_after,
                "dst_power_after": dst_after,
            }
            audit(
                conn,
                holder,
                "delegation.revoke",
                code,
                json.dumps(evidence, ensure_ascii=False),
            )
            # 锁行随主事务一起提交并短暂保留，供并发败方在互斥检查处识别占用
            conn.commit()
            lock_committed = True
        except HTTPException:
            # 甲路径：校验/回退失败，整笔可见回滚，委托正式仍 active、算力零增、无残留锁
            conn.rollback()
            raise
        except Exception as exc:  # 任一侧回退失败：整笔回滚
            conn.rollback()
            raise HTTPException(409, f"撤销双边回退失败，整笔回滚：{exc}") from exc

        # 事务已提交后再组装响应（读连接，不占写锁）
        with connect() as read_conn:
            dlg = row_to_dict(
                read_conn.execute("SELECT * FROM delegations WHERE code=?", (code,)).fetchone()
            )
            delegates = {
                d["address"]: d["voting_power"]
                for d in read_conn.execute("SELECT address, voting_power FROM delegates").fetchall()
            }
            state = _rollback_state(
                read_conn, dlg, delegates, _revoke_evidence_map(read_conn).get(code)
            )
        dlg["rollback"] = {
            "from_address": dlg["from_address"],
            "to_address": dlg["to_address"],
            "src_added": amount,
            "dst_deducted": amount,
        }
        dlg["rollback_state"] = state["rollback_state"]
        dlg["rollback_verified"] = state["verified"]
        return dlg
    finally:
        # 成功路径清除互斥锁行（独立短事务），任何异常路径锁行已随主事务回滚，均不残留
        if lock_committed:
            try:
                conn.execute(
                    "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
                    (revoke_lock_key(code), holder),
                )
                conn.commit()
            except Exception:
                conn.rollback()
        conn.close()

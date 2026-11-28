"""资源争用锁。"""
from __future__ import annotations

import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import audit, connect, row_to_dict, rows_to_list

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource_key: str
    reason: str = ""


def revoke_lock_key(code: str) -> str:
    """撤销回退互斥锁键，按委托单号隔离。"""
    return f"delegation:revoke:{code}"


def ensure_revocation_lock_free(conn, code: str) -> None:
    """同事务占用检查：在已持有写锁（BEGIN IMMEDIATE）的连接上判断委托是否正被撤销。

    锁行与双边回退处于同一事务、同一写锁，败方在 IMMEDIATE 取写锁时即被序列化，
    待其取得写锁后本检查必见胜方未提交/已占用的锁行，从而在锁处 409、正式零写入。
    """
    key = revoke_lock_key(code)
    existing = conn.execute(
        "SELECT * FROM resource_locks WHERE resource_key=?", (key,)
    ).fetchone()
    if existing:
        raise HTTPException(
            409, f"撤销回退互斥：委托单 {code} 正在被 {existing['holder']} 撤销"
        )


def try_acquire(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    existing = conn.execute(
        "SELECT * FROM resource_locks WHERE resource_key=?", (resource_key,)
    ).fetchone()
    if existing and existing["holder"] != holder:
        return False
    if existing:
        return True
    conn.execute(
        "INSERT INTO resource_locks(resource_key,holder,reason,created_at) VALUES(?,?,?,?)",
        (resource_key, holder, reason, time.time()),
    )
    return True


def release(conn, resource_key: str, holder: str | None = None) -> None:
    if holder:
        conn.execute(
            "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
            (resource_key, holder),
        )
    else:
        conn.execute("DELETE FROM resource_locks WHERE resource_key=?", (resource_key,))


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM resource_locks ORDER BY id DESC").fetchall())


@router.post("/acquire")
def acquire_lock(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        ok = try_acquire(conn, body.resource_key, user["username"], body.reason)
        if not ok:
            row = conn.execute(
                "SELECT * FROM resource_locks WHERE resource_key=?", (body.resource_key,)
            ).fetchone()
            raise HTTPException(409, f"资源已被占用：{row['holder']}")
        audit(conn, user["username"], "lock.acquire", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True, "resource_key": body.resource_key}


@router.post("/release")
def release_lock(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release(conn, body.resource_key, user["username"])
        audit(conn, user["username"], "lock.release", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True}

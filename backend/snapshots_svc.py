"""投票权快照。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_council_active, assert_snapshot_status

router = APIRouter(prefix="/api/snapshots", tags=["snapshots"])

_EPS = 1e-9


def sync_draft_snapshot_rows(conn, addresses) -> None:
    """撤销双边回退与算力册须同册：在同一事务内把受影响地址的草稿快照行刷新到当前算力。

    只动 status='draft' 的快照；frozen/void 是历史封存，不回写。
    """
    targets = tuple(dict.fromkeys(addresses))
    if not targets:
        return
    placeholders = ",".join("?" for _ in targets)
    draft_ids = [
        r["id"]
        for r in conn.execute(
            f"SELECT id FROM power_snapshots WHERE status='draft'"
        ).fetchall()
    ]
    if not draft_ids:
        return
    current = {
        r["address"]: (r["voting_power"], r["status"])
        for r in conn.execute(
            f"SELECT address, voting_power, status FROM delegates WHERE address IN ({placeholders})",
            targets,
        ).fetchall()
    }
    for sid in draft_ids:
        for address in targets:
            existing = conn.execute(
                "SELECT id FROM snapshot_rows WHERE snapshot_id=? AND address=?",
                (sid, address),
            ).fetchone()
            if address not in current or current[address][1] != "active":
                if existing:
                    conn.execute(
                        "DELETE FROM snapshot_rows WHERE snapshot_id=? AND address=?",
                        (sid, address),
                    )
                continue
            power = float(current[address][0])
            if existing:
                conn.execute(
                    "UPDATE snapshot_rows SET power=? WHERE snapshot_id=? AND address=?",
                    (power, sid, address),
                )
            else:
                conn.execute(
                    "INSERT INTO snapshot_rows(snapshot_id,address,power) VALUES(?,?,?)",
                    (sid, address, power),
                )
        total = conn.execute(
            "SELECT COALESCE(SUM(power),0) s FROM snapshot_rows WHERE snapshot_id=?",
            (sid,),
        ).fetchone()["s"]
        conn.execute("UPDATE power_snapshots SET total_power=? WHERE id=?", (total, sid))


def ledger_aligned(conn, snapshot_id: int, status: str) -> bool | None:
    """账实核对：草稿快照的逐行算力必须与当前算力册完全一致，否则显式 unaligned。

    frozen/void 为历史封存（null），不参与当前账实判定，避免把封存快照误报为失真。
    """
    if status != "draft":
        return None
    snap_rows = {
        r["address"]: float(r["power"])
        for r in conn.execute(
            "SELECT address, power FROM snapshot_rows WHERE snapshot_id=?", (snapshot_id,)
        ).fetchall()
    }
    live = {
        r["address"]: float(r["voting_power"])
        for r in conn.execute("SELECT address, voting_power FROM delegates WHERE status='active'").fetchall()
    }
    if set(snap_rows) != set(live):
        return False
    return all(abs(snap_rows[a] - live[a]) <= _EPS for a in live)


class SnapshotIn(BaseModel):
    code: str
    council_id: int
    block_label: str
    note: str = ""


@router.get("")
def list_snapshots(user=Depends(current_user)):
    with connect() as conn:
        rows = rows_to_list(conn.execute("SELECT * FROM power_snapshots ORDER BY id DESC").fetchall())
        for row in rows:
            row["ledger_aligned"] = ledger_aligned(conn, row["id"], row["status"])
        return rows


@router.get("/{snapshot_id}")
def get_snapshot(snapshot_id: int, user=Depends(current_user)):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        if not snap:
            raise HTTPException(404, "快照不存在")
        rows = rows_to_list(
            conn.execute(
                "SELECT * FROM snapshot_rows WHERE snapshot_id=? ORDER BY power DESC",
                (snapshot_id,),
            ).fetchall()
        )
        data = row_to_dict(snap)
        data["rows"] = rows
        data["ledger_aligned"] = ledger_aligned(conn, snapshot_id, snap["status"])
        return data


@router.post("")
def create_draft(body: SnapshotIn, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        council = conn.execute("SELECT * FROM councils WHERE id=?", (body.council_id,)).fetchone()
        assert_council_active(council)
        if conn.execute("SELECT 1 FROM power_snapshots WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "快照编号已存在")
        cur = conn.execute(
            "INSERT INTO power_snapshots(code,council_id,block_label,status,total_power,created_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (body.code, body.council_id, body.block_label, "draft", 0, time.time(), body.note),
        )
        sid = cur.lastrowid
        total = 0.0
        for d in conn.execute("SELECT * FROM delegates WHERE status='active'").fetchall():
            conn.execute(
                "INSERT INTO snapshot_rows(snapshot_id,address,power) VALUES(?,?,?)",
                (sid, d["address"], d["voting_power"]),
            )
            total += float(d["voting_power"])
        conn.execute("UPDATE power_snapshots SET total_power=? WHERE id=?", (total, sid))
        audit(conn, user["username"], "snapshot.draft", body.code, body.block_label)
        conn.commit()
        return get_snapshot(sid, user)


@router.post("/{snapshot_id}/freeze")
def freeze_snapshot(snapshot_id: int, user=Depends(require_roles("admin"))):
    key = f"snapshot:{snapshot_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "freeze-snapshot"):
            raise HTTPException(409, "快照争用中")
        try:
            snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            assert_snapshot_status(snap, "draft")
            # 正式路径：同事务冻结
            conn.execute(
                "UPDATE power_snapshots SET status='frozen', frozen_at=? WHERE id=?",
                (time.time(), snapshot_id),
            )
            audit(conn, user["username"], "snapshot.freeze", snap["code"], "正式冻结")
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_snapshot(snapshot_id, user)


@router.post("/{snapshot_id}/void")
def void_snapshot(snapshot_id: int, user=Depends(require_roles("admin", "guardian"))):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        assert_snapshot_status(snap, "draft", "frozen")
        used = conn.execute(
            "SELECT 1 FROM proposals WHERE snapshot_id=? AND status NOT IN ('draft','cancelled')",
            (snapshot_id,),
        ).fetchone()
        if used:
            raise HTTPException(409, "快照已被提案引用，禁止作废")
        conn.execute("UPDATE power_snapshots SET status='void' WHERE id=?", (snapshot_id,))
        audit(conn, user["username"], "snapshot.void", snap["code"], "作废快照")
        conn.commit()
        return get_snapshot(snapshot_id, user)

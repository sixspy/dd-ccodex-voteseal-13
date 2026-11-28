"""历史检索。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("/timeline")
def timeline(limit: int = 50, user=Depends(current_user)):
    limit = max(1, min(limit, 200))
    with connect() as conn:
        audits = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at, 'audit' AS kind "
                "FROM audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        # 撤销双边回退条目附带结构化回退凭证，时间线页可直接展示源址/目标址差额
        for entry in audits:
            if entry["action"] != "delegation.revoke":
                continue
            try:
                payload = json.loads(entry["detail"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("kind") == "delegation_revoke_rollback":
                entry["rollback"] = payload
        receipts = rows_to_list(
            conn.execute(
                "SELECT code, executed_by AS actor, 'execute' AS action, "
                "printf('proposal:%s', proposal_id) AS target, tx_digest AS detail, created_at, "
                "'receipt' AS kind FROM execution_receipts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        vetoes = rows_to_list(
            conn.execute(
                "SELECT code, guardian AS actor, 'veto' AS action, "
                "printf('proposal:%s', proposal_id) AS target, reason AS detail, created_at, "
                "'veto' AS kind FROM veto_records ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        merged = audits + receipts + vetoes
        merged.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return merged[:limit]

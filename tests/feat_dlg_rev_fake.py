"""voteseal-13 失败测乙（独占测源）：委托算力页不得把单边状态当成已回退假绿。

口径：回退状态以跨表账实为准——只翻 delegations.status 而算力双边未回退，
或撤销后发生单边漂移，回退册必须判 not_rolled_back/drift，页面不得显示已回退。
草稿快照须与算力册同账，失真须显式标 unaligned，禁止假绿。

测试器标记：空桩寅流
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

pytestmark = pytest.mark.空桩寅流


@pytest.fixture()
def client(tmp_path):
    dbmod.DB_PATH = tmp_path / "feat_dlg_rev_fake.db"
    dbmod.init_db()
    with TestClient(app_import(), raise_server_exceptions=False) as c:
        yield c


def app_import():
    from app import app

    return app


def auth(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def power(client, h, address):
    rows = client.get("/api/power/delegates", headers=h).json()
    return next(d["voting_power"] for d in rows if d["address"] == address)


def revoke_ready(client, h, code, src="0xAAA1", dst="0xBBB2", amount=100.0):
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": src, "to_address": dst, "amount": amount},
    )
    assert r.status_code == 200, r.text
    return client.post(f"/api/power/delegations/{code}/revoke", headers=h)


def test_status_only_revoke_is_not_treated_as_rolled_back(client):
    """失败测乙起笔：状态翻 revoked 但算力单边未回退，回退册不得假绿。"""
    h = auth(client)
    code = f"DLG-F-{int(time.time() * 1000)}"
    assert revoke_ready(client, h, code).status_code == 200

    # 模拟“只改委托状态”的事故现场：把双边算力拨回撤销前的漂移形态
    with dbmod.connect() as conn:
        conn.execute("UPDATE delegates SET voting_power=voting_power-? WHERE address=?", (100.0, "0xAAA1"))
        conn.execute("UPDATE delegates SET voting_power=voting_power+? WHERE address=?", (100.0, "0xBBB2"))
        conn.commit()

    reg = client.get(f"/api/power/delegations/{code}/rollback", headers=h)
    assert reg.status_code == 200, reg.text
    body = reg.json()
    assert body["status"] == "revoked"
    # 假绿防线：状态 revoked ≠ 已回退
    assert body["rollback_state"] != "rolled_back"
    assert body["verified"] is False
    assert body["src_address"] == "0xAAA1"
    assert body["dst_address"] == "0xBBB2"


def test_rollback_register_carries_dual_column_deltas(client):
    """秘书只核源址/目标址差额双栏：回退册必须给双边差额与当前算力。"""
    h = auth(client)
    code = f"DLG-FD-{int(time.time() * 1000)}"
    assert revoke_ready(client, h, code).status_code == 200

    body = client.get(f"/api/power/delegations/{code}/rollback", headers=h).json()
    assert pytest.approx(body["expected_src_added"], abs=1e-9) == 100.0
    assert pytest.approx(body["expected_dst_deducted"], abs=1e-9) == 100.0
    assert "src_power_now" in body and "dst_power_now" in body
    assert body["rollback_state"] == "rolled_back"
    assert body["verified"] is True


def test_draft_snapshot_reflects_revoke_and_stays_aligned(client):
    """撤销双边回退与算力册须同册：撤销后新建草稿快照行与算力册同账。"""
    h = auth(client)
    code = f"DLG-FS-{int(time.time() * 1000)}"
    assert revoke_ready(client, h, code).status_code == 200

    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-F-{int(time.time() * 1000)}", "council_id": 1, "block_label": "b-fake"},
    )
    assert snap.status_code == 200, snap.text
    sid = snap.json()["id"]
    detail = client.get(f"/api/snapshots/{sid}", headers=h).json()

    expected = {d["address"]: d["voting_power"] for d in client.get("/api/power/delegates", headers=h).json()}
    for row in detail["rows"]:
        assert pytest.approx(row["power"], abs=1e-9) == expected[row["address"]]
    assert detail["ledger_aligned"] is True


def test_drift_after_revoke_flags_snapshot_unaligned_not_green(client):
    """撤销后单边漂移：草稿快照须显式 unaligned，投票快照页不得假绿。"""
    h = auth(client)
    code = f"DLG-FU-{int(time.time() * 1000)}"
    assert revoke_ready(client, h, code).status_code == 200

    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-U-{int(time.time() * 1000)}", "council_id": 1, "block_label": "b-drift"},
    ).json()

    # 算力册单边漂移，快照行保持旧值 → 账实分叉
    with dbmod.connect() as conn:
        conn.execute("UPDATE delegates SET voting_power=voting_power+? WHERE address=?", (40.0, "0xBBB2"))
        conn.commit()

    detail = client.get(f"/api/snapshots/{snap['id']}", headers=h).json()
    assert detail["ledger_aligned"] is False

    listed = client.get("/api/snapshots", headers=h).json()
    mine = next(x for x in listed if x["id"] == snap["id"])
    assert mine["ledger_aligned"] is False

    reg = client.get(f"/api/power/delegations/{code}/rollback", headers=h).json()
    assert reg["verified"] is False
    assert reg["rollback_state"] == "drift"


def test_delegation_list_exposes_truthful_rollback_state(client):
    """委托算力页列表行内状态以回退册为准，不靠提示色假装成功。"""
    h = auth(client)
    ok_code = f"DLG-FO-{int(time.time() * 1000)}"
    assert revoke_ready(client, h, ok_code).status_code == 200
    active_code = f"DLG-FA-{int(time.time() * 1000)}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": active_code, "from_address": "0xCCC3", "to_address": "0xDDD4", "amount": 30.0},
    )
    assert r.status_code == 200

    rows = client.get("/api/power/delegations", headers=h).json()
    revoked_row = next(x for x in rows if x["code"] == ok_code)
    active_row = next(x for x in rows if x["code"] == active_code)
    assert revoked_row["rollback_state"] == "rolled_back"
    assert revoked_row["rollback_verified"] is True
    assert active_row["rollback_state"] == "not_rolled_back"
    assert active_row["rollback_verified"] is False

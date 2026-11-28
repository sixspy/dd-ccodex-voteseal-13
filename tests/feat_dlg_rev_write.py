"""voteseal-13 失败测甲（独占测源）：撤销委托必须同事务双边回退算力。

口径：甲路径——撤销在同一事务内完成 接收方减/源地址加 并置 delegations.status=revoked；
任一侧回退失败则整笔可见回滚，委托正式仍 active，双边算力零增，无残留锁。

测试器标记：空桩寅流
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

pytestmark = pytest.mark.空桩寅流


class _ConnProxy:
    """连接代理：拦截 execute 注入故障，其余属性透传真实 sqlite 连接。"""

    def __init__(self, real, on_execute=None):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_on_execute", on_execute)

    def execute(self, sql, params=()):
        hook = object.__getattribute__(self, "_on_execute")
        if hook is not None:
            hook(sql, params)
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_real"), name)

    def __setattr__(self, name, value):
        setattr(self._real, name, value)

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)


def _install_execute_hook(monkeypatch, on_execute):
    # 各服务以 from db import connect 绑定了同一函数，须逐模块重指向
    real_connect = dbmod.connect

    def factory(*args, **kwargs):
        return _ConnProxy(real_connect(*args, **kwargs), on_execute)

    for module in list(sys.modules.values()):
        if module is not None and getattr(module, "connect", None) is real_connect:
            monkeypatch.setattr(module, "connect", factory)


@pytest.fixture()
def client(tmp_path):
    # 每测独立库，杜绝跨用例账实污染
    dbmod.DB_PATH = tmp_path / "feat_dlg_rev_write.db"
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


def make_delegation(client, h, code, src="0xAAA1", dst="0xBBB2", amount=100.0):
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": src, "to_address": dst, "amount": amount},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_revoke_rolls_back_both_sides_and_marks_revoked(client):
    """revoke 后算力未回退——甲路径正例：源加目标减同票，委托正式 revoked。"""
    h = auth(client)
    code = f"DLG-W-{int(time.time() * 1000)}"
    make_delegation(client, h, code)
    src_before = power(client, h, "0xAAA1")
    dst_before = power(client, h, "0xBBB2")

    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "revoked"

    # 双边回退同额同票（源址/目标址差额双栏）
    rollback = body["rollback"]
    assert rollback["from_address"] == "0xAAA1"
    assert rollback["to_address"] == "0xBBB2"
    assert pytest.approx(rollback["src_added"], abs=1e-9) == 100.0
    assert pytest.approx(rollback["dst_deducted"], abs=1e-9) == 100.0

    assert pytest.approx(power(client, h, "0xAAA1"), abs=1e-9) == src_before + 100.0
    assert pytest.approx(power(client, h, "0xBBB2"), abs=1e-9) == dst_before - 100.0

    # 回退册可复核：已撤销且双边账实相符
    reg = client.get(f"/api/power/delegations/{code}/rollback", headers=h)
    assert reg.status_code == 200, reg.text
    reg_body = reg.json()
    assert reg_body["status"] == "revoked"
    assert reg_body["rollback_state"] == "rolled_back"
    assert reg_body["verified"] is True


def test_rollback_failure_aborts_whole_transaction_and_keeps_active(client, monkeypatch):
    """缺一侧则整笔回滚：模拟接收方回减失败，委托正式仍 active，算力零增。"""
    h = auth(client)
    code = f"DLG-WF-{int(time.time() * 1000)}"
    make_delegation(client, h, code)
    src_before = power(client, h, "0xAAA1")
    dst_before = power(client, h, "0xBBB2")

    # app 已在 fixture 内导入，power_svc 等服务模块随之加载并绑定 connect 工厂
    def flaky_execute(sql, params):
        # 只打接收方回减这一笔，源址加回与状态翻牌必须随之整笔回滚
        if "voting_power=voting_power-?" in sql and params and params[0] == 100.0:
            raise RuntimeError("注入：接收方回减失败")

    _install_execute_hook(monkeypatch, flaky_execute)
    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    monkeypatch.undo()

    # 甲路径：整笔可见回滚，返回受控冲突而非 500
    assert r.status_code == 409, r.text
    dlg = client.get("/api/power/delegations", headers=h).json()
    row = next(x for x in dlg if x["code"] == code)
    assert row["status"] == "active"
    assert pytest.approx(power(client, h, "0xAAA1"), abs=1e-9) == src_before
    assert pytest.approx(power(client, h, "0xBBB2"), abs=1e-9) == dst_before

    # 回退册不得假绿：未回退
    reg = client.get(f"/api/power/delegations/{code}/rollback", headers=h).json()
    assert reg["rollback_state"] == "not_rolled_back"
    assert reg["verified"] is False

    # 无残留锁
    locks = client.get("/api/locks", headers=h).json()
    assert not any(lock["resource_key"] == f"delegation:revoke:{code}" for lock in locks)


def test_revoke_is_idempotent_guard_second_call_rejected(client):
    """已撤销委托再次撤销必须 409，双边算力不得二次漂移。"""
    h = auth(client)
    code = f"DLG-WI-{int(time.time() * 1000)}"
    make_delegation(client, h, code)
    assert client.post(f"/api/power/delegations/{code}/revoke", headers=h).status_code == 200
    src_after = power(client, h, "0xAAA1")
    dst_after = power(client, h, "0xBBB2")

    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 409
    assert pytest.approx(power(client, h, "0xAAA1"), abs=1e-9) == src_after
    assert pytest.approx(power(client, h, "0xBBB2"), abs=1e-9) == dst_after


def test_insufficient_dst_power_rejects_before_any_write(client):
    """接收方算力不足以回退：拒写且委托仍 active，账实零改。"""
    h = auth(client)
    code = f"DLG-WN-{int(time.time() * 1000)}"
    make_delegation(client, h, code, src="0xEEE5", dst="0xFFF6", amount=20.0)
    src_before = power(client, h, "0xEEE5")
    dst_before = power(client, h, "0xFFF6")

    # 人为抽空接收方算力，制造回退缺口
    with dbmod.connect() as conn:
        conn.execute("UPDATE delegates SET voting_power=0 WHERE address=?", ("0xFFF6",))
        conn.commit()

    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 409, r.text
    row = next(x for x in client.get("/api/power/delegations", headers=h).json() if x["code"] == code)
    assert row["status"] == "active"
    assert pytest.approx(power(client, h, "0xEEE5"), abs=1e-9) == src_before
    assert pytest.approx(power(client, h, "0xFFF6"), abs=1e-9) == 0.0
    assert dst_before != 0.0  # 确认缺口确实存在，断言有意义


def test_no_double_track_shadow_columns_present(client):
    """锁死甲路径：库内不得出现影子撤销草案/待升正一类双轨结构。"""
    with dbmod.connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(delegations)").fetchall()}
    forbidden = {"shadow_status", "pending_revoke", "revoke_draft", "shadow_amount"}
    assert cols.isdisjoint(forbidden)

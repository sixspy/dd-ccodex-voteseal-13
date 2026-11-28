"""voteseal-13 争用失败测（独占测源）：两路「撤销回退互斥」无锁不得双成。

口径：双会话并发撤销同一委托，仅持锁一方可落库；败方 409 且正式零写入，
锁键 delegation:revoke:{code}，事务结束后不得残留。

测试器标记：空桩寅流
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

pytestmark = pytest.mark.空桩寅流

# 撤销回退互斥取锁的立即事务开启点（backend/power_svc.revoke_delegation）
BEGIN_IMMEDIATE_SQL = "BEGIN IMMEDIATE"


class _ConnProxy:
    """连接代理：拦截 execute 注入确定性争用编排，其余属性透传。"""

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
    real_connect = dbmod.connect

    def factory(*args, **kwargs):
        return _ConnProxy(real_connect(*args, **kwargs), on_execute)

    for module in list(sys.modules.values()):
        if module is not None and getattr(module, "connect", None) is real_connect:
            monkeypatch.setattr(module, "connect", factory)


@pytest.fixture()
def client(tmp_path):
    dbmod.DB_PATH = tmp_path / "feat_dlg_rev_race.db"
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


def test_concurrent_revoke_only_one_side_commits(client, monkeypatch):
    """双会话并发撤销同一委托：一成一败，败方零正式落库。"""
    h1 = auth(client)
    h2 = auth(client)
    assert h1["Authorization"] != h2["Authorization"]  # 确为两个独立会话

    code = f"DLG-R-{int(time.time() * 1000)}"
    src0 = power(client, h1, "0xAAA1")
    dst0 = power(client, h1, "0xBBB2")
    created = client.post(
        "/api/power/delegations",
        headers=h1,
        json={"code": code, "from_address": "0xAAA1", "to_address": "0xBBB2", "amount": 100.0},
    )
    assert created.status_code == 200, created.text

    # 确定性争用编排（单连接 BEGIN IMMEDIATE，写锁覆盖整个双边回退事务）：
    # - 两路在 BEGIN IMMEDIATE 处对齐后同时抢写锁，先得者为胜方；
    # - 胜方持写锁跑完整个回退事务并提交；败方在 IMMEDIATE 处等写锁（busy_timeout）；
    # - 胜方提交后败方取得写锁，委托已是 revoked，必在撤销闸 409，正式零写入。
    barrier = threading.Barrier(2)
    seen: set[int] = set()

    def before_execute(sql, params):
        ident = threading.get_ident()
        if sql.strip() == BEGIN_IMMEDIATE_SQL and ident not in seen:
            seen.add(ident)
            barrier.wait(timeout=10)

    _install_execute_hook(monkeypatch, before_execute)

    results: dict[str, tuple[int, str]] = {}

    def worker(name: str, headers: dict):
        r = client.post(f"/api/power/delegations/{code}/revoke", headers=headers)
        results[name] = (r.status_code, r.text)

    t1 = threading.Thread(target=worker, args=("a", h1))
    t2 = threading.Thread(target=worker, args=("b", h2))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    monkeypatch.undo()

    assert len(seen) == 2, "两路都应到达 BEGIN IMMEDIATE 取锁点"
    statuses = sorted(status for status, _ in results.values())
    assert statuses == [200, 409], results
    loser_text = next(text for status, text in results.values() if status == 409)
    assert "撤销回退互斥" in loser_text or "委托单不可撤销" in loser_text

    # 正式账实：只回退一次，双边各漂一笔而非两笔
    row = next(x for x in client.get("/api/power/delegations", headers=h1).json() if x["code"] == code)
    assert row["status"] == "revoked"
    assert pytest.approx(power(client, h1, "0xAAA1"), abs=1e-9) == src0
    assert pytest.approx(power(client, h1, "0xBBB2"), abs=1e-9) == dst0

    # 撤销审计仅一条，无重复落账
    audits = client.get("/api/audit?limit=500", headers=h1).json()
    revoke_audits = [a for a in audits if a["action"] == "delegation.revoke" and a["target"] == code]
    assert len(revoke_audits) == 1

    locks = client.get("/api/locks", headers=h1).json()
    assert not any(lock["resource_key"] == f"delegation:revoke:{code}" for lock in locks)


def test_revoke_lock_is_always_released_after_completion(client):
    """撤销回退互斥锁在用毕（含正常完成）后必须释放，不得占坑。"""
    h = auth(client)
    code = f"DLG-RL-{int(time.time() * 1000)}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": "0xCCC3", "to_address": "0xDDD4", "amount": 25.0},
    )
    assert r.status_code == 200
    assert client.post(f"/api/power/delegations/{code}/revoke", headers=h).status_code == 200

    locks = client.get("/api/locks", headers=h).json()
    assert not any(lock["resource_key"] == f"delegation:revoke:{code}" for lock in locks)

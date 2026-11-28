#!/usr/bin/env python3
"""race_dlg_revoke：双会话并发撤销同一委托，验证撤销回退互斥。

预期：仅一方 200 落库，另一方在锁处 409（撤销回退互斥），正式只回退一次。
用法：python scripts/race_dlg_revoke.py [base_url]
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8140"


def _req(path, method="GET", token=None, body=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def login():
    _, body = _req("/api/auth/login", "POST", body={"username": "admin", "password": "admin123"})
    return body["token"]


def power(token, address):
    _, rows = _req("/api/power/delegates", token=token)
    return next(d["voting_power"] for d in rows if d["address"] == address)


def main() -> int:
    t1, t2 = login(), login()
    assert t1 != t2, "必须是两个独立会话"
    code = f"DLG-RACE-{int(time.time() * 1000)}-{os.urandom(3).hex()}"
    src0, dst0 = power(t1, "0xCCC3"), power(t1, "0xDDD4")
    status, body = _req(
        "/api/power/delegations", "POST", t1,
        {"code": code, "from_address": "0xCCC3", "to_address": "0xDDD4", "amount": 20.0},
    )
    assert status == 200, f"建委托失败 {status} {body}"

    results = {}
    barrier = threading.Barrier(2)

    def worker(name, token):
        barrier.wait()
        results[name] = _req(f"/api/power/delegations/{code}/revoke", "POST", token)

    th = [threading.Thread(target=worker, args=(n, tk)) for n, tk in (("a", t1), ("b", t2))]
    for x in th:
        x.start()
    for x in th:
        x.join()

    statuses = sorted(s for s, _ in results.values())
    print("并发撤销结果：", {k: v[0] for k, v in results.items()})
    for name, (st, body) in results.items():
        if st == 409:
            print(f"败方 {name} 消息：{body.get('detail')}")
    assert statuses == [200, 409], f"争用口径不符：{statuses}"

    _, delegations = _req("/api/power/delegations", token=t1)
    row = next(d for d in delegations if d["code"] == code)
    assert row["status"] == "revoked"
    assert power(t1, "0xCCC3") == src0, "源址算力应只回加一次"
    assert power(t1, "0xDDD4") == dst0, "目标址算力应只回减一次"
    _, locks = _req("/api/locks", token=t1)
    assert not any(l["resource_key"] == f"delegation:revoke:{code}" for l in locks), "锁不得残留"
    # 败方必须是互斥拒绝（锁处或撤销闸），不得成功落库
    loser_detail = next(b.get("detail", "") for s, b in results.values() if s == 409)
    assert "撤销回退互斥" in loser_detail or "不可撤销" in loser_detail, loser_detail
    print("正式账实：仅回退一次，双边回到", power(t1, "0xCCC3"), power(t1, "0xDDD4"), "，锁已释放")
    print("PASS race_dlg_revoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""pytest 自测：覆盖核账传播、实测约束、两闸放行、更正两阶段与并发。

每个测试函数使用独立临时库；DB_PATH 在 import app 之前注入。
"""

from __future__ import annotations

import os
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest

# 先指定临时库路径，再导入应用
_tmp = tempfile.mkdtemp(prefix="waterhall-test-")
os.environ["DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["POOL_CAPACITY"] = "1000"
os.environ["INITIAL_LEVEL"] = "600"

from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.post("/admin/reset", json={"capacity": 1000, "initial_level": 600})
        yield c


def bf(client, direction, lo, hi=None, measured=None):
    body = {"direction": direction, "amount_lo": lo}
    if hi is not None:
        body["amount_hi"] = hi
    if measured is not None:
        body["measured_after"] = measured
    return client.post("/entries/backfill", json=body)


def test_01_initial_pool(client):
    r = client.get("/pool").json()
    assert r["current_lo"] == r["current_hi"] == 600
    assert r["capacity"] == 1000


def test_02_backfill_interval_and_measurement(client):
    # 回水 [100, 200]：池量变为 [700, 800]
    r = bf(client, "in", 100, 200)
    assert r.status_code == 201, r.text
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (700, 800)

    # 取水 [50, 80]：池量 [620, 750]
    r = bf(client, "out", 50, 80)
    assert r.status_code == 201
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (620, 750)

    # 实测 700 落在 [620, 750]，收敛到确定值
    r = bf(client, "in", 0, 0, measured=700)
    assert r.status_code == 201
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (700, 700)

    # 实测不在可行区间 -> 拒绝，原账照用
    r = bf(client, "out", 10, 10, measured=999)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "ledger_infeasible"
    assert err["conflict"]["reason"] == "measurement"
    # 最早对不上的是新补的这笔（第 4 笔）
    assert err["conflict"]["entry_id"] == 4
    # 原账未变
    assert client.get("/pool").json()["current_lo"] == 700


def test_03_level_range_violation(client):
    # 取水 700 升 -> 区间 [-100, -100]，越过零界
    r = bf(client, "out", 700)
    assert r.status_code == 422
    c = r.json()["error"]["conflict"]
    assert c["reason"] == "level_range"
    assert c["entry_id"] == 1
    assert client.get("/ledger").json()["entries"] == []


def test_04_intake_grant_and_deny(client):
    # 当前确定 600：申请 500 放行
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 500})
    assert r.status_code == 200 and r.json()["granted"] is True
    assert r.json()["current_lo"] == 100

    # 2 闸申请 101：最低池量 100 不够 -> 409，且不入账
    r = client.post("/locks/intake", json={"lock_id": 2, "amount": 101})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "insufficient_water"
    assert r.json()["error"]["shortfall"] == 1
    assert len(client.get("/ledger").json()["entries"]) == 1

    # 申请 100 恰好放行
    r = client.post("/locks/intake", json={"lock_id": 2, "amount": 100})
    assert r.status_code == 200
    assert r.json()["current_lo"] == 0

    # 池量为 0，任何正整数取水都拒绝
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 1})
    assert r.status_code == 409


def test_05_min_level_rule_with_uncertainty(client):
    # 回水 [0, 400] -> 池量 [600, 1000]，最低仍为 600
    bf(client, "in", 0, 400)
    # 申请 601：最低 600 不够
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 601})
    assert r.status_code == 409
    # 申请 600：按最低池量放行；入账后区间 [0, 400]
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 600})
    assert r.status_code == 200
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (0, 400)


def test_06_correction_pending_does_not_affect_ledger(client):
    # 先补一笔取水 [100, 200]
    r = bf(client, "out", 100, 200)
    entry_id = r.json()["entry_id"]
    assert client.get("/pool").json()["current_lo"] == 400

    # 提交一个会导致无解的更正：取水 900（最低 600-900 < 0）
    r = client.post(
        f"/corrections?entry_id={entry_id}",
        json={"direction": "out", "amount_lo": 900},
    )
    assert r.status_code == 201
    cid = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is False
    assert r.json()["precheck_conflict"]["reason"] == "level_range"

    # pending 不影响现账
    assert client.get("/pool").json()["current_lo"] == 400

    # 生效被拒，原账照用
    r = client.post(f"/corrections/{cid}/apply")
    assert r.status_code == 422
    assert client.get("/ledger").json()["entries"][0]["amount_lo"] == 100


def test_07_correction_apply_counts_intervening_intakes(client):
    # 演示轮次补记：回水 [100, 200] -> [700, 800]
    r = bf(client, "in", 100, 200)
    entry_id = r.json()["entry_id"]

    # 复核期间 1 闸先入账取水 200（确定）-> [500, 600]
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 200})
    assert r.status_code == 200

    # 更正原补记为回水 [300, 400]：600+[300,400]-200 => [700, 800]
    r = client.post(
        f"/corrections?entry_id={entry_id}",
        json={"direction": "in", "amount_lo": 300, "amount_hi": 400},
    )
    cid = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is True
    r = client.post(f"/corrections/{cid}/apply")
    assert r.status_code == 200
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (700, 800)

    # 再更正为回水 350 单点：第一笔后 950（<=容量），再减 200 => 750，可行
    r = client.post(
        f"/corrections?entry_id={entry_id}",
        json={"direction": "in", "amount_lo": 350},
    )
    cid2 = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is True
    r = client.post(f"/corrections/{cid2}/apply")
    assert r.status_code == 200
    assert r.json()["current_lo"] == r.json()["current_hi"] == 750

    # 再更到 401：第一笔后 1001 超容量，预检与生效均失败
    r = client.post(
        f"/corrections?entry_id={entry_id}",
        json={"direction": "in", "amount_lo": 401},
    )
    cid3 = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is False
    r = client.post(f"/corrections/{cid3}/apply")
    assert r.status_code == 422
    assert client.get("/pool").json()["current_lo"] == 750  # 原账照用


def test_08_correction_target_rules(client):
    r = client.post("/locks/intake", json={"lock_id": 2, "amount": 50})
    intake_id = r.json()["entry_id"]

    # 不能更正船闸取水
    r = client.post(
        f"/corrections?entry_id={intake_id}",
        json={"direction": "out", "amount_lo": 1},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "correction_target_invalid"

    # 不存在的流水
    r = client.post(
        "/corrections?entry_id=999",
        json={"direction": "out", "amount_lo": 1},
    )
    assert r.status_code == 404

    # 撤销更正单
    r = bf(client, "in", 10)
    eid = r.json()["entry_id"]
    r = client.post(
        f"/corrections?entry_id={eid}",
        json={"direction": "in", "amount_lo": 20},
    )
    cid = r.json()["correction_id"]
    assert client.post(f"/corrections/{cid}/cancel").status_code == 200
    r = client.post(f"/corrections/{cid}/apply")
    assert r.status_code == 409
    assert client.get("/corrections?status=pending").json()["corrections"] == []


def test_09_reconcile_report_and_earliest_conflict(client):
    bf(client, "in", 100, 200)          # #1 [700,800]
    bf(client, "out", 50, 80)           # #2 [620,750]
    r = bf(client, "out", 1000)         # #3 必无解
    assert r.status_code == 422
    # 直接看完整报告接口（现账仍有解）
    rep = client.get("/reconcile").json()
    assert rep["ok"] is True
    assert [s["entry_id"] for s in rep["steps"]] == [1, 2]
    assert rep["steps"][-1]["after_lo"] == 620

    # 用更正制造中间冲突：把 #1 改成回水 900 单点 -> 1500 超容量
    r = client.post(
        "/corrections?entry_id=1",
        json={"direction": "in", "amount_lo": 900},
    )
    cid = r.json()["correction_id"]
    r = client.post(f"/corrections/{cid}/apply")
    assert r.status_code == 422
    c = r.json()["error"]["conflict"]
    assert c["entry_id"] == 1 and c["reason"] == "level_range"


def test_10_concurrent_intakes_no_oversell(client):
    # 池量 600，两闸同时各申请 400：只能有一笔成功
    def call(lock_id):
        c = TestClient(app)
        return c.post("/locks/intake", json={"lock_id": lock_id,
                                             "amount": 400}).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(call, [1, 2, 1, 2, 1, 2, 1, 2]))
    assert codes.count(200) == 1
    assert codes.count(409) == 7
    # 账上只有一笔 400
    entries = client.get("/ledger").json()["entries"]
    assert len(entries) == 1 and entries[0]["amount_lo"] == 400
    assert client.get("/pool").json()["current_lo"] == 200


def test_11_validation_errors(client):
    # 闭区间倒挂
    r = client.post("/entries/backfill",
                    json={"direction": "in", "amount_lo": 10, "amount_hi": 5})
    assert r.status_code == 422
    # 非正取水
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 0})
    assert r.status_code == 422
    # 非法闸号
    r = client.post("/locks/intake", json={"lock_id": 3, "amount": 1})
    assert r.status_code == 422
    # 实测超容量
    r = bf(client, "in", 0, 0, measured=1001)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "measurement_out_of_range"

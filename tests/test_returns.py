"""回水核销自测：归属可行集（合流分法）、单闸核销、核销退回、排空确认。

覆盖需求点：
- 按流水先后核销已放行取水，每升只核销一次，每笔后两闸待回水非负；
- 合流保留所有可行分法，后续单闸回水与此前流水对得上（会收窄可行集）；
- 核销成功记不可更正的回水流水，下次取水按新池量办理；
- 归属无解 / 核账不通过时原账与待回水照旧；
- 既有放行记录计入，普通补记不核销；重开演示清空本轮核销；
- 旧库（ledger CHECK 不含 'return'）打开时自动迁移，数据保留。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile

import pytest

# 与 tests/test_api.py 共用同一个临时库路径（后导入者不覆盖已设值）
_tmp = tempfile.mkdtemp(prefix="waterhall-test-")
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
os.environ.setdefault("POOL_CAPACITY", "1000")
os.environ.setdefault("INITIAL_LEVEL", "600")

from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.post("/admin/reset", json={"capacity": 1000, "initial_level": 600})
        yield c


def intake(client, lock_id, amount):
    return client.post("/locks/intake", json={"lock_id": lock_id, "amount": amount})


def writeoff(client, mode, total, lock_id=None):
    body = {"mode": mode, "total": total}
    if lock_id is not None:
        body["lock_id"] = lock_id
    return client.post("/returns/writeoff", json=body)


def pending(client):
    return client.get("/returns/pending").json()


def test_01_single_writeoff_exact_attribution(client):
    # 两闸各放行一笔：待回水 1 闸 500、2 闸 100（都是确定值）
    assert intake(client, 1, 500).status_code == 200
    assert intake(client, 2, 100).status_code == 200
    p = pending(client)
    assert (p["lock1"]["min"], p["lock1"]["max"]) == (500, 500)
    assert (p["lock2"]["min"], p["lock2"]["max"]) == (100, 100)
    assert p["total_pending"] == 600

    # 1 闸单独回水 200：归属确定，池量从 0 回到 200
    r = writeoff(client, "single", 200, lock_id=1)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["entry_id"] == 3
    assert body["alloc_lock1"] == {"lo": 200, "hi": 200}
    assert body["alloc_lock2"] == {"lo": 0, "hi": 0}
    assert (body["pending"]["lock1"]["min"], body["pending"]["lock1"]["max"]) == (
        300,
        300,
    )
    assert body["current_lo"] == body["current_hi"] == 200

    # 回水流水入账且不可更正
    entries = client.get("/ledger").json()["entries"]
    assert entries[-1]["kind"] == "return"
    assert entries[-1]["direction"] == "in"
    assert entries[-1]["amount_lo"] == entries[-1]["amount_hi"] == 200
    r = client.post("/corrections?entry_id=3", json={"direction": "in", "amount_lo": 1})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "correction_target_invalid"


def test_02_combined_keeps_all_feasible_splits(client):
    intake(client, 1, 500)
    intake(client, 2, 100)
    # 合流 150：1 闸分摊 [50,150]，2 闸分摊 [0,100]，两种边界都可行
    r = writeoff(client, "combined", 150)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["alloc_lock1"] == {"lo": 50, "hi": 150}
    assert body["alloc_lock2"] == {"lo": 0, "hi": 100}
    p = body["pending"]
    # 待回水：1 闸 [350,450]，2 闸 [0,100]，合计确定 450
    assert (p["lock1"]["min"], p["lock1"]["max"]) == (350, 450)
    assert (p["lock2"]["min"], p["lock2"]["max"]) == (0, 100)
    assert p["total_pending"] == 450
    assert p["lock1"]["drained"] is False and p["lock2"]["drained"] is False


def test_03_later_single_writeoff_narrows_and_must_match_history(client):
    intake(client, 1, 500)
    intake(client, 2, 100)
    writeoff(client, "combined", 150)  # 1 闸待回水 [350,450]

    # 1 闸单独回水 400：只有“合流时 1 闸分摊 <= 100”的分法对得上，
    # 可行集收窄为 1 闸 [0,50]、2 闸 [0,50]，合计 50
    r = writeoff(client, "single", 400, lock_id=1)
    assert r.status_code == 201, r.text
    p = r.json()["pending"]
    assert (p["lock1"]["min"], p["lock1"]["max"]) == (0, 50)
    assert (p["lock2"]["min"], p["lock2"]["max"]) == (0, 50)
    assert p["total_pending"] == 50

    # 再报 1 闸单独回水 51：超过可行上界 50，归属无解 -> 退回
    r = writeoff(client, "single", 51, lock_id=1)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "return_attribution_infeasible"
    assert err["pending"]["lock1"]["max"] == 50
    # 原账与待回水照旧
    assert pending(client)["total_pending"] == 50
    assert len(client.get("/ledger").json()["entries"]) == 4

    # 2 闸单独回水 50 可行（要求合流时 2 闸分摊 >= 100 的分法）
    r = writeoff(client, "single", 50, lock_id=2)
    assert r.status_code == 201
    p = r.json()["pending"]
    assert p["lock2"]["max"] == 0 and p["lock2"]["drained"] is True
    assert p["total_pending"] == 0
    # 两闸都确定排空
    assert p["lock1"]["drained"] is True


def test_04_combined_chain_and_drained_confirmation(client):
    intake(client, 1, 100)
    intake(client, 2, 100)
    # 合流 100：1 闸待回水 [0,100]，无法确认哪闸已排空
    r = writeoff(client, "combined", 100)
    p = r.json()["pending"]
    assert (p["lock1"]["min"], p["lock1"]["max"]) == (0, 100)
    assert p["lock1"]["drained"] is False
    assert p["lock2"]["drained"] is False
    # 2 闸单独回水 100：唯一能与历史对上的分法是合流全归 1 闸，
    # 此后两闸都确定排空
    r = writeoff(client, "single", 100, lock_id=2)
    assert r.status_code == 201
    p = r.json()["pending"]
    assert p["lock1"]["drained"] is True
    assert p["lock2"]["drained"] is True
    assert p["total_pending"] == 0


def test_05_writeoff_rejections_leave_state_unchanged(client):
    intake(client, 1, 100)
    # 每升只能核销一次：超出该闸待回水的单闸回水 -> 退回
    r = writeoff(client, "single", 101, lock_id=1)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "return_attribution_infeasible"
    # 2 闸从未取水，待回水为 0 -> 退回
    r = writeoff(client, "single", 1, lock_id=2)
    assert r.status_code == 422
    # 合流总量超过两闸待回水合计 -> 退回
    r = writeoff(client, "combined", 101)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["pending"]["total_pending"] == 100
    # 原账与待回水照旧：无回水流水入账
    assert client.get("/returns").json()["writeoffs"] == []
    assert len(client.get("/ledger").json()["entries"]) == 1
    assert pending(client)["total_pending"] == 100


def test_06_writeoff_respects_ledger_order(client):
    # 先核销后取水不行：核销只能冲减此前已放行的取水
    r = writeoff(client, "single", 50, lock_id=1)
    assert r.status_code == 422
    intake(client, 1, 100)
    assert writeoff(client, "single", 100, lock_id=1).status_code == 201
    # 全部核销后再取 100，又可再核销 100（按流水先后）
    intake(client, 1, 100)
    assert writeoff(client, "single", 100, lock_id=1).status_code == 201
    assert pending(client)["total_pending"] == 0


def test_07_backfill_not_written_off_and_existing_intakes_count(client):
    # 普通补记取水不产生待回水（普通补记不核销）
    r = client.post("/entries/backfill", json={"direction": "out", "amount_lo": 100})
    assert r.status_code == 201
    assert pending(client)["total_pending"] == 0
    r = writeoff(client, "combined", 1)
    assert r.status_code == 422
    # 放行记录计入待回水
    intake(client, 2, 60)
    p = pending(client)
    assert (p["lock2"]["min"], p["lock2"]["max"]) == (60, 60)


def test_08_next_intake_uses_new_pool_level(client):
    intake(client, 1, 500)  # 池量 600 -> 100
    # 不放回水时 2 闸取 600 不够
    r = intake(client, 2, 600)
    assert r.status_code == 409
    # 1 闸回水 500 核销成功 -> 池量回到 600，下次取水按新池量办理
    assert writeoff(client, "single", 500, lock_id=1).status_code == 201
    r = intake(client, 2, 600)
    assert r.status_code == 200
    assert r.json()["current_lo"] == 0


def test_09_writeoff_failing_pool_reconciliation_rolls_back(client):
    # 池量 [0,400]（回水补记 [0,400] 后 1 闸取 600），再补回水 400
    # 使池量确定为 [400,800]；此时核销 600 会到 [1000,1400] 超容量
    client.post(
        "/entries/backfill", json={"direction": "in", "amount_lo": 0, "amount_hi": 400}
    )
    intake(client, 1, 600)
    client.post("/entries/backfill", json={"direction": "in", "amount_lo": 400})
    assert client.get("/pool").json()["current_hi"] == 800
    r = writeoff(client, "single", 600, lock_id=1)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "ledger_infeasible"
    assert err["conflict"]["reason"] == "level_range"
    # 归属可行但核账不通过：原账与待回水照旧
    assert pending(client)["total_pending"] == 600
    assert client.get("/returns").json()["writeoffs"] == []
    assert len(client.get("/ledger").json()["entries"]) == 3


def test_10_reset_clears_writeoffs(client):
    intake(client, 1, 100)
    writeoff(client, "combined", 40)
    assert len(client.get("/returns").json()["writeoffs"]) == 1
    client.post("/admin/reset", json={"capacity": 1000, "initial_level": 600})
    assert client.get("/returns").json()["writeoffs"] == []
    p = pending(client)
    assert p["total_pending"] == 0
    assert p["lock1"]["drained"] is True and p["lock2"]["drained"] is True


def test_11_writeoff_validation(client):
    intake(client, 1, 100)
    # 总量必须为正整数
    assert writeoff(client, "single", 0, lock_id=1).status_code == 422
    assert writeoff(client, "combined", -5).status_code == 422
    # 单闸回水必须注明闸号
    assert writeoff(client, "single", 10).status_code == 422
    # 合流不应填写闸号
    assert writeoff(client, "combined", 10, lock_id=1).status_code == 422
    # 非法闸号 / 非法模式
    assert writeoff(client, "single", 10, lock_id=3).status_code == 422
    r = client.post("/returns/writeoff", json={"mode": "mixed", "total": 10})
    assert r.status_code == 422
    # 全部校验失败都不入账
    assert client.get("/returns").json()["writeoffs"] == []


def test_12_returns_listing_shows_per_entry_ranges(client):
    intake(client, 1, 500)
    intake(client, 2, 100)
    writeoff(client, "combined", 150)
    writeoff(client, "single", 400, lock_id=1)
    items = client.get("/returns").json()["writeoffs"]
    assert len(items) == 2
    assert items[0]["mode"] == "combined"
    assert items[0]["alloc_lock1"] == {"lo": 50, "hi": 150}
    assert (items[0]["after"]["lock1"]["min"], items[0]["after"]["lock1"]["max"]) == (
        350,
        450,
    )
    assert items[1]["mode"] == "single" and items[1]["lock_id"] == 1
    assert items[1]["after"]["total_pending"] == 50


def test_13_old_database_migrated_in_place(tmp_path):
    """沿用旧库：ledger CHECK 不含 'return' 的旧库打开时自动迁移。"""
    from app.db import Database

    db_file = tmp_path / "old.db"
    conn = sqlite3.connect(db_file)
    conn.executescript("""
    CREATE TABLE meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        capacity INTEGER NOT NULL,
        initial_level INTEGER NOT NULL
    );
    CREATE TABLE ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK (kind IN ('backfill', 'intake')),
        direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
        amount_lo INTEGER NOT NULL,
        amount_hi INTEGER NOT NULL,
        measured_after INTEGER,
        lock_id INTEGER,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id INTEGER NOT NULL REFERENCES ledger(id),
        direction TEXT NOT NULL,
        amount_lo INTEGER NOT NULL,
        amount_hi INTEGER NOT NULL,
        measured_after INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        conflict_json TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        applied_at TEXT
    );
    INSERT INTO meta VALUES (1, 1000, 600);
    INSERT INTO ledger(kind, direction, amount_lo, amount_hi, lock_id)
        VALUES ('intake', 'out', 200, 200, 1);
    INSERT INTO corrections(entry_id, direction, amount_lo, amount_hi)
        VALUES (1, 'out', 200, 200);
    """)
    conn.commit()
    conn.close()

    db = Database(str(db_file))
    # 旧数据保留：既有放行记录计入待回水
    assert db.get_meta() == {"capacity": 1000, "initial_level": 600}
    entries = db.list_entries()
    assert len(entries) == 1 and entries[0]["kind"] == "intake"
    assert len(db.list_corrections()) == 1
    # 新 schema 生效：回水流水与核销单可同一事务落库
    eid, wid = db.add_return_with_writeoff("single", 1, 50)
    assert wid == 1
    assert db.get_entry(eid)["kind"] == "return"
    assert db.list_return_writeoffs()[0]["entry_id"] == eid
    # 自增 id 连续（旧行 id=1，新行 id=2）
    assert eid == 2
    db.conn.close()


def test_14_segment_model_matches_brute_force():
    """线段可行集 vs 暴力枚举：随机事件序列下两者逐步一致。

    直接验证“合流保留所有可行分法、后续单闸回水与历史对得上”：
    暴力模型显式枚举所有可行 (pending1, pending2) 状态，线段模型
    用 (total, lo, hi) 闭式转移，两者在每步事件后必须等价。
    """
    import random

    from app.returns import (
        PendingState,
        alloc_ranges,
        apply_intake,
        apply_writeoff,
        initial_state,
    )

    def bf_intake(states, lock_id, amount):
        if lock_id == 1:
            return {(p1 + amount, p2) for p1, p2 in states}
        return {(p1, p2 + amount) for p1, p2 in states}

    def bf_writeoff(states, mode, lock_id, total):
        """返回 (核销后状态集, 每笔可行转移中归属 1 闸的升数集合)。"""
        out = set()
        alloc1 = set()
        for p1, p2 in states:
            if mode == "single" and lock_id == 1 and p1 >= total:
                out.add((p1 - total, p2))
                alloc1.add(total)
            elif mode == "single" and lock_id == 2 and p2 >= total:
                out.add((p1, p2 - total))
                alloc1.add(0)
            elif mode == "combined":
                for x in range(total + 1):
                    if x <= p1 and total - x <= p2:
                        out.add((p1 - x, p2 - (total - x)))
                        alloc1.add(x)
        return out, alloc1

    def to_set(seg: PendingState):
        return {(p1, seg.total - p1) for p1 in range(seg.lo, seg.hi + 1)}

    rng = random.Random(20261202)
    for _ in range(300):
        seg = initial_state()
        states = {(0, 0)}
        for _ in range(rng.randint(1, 25)):
            kind = rng.choice(["intake", "intake", "writeoff", "writeoff"])
            if kind == "intake":
                lock_id = rng.choice([1, 2])
                amount = rng.randint(1, 60)
                seg = apply_intake(seg, lock_id, amount)
                states = bf_intake(states, lock_id, amount)
            else:
                mode = rng.choice(["single", "combined"])
                lock_id = rng.choice([1, 2]) if mode == "single" else None
                total = rng.randint(1, 80)
                nxt = apply_writeoff(seg, mode, lock_id, total)
                nxt_states, alloc1 = bf_writeoff(states, mode, lock_id, total)
                # 可行性判定一致：线段返回 None 当且仅当暴力集为空
                assert (nxt is None) == (not nxt_states)
                if nxt is None:
                    continue  # 退回：状态照旧
                # 本笔归属范围与暴力枚举的所有可行分法一致
                a1, a2 = alloc_ranges(seg, mode, lock_id, total)
                assert (a1[0], a1[1]) == (min(alloc1), max(alloc1))
                assert (a2[0], a2[1]) == (total - max(alloc1), total - min(alloc1))
                seg = nxt
                states = nxt_states
                # 核销后两闸待回水均非负
                assert all(p1 >= 0 and p2 >= 0 for p1, p2 in states)
            assert to_set(seg) == states
        # 线段表示的 min/max 与暴力集一致
        p1s = {p1 for p1, _ in states}
        p2s = {p2 for _, p2 in states}
        assert (seg.lo, seg.hi) == (min(p1s), max(p1s))
        assert seg.lock2_range() == (min(p2s), max(p2s))

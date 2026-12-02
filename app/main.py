"""水运馆双闸蓄水池取水放行 API。

启动配置（环境变量，均有默认值）：
- DB_PATH：SQLite 文件路径，默认 /data/waterhall.db
- POOL_CAPACITY：池容量（整数升），默认 1000
- INITIAL_LEVEL：初始水量（整数升），默认 600
仅在库中尚无配置时写入；演示重置走 POST /admin/reset。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .db import Database, db_path_from_env
from .schemas import (
    BackfillRequest,
    CorrectionRequest,
    IntakeRequest,
    ResetRequest,
    ReturnWriteoffRequest,
)
from .service import ServiceError, WaterService


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw is not None else default


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(db_path_from_env())
    capacity = _env_int("POOL_CAPACITY", 1000)
    initial = _env_int("INITIAL_LEVEL", 600)
    if initial > capacity:
        raise RuntimeError("INITIAL_LEVEL 不能大于 POOL_CAPACITY")
    db.ensure_meta(capacity, initial)
    app.state.db = db
    app.state.service = WaterService(db)
    yield


app = FastAPI(
    title="水运馆双闸蓄水池取水放行 API",
    version="1.1.0",
    description=(
        "两座模型船闸共用一个蓄水池。补记取/回水按整数升闭区间入账，"
        "可附操作后实测池量；核账要求从初始水量起存在同一条变化过程，"
        "满足每笔区间与实测且池量始终在 [0, 容量]。船闸取水仅当当前"
        "可能的最低池量够用时放行并同步入账。两闸合用一根回水管，"
        "水表只记总量：回水核销按流水先后冲减已放行取水的待回水量，"
        "合流时保留所有可行归属分法，核销成功即记一笔不可更正的回水流水。"
    ),
    lifespan=lifespan,
)


def service(request: Request) -> WaterService:
    return request.app.state.service


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, exc: ServiceError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                **exc.extra,
            }
        },
    )


@app.get("/", tags=["meta"])
def root(request: Request):
    s = service(request)
    meta = s.pool_range()
    return {
        "service": "waterhall-lock-pool",
        "docs": "/docs",
        **meta,
    }


@app.get("/config", tags=["meta"])
def get_config(request: Request):
    return service(request).pool_range()


@app.post("/admin/reset", tags=["meta"])
def reset(request: Request, body: ResetRequest):
    """演示用：清空全部流水、更正单与本轮核销，重设容量和初始水量。"""
    request.app.state.db.reset(body.capacity, body.initial_level)
    return {
        "reset": True,
        "capacity": body.capacity,
        "initial_level": body.initial_level,
    }


@app.get("/pool", tags=["query"])
def get_pool(request: Request):
    """查当前池量范围；只用已生效的账（pending 更正不参与）。"""
    return service(request).pool_range()


@app.get("/ledger", tags=["query"])
def get_ledger(request: Request):
    """已生效流水及每笔之后的可行池量区间。"""
    return service(request).ledger()


@app.get("/reconcile", tags=["query"])
def get_reconcile(request: Request):
    """完整核账报告：逐笔传播过程与（若有）最早冲突。"""
    return service(request).reconcile_report()


@app.post("/entries/backfill", tags=["write"], status_code=201)
def post_backfill(request: Request, body: BackfillRequest):
    """补记一笔取水/回水（整数升闭区间，可附实测池量）。

    无解则拒绝入账，并指出最早对不上的一笔，原账照用。
    """
    return service(request).add_backfill(
        body.direction, body.amount_lo, body.amount_hi, body.measured_after
    )


@app.post("/locks/intake", tags=["write"])
def post_intake(request: Request, body: IntakeRequest):
    """船闸申请取水：最低池量够用才放行，并同步记一笔确定取水。"""
    return service(request).request_intake(body.lock_id, body.amount)


@app.post("/returns/writeoff", tags=["return"], status_code=201)
def post_return_writeoff(request: Request, body: ReturnWriteoffRequest):
    """回水核销：值班员填报水表总量（正整数升），注明单闸回水或两闸合流。

    按流水先后核销已放行取水的待回水量，每升只核销一次，核销后两闸
    待回水量都须非负；合流时保留所有可行归属分法。核销成功即把总量
    记成一笔不可更正的回水流水（kind=return），下次取水按新池量办理。
    归属无解或全账核不通时，原账与待回水量照旧。
    """
    return service(request).request_return_writeoff(
        body.mode, body.lock_id, body.total
    )


@app.get("/returns/pending", tags=["return"])
def get_pending_returns(request: Request):
    """每闸待回水的最小/最大升数；max=0 表示该闸确定已排空。"""
    return service(request).pending_returns()


@app.get("/returns", tags=["return"])
def get_return_writeoffs(request: Request):
    """全部核销事件：归属可行范围及每笔之后两闸的待回水区间。"""
    return service(request).list_writeoffs()


@app.post("/corrections", tags=["correction"], status_code=201)
def post_correction(request: Request, body: CorrectionRequest,
                    entry_id: int = Query(..., description="要更正的补记流水 id")):
    """提交更正（pending，不影响现账）；返回预检结果。"""
    return service(request).submit_correction(
        entry_id, body.direction, body.amount_lo, body.amount_hi,
        body.measured_after,
    )


@app.post("/corrections/{correction_id}/apply", tags=["correction"])
def apply_correction(request: Request, correction_id: int):
    """更正生效：按最新已生效账（含先入账的取水）重算，有解才覆盖原笔。"""
    return service(request).apply_correction(correction_id)


@app.post("/corrections/{correction_id}/cancel", tags=["correction"])
def cancel_correction(request: Request, correction_id: int):
    return service(request).cancel_correction(correction_id)


@app.get("/corrections", tags=["correction"])
def get_corrections(
    request: Request,
    status: str | None = Query(
        default=None, pattern="^(pending|applied|cancelled)$"
    ),
):
    return service(request).list_corrections(status)

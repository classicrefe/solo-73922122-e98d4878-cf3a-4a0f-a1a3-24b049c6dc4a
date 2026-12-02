"""Pydantic 请求/响应模型（整数升数，闭区间）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class BackfillRequest(BaseModel):
    direction: Literal["in", "out"] = Field(
        description="in=回水（向蓄水池注水），out=取水（从蓄水池放水）"
    )
    amount_lo: int = Field(ge=0, description="取/回水量下界（整数升，闭区间）")
    amount_hi: int | None = Field(
        default=None, ge=0, description="取/回水量上界；缺省等于 amount_lo"
    )
    measured_after: int | None = Field(
        default=None, ge=0, description="可选：操作后实测池量（整数升）"
    )

    @model_validator(mode="after")
    def _check_interval(self) -> BackfillRequest:
        hi = self.amount_lo if self.amount_hi is None else self.amount_hi
        if hi < self.amount_lo:
            raise ValueError("amount_hi 不能小于 amount_lo")
        object.__setattr__(self, "amount_hi", hi)
        return self


class IntakeRequest(BaseModel):
    lock_id: Literal[1, 2] = Field(description="申请取水的船闸：1 或 2")
    amount: int = Field(gt=0, description="所需整数升数，必须为正数")


class ReturnWriteoffRequest(BaseModel):
    """回水核销：值班员填报水表总量（正整数升），注明单闸回水或两闸合流。"""

    mode: Literal["single", "combined"] = Field(
        description="single=某一闸单独回水；combined=两闸合流（水表只记总量）"
    )
    lock_id: Literal[1, 2] | None = Field(
        default=None,
        description="single 模式必填：单独回水的闸（1 或 2）；combined 模式须留空",
    )
    total: int = Field(gt=0, description="回水总量（正整数升，水表读数）")

    @model_validator(mode="after")
    def _check_lock(self) -> ReturnWriteoffRequest:
        if self.mode == "single" and self.lock_id is None:
            raise ValueError("单闸回水（single）必须注明 lock_id：1 或 2")
        if self.mode == "combined" and self.lock_id is not None:
            raise ValueError("两闸合流（combined）不应填写 lock_id")
        return self


class CorrectionRequest(BaseModel):
    direction: Literal["in", "out"]
    amount_lo: int = Field(ge=0)
    amount_hi: int | None = Field(default=None, ge=0)
    measured_after: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check_interval(self) -> CorrectionRequest:
        hi = self.amount_lo if self.amount_hi is None else self.amount_hi
        if hi < self.amount_lo:
            raise ValueError("amount_hi 不能小于 amount_lo")
        object.__setattr__(self, "amount_hi", hi)
        return self


class ResetRequest(BaseModel):
    capacity: int = Field(gt=0, description="池容量（整数升）")
    initial_level: int = Field(ge=0, description="初始水量（整数升）")

    @model_validator(mode="after")
    def _check_level(self) -> ResetRequest:
        if self.initial_level > self.capacity:
            raise ValueError("初始水量不能超过池容量")
        return self

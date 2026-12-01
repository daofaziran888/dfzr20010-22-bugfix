"""赛程同步确认与时间线检录流程接口。

固定路径优先于通用资源路由注册，避免 /api/{module} 动态段抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.schedule_sync import sync_service
from app.services.timeline import TimelineService
from app.store import store

router = APIRouter(prefix="/api", tags=["赛程同步与检录"])


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class VerificationPayload(_Strict):
    operator: str = Field(min_length=1, alias="操作员")
    athletes: list[str] = Field(min_length=1, alias="选手")
    source: str | None = Field(default=None, alias="来源")


class OpenRequestPayload(_Strict):
    applicant: str = Field(min_length=1, alias="申请人")


class OpenPayload(_Strict):
    operator: str = Field(min_length=1, alias="操作员")


class CheckinPayload(_Strict):
    athlete: str = Field(min_length=1, alias="选手")
    operator: str = Field(min_length=1, alias="操作员")


def _require_node(node_id: int) -> dict[str, Any]:
    node = store.find("timeline", node_id)
    if node is None:
        raise HTTPException(404, f"时间节点 {node_id} 不存在或已归档")
    return node


# ----------------------------------------------------------------------
# 赛程同步确认：查回与续办
# ----------------------------------------------------------------------
@router.get("/schedule-sync/slots/{slot_id}")
def sync_for_slot(slot_id: int) -> dict[str, Any]:
    """查回某场次的赛程同步确认，证明时间线已收到更新或存在可续办记录。"""
    records = sync_service.list_for_slot(slot_id)
    if not records:
        raise HTTPException(404, f"场次 {slot_id} 暂无赛程同步确认")
    pending = [r for r in records if r.get("同步状态") == "待确认"]
    return {
        "场次编号": slot_id,
        "同步确认": records,
        "是否已送达时间线": not pending,
        "可续办": bool(pending),
    }


@router.post("/schedule-sync/resume")
def resume_sync() -> dict[str, Any]:
    """时间线恢复后续办所有留存（待确认）的赛程同步确认。"""
    resumed = sync_service.resume_pending()
    return {"续办条数": len(resumed), "续办结果": resumed}


# ----------------------------------------------------------------------
# 时间线检录流程：验件补录 → 申请开检 → 开办检录 → 办理检录/进场
# ----------------------------------------------------------------------
@router.post("/timeline/{node_id}/verification")
def backfill_verification(node_id: int, payload: VerificationPayload) -> dict[str, Any]:
    _require_node(node_id)
    node, message = TimelineService().backfill_verification(
        node_id, payload.operator, payload.athletes,
        payload.source or "现场签单补录",
    )
    return {"ok": node is not None, "message": message, "entry": node}


@router.post("/timeline/{node_id}/open-request")
def request_open(node_id: int, payload: OpenRequestPayload) -> dict[str, Any]:
    _require_node(node_id)
    node, message = TimelineService().request_open_checkin(node_id, payload.applicant)
    return {"ok": node is not None, "message": message, "entry": node}


@router.post("/timeline/{node_id}/open")
def open_checkin(node_id: int, payload: OpenPayload) -> dict[str, Any]:
    _require_node(node_id)
    node, message = TimelineService().open_checkin(node_id, payload.operator)
    if node is None:
        raise HTTPException(409, message)
    return {"ok": True, "message": message, "entry": node}


@router.post("/timeline/{node_id}/checkin")
def checkin(node_id: int, payload: CheckinPayload) -> dict[str, Any]:
    _require_node(node_id)
    node, message = TimelineService().checkin_athlete(
        node_id, payload.athlete, payload.operator
    )
    if node is None:
        raise HTTPException(409, message)
    return {"ok": True, "message": message, "entry": node}


@router.get("/timeline/admission/eligible")
def admission_eligible() -> dict[str, Any]:
    """当前允许进场的节点：已确认且检录队列已开办。"""
    nodes = TimelineService().admission_nodes()
    return {"允许进场节点": [n["id"] for n in nodes], "节点明细": nodes}

"""赛程同步确认领域服务。

场次发布成功后，发布入口与赛程时间线之间需要一份「可查回、可续办」的同步确认：

* 发布与同步确认在同一数据库事务内落库，杜绝「入口返回已确认、时间线却没更新」；
* 每份同步确认带幂等键（场次编号 + 发布序号），重放同一份发布确认不会多开节点；
* 同步只推动与所发布场次对应、且仍需确认（草稿/待确认）的时间线节点，
  已人工确认的节点不退回，其他组的同名检录节点不受影响；
* 时间线不可用（重启等）时同步确认先以「待确认」留存，恢复后续办，不重复建节点。
"""
from __future__ import annotations

import os
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

MODULE = "schedule_sync"

# 仍需时间线确认、可被赛程同步接续推动的节点状态。
NODE_STATES_NEEDING_CONFIRMATION = ("草稿", "待确认")


class ScheduleSyncService(BaseModuleService):
    MODULE = MODULE
    ENTITY = "赛程同步确认"
    OPERATION_TERM = "赛程同步"
    LIST_FIELDS = ["场次编号", "所属赛项", "幂等键", "同步状态", "目标节点", "备注说明"]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["待确认", "已确认", "无待办"]
    ACTION_RULES: dict[str, str] = {}

    # ------------------------------------------------------------------
    # 发布入口调用：登记同步确认并（在时间线可用时）立即接续时间线节点
    # ------------------------------------------------------------------
    def record_publish(self, slot: dict[str, Any]) -> dict[str, Any]:
        """在发布事务内登记一条幂等的赛程同步确认，并尝试接续时间线。

        环境变量 SCHEDULE_SYNC_HOLD=1 时模拟时间线暂不可用（重启窗口），
        同步确认先留存为「待确认」，由 resume_pending 续办。
        """
        slot_id = int(slot["id"])
        publish_seq = int(slot.get("发布序号") or 1)
        idem_key = f"slot-{slot_id}#pub-{publish_seq}"

        with store.edit(MODULE):
            records = store.rows(MODULE)
            sync = next((r for r in records if r.get("幂等键") == idem_key), None)
            if sync is None:
                sync = {
                    "id": max((int(r.get("id", 0)) for r in records), default=0) + 1,
                    "场次编号": slot_id,
                    "所属赛项": slot.get("所属赛项", ""),
                    "幂等键": idem_key,
                    "发布序号": publish_seq,
                    "同步状态": "待确认",
                    "目标节点": [],
                    "已推动节点": [],
                    "跳过节点": [],
                    "备注说明": "",
                }
                records.append(sync)

            held = os.environ.get("SCHEDULE_SYNC_HOLD", "").strip() in ("1", "true", "TRUE")
            if not held:
                self._apply_to_timeline(sync)
            else:
                sync["同步状态"] = "待确认"
                sync["备注说明"] = "时间线暂不可用，同步确认留存待续办"
            return sync

    # ------------------------------------------------------------------
    # 把一份同步确认接续到时间线；可安全重放
    # ------------------------------------------------------------------
    def _apply_to_timeline(self, sync: dict[str, Any]) -> dict[str, Any]:
        slot_id = int(sync["场次编号"])
        event_name = (sync.get("所属赛项") or "").strip()

        target_ids: list[int] = []
        moved: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        with store.edit("timeline"):
            for node in store.rows("timeline"):
                if not self._node_belongs_to_slot(node, slot_id, event_name):
                    continue
                target_ids.append(int(node["id"]))
                node_status = node.get("status")
                if node_status not in NODE_STATES_NEEDING_CONFIRMATION:
                    # 已人工确认/已撤回：同步绝不退回。
                    skipped.append({"节点": node["id"], "原因": f"节点状态「{node_status}」无需推动"})
                    continue
                if node_status == "草稿":
                    node["status"] = "待确认"
                    node["pending"] = True
                    moved.append({"节点": node["id"], "节点名称": node.get("节点名称", "")})
                else:
                    # 已是待确认：保持待确认，不重复制造待办。
                    moved.append({"节点": node["id"], "节点名称": node.get("节点名称", "")})

        sync["目标节点"] = target_ids
        already = {item["节点"] for item in sync.get("已推动节点", [])}
        for item in moved:
            if item["节点"] not in already:
                sync.setdefault("已推动节点", []).append(item)
                already.add(item["节点"])
        sync["跳过节点"] = skipped
        sync["同步状态"] = "已确认" if target_ids else "无待办"
        if not target_ids:
            sync["备注说明"] = "该场次没有仍需确认的时间线节点"
        else:
            sync["备注说明"] = f"时间线已收到赛程同步，覆盖节点 {target_ids}"
        return sync

    @staticmethod
    def _node_belongs_to_slot(node: dict[str, Any], slot_id: int, event_name: str) -> bool:
        """节点归属判定：显式场次编号优先；老数据无编号时回退到赛项名称匹配。

        显式绑定到其他场次的节点（即便同名检录）一律不匹配，避免推动另一个组。
        """
        bound = node.get("关联场次编号")
        if bound not in (None, ""):
            try:
                return int(bound) == slot_id
            except (TypeError, ValueError):
                return False
        return (node.get("关联场次") or "").strip() == event_name.strip()

    # ------------------------------------------------------------------
    # 续办：恢复时间线后把所有留存的同步确认接续完
    # ------------------------------------------------------------------
    def resume_pending(self) -> list[dict[str, Any]]:
        resumed: list[dict[str, Any]] = []
        with store.edit(MODULE):
            for sync in store.rows(MODULE):
                if sync.get("同步状态") == "待确认":
                    resumed.append(self._apply_to_timeline(sync))
        return resumed

    def get_by_idem_key(self, idem_key: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.cross_read(MODULE) if r.get("幂等键") == idem_key),
            None,
        )

    def list_for_slot(self, slot_id: int) -> list[dict[str, Any]]:
        return [
            r for r in store.cross_read(MODULE)
            if int(r.get("场次编号", -1)) == int(slot_id)
        ]


sync_service = ScheduleSyncService()

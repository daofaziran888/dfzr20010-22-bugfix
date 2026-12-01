"""赛程时间线领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

时间线节点除通用的草稿/待确认/已确认流转外，还承载现场检录流程：
验件（可由现场签单补录）→ 申请开检 → 节点确认后才允许开办检录 → 办理检录/进场。
节点通过「关联场次编号」绑定具体场次，避免不同组同名检录互相推动。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class TimelineService(BaseModuleService):
    MODULE = "timeline"
    ENTITY = "时间节点"
    OPERATION_TERM = "确认节点"
    ACTION_HOLD = None
    LIST_FIELDS = ["节点名称", "开始时间", "结束时间", "关联场次", "关联场次编号",
                   "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["节点名称", "开始时间", "结束时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认节点": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        # 绑定具体场次时，校验场次存在，并把场次所属赛项回填为关联场次名称，
        # 使节点同时具备精确的场次编号关联与可读的赛项名称。
        slot_id_raw = str(values.get("关联场次编号") or "").strip()
        if slot_id_raw:
            try:
                slot_id = int(slot_id_raw)
            except ValueError:
                return f"关联场次编号「{slot_id_raw}」不是有效编号"
            slot = store.find("match_slot", slot_id)
            if slot is None:
                return f"关联场次编号「{slot_id_raw}」对应场次不存在"
            values["关联场次编号"] = slot_id
            event_name = (values.get("关联场次") or "").strip()
            if not event_name:
                values["关联场次"] = slot.get("所属赛项")
        return None

    # ------------------------------------------------------------------
    # 现场检录流程（验件/开检/检录进场）
    # ------------------------------------------------------------------
    def backfill_verification(self, node_id: int, operator: str, athletes: list[str],
                              source: str = "现场签单补录") -> tuple[dict[str, Any] | None, str]:
        """用手持本节点编号的现场签单补录验件；未确认节点也允许先补录。"""
        with store.edit("timeline"):
            node = store.find("timeline", node_id)
            if node is None:
                return None, f"时间节点 {node_id} 不存在或已归档"
            athletes = [str(a).strip() for a in athletes if str(a).strip()]
            if not athletes:
                return None, "验件至少包含一名选手"
            records = list(node.get("验件记录") or [])
            for name in athletes:
                records.append({
                    "选手": name,
                    "操作员": operator,
                    "来源": source,
                })
            node["验件记录"] = records
            node["验件操作员"] = operator
            return node, f"节点 {node_id} 已补录 {len(athletes)} 名选手验件"

    def request_open_checkin(self, node_id: int, applicant: str) -> tuple[dict[str, Any] | None, str]:
        """提交开检申请（替岗员/检录员均可）。节点未确认时申请挂起，确认后续办。"""
        with store.edit("timeline"):
            node = store.find("timeline", node_id)
            if node is None:
                return None, f"时间节点 {node_id} 不存在或已归档"
            existing = node.get("开检申请")
            if existing:
                # 同一份申请可续办，不产生第二条申请；已开办则视为重复申请。
                if node.get("检录队列", {}).get("状态") == "已开办":
                    return node, f"节点 {node_id} 检录已开办，无需重复申请"
                existing["申请人"] = applicant
                existing["状态"] = "待节点确认" if node.get("status") != "已确认" else "待开办"
                return node, f"节点 {node_id} 开检申请已续办（申请人：{applicant}）"
            node["开检申请"] = {
                "申请人": applicant,
                "状态": "待节点确认" if node.get("status") != "已确认" else "待开办",
            }
            return node, f"节点 {node_id} 开检申请已登记（申请人：{applicant}）"

    def open_checkin(self, node_id: int, operator: str) -> tuple[dict[str, Any] | None, str]:
        """开办检录队列。仅已确认节点可开办，且每个节点至多一条队列（幂等）。"""
        with store.edit("timeline"):
            node = store.find("timeline", node_id)
            if node is None:
                return None, f"时间节点 {node_id} 不存在或已归档"
            queue = node.get("检录队列")
            if queue and queue.get("状态") == "已开办":
                # 重发赛程/重复开办不得开出第二条检录队列。
                return node, f"节点 {node_id} 检录队列已开办，沿用原队列"
            if node.get("status") != "已确认":
                return None, f"节点 {node_id} 尚未确认，不能开办检录"
            if not node.get("验件记录"):
                return None, f"节点 {node_id} 缺少验件记录，不能开办检录"
            node["检录队列"] = {
                "状态": "已开办",
                "开办人": operator,
                "已检录": [],
            }
            application = node.get("开检申请")
            if application:
                application["状态"] = "已开办"
            node["进场许可"] = True
            return node, f"节点 {node_id} 检录队列已开办（开办人：{operator}）"

    def checkin_athlete(self, node_id: int, athlete: str, operator: str) -> tuple[dict[str, Any] | None, str]:
        """节点确认且检录开办后办理实际检录；重复检录同一名选手不产生第二条记录。"""
        with store.edit("timeline"):
            node = store.find("timeline", node_id)
            if node is None:
                return None, f"时间节点 {node_id} 不存在或已归档"
            queue = node.get("检录队列")
            if not queue or queue.get("状态") != "已开办":
                return None, f"节点 {node_id} 检录尚未开办，无法办理检录"
            verified = {r.get("选手") for r in node.get("验件记录") or []}
            if athlete not in verified:
                return None, f"选手「{athlete}」未在节点 {node_id} 完成验件，不能检录"
            done = queue.setdefault("已检录", [])
            if athlete in done:
                return node, f"选手「{athlete}」已完成检录，无需重复办理"
            done.append(athlete)
            return node, f"选手「{athlete}」已在节点 {node_id} 完成检录（办理人：{operator}）"

    def admission_nodes(self) -> list[dict[str, Any]]:
        """返回允许进场的节点：已确认且检录队列已开办。"""
        return [
            node for node in store.cross_read("timeline")
            if node.get("status") == "已确认"
            and (node.get("检录队列") or {}).get("状态") == "已开办"
        ]

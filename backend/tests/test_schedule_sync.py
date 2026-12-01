"""赛程同步确认与时间线检录流程的业务场景测试。

覆盖：
1. 场次发布与时间线同步在同一事务落库，发布成功后可查回同步确认；
2. 发布后立即重启（时间线暂不可用）→ 同步确认留存，恢复后续办，节点再确认；
3. 同步只推动与所发布场次对应、仍需确认的节点，不推动另一组同名检录；
4. 重放同一份发布确认不新增待确认节点，也不让人工确认好的节点退回；
5. 现场签单补录验件、替岗员申请开检、节点确认后才允许开办/进场，且只开一条检录队列。
"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import patch

import pytest


@pytest.fixture
def fresh_store(tmp_path):
    db_path = str(tmp_path / "sync.sqlite3")
    for key in list(sys.modules):
        if key.startswith("app.") or key == "app":
            del sys.modules[key]
    with patch.dict(os.environ, {"WORKBENCH_DB": db_path}):
        import app.store as mod_store
        mod_store.store = mod_store.Store()
        import app.services  # noqa: F401
        yield mod_store.store, db_path


def _restart(db_path: str, hold: bool = False):
    """模拟进程重启：同一 sqlite 文件保留数据，重新装载 store 与服务。"""
    extra = {"SCHEDULE_SYNC_HOLD": "1"} if hold else {}
    env = {"WORKBENCH_DB": db_path, **extra}
    for key in list(sys.modules):
        if key.startswith("app.") or key == "app":
            del sys.modules[key]
    with patch.dict(os.environ, env, clear=False):
        import app.store as mod_store
        mod_store.store = mod_store.Store()
        import app.services  # noqa: F401
        from app.services.schedule_sync import sync_service
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService
        return mod_store.store, sync_service, MatchSlotService(), TimelineService()


def _make_checkin_nodes(ts, *, name="男子100米检录"):
    """两个组各一个同名检录节点，分别绑定场次 1 与场次 3。"""
    node1, _ = ts.create_entry({
        "节点名称": name, "开始时间": "2026-09-01 09:00",
        "结束时间": "2026-09-01 09:30", "关联场次编号": "1",
    })
    node3, _ = ts.create_entry({
        "节点名称": name, "开始时间": "2026-09-02 09:00",
        "结束时间": "2026-09-02 09:30", "关联场次编号": "3",
    })
    return node1, node3


class TestScheduleSync:

    def test_publish_records_queryable_sync_and_moves_only_bound_node(self, fresh_store):
        store, _ = fresh_store
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService
        from app.services.schedule_sync import sync_service

        ms, ts = MatchSlotService(), TimelineService()
        node1, node3 = _make_checkin_nodes(ts)

        result, msg = ms.run_action(1, "发布赛程")
        assert result is not None, msg
        assert result["status"] == "已确认"

        # 发布成功后必须能查回同步确认，且显示已送达时间线。
        records = sync_service.list_for_slot(1)
        assert len(records) == 1
        assert records[0]["同步状态"] == "已确认"
        assert node1["id"] in records[0]["目标节点"]

        # 绑定场次 1 的节点被推到待确认；另一个组的同名节点仍停留草稿。
        assert store.find("timeline", node1["id"])["status"] == "待确认"
        assert store.find("timeline", node3["id"])["status"] == "草稿"

    def test_group_isolation_other_same_named_node_not_touched(self, fresh_store):
        store, _ = fresh_store
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService

        ms, ts = MatchSlotService(), TimelineService()
        node1, node3 = _make_checkin_nodes(ts)

        ms.run_action(3, "发布赛程")  # 只发布场次 3
        assert store.find("timeline", node3["id"])["status"] == "待确认"
        assert store.find("timeline", node1["id"])["status"] == "草稿"

    def test_replay_is_idempotent_and_never_reverts_confirmed_node(self, fresh_store):
        store, _ = fresh_store
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService

        ms, ts = MatchSlotService(), TimelineService()
        node1, _ = _make_checkin_nodes(ts)

        first, _ = ms.run_action(1, "发布赛程")
        idem = first["最近同步确认"]
        pending_after_first = sum(
            1 for n in store.cross_read("timeline") if n["status"] == "待确认"
        )

        # 重放同一份发布确认：同一幂等键，不新增待确认节点。
        second, _ = ms.run_action(1, "发布赛程")
        assert second["最近同步确认"] == idem
        pending_after_second = sum(
            1 for n in store.cross_read("timeline") if n["status"] == "待确认"
        )
        assert pending_after_second == pending_after_first

        # 人工确认节点后再次重放，节点不得退回。
        confirmed, _ = ts.run_action(node1["id"], "确认节点")
        assert confirmed["status"] == "已确认"
        ms.run_action(1, "发布赛程")
        assert store.find("timeline", node1["id"])["status"] == "已确认"

    def test_restart_then_resume_continues_held_sync(self, fresh_store):
        store, db_path = fresh_store
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService

        ms, ts = MatchSlotService(), TimelineService()
        node1, _ = _make_checkin_nodes(ts)

        # 发布后立即“重启”：时间线暂不可用，同步确认先留存。
        with patch.dict(os.environ, {"SCHEDULE_SYNC_HOLD": "1"}):
            held, msg = ms.run_action(1, "发布赛程")
            assert held is not None, msg
            assert held["同步状态"] == "待确认"
        assert store.find("timeline", node1["id"])["status"] == "草稿"

        # 重启进程：数据仍在 sqlite，启动续办把留存确认接续到时间线。
        store2, sync2, ms2, ts2 = _restart(db_path, hold=False)
        pending_before = sync2.list_for_slot(1)
        assert pending_before[0]["同步状态"] == "待确认"  # 可续办记录确实留存
        resumed = sync2.resume_pending()
        assert len(resumed) == 1 and resumed[0]["同步状态"] == "已确认"
        assert store2.find("timeline", node1["id"])["status"] == "待确认"

        # 再次重启/续办不产生重复动作。
        _, sync3, _, _ = _restart(db_path, hold=False)
        assert sync3.resume_pending() == []

        # 节点确认后才能办理实际检录。
        ts2.run_action(node1["id"], "确认节点")
        assert store2.find("timeline", node1["id"])["status"] == "已确认"

    def test_checkin_gating_and_single_queue(self, fresh_store):
        store, _ = fresh_store
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService

        ms, ts = MatchSlotService(), TimelineService()
        node1, _ = _make_checkin_nodes(ts)
        ms.run_action(1, "发布赛程")

        # 节点未确认：领班直接办理检录/开办都被拒绝，并指明尚缺步骤。
        blocked, bmsg = ts.checkin_athlete(node1["id"], "王飞人", "领班")
        assert blocked is None and "尚未开办" in bmsg
        open_blocked, obmsg = ts.open_checkin(node1["id"], "领班")
        assert open_blocked is None and "尚未确认" in obmsg

        # 扣住节点确认期间，检录员用现场签单补录两名选手验件，替岗员申请开检。
        node, vmsg = ts.backfill_verification(
            node1["id"], "检录员甲", ["王飞人", "李快跑"]
        )
        assert node is not None
        assert {r["选手"] for r in node["验件记录"]} == {"王飞人", "李快跑"}
        req, rmsg = ts.request_open_checkin(node1["id"], "替岗员乙")
        assert req["开检申请"]["状态"] == "待节点确认"

        # 未验件的选手不能检录；验件由检录员甲那班补录的记录继续有效。
        ts.run_action(node1["id"], "确认节点")
        opened, omsg = ts.open_checkin(node1["id"], "替岗员乙")
        assert opened["检录队列"]["状态"] == "已开办"
        assert opened["进场许可"] is True

        bad, bad_msg = ts.checkin_athlete(node1["id"], "外人丙", "替岗员乙")
        assert bad is None and "未在节点" in bad_msg

        ok, _ = ts.checkin_athlete(node1["id"], "王飞人", "替岗员乙")
        assert ok is not None
        dup, _ = ts.checkin_athlete(node1["id"], "王飞人", "替岗员乙")
        assert dup["检录队列"]["已检录"] == ["王飞人"]  # 不重复办理

        # 重发赛程 + 再次开办：不得开出第二条检录队列，只有一次有效开办。
        ms.run_action(1, "发布赛程")
        again, amsg = ts.open_checkin(node1["id"], "领班")
        assert "沿用原队列" in amsg
        assert again["检录队列"]["开办人"] == "替岗员乙"
        assert len(ts.admission_nodes()) == 1
        assert ts.admission_nodes()[0]["id"] == node1["id"]

    def test_verification_and_application_survive_restart(self, fresh_store):
        store, db_path = fresh_store
        from app.services.match_slot import MatchSlotService
        from app.services.timeline import TimelineService

        ms, ts = MatchSlotService(), TimelineService()
        node1, node3 = _make_checkin_nodes(ts)

        # 重启窗口内：发布被留存，现场验件与开检申请照常登记。
        with patch.dict(os.environ, {"SCHEDULE_SYNC_HOLD": "1"}):
            ms.run_action(1, "发布赛程")
        ts.backfill_verification(node1["id"], "检录员甲", ["王飞人"])
        ts.request_open_checkin(node1["id"], "替岗员乙")

        # 重连时间线后续办，验件/申请仍归属原班次，且只有场次 1 的节点可进场。
        store2, sync2, ms2, ts2 = _restart(db_path, hold=False)
        sync2.resume_pending()
        ts2.run_action(node1["id"], "确认节点")
        ts2.open_checkin(node1["id"], "替岗员乙")

        live = store2.find("timeline", node1["id"])
        assert live["验件记录"][0]["操作员"] == "检录员甲"  # 验件由原班继续
        assert live["开检申请"]["申请人"] == "替岗员乙"
        eligible = [n["id"] for n in ts2.admission_nodes()]
        assert eligible == [node1["id"]]
        assert node3["id"] not in eligible  # 另一组同名检录不允许进场


class TestCrossModuleWriteDurability:
    """跨模块写入必须真实落库（修复前会被事务边界静默丢弃）。"""

    def test_athlete_registration_updates_team_headcount(self, fresh_store):
        store, _ = fresh_store
        from app.services.athlete import AthleteService

        svc = AthleteService()
        before = store.find_by_field("team_roster", "代表队名称", "北京队")[0]
        before_count = store.count_athletes_by_team(before["id"])

        entry, missing = svc.create_entry({
            "姓名": "新增选手", "所属队伍": "北京队",
            "参赛号码": "ATH-900", "报名项目": "男子100米",
        })
        assert entry is not None, missing
        result, msg = svc.run_action(entry["id"], "登记运动员")
        assert result is not None, msg

        # 代表队人数更新必须跨模块持久化（修复前该写入被丢弃）。
        roster = store.find_by_field("team_roster", "代表队名称", "北京队")[0]
        assert int(roster["队员人数"]) == before_count + 1

    def test_event_confirmation_moves_linked_draft_timeline_node(self, fresh_store):
        store, _ = fresh_store
        from app.services.sport_event import SportEventService
        from app.services.timeline import TimelineService

        # 新建一个前置条件齐备的赛项（主体育场已确认），并配一名合格裁判。
        with store.edit("referee"):
            referees = store.rows("referee")
            referees.append({
                "id": max((int(r.get("id", 0)) for r in referees), default=0) + 1,
                "status": "已确认", "pending": False, "abnormal": False,
                "裁判姓名": "测试裁判", "执裁项目": "测试径赛",
                "资格等级": "国家级", "可执裁时段": "2026-09-10",
                "登记编号": "REFE-TEST", "负责人": "测试",
                "生效版本": "v1.0", "备注说明": "",
            })

        svc = SportEventService()
        event, missing = svc.create_entry({
            "项目名称": "测试径赛", "组别分类": "成年组",
            "场地需求": "主体育场", "裁判人数": "1",
        })
        assert event is not None, missing

        ts = TimelineService()
        node, _ = ts.create_entry({
            "节点名称": "测试径赛检录", "开始时间": "2026-09-10 09:00",
            "结束时间": "2026-09-10 09:30", "关联场次": "测试径赛",
        })
        assert store.find("timeline", node["id"])["status"] == "草稿"

        result, msg = svc.run_action(event["id"], "登记赛项")
        assert result is not None, msg
        # 赛项确认对时间线的通知必须跨模块持久化（修复前该写入被丢弃）。
        assert store.find("timeline", node["id"])["status"] == "待确认"

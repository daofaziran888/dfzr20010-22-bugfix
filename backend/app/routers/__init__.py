"""业务路由汇总：固定路径路由优先注册，通用资源路由兜底。"""
from __future__ import annotations

from app.routers import resource, schedule_sync

ROUTERS = [schedule_sync, resource]

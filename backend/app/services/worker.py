"""执行器状态领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services import handoff


class WorkerService(BaseModuleService):
    def _mark_leases_withdrawn(self, entry):
        """执行器心跳超时：它负责的租约撤回，并把每轮事项交付死信。

        调用方需已经用 store.edit 把 lease / deadletter 纳入同一个事务。
        """
        from app.store import store
        for lr in store.rows("lease"):
            if lr.get("负责人") != entry.get("执行器编号"):
                continue
            lr["status"] = "已撤回"
            lr["abnormal"] = True
            handoff.deliver_withdrawal(lr, "执行器心跳超时，租约撤回")

    def after_create(self, entry):
        from datetime import datetime, timedelta
        try:
            last = datetime.strptime(entry.get("上次心跳", ""), "%Y-%m-%d %H:%M")
            if datetime.now() - last > timedelta(seconds=30):
                entry["abnormal"] = True
                self._mark_leases_withdrawn(entry)
        except Exception:
            pass

    def after_action(self, entry, action, values=None):
        if action in ("状态确认", "撤回记录") and entry.get("abnormal"):
            # 执行器状态动作也可能反映失联：同样要为未交接的撤回补齐死信。
            self._mark_leases_withdrawn(entry)
    MODULE = "worker"
    ENTITY = "执行器"
    OPERATION_TERM = "状态确认"
    ACTION_HOLD = None
    RELATED_MODULES = ["lease", "deadletter"]
    LIST_FIELDS = ["执行器编号", "运行状态", "当前任务", "上次心跳", "负责人", "附注"]
    REQUIRED_FIELDS = ["执行器编号", "运行状态", "当前任务"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"状态确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

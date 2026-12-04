"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from datetime import datetime

from app.services.base import BaseModuleService
from app.services import handoff


class LeaseService(BaseModuleService):
    def after_create(self, entry):
        from app.store import store
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def _apply_withdrawal(self, entry, reason: str,
                          executor: str = "") -> tuple[dict, bool]:
        """把本轮撤回交付死信，并把交接回执写回租约。

        交付按轮次幂等：同一轮重复提交返回同一条死信。已经受理的接管结果
        不会因为原执行器迟到的结果被改写，也不会因此再派一次。
        """
        reason = str(reason or "").strip() or "租约撤回"
        deadletter, created = handoff.deliver_withdrawal(entry, reason)
        entry["交接死信编号"] = deadletter["死信编号"]
        entry["交接回执"] = deadletter["交接回执"]
        if executor:
            entry["原执行器"] = executor
        if entry.get("受理状态") == "已受理":
            # 死信已被接手执行器受理：原执行器的迟到结果只做记录留痕。
            entry["原执行器结果"] = reason
            entry["迟到结果时间"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return deadletter, created

    def withdraw(self, entry_id: int, reason: str,
                 executor: str = "") -> tuple[dict | None, str]:
        """撤回租约并交付死信，供程序化调用；HTTP 动作走 after_action。"""
        from app.store import store

        with store.edit(self.MODULE, "deadletter"):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            entry["status"] = "已撤回"
            entry["pending"] = False
            entry["abnormal"] = True
            deadletter, created = self._apply_withdrawal(entry, reason, executor)
            message = (
                f"租约已撤回，事项已交付死信 {deadletter['死信编号']}"
                if created
                else f"租约已撤回（重复提交），死信 {deadletter['死信编号']} 已存在"
            )
            return entry, message

    def after_action(self, entry, action, values=None):
        if action == "撤回记录":
            values = values or {}
            reason = str(
                values.get("remark") or values.get("reason")
                or values.get("撤回原因") or ""
            ).strip()
            self._apply_withdrawal(entry, reason, str(values.get("executor") or ""))
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    RELATED_MODULES = ["deadletter"]
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

"""死信队列领域服务：凭撤回交接回执办理接管，并把结果回写租约台账。"""
from __future__ import annotations

from datetime import datetime

from app.services.base import BaseModuleService
from app.services import handoff


class DeadletterService(BaseModuleService):
    def _run_action(self, entry_id: int, action: str,
                    values: dict | None = None) -> tuple[dict | None, str]:
        from app.store import store

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "死信确认":
            return self._takeover(entry, action, values or {})
        if action == "续办":
            return self._resume(entry)
        return super()._run_action(entry_id, action, values)

    def _takeover(self, entry: dict, action: str, values: dict) -> tuple[dict | None, str]:
        number = str(entry.get("死信编号") or "").strip()
        receipt = str(entry.get("交接回执") or "").strip()
        if not receipt:
            # 历史死信与早期样例没有交接回执，按死信编号补一条可追查的回执。
            if not number:
                return None, "缺少死信编号，无法办理死信接管"
            receipt = f"{handoff.RECEIPT_PREFIX}{number}"
            entry["交接回执"] = receipt
        executor = str(values.get("executor") or "").strip()
        entry["status"] = self.ACTION_RULES[action]
        entry["pending"] = False
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        lease, credential = handoff.confirm_takeover(entry, executor)
        self.after_action(entry, action, values)
        if lease is None:
            return entry, f"死信已确认，接手凭据 {credential}（未找到关联租约台账）"
        entry.setdefault("租约编号", lease.get("租约编号"))
        entry.setdefault("关联租约", lease.get("租约编号"))
        return entry, (
            f"死信已确认，由执行器 {entry.get('接手执行器') or '待指派'} 接管，"
            f"接手凭据 {credential}，租约 {lease.get('租约编号')} 台账已回写"
        )

    def _resume(self, entry: dict) -> tuple[dict | None, str]:
        # 续办只能消费已经受理的撤回结果。
        if entry.get("受理状态") != "已受理":
            return None, "死信尚未受理，不能续办"
        lease = handoff.resolve_lease(entry)
        if lease is None:
            return entry, f"{self.ENTITY}已续办（未找到关联租约台账）"
        lease["续办状态"] = "已续办"
        lease["续办时间"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return entry, f"{self.ENTITY}已续办，租约 {lease.get('租约编号')} 台账已回写"
    MODULE = "deadletter"
    ENTITY = "死信"
    OPERATION_TERM = "死信确认"
    ACTION_HOLD = None
    RELATED_MODULES = ["lease"]
    LIST_FIELDS = ["死信编号", "租约编号", "原始队列", "失败原因", "撤回原因",
                   "重投次数", "负责人", "附注"]
    REQUIRED_FIELDS = ["死信编号", "原始队列", "失败原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    # 「续办」在服务里校验受理状态后办理，不在这里做静态流转。
    ACTION_RULES = {"死信确认": "已确认", "提交确认": "待确认",
                    "撤回记录": "已撤回", "续办": "已确认"}
    NEGATIVE_ACTIONS = ["撤回记录"]

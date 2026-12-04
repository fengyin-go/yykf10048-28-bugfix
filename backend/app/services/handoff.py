"""租约撤回交接：把撤回事项交付死信队列，并办理死信接管。

这里集中放跨模块写入，调用方必须让 `store.edit` 同时持有 `lease` 与
`deadletter` 的快照（见服务的 RELATED_MODULES），否则交接不会被提交。
"""
from __future__ import annotations

from datetime import datetime

from app.store import store

# 撤回交接回执与接手凭据都由死信编号派生，重放同一轮撤回时保持一致。
RECEIPT_PREFIX = "HR-"
CREDENTIAL_PREFIX = "TK-"


def _text(value) -> str:
    return str(value or "").strip()


def _round(row) -> int:
    try:
        return int(row.get("撤回轮次") or 0)
    except (TypeError, ValueError):
        return 0


def _find_by_number(rows, number: str):
    return next((row for row in rows if _text(row.get("死信编号")) == number), None)


def _find_round(rows, lease_no: str, round_no: int):
    return next(
        (
            row for row in rows
            if (
                _text(row.get("租约编号")) == lease_no
                or _text(row.get("关联租约")) == lease_no
            )
            and _round(row) == round_no
        ),
        None,
    )


def _find_legacy(rows, lease_id: int):
    """旧版本交接写出的死信只带 `DL-<租约id>` 编号，没有租约关联字段。"""
    legacy_no = f"DL-{lease_id}"
    return next(
        (
            row for row in rows
            if _text(row.get("死信编号")) == legacy_no
            and not _text(row.get("租约编号"))
        ),
        None,
    )


def _link_deadletter(deadletter, lease, *, reason: str, round_no: int, now: str,
                     reset_takeover: bool, receipt: str = "") -> None:
    number = _text(deadletter.get("死信编号"))
    deadletter.update({
        "租约编号": _text(lease.get("租约编号")),
        "关联租约": _text(lease.get("租约编号")),
        "原租约ID": lease.get("id"),
        "原始队列": lease.get("任务类型", ""),
        "失败原因": reason,
        "撤回原因": reason,
        "实际撤回原因": reason,
        "交接回执": _text(deadletter.get("交接回执")) or receipt or f"{RECEIPT_PREFIX}{number}",
        "撤回轮次": round_no,
        "重投次数": deadletter.get("重投次数", 0),
        "负责人": lease.get("负责人", ""),
    })
    if not _text(deadletter.get("附注")):
        deadletter["附注"] = "租约撤回交接"
    if reset_takeover:
        deadletter.setdefault("接管状态", "待接管")
        deadletter["受理状态"] = "未受理"
        deadletter["接手凭据"] = ""
        deadletter["接手执行器"] = ""
    deadletter.setdefault("status", "草稿")
    deadletter.setdefault("pending", True)
    deadletter.setdefault("abnormal", True)

    lease["撤回原因"] = reason
    lease["撤回轮次"] = round_no
    lease["交接死信编号"] = number
    lease["死信编号"] = number
    lease["交接回执"] = deadletter["交接回执"]
    lease["交接时间"] = now
    if reset_takeover:
        lease["接管状态"] = "待接管"
        lease["受理状态"] = "未受理"
        lease["接手凭据"] = ""
        lease["接手执行器"] = ""
        lease["续办状态"] = ""


def deliver_withdrawal(lease, reason: str) -> tuple[dict, bool]:
    """为当前撤回轮次交付一条死信，重复提交返回同一条。

    返回 `(deadletter, created)`。首轮沿用旧查账编号 `DL-<租约id>`，后续
    轮次追加 `-R<n>`，历史编号仍可按原样查到。

    事务要求：调用方必须已用 `store.edit("lease", "deadletter")` 打开同一
    个写事务，否则死信写入不会随租约一起提交。
    """
    rows = store.rows("deadletter")
    lease_no = _text(lease.get("租约编号")) or f"LEASE-{lease.get('id')}"
    link = _text(lease.get("交接死信编号"))
    recorded_round = _round(lease)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if recorded_round:
        existing = _find_round(rows, lease_no, recorded_round)
        if existing is not None:
            # 同一轮撤回的重送：只刷新关联信息，不改写已受理的接管结果。
            _link_deadletter(
                existing, lease, reason=_text(existing.get("撤回原因")) or reason,
                round_no=recorded_round, now=now, reset_takeover=False,
                receipt=_text(lease.get("交接回执")),
            )
            return existing, False

    legacy = _find_legacy(rows, int(lease["id"]))
    if legacy is not None and not link and recorded_round == 0:
        # 历史交接已经存在：补上租约关联，不重复交付。
        _link_deadletter(
            legacy, lease, reason=reason, round_no=1, now=now, reset_takeover=True,
            receipt=_text(lease.get("交接回执")),
        )
        return legacy, False

    if link:
        round_no = recorded_round or 1
        number = link
    else:
        round_no = max(
            [recorded_round, *[_round(row) for row in rows
                              if _text(row.get("租约编号")) == lease_no], 0],
        ) + 1
        number = f"DL-{lease['id']}" if round_no == 1 else f"DL-{lease['id']}-R{round_no}"

    existing = _find_by_number(rows, number)
    if existing is not None:
        _link_deadletter(
            existing, lease, reason=reason, round_no=round_no, now=now,
            reset_takeover=False, receipt=_text(lease.get("交接回执")),
        )
        return existing, False

    deadletter = {
        "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
        "死信编号": number,
        "status": "草稿",
        "pending": True,
        "abnormal": True,
    }
    _link_deadletter(
        deadletter, lease, reason=reason, round_no=round_no, now=now,
        reset_takeover=True, receipt=_text(lease.get("交接回执")),
    )
    rows.append(deadletter)
    return deadletter, True


def resolve_lease(deadletter):
    lease_module = store.rows("lease")
    lease_id = deadletter.get("原租约ID")
    if lease_id is not None:
        lease = next((row for row in lease_module if row.get("id") == lease_id), None)
        if lease is not None:
            return lease
    lease_no = _text(deadletter.get("租约编号")) or _text(deadletter.get("关联租约"))
    if lease_no:
        return next(
            (row for row in lease_module if _text(row.get("租约编号")) == lease_no),
            None,
        )
    # 历史死信只留 `DL-<租约id>` 编号，按编号尾部反查原租约。
    number = _text(deadletter.get("死信编号"))
    if number.startswith("DL-"):
        try:
            lease_id = int(number[3:].split("-")[0])
        except ValueError:
            return None
        return next((row for row in lease_module if row.get("id") == lease_id), None)
    return None


def confirm_takeover(deadletter, executor: str = "") -> tuple[dict | None, str]:
    """死信确认即接管：按交接回执签发凭据并回写租约台账。

    同一份交接回执重复确认时凭据保持不变，重连的执行器按原回执取回同一凭据。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    number = _text(deadletter.get("死信编号"))
    receipt = _text(deadletter.get("交接回执")) or f"{RECEIPT_PREFIX}{number}"
    credential = _text(deadletter.get("接手凭据")) or f"{CREDENTIAL_PREFIX}{number}"

    deadletter.update({
        "交接回执": receipt,
        "接管状态": "已接管",
        "受理状态": "已受理",
        "接手凭据": credential,
        "接手执行器": executor or _text(deadletter.get("接手执行器")),
        "接管时间": now,
    })
    deadletter.setdefault("pending", False)
    deadletter.setdefault("abnormal", False)

    lease = resolve_lease(deadletter)
    if lease is None:
        # 历史死信没有租约关联时仍可确认，只是没有台账可回写。
        return None, credential
    lease.update({
        "死信编号": number,
        "交接死信编号": number,
        "交接回执": receipt,
        "接管状态": "已接管",
        "受理状态": "已受理",
        "接手凭据": credential,
        "接手执行器": deadletter.get("接手执行器", ""),
        "接管时间": now,
        "续办状态": "待续办",
    })
    lease.setdefault("pending", False)
    return lease, credential


def accepted_deadletter_for(lease):
    """返回该租约当前轮次里已经受理的撤回结果，供续办消费。"""
    rows = store.rows("deadletter")
    number = _text(lease.get("交接死信编号")) or _text(lease.get("死信编号"))
    if number:
        row = _find_by_number(rows, number)
        if row is not None:
            return row
    lease_no = _text(lease.get("租约编号"))
    candidates = [
        row for row in rows
        if _text(row.get("租约编号")) == lease_no or _text(row.get("关联租约")) == lease_no
    ]
    return max(candidates, key=_round, default=None)

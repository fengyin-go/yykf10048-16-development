"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

登记租约时会在周期核对表中核对任务类型当前已验收的周期版本：命中则签发额度
凭条并把申请结果回写周期台账，凭条钉在签发时的周期版本上，旧周期消费始终按
原周期核算；额度用尽时把租约标记为异常（沿用既有「配额已用完」约定）。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class LeaseService(BaseModuleService):
    def after_create(self, entry):
        from app.services.quota_reconcile import reconcile
        from app.store import store

        ttype = str(entry.get("任务类型", "") or "").strip()
        dispatch_no = str(entry.get("租约编号", "") or "").strip() or None

        # 1) 新的周期核对表链路：按已验收批次的周期版本核对并签发凭条。
        try:
            allocation = reconcile.allocate(
                task_type=ttype,
                dispatch_no=dispatch_no,
                lease_id=entry.get("id"),
            )
        except Exception:
            allocation = None

        if allocation is not None:
            entry["配额核对"] = {
                "granted": allocation.get("granted"),
                "duplicated": allocation.get("duplicated"),
                "code": allocation.get("code"),
                "message": allocation.get("message"),
                "version_id": allocation.get("version_id"),
                "voucher_no": allocation.get("voucher_no"),
                "period_type": allocation.get("period_type"),
                "period_key": allocation.get("period_key"),
                "remaining_after": allocation.get("remaining_after"),
            }
            if allocation.get("granted"):
                entry["配额结果"] = "受理"
                entry["凭条编号"] = allocation.get("voucher_no") or ""
                if allocation.get("version_id") is not None:
                    entry["周期版本"] = f"V{allocation['version_id']}"
                if allocation.get("period_type"):
                    entry["周期类型"] = allocation["period_type"]
                if allocation.get("remaining_after") is not None:
                    entry["剩余额度"] = str(allocation["remaining_after"])
            elif allocation.get("code") == "QUOTA_EXHAUSTED":
                entry["abnormal"] = True
                entry["配额结果"] = "拒受"
                old_note = entry.get("附注") or ""
                reason = allocation.get("message", "配额已用完")
                entry["附注"] = f"{old_note}；{reason}".strip("；") if old_note else reason
            else:
                # 任务类型尚未被任何已验收核对表覆盖：登记照常，仅记录未核对状态。
                entry["配额结果"] = "未核对"

        # 2) 兼容旧示例数据：若 quota 模块里存在同名配额行，按旧骨架扣减剩余额度。
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                try:
                    rem = int(str(row.get("剩余额度", 0) or 0).strip())
                except (TypeError, ValueError):
                    rem = 0
                if rem <= 0:
                    entry["abnormal"] = True
                    if "配额已用完" not in str(entry.get("附注", "")):
                        entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def after_action(self, entry, action):
        from app.store import store
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

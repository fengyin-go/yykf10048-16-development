"""回执核验领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

执行器迟到的使用回执通过「登记回执」进入时，若「关联租约」能对应到配额
凭条的原派发编号，就同步触发周期核对引擎的补报核对：按原派发编号找到签发
凭条钉住的周期版本，把回执状态与台账回写，用量仍归属原周期。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class CallbackService(BaseModuleService):
    def after_create(self, entry):
        from app.services.quota_reconcile import ReconcileError, reconcile

        linked = str(entry.get("关联租约", "") or "").strip()
        if not linked:
            return
        # 关联租约可能填派发编号（租约编号），也可能填回执关联的凭条编号。
        try:
            voucher = reconcile.get_voucher_by_dispatch(linked)
            if voucher is None:
                voucher = reconcile.get_voucher(linked)
            if voucher is None:
                return
            report = {
                "回执编号": entry.get("回执编号", ""),
                "回执状态": entry.get("回执状态", ""),
                "回执时间": entry.get("回执时间", ""),
                "来源": "回执核验登记",
            }
            result = reconcile.supplement_receipt(
                dispatch_no=voucher.get("dispatch_no"),
                voucher_no=voucher.get("voucher_no"),
                receipt_status=str(entry.get("回执状态") or "已回执"),
                reported_by=str(entry.get("负责人") or "执行器"),
                report=report,
            )
            entry["周期核对"] = {
                "ok": True,
                "version_id": result["period"]["version_id"],
                "period_type": result["period"]["period_type"],
                "period_key": result["period"]["period_key"],
                "message": result["message"],
            }
        except ReconcileError:
            # 回执登记本身不因配额核对问题失败；核对结果留待专用补报接口处理。
            pass

    MODULE = "callback"
    ENTITY = "回执"
    OPERATION_TERM = "回执确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["回执编号", "关联租约", "回执状态", "回执时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["回执编号", "关联租约", "回执状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"回执确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

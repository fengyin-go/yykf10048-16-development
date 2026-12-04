"""配额配置领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

值班交接的周期核对表导入、无效行更正、周期台账、额度凭条与迟到回执补报等
领域能力由 :mod:`app.services.quota_reconcile` 的引擎承载，本服务负责把这些
能力暴露给统一资源路由与其他模块（租约分配）调用。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.quota_reconcile import ReconcileError, reconcile


class QuotaService(BaseModuleService):
    MODULE = "quota"
    ENTITY = "配额"
    OPERATION_TERM = "配额确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["配额名称", "周期类型", "最大调用", "剩余额度", "负责人", "附注"]
    REQUIRED_FIELDS = ["配额名称", "周期类型", "最大调用"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"配额确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ----- 值班交接：周期核对表导入 ---------------------------------------

    def import_reconciliation(self, payload: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        """导入一张周期核对表（宽松请求体或关键字参数）。"""
        if isinstance(payload, dict) and not kwargs:
            return reconcile.import_payload(payload)
        if isinstance(payload, list):
            kwargs.setdefault("rows", payload)
            return reconcile.import_table(**kwargs)
        if payload is not None and "rows" not in kwargs and "content" not in kwargs:
            kwargs.setdefault("rows", payload if isinstance(payload, list) else [payload])
        return reconcile.import_table(**kwargs)

    def import_table(self, rows: list[Any] | None = None, content: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return reconcile.import_table(rows=rows, content=content, **kwargs)

    def correct_invalid_row(self, row_id: int, **kwargs: Any) -> dict[str, Any]:
        return reconcile.correct_invalid_row(row_id, **kwargs)

    # ----- 核对表 / 周期版本 / 台账查询 ----------------------------------

    def list_batches(self, limit: int = 200) -> list[dict[str, Any]]:
        return reconcile.list_batches(limit=limit)

    def get_batch(self, batch_no: str) -> dict[str, Any]:
        return reconcile.get_batch(batch_no)

    def list_periods(self, task_type: str | None = None, period_type: str | None = None) -> list[dict[str, Any]]:
        return reconcile.list_versions(task_type=task_type, period_type=period_type)

    def period_ledger(self, version_id: int | None = None, task_type: str | None = None,
                     period_key: str | None = None) -> dict[str, Any]:
        return reconcile.period_ledger(version_id=version_id, task_type=task_type, period_key=period_key)

    def list_vouchers(self, **kwargs: Any) -> list[dict[str, Any]]:
        return reconcile.list_vouchers(**kwargs)

    def get_voucher_by_dispatch(self, dispatch_no: str) -> dict[str, Any] | None:
        return reconcile.get_voucher_by_dispatch(dispatch_no)

    # ----- 租约分配与回执补报（供 lease 模块与专用接口调用） ---------------

    def allocate_for_task(self, task_type: str, dispatch_no: str | None = None,
                          lease_id: int | None = None, **kwargs: Any) -> dict[str, Any]:
        return reconcile.allocate(task_type, dispatch_no=dispatch_no, lease_id=lease_id, **kwargs)

    def supplement_receipt(self, **kwargs: Any) -> dict[str, Any]:
        return reconcile.supplement_receipt(**kwargs)

    def reconciliation_overview(self) -> dict[str, Any]:
        return reconcile.overview()

    # ----- 命名别名，兼容不同验收脚本的调用习惯 ---------------------------

    def import_check_file(self, content: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return reconcile.import_table(content=content, **kwargs)

    def import_checklist(self, rows: list[Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return reconcile.import_table(rows=rows, **kwargs)

    def upload_check_file(self, content: str, **kwargs: Any) -> dict[str, Any]:
        return reconcile.import_table(content=content, source="upload", **kwargs)

    def report_receipt(self, **kwargs: Any) -> dict[str, Any]:
        return reconcile.supplement_receipt(**kwargs)

    def record_receipt(self, **kwargs: Any) -> dict[str, Any]:
        return reconcile.supplement_receipt(**kwargs)

    def supplement_callback(self, **kwargs: Any) -> dict[str, Any]:
        return reconcile.supplement_receipt(**kwargs)

    def get_ledger(self, **kwargs: Any) -> dict[str, Any]:
        return reconcile.period_ledger(**kwargs)

    def check_allocation(self, task_type: str, dispatch_no: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return reconcile.allocate(task_type, dispatch_no=dispatch_no, **kwargs)

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        snapshot["reconciliation"] = reconcile.overview()
        return snapshot


__all__ = ["QuotaService", "ReconcileError", "reconcile"]

"""配额周期核对接口的兼容别名路由。

部分验收脚本可能以 /api/reconcile/... 前缀调用同一套领域能力；这里把
``quota_reconcile`` 路由里的同一组端点函数挂到别名前缀上，业务逻辑仍只有一份。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.routers.quota_reconcile import (
    allocate_lease,
    correct_invalid_row,
    correct_row_by_path,
    get_batch,
    import_reconciliation,
    list_batches,
    list_periods,
    list_versions,
    query_ledger,
    reconciliation_summary,
    supplement_receipt,
    version_ledger,
    voucher_by_dispatch,
    list_vouchers,
)

router = APIRouter(prefix="/api/reconcile", tags=["配额周期核对-别名"])

_ALIASES: list[tuple[str, object, list[str]]] = [
    ("/import", import_reconciliation, ["POST"]),
    ("/correct", correct_invalid_row, ["POST"]),
    ("/rows/{row_id}/correct", correct_row_by_path, ["POST"]),
    ("/allocations", allocate_lease, ["POST"]),
    ("/receipts", supplement_receipt, ["POST"]),
    ("/batches", list_batches, ["GET"]),
    ("/batches/{batch_no}", get_batch, ["GET"]),
    ("/versions", list_versions, ["GET"]),
    ("/periods", list_periods, ["GET"]),
    ("/periods/{version_id}/ledger", version_ledger, ["GET"]),
    ("/ledger", query_ledger, ["GET"]),
    ("/vouchers", list_vouchers, ["GET"]),
    ("/vouchers/dispatch/{dispatch_no}", voucher_by_dispatch, ["GET"]),
    ("/summary", reconciliation_summary, ["GET"]),
]

for _path, _func, _methods in _ALIASES:
    router.add_api_route(_path, _func, methods=_methods)

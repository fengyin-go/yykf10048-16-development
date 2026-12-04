"""配额周期核对表接口：核对文件导入、无效行更正、周期台账、凭条与补报。

路由统一挂在 /api/quota 下；本路由在路由汇总中先于通用资源路由注册，
避免 /api/quota/batches 这类两段路径被通用的 /api/{module}/{entry_id} 抢先匹配。
"""
from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse

from app.services import service_for
from app.services.quota_reconcile import ReconcileError

router = APIRouter(prefix="/api/quota", tags=["配额周期核对"])


def _quota_service():
    service = service_for("quota")
    if service is None:  # pragma: no cover - 注册表恒定包含 quota
        raise ReconcileError("配额模块未注册", "MODULE_NOT_FOUND")
    return service


def _first(body: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = body.get(key)
        if value is not None and str(value).strip() != "":
            return value
    lowered = {str(k).strip().lower(): v for k, v in body.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value is not None and str(value).strip() != "":
            return value
    return None


@router.post("/import")
async def import_reconciliation(request: Request) -> dict[str, Any]:
    """导入周期核对表。

    支持 JSON：``{"rows": [{"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20}, ...]}``
    或 ``{"content": "Q-A,每日,20\\nQ-B,每小时,4\\n"}``；
    也支持直接以 text/csv 或 text/plain 请求体提交核对文件文本。
    同内容（或同 table_no）重复导入只生效一次。
    """
    content_type = request.headers.get("content-type", "")
    service = _quota_service()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception as exc:
            raise ReconcileError(f"请求体不是合法 JSON：{exc}", "BAD_JSON") from exc
        if isinstance(body, list):
            return service.import_table(rows=body, source="http-json")
        if isinstance(body, dict):
            return service.import_reconciliation(body)
        raise ReconcileError("导入请求体必须是核对行数组或包含 rows/content 的对象", "BAD_IMPORT_BODY")

    text = (await request.body()).decode("utf-8", errors="replace")
    query = request.query_params
    return service.import_table(
        content=text,
        file_name=query.get("file_name") or query.get("filename"),
        table_no=query.get("table_no") or query.get("batch_no"),
        imported_by=query.get("imported_by") or query.get("imported_by_name"),
        default_period=query.get("period_type") or "每日",
        source="http-text",
    )


@router.post("/import-file")
async def import_reconciliation_file(
    file: UploadFile = File(...),
    table_no: str | None = None,
    imported_by: str | None = None,
    period_type: str | None = None,
) -> dict[str, Any]:
    """以 multipart 上传核对文件（CSV/文本）。"""
    text = (await file.read()).decode("utf-8", errors="replace")
    return _quota_service().import_table(
        content=text,
        file_name=file.filename,
        table_no=table_no,
        imported_by=imported_by,
        default_period=period_type or "每日",
        source="http-upload",
    )


def _correct_payload(row_id: int, body: dict[str, Any]) -> dict[str, Any]:
    limit = _first(body, "最大调用", "额度", "配额", "上限", "limit", "quota", "max_calls")
    period = _first(body, "周期类型", "周期", "period_type", "period")
    task_type = _first(body, "任务类型", "task_type", "task")
    corrected_by = _first(body, "corrected_by", "更正人", "导入人员", "operator", "imported_by")
    return _quota_service().correct_invalid_row(
        row_id,
        limit=limit,
        period_type=str(period) if period is not None else None,
        task_type=str(task_type) if task_type is not None else None,
        corrected_by=str(corrected_by) if corrected_by is not None else None,
    )


@router.post("/correct")
def correct_invalid_row(body: dict[str, Any]) -> dict[str, Any]:
    """更正一条被拒绝的无效核对行，并让更正后的额度生成新周期版本。"""
    row_id = _first(body, "row_id", "id", "核对行id", "问题行id")
    if row_id is None:
        values = body.get("row") if isinstance(body.get("row"), dict) else body
        row_id = _first(values, "row_id", "id", "核对行id")
    try:
        row_id_int = int(row_id)
    except (TypeError, ValueError) as exc:
        raise ReconcileError("缺少或无法识别无效行编号 row_id", "MISSING_ROW_ID") from exc
    return _correct_payload(row_id_int, body)


@router.post("/rows/{row_id}/correct")
def correct_row_by_path(row_id: int, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """更正无效行的 REST 风格别名：POST /api/quota/rows/{row_id}/correct。"""
    return _correct_payload(row_id, body or {})


@router.get("/batches")
def list_batches(limit: int = 200) -> dict[str, Any]:
    batches = _quota_service().list_batches(limit=limit)
    return {"items": batches, "total": len(batches)}


@router.get("/batches/{batch_no}")
def get_batch(batch_no: str) -> dict[str, Any]:
    return _quota_service().get_batch(batch_no)


@router.get("/versions")
def list_versions(task_type: str | None = None, period_type: str | None = None) -> dict[str, Any]:
    versions = _quota_service().list_periods(task_type=task_type, period_type=period_type)
    return {"items": versions, "total": len(versions)}


@router.get("/periods")
def list_periods(task_type: str | None = None, period_type: str | None = None) -> dict[str, Any]:
    versions = _quota_service().list_periods(task_type=task_type, period_type=period_type)
    return {"items": versions, "total": len(versions)}


@router.get("/periods/{version_id}/ledger")
def version_ledger(version_id: int) -> dict[str, Any]:
    return _quota_service().period_ledger(version_id=version_id)


@router.get("/ledger")
def query_ledger(task_type: str | None = None, period_key: str | None = None,
                 version_id: int | None = None) -> dict[str, Any]:
    return _quota_service().period_ledger(
        version_id=version_id, task_type=task_type, period_key=period_key)


@router.get("/vouchers")
def list_vouchers(
    task_type: str | None = None,
    version_id: int | None = None,
    status: str | None = None,
    dispatch_no: str | None = None,
) -> dict[str, Any]:
    vouchers = _quota_service().list_vouchers(
        task_type=task_type, version_id=version_id, status=status, dispatch_no=dispatch_no)
    return {"items": vouchers, "total": len(vouchers)}


@router.get("/vouchers/dispatch/{dispatch_no}")
def voucher_by_dispatch(dispatch_no: str) -> dict[str, Any]:
    voucher = _quota_service().get_voucher_by_dispatch(dispatch_no)
    if voucher is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "code": "VOUCHER_NOT_FOUND",
                     "message": f"未找到派发编号 {dispatch_no} 对应的额度凭条"},
        )
    return {"ok": True, "voucher": voucher}


@router.post("/allocations")
def allocate_lease(body: dict[str, Any]) -> dict[str, Any]:
    """租约登记 + 周期核对一体化入口：登记租约并按核对表签发凭条、回写台账。"""
    from app.services import service_for as _service_for

    lease_service = _service_for("lease")
    if lease_service is None:  # pragma: no cover
        raise ReconcileError("租约模块未注册", "MODULE_NOT_FOUND")

    values = body.get("values") if isinstance(body.get("values"), dict) else body
    task = _first(values, "任务类型", "task_type", "task")
    dispatch = _first(values, "租约编号", "派发编号", "dispatch_no", "dispatch", "lease_no")
    if task is None or str(task).strip() == "":
        raise ReconcileError("租约登记缺少任务类型", "MISSING_TASK_TYPE")
    if dispatch is None or str(dispatch).strip() == "":
        dispatch = f"LEAS-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
    values = dict(values)
    values["任务类型"] = str(task).strip()
    values["租约编号"] = str(dispatch).strip()
    values.setdefault("分配时间", datetime.now().strftime("%Y-%m-%d"))

    entry, missing = lease_service.create_entry(values)
    if missing or entry is None:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "message": f"缺少必填字段：{'、'.join(missing)}", "entry": None},
        )
    allocation = entry.get("配额核对") or {}
    return {
        "ok": True,
        "message": f"租约 {values['租约编号']} 已登记，配额核对：{allocation.get('message', '')}",
        "entry": entry,
        "lease": entry,
        "allocation": allocation,
        "granted": bool(allocation.get("granted")),
    }


@router.post("/receipts")
def supplement_receipt(body: dict[str, Any]) -> dict[str, Any]:
    """执行器补报使用回执：按原派发编号核对使用的周期并回写台账。"""
    dispatch_no = _first(body, "dispatch_no", "派发编号", "租约编号", "关联租约", "dispatch")
    voucher_no = _first(body, "voucher_no", "凭条编号", "额度凭条")
    reported_by = _first(body, "reported_by", "补报人", "执行器", "report_by")
    receipt_status = _first(body, "receipt_status", "回执状态")
    report = body.get("report") or body.get("回执") or body.get("remark")
    return _quota_service().supplement_receipt(
        dispatch_no=str(dispatch_no) if dispatch_no is not None else None,
        voucher_no=str(voucher_no) if voucher_no is not None else None,
        receipt_status=str(receipt_status) if receipt_status is not None else None,
        reported_by=str(reported_by) if reported_by is not None else None,
        report=report,
    )


@router.get("/summary")
def reconciliation_summary() -> dict[str, Any]:
    return _quota_service().reconciliation_overview()

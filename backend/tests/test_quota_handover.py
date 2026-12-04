"""值班交接：配额周期核对表导入与租约核算的端到端验收场景。

覆盖任务书的全部关键不变量：
1. 导入 Q-A=20、Q-B=-1 时拒绝 Q-B 并返回输入问题，无效行不变成可用额度；
2. 旧周期先用 3 次，导入新版后仍能按原周期核到用量 3（关联实际凭条/派发编号）；
3. 旧周期凭条实际使用但回执丢失时，重复导入同一张核对表不返还占用，
   新周期未争用额度仍可签发；
4. 执行器补报后按原派发编号核对使用周期，更正后的 Q-B 可用于新租约；
5. 通用租约登记接口在登记请求中核对周期核对表并回写周期台账；
6. HTTP 接口、文本/文件导入、幂等去重与无效行更正。
"""
from __future__ import annotations

import pytest

from app.services import SERVICES
from app.services.quota_reconcile import ReconcileError, reconcile


@pytest.fixture
def qr(tmp_path):
    """每个用例使用独立的核对库，避免场景之间互相污染。"""
    original = reconcile.db_path
    reconcile.reset(str(tmp_path / "quota_reconcile.db"))
    try:
        yield reconcile
    finally:
        reconcile.db_path = original
        reconcile._init_schema()


@pytest.fixture
def client(qr):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 1. 无效行拒绝与输入问题
# ---------------------------------------------------------------------------

class TestInvalidRow:
    def test_negative_qb_rejected_with_input_problem_and_qa_accepted(self, qr):
        result = qr.import_table(
            rows=[
                {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20},
                {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1},
            ],
            table_no="HANDOVER-20261204",
            imported_by="交班人甲",
        )

        assert result["ok"] is True
        assert result["summary"] == {"total": 2, "accepted": 1, "rejected": 1, "status": "部分接受"}

        bad = result["rejected_rows"][0]
        assert bad["task_type"] == "Q-B"
        assert bad["outcome"] == "rejected"
        assert bad["code"] == "NEGATIVE_LIMIT"
        assert "Q-B" in bad["message"]
        assert "负" in bad["message"] or "无效" in bad["message"]
        assert result["problems"][0]["code"] == "NEGATIVE_LIMIT"
        assert result["errors"] and "Q-B" in result["errors"][0]

        # 无效额度不能变成可用额度：Q-B 没有任何周期版本
        assert qr.latest_version("Q-B") is None
        assert qr.list_versions(task_type="Q-B") == []

        # 合法的 Q-A=20 正常生效
        qa = qr.latest_version("Q-A")
        assert qa is not None
        assert qa["limit_value"] == 20
        assert qa["period_type"] == "daily"
        assert qa["used"] == 0
        assert qa["remaining"] == 20

        batch = qr.get_batch("HANDOVER-20261204")
        assert batch["accepted"] == 1
        assert batch["rejected"] == 1
        assert batch["imported_by"] == "交班人甲"

    def test_non_numeric_and_missing_task_are_input_problems(self, qr):
        result = qr.import_table(rows=[
            {"任务类型": "Q-C", "周期类型": "每日", "最大调用": "abc"},
            {"周期类型": "每小时", "最大调用": 3},
        ])
        assert result["summary"]["rejected"] == 2
        codes = {row["code"] for row in result["rejected_rows"]}
        assert "INVALID_LIMIT" in codes
        assert "MISSING_TASK_TYPE" in codes
        assert qr.list_versions() == []

    def test_text_forms_supported(self, qr):
        # 任务=额度 的简写形式，周期取文件默认
        short = qr.import_table(content="Q-A=20\nQ-B=-1\n", default_period="每日")
        assert short["summary"]["accepted"] == 1
        assert short["rejected_rows"][0]["task_type"] == "Q-B"

        # 完整 CSV 形式：Q-A 每日 20、Q-B 每小时 4
        full = qr.import_table(content="任务类型,周期类型,最大调用\nQ-A,每日,20\nQ-B,每小时,4\n")
        assert full["summary"]["accepted"] == 2
        by_task = {v["task_type"]: v for v in full["accepted_versions"]}
        assert by_task["Q-A"]["limit_value"] == 20
        assert by_task["Q-A"]["period_type"] == "daily"
        assert by_task["Q-B"]["limit_value"] == 4
        assert by_task["Q-B"]["period_type"] == "hourly"

        # 空格与中文单位
        spaced = qr.import_table(content="Q-D 每日 7 次\n")
        assert spaced["accepted_versions"][0]["limit_value"] == 7


# ---------------------------------------------------------------------------
# 2. 旧周期用量在新版导入后仍按原周期核算
# ---------------------------------------------------------------------------

class TestPeriodContinuity:
    def test_old_three_usages_reconciled_against_original_version(self, qr):
        old = qr.import_table(
            table_no="OLD-QA-DAILY",
            rows=[{"任务类型": "Q-A", "周期类型": "每日", "最大调用": 10}],
            imported_by="前任交班人",
        )
        v1 = old["accepted_versions"][0]

        # 旧周期先受理 3 次（3 张实际派发的租约凭条）
        for i in range(1, 4):
            allocation = qr.allocate("Q-A", dispatch_no=f"DISP-OLD-{i:03d}")
            assert allocation["granted"] is True
            assert allocation["version_id"] == v1["id"]
            assert allocation["voucher_no"]

        # 交班导入新版核对表（Q-A=20；同文件 Q-B=-1 被拒）
        new = qr.import_table(
            table_no="NEW-QA-HANDOVER",
            rows=[
                {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20},
                {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1},
            ],
            imported_by="交班人甲",
        )
        v2 = new["accepted_versions"][0]
        assert v2["id"] > v1["id"]
        assert qr.latest_version("Q-A")["id"] == v2["id"]

        # 按原周期版本核到用量 3，且每笔都关联实际凭条与派发编号
        ledger = qr.period_ledger(version_id=v1["id"])
        assert ledger["limit"] == 10
        assert ledger["used"] == 3
        assert ledger["remaining"] == 7
        assert ledger["voucher_count"] == 3
        assert {v["dispatch_no"] for v in ledger["vouchers"]} == {
            "DISP-OLD-001", "DISP-OLD-002", "DISP-OLD-003",
        }
        assert all(v["version_id"] == v1["id"] for v in ledger["vouchers"])
        grant_entries = [e for e in ledger["entries"] if e["kind"] == "额度凭条签发"]
        assert len(grant_entries) == 3
        assert {e["dispatch_no"] for e in grant_entries} == {
            "DISP-OLD-001", "DISP-OLD-002", "DISP-OLD-003",
        }

        # 新版周期从零开始，不被旧占用污染
        v2_after = qr.get_version(v2["id"])
        assert v2_after["used"] == 0
        assert v2_after["remaining"] == 20


# ---------------------------------------------------------------------------
# 3. 丢失回执的旧凭条 + 重复导入幂等 + 新周期额度仍可发出
# ---------------------------------------------------------------------------

class TestIdempotentHandover:
    def test_lost_receipt_occupation_survives_duplicate_import(self, qr):
        old = qr.import_table(
            table_no="OLD-QA",
            rows=[{"任务类型": "Q-A", "周期类型": "每日", "最大调用": 10}],
        )
        v1 = old["accepted_versions"][0]

        # 交班时刻一份旧周期凭条已实际被执行器使用，但回执丢失（不补报）
        lost = qr.allocate("Q-A", dispatch_no="DISP-HANDOVER-LOST")
        assert lost["granted"] is True
        assert lost["version_id"] == v1["id"]

        table_rows = [{"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20}]
        first = qr.import_table(rows=table_rows, table_no="HANDOVER-QA-20")
        v2 = first["accepted_versions"][0]
        assert first["idempotent"] is False
        assert len(qr.list_batches()) == 2

        # 重复导入同一张核对表（带相同表号）
        dup_same_no = qr.import_table(rows=table_rows, table_no="HANDOVER-QA-20")
        assert dup_same_no["idempotent"] is True
        assert dup_same_no["batch_no"] == "HANDOVER-QA-20"

        # 再以纯内容重复导入（无表号，走内容指纹）
        dup_fingerprint = qr.import_table(rows=table_rows)
        assert dup_fingerprint["idempotent"] is True

        # 配额变更只生效一次：批次与版本数量不变，Q-A 只有旧/新两份版本
        assert len(qr.list_batches()) == 2
        qa_versions = qr.list_versions(task_type="Q-A")
        assert [v["limit_value"] for v in qa_versions] == [20, 10]
        assert [v["id"] for v in qa_versions] == [v2["id"], v1["id"]]

        # 重复导入不返还这份占用：旧周期用量仍是 1，凭条仍钉在旧版本且待回执
        old_ledger = qr.period_ledger(version_id=v1["id"])
        assert old_ledger["used"] == 1
        lost_voucher = qr.get_voucher_by_dispatch("DISP-HANDOVER-LOST")
        assert lost_voucher["version_id"] == v1["id"]
        assert lost_voucher["status"] == "待回执"
        assert lost_voucher["receipt_at"] is None

        # 新周期未争用的额度仍可发出，且记到新版本
        fresh = qr.allocate("Q-A", dispatch_no="DISP-NEW-AFTER-HANDOVER")
        assert fresh["granted"] is True
        assert fresh["version_id"] == v2["id"]
        assert qr.get_version(v2["id"])["used"] == 1
        assert qr.get_version(v1["id"])["used"] == 1

        # 其他任务类型的请求不受影响
        other = qr.import_table(
            table_no="QB-HOURLY",
            rows=[{"任务类型": "Q-B", "周期类型": "每小时", "最大调用": 4}],
        )
        assert other["summary"]["accepted"] == 1
        assert qr.allocate("Q-B", dispatch_no="DISP-QB-ANY")["granted"] is True

    def test_same_table_no_different_content_conflicts(self, qr):
        qr.import_table(table_no="CHECK-1", rows=[
            {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20}])
        with pytest.raises(ReconcileError) as exc:
            qr.import_table(table_no="CHECK-1", rows=[
                {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 30}])
        assert exc.value.code == "TABLE_NO_CONFLICT"


# ---------------------------------------------------------------------------
# 4. 补报按派发编号核对周期；更正后的 Q-B 用于新租约
# ---------------------------------------------------------------------------

class TestLateReportAndCorrection:
    def test_supplement_by_dispatch_and_corrected_qb(self, qr):
        # 旧 Q-B 每小时版本，一张旧凭条已派发、使用答复迟到
        old_qb = qr.import_table(
            table_no="OLD-QB-HOURLY",
            rows=[{"任务类型": "Q-B", "周期类型": "每小时", "最大调用": 2}],
        )
        vb1 = old_qb["accepted_versions"][0]
        late = qr.allocate("Q-B", dispatch_no="DISP-QB-LATE-1")
        assert late["granted"] is True
        assert late["version_id"] == vb1["id"]

        # 交班导入里 Q-B=-1 被拒绝：不产生新版本，最新仍是旧周期版本
        bad = qr.import_table(
            table_no="BAD-QB-IMPORT",
            rows=[{"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1}],
        )
        bad_row_id = bad["rejected_rows"][0]["id"]
        assert qr.latest_version("Q-B")["id"] == vb1["id"]

        # 执行器补报：按原派发编号核对使用的周期
        report = qr.supplement_receipt(
            dispatch_no="DISP-QB-LATE-1",
            reported_by="执行器乙",
            report={"result": "used", "note": "交班时已实际执行"},
        )
        assert report["ok"] is True
        assert report["period"]["version_id"] == vb1["id"]
        assert report["period"]["period_type"] == "hourly"
        assert report["period"]["task_type"] == "Q-B"

        voucher = qr.get_voucher_by_dispatch("DISP-QB-LATE-1")
        assert voucher["status"] == "已回执"
        assert voucher["receipt_source"] == "执行器补报"
        assert voucher["version_id"] == vb1["id"]
        assert "交班时已实际执行" in (voucher["report_payload"] or "")

        ledger = qr.period_ledger(version_id=vb1["id"])
        assert any(
            e["kind"] == "回执补报核对" and e["dispatch_no"] == "DISP-QB-LATE-1"
            and str(vb1["id"]) in e["message"]
            for e in ledger["entries"]
        )
        # 补报不改变占用量（签发时已占用）
        assert ledger["used"] == 1

        # 导入人员更正无效行：Q-B 每小时 4 次生效为新周期版本
        corrected = qr.correct_invalid_row(
            bad_row_id, limit=4, period_type="每小时", corrected_by="交班人甲",
        )
        vb2 = corrected["version"]
        assert vb2["task_type"] == "Q-B"
        assert vb2["period_type"] == "hourly"
        assert vb2["limit_value"] == 4
        assert qr.latest_version("Q-B")["id"] == vb2["id"]
        assert corrected["row"]["corrected_from_row_id"] == bad_row_id

        # 更正后的 Q-B 用于新租约：4 次全部受理，第 5 次拒受
        for i in range(1, 5):
            allocation = qr.allocate("Q-B", dispatch_no=f"DISP-QB-NEW-{i}")
            assert allocation["granted"] is True
            assert allocation["version_id"] == vb2["id"]
        fifth = qr.allocate("Q-B", dispatch_no="DISP-QB-NEW-5")
        assert fifth["granted"] is False
        assert fifth["code"] == "QUOTA_EXHAUSTED"
        assert qr.get_version(vb2["id"])["used"] == 4

        # 旧周期 Q-B 核算保持不变
        assert qr.get_version(vb1["id"])["used"] == 1

    def test_correction_still_invalid_returns_input_problem(self, qr):
        bad = qr.import_table(rows=[
            {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1}])
        row_id = bad["rejected_rows"][0]["id"]
        with pytest.raises(ReconcileError) as exc:
            qr.correct_invalid_row(row_id, limit=-9)
        assert exc.value.code in ("NEGATIVE_LIMIT", "INVALID_LIMIT")
        # 仍然没有可用的 Q-B 新版本
        assert qr.latest_version("Q-B") is None

    def test_supplement_unknown_dispatch_raises(self, qr):
        with pytest.raises(ReconcileError) as exc:
            qr.supplement_receipt(dispatch_no="DISP-NOT-EXIST")
        assert exc.value.code == "VOUCHER_NOT_FOUND"

    def test_allocation_idempotent_by_dispatch(self, qr):
        qr.import_table(rows=[{"任务类型": "Q-A", "周期类型": "每日", "最大调用": 5}])
        first = qr.allocate("Q-A", dispatch_no="DUP-DISP")
        second = qr.allocate("Q-A", dispatch_no="DUP-DISP")
        assert first["granted"] and second["granted"]
        assert second["duplicated"] is True
        assert first["voucher_no"] == second["voucher_no"]
        assert qr.latest_version("Q-A")["used"] == 1


# ---------------------------------------------------------------------------
# 5. 通用租约登记链路集成
# ---------------------------------------------------------------------------

class TestLeaseRegistrationIntegration:
    def test_create_lease_checks_table_and_writes_ledger(self, qr):
        qr.import_table(table_no="LEASE-INT", rows=[
            {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 2}])
        lease_service = SERVICES["lease"]

        entry, missing = lease_service.create_entry({
            "租约编号": "LEAS-QA-001",
            "任务类型": "Q-A",
            "分配时间": "2026-12-04",
            "过期时间": "2026-12-05",
            "负责人": "调度员",
        })
        assert missing == []
        assert entry is not None
        assert entry["status"] == "草稿"
        assert entry["配额结果"] == "受理"
        assert entry["凭条编号"].startswith("QP-")
        assert entry["配额核对"]["granted"] is True
        assert entry["周期版本"] == f"V{entry['配额核对']['version_id']}"

        ledger = qr.period_ledger(task_type="Q-A")
        assert any(
            e["dispatch_no"] == "LEAS-QA-001" and e["kind"] == "额度凭条签发"
            for e in ledger["entries"]
        )

        entry2, _ = lease_service.create_entry({
            "租约编号": "LEAS-QA-002", "任务类型": "Q-A", "分配时间": "2026-12-04"})
        assert entry2["配额结果"] == "受理"

        entry3, _ = lease_service.create_entry({
            "租约编号": "LEAS-QA-003", "任务类型": "Q-A", "分配时间": "2026-12-04"})
        assert entry3["abnormal"] is True
        assert entry3["配额结果"] == "拒受"
        assert "配额" in entry3["附注"]

        assert qr.latest_version("Q-A")["used"] == 2

    def test_lease_for_untracked_task_still_registers(self, qr):
        lease_service = SERVICES["lease"]
        entry, missing = lease_service.create_entry({
            "租约编号": "LEAS-UNKNOWN-1", "任务类型": "Q-ZZZ", "分配时间": "2026-12-04"})
        assert missing == []
        assert entry["配额结果"] == "未核对"
        assert entry["abnormal"] is False

    def test_quota_service_snapshot_contains_reconciliation(self, qr):
        qr.import_table(rows=[{"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20}])
        snap = SERVICES["quota"].domain_snapshot()
        assert snap["module"] == "quota"
        assert "count" in snap
        assert snap["reconciliation"]["version_count"] == 1
        assert snap["reconciliation"]["batch_count"] == 1


# ---------------------------------------------------------------------------
# 6. HTTP 接口
# ---------------------------------------------------------------------------

class TestHttpApi:
    def test_full_handover_flow_over_http(self, client):
        # 导入含无效行的核对表
        resp = client.post("/api/quota/import", json={"rows": [
            {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20},
            {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1},
        ]})
        assert resp.status_code == 200
        data = resp.json()
        assert data["summary"]["rejected"] == 1
        bad_row_id = data["rejected_rows"][0]["id"]
        assert data["rejected_rows"][0]["task_type"] == "Q-B"

        # 两段式 GET 路径由核对路由处理（不被通用 entry 路由拦截成 422）
        assert client.get("/api/quota/batches").status_code == 200
        assert client.get("/api/quota/versions").status_code == 200
        assert client.get("/api/quota/vouchers").status_code == 200
        assert client.get("/api/quota/summary").status_code == 200
        assert client.get("/api/quota/batches").status_code == 200

        # 重复导入幂等
        dup = client.post("/api/quota/import", json={"rows": [
            {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20},
            {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1},
        ]}).json()
        assert dup["idempotent"] is True

        # 登记租约 -> 核对 Q-A 周期表 -> 签发凭条
        alloc = client.post("/api/quota/allocations", json={"values": {
            "任务类型": "Q-A", "租约编号": "HTTP-DISP-1", "分配时间": "2026-12-04"}})
        assert alloc.status_code == 200
        alloc_json = alloc.json()
        assert alloc_json["granted"] is True
        assert alloc_json["entry"]["配额结果"] == "受理"

        # 执行器补报
        receipt = client.post("/api/quota/receipts", json={
            "dispatch_no": "HTTP-DISP-1", "reported_by": "执行器丙"})
        assert receipt.status_code == 200
        assert receipt.json()["period"]["task_type"] == "Q-A"

        # 按派发编号查凭条与周期
        lookup = client.get("/api/quota/vouchers/dispatch/HTTP-DISP-1")
        assert lookup.status_code == 200
        assert lookup.json()["voucher"]["dispatch_no"] == "HTTP-DISP-1"
        assert lookup.json()["voucher"]["status"] == "已回执"

        # 更正 Q-B 无效行 -> 新租约可用
        correct = client.post("/api/quota/correct", json={
            "row_id": bad_row_id, "最大调用": 4, "周期类型": "每小时",
            "corrected_by": "交班人甲"})
        assert correct.status_code == 200
        assert correct.json()["version"]["limit_value"] == 4

        qb_alloc = client.post("/api/quota/allocations", json={
            "任务类型": "Q-B", "dispatch_no": "HTTP-QB-1"})
        assert qb_alloc.status_code == 200
        assert qb_alloc.json()["granted"] is True
        assert qb_alloc.json()["allocation"]["period_type"] == "hourly"

        # 文本原始请求体导入
        text_resp = client.post(
            "/api/quota/import",
            content="Q-C,每周,7\n",
            headers={"Content-Type": "text/csv"},
        )
        assert text_resp.status_code == 200
        assert text_resp.json()["summary"]["accepted"] == 1

        # multipart 文件上传
        files = {"file": ("shift-check.csv", "Q-D,每月,3\n".encode("utf-8"), "text/csv")}
        file_resp = client.post("/api/quota/import-file", files=files)
        assert file_resp.status_code == 200
        assert file_resp.json()["summary"]["accepted"] == 1
        assert file_resp.json()["accepted_versions"][0]["task_type"] == "Q-D"

        # 未知派发编号补报 -> 400 结构化错误
        missing = client.post("/api/quota/receipts", json={"dispatch_no": "NOPE"})
        assert missing.status_code == 400
        assert missing.json()["code"] == "VOUCHER_NOT_FOUND"

    def test_generic_lease_endpoint_still_works_with_quota(self, client):
        client.post("/api/quota/import", json={"rows": [
            {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 1}]})
        resp = client.post("/api/lease", json={"values": {
            "租约编号": "GENERIC-LEASE-1", "任务类型": "Q-A", "分配时间": "2026-12-04"}})
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["entry"]["配额结果"] == "受理"
        # 额度只有 1，第二张租约被拒受并标记异常
        resp2 = client.post("/api/lease", json={"values": {
            "租约编号": "GENERIC-LEASE-2", "任务类型": "Q-A", "分配时间": "2026-12-04"}})
        assert resp2.json()["entry"]["abnormal"] is True

    def test_generic_callback_registration_reconciles_period(self, client):
        # 旧 Q-B 周期 + 一张已派发、回执迟到的凭条
        client.post("/api/quota/import", json={"table_no": "CB-OLD", "rows": [
            {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": 2}]})
        alloc = client.post("/api/quota/allocations", json={
            "values": {"任务类型": "Q-B", "租约编号": "CB-DISP-1"}}).json()
        old_version = alloc["allocation"]["version_id"]

        # 执行器通过通用「回执核验」登记补报：关联租约填原派发编号
        resp = client.post("/api/callback", json={"values": {
            "回执编号": "CALL-SUPP-1",
            "关联租约": "CB-DISP-1",
            "回执状态": "已回执",
            "回执时间": "2026-12-04 09:30:00",
            "负责人": "执行器戊",
        }})
        assert resp.status_code == 200
        cb_entry = resp.json()["entry"]
        assert cb_entry["周期核对"]["version_id"] == old_version
        assert cb_entry["周期核对"]["period_type"] == "hourly"

        voucher = client.get("/api/quota/vouchers/dispatch/CB-DISP-1").json()["voucher"]
        assert voucher["status"] == "已回执"

    def test_correction_alias_route(self, client):
        imp = client.post("/api/quota/import", json={"rows": [
            {"任务类型": "Q-B", "周期类型": "每小时", "最大调用": -1}]}).json()
        row_id = imp["rejected_rows"][0]["id"]
        resp = client.post(f"/api/quota/rows/{row_id}/correct", json={
            "最大调用": 4, "周期类型": "每小时"})
        assert resp.status_code == 200
        assert resp.json()["version"]["limit_value"] == 4

    def test_reconcile_alias_prefix(self, client):
        resp = client.post("/api/reconcile/import", json={"rows": [
            {"任务类型": "Q-A", "周期类型": "每日", "最大调用": 20}]})
        assert resp.status_code == 200
        assert resp.json()["summary"]["accepted"] == 1
        assert client.get("/api/reconcile/versions").status_code == 200
        assert client.get("/api/reconcile/summary").json()["version_count"] == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

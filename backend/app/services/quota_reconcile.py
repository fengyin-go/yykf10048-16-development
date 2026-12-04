"""配额周期核对表领域引擎。

值班交接时导入「周期核对表」：每行描述一个任务类型在某个周期（每日/每小时…）
内可受理的次数。导入按核对表内容指纹幂等去重；无效行被拒绝并结构化返回输入
问题，绝不落成可用额度；导入人员可以更正无效行。

同一任务类型的每次验收导入都会生成一份新的「周期版本」。租约登记时按当前最新
已验收版本签发额度凭条并把占用/申请结果回写周期台账，凭条永远钉在签发时的版本
上，因此导入新版后，旧周期的消费仍能按原版本、原派发编号核算；执行器迟到的回执
按派发编号补报，不改变占用归属，也不会因重复导入而返还占用。

持久化使用与主仓库同一个 SQLite 数据库文件旁的独立表（qr_*），每次操作使用
短连接，可被 FastAPI 线程池与直接服务调用共同使用。
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from app.store import store


class ReconcileError(Exception):
    """领域输入/状态错误，携带稳定错误码。"""

    def __init__(self, message: str, code: str = "RECONCILE_ERROR", details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# 行解析与周期归一化
# ---------------------------------------------------------------------------

TASK_KEYS = (
    "任务类型", "任务编码", "任务", "配额名称", "名称", "类型", "code", "key",
    "task_type", "task", "type", "name",
)
PERIOD_KEYS = (
    "周期类型", "周期单位", "周期", "计费周期", "时间窗口", "window",
    "period_type", "period", "cycle",
)
LIMIT_KEYS = (
    "最大调用", "最大额度", "配额上限", "额度上限", "调用上限", "调用次数",
    "次数", "配额", "额度", "上限", "限额", "limit", "quota", "max",
    "capacity", "count", "amount", "value",
)
ROW_LIST_KEYS = (
    "rows", "items", "data", "records", "entries", "lines", "table",
    "checklist", "check_rows", "checklist_rows", "核对行", "核对明细", "导入行",
)
CONTENT_KEYS = (
    "content", "text", "csv", "raw", "file_content", "body", "file",
    "核对文件", "核对表内容", "文件内容", "content_text",
)

PERIOD_ALIASES: dict[str, tuple[str, str]] = {
    "每日": ("daily", "每日"), "每天": ("daily", "每日"), "日报": ("daily", "每日"),
    "日": ("daily", "每日"), "天": ("daily", "每日"), "daily": ("daily", "每日"),
    "day": ("daily", "每日"), "d": ("daily", "每日"), "1d": ("daily", "每日"),
    "每小时": ("hourly", "每小时"), "小时": ("hourly", "每小时"), "时": ("hourly", "每小时"),
    "hourly": ("hourly", "每小时"), "hour": ("hourly", "每小时"), "h": ("hourly", "每小时"),
    "1h": ("hourly", "每小时"),
    "每周": ("weekly", "每周"), "周": ("weekly", "每周"), "weekly": ("weekly", "每周"),
    "week": ("weekly", "每周"), "w": ("weekly", "每周"),
    "每月": ("monthly", "每月"), "月": ("monthly", "每月"), "monthly": ("monthly", "每月"),
    "month": ("monthly", "每月"), "m": ("monthly", "每月"),
}

_UNIT_TAIL = re.compile(r"^\s*(-?\d+)\s*(?:次|回|遍|calls?|times?)?\s*$", re.IGNORECASE)
_INT_RE = re.compile(r"^-?\d+$")


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_period(value: Any, default: str = "每日") -> tuple[str, str, str | None]:
    """返回 (period_code, period_label, explicit_period_key)。

    可识别每日/每小时/每周/每月别名；形如 2026-12-04 / 2026-12-04T10 的值
    被当作显式周期键。无法识别的非空值原样作为周期编码。
    """
    if value is None or str(value).strip() == "":
        code, label = PERIOD_ALIASES[default] if default in PERIOD_ALIASES else (default, default)
        return code, label, None
    raw = str(value).strip()
    low = raw.lower()
    if raw in PERIOD_ALIASES:
        code, label = PERIOD_ALIASES[raw]
        return code, label, None
    if low in PERIOD_ALIASES:
        code, label = PERIOD_ALIASES[low]
        return code, label, None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}(?::\d{2})?)?", raw):
        return "custom", raw, raw
    # 形如 2026W49 / 2026-12 / 20261204 等显式周期键
    if re.fullmatch(r"[\w一-龥\-:]{2,32}", raw):
        return f"custom:{raw}", raw, raw
    return raw, raw, None


def parse_limit(value: Any) -> tuple[int | None, str | None]:
    if value is None:
        return None, "缺少额度数值"
    if isinstance(value, bool):
        return None, "额度必须是整数次数"
    if isinstance(value, int):
        return value, None
    if isinstance(value, float):
        if not value.is_integer():
            return None, f"额度 {value} 不是整数次数"
        return int(value), None
    text = str(value).strip()
    match = _UNIT_TAIL.match(text)
    if match:
        return int(match.group(1)), None
    if _INT_RE.match(text):
        return int(text), None
    return None, f"额度「{text}」不是有效的整数次数"


def _pick_key(mapping: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None and str(mapping[key]).strip() != "":
            return mapping[key]
    # 退化为大小写不敏感 / 包含匹配，兼容前端或外部脚本的不同命名
    lowered = {str(k).strip().lower(): v for k, v in mapping.items()}
    for key in keys:
        if key.lower() in lowered and lowered[key.lower()] is not None:
            val = lowered[key.lower()]
            if str(val).strip() != "":
                return val
    return None


def parse_text_rows(content: str, default_period: str = "每日") -> list[dict[str, Any]]:
    """把核对文件文本解析为原始行字典列表。

    支持：
      Q-A,每日,20 / Q-A，每日，20 / Q-A\t每日\t20
      Q-A 每日 20 次 / Q-A=20（周期取文件默认）
      Q-A=每日=20 / Q-A:每日:20 / Q-A|每日|20
      带表头（任务类型,周期类型,最大调用）的 CSV。
    """
    rows: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        cells: list[str] = []
        if re.search(r"[,，\t|；;]", line):
            cells = [c.strip() for c in re.split(r"[,，\t|；;]", line) if c.strip() != ""]
        elif "=" in line or "：" in line or ":" in line:
            cells = [c.strip() for c in re.split(r"[=：:]", line) if c.strip() != ""]
        else:
            cells = [c.strip() for c in line.split() if c.strip()]
        if not cells:
            continue
        # 表头行跳过
        joined = "".join(cells)
        if any(h in joined for h in ("任务类型", "任务编码", "task_type")) and any(
            h in joined for h in ("最大调用", "额度", "上限", "limit", "quota")
        ):
            continue
        parsed: dict[str, Any] = {"_line": line_no, "_raw": line}
        int_index = next((i for i, c in enumerate(cells) if parse_limit(c)[0] is not None), None)
        if len(cells) >= 3 and int_index is not None:
            limit_cell = cells[int_index]
            rest = [c for i, c in enumerate(cells) if i != int_index]
            # 周期单元格：能归一化为已知周期别名，或本身是显式周期键
            period_cell = None
            for c in rest:
                code, _label, key = normalize_period(c)
                if c in PERIOD_ALIASES or code in ("daily", "hourly", "weekly", "monthly") \
                        or (key is not None and key != c):
                    period_cell = c
                    break
            task_cell = next((c for c in rest if c != period_cell), rest[0])
            parsed["任务类型"] = task_cell
            parsed["周期类型"] = period_cell or default_period
            parsed["最大调用"] = limit_cell
        elif len(cells) == 2:
            first_limit, _ = parse_limit(cells[0])
            second_limit, _ = parse_limit(cells[1])
            if second_limit is not None and first_limit is None:
                parsed["任务类型"] = cells[0]
                parsed["周期类型"] = default_period
                parsed["最大调用"] = cells[1]
            elif first_limit is not None and second_limit is None:
                parsed["任务类型"] = cells[1]
                parsed["周期类型"] = default_period
                parsed["最大调用"] = cells[0]
            else:
                # 两个非数字单元格：任务 + 周期，缺额度
                parsed["任务类型"] = cells[0]
                parsed["周期类型"] = cells[1]
                parsed["最大调用"] = None
        else:
            # 单单元格，尝试 Q-A=20 之外的兜底：整行作为任务，额度缺失
            parsed["任务类型"] = cells[0]
            parsed["周期类型"] = default_period
            parsed["最大调用"] = None
        parsed["_line"] = line_no
        parsed["_raw"] = line
        rows.append(parsed)
    return rows


def normalize_row(row: Any, index: int, default_period: str = "每日") -> dict[str, Any]:
    """把任意来源的一行归一化为校验后的结构。"""
    if isinstance(row, str):
        parsed_rows = parse_text_rows(row, default_period)
        if parsed_rows:
            parsed = parsed_rows[0]
        else:
            parsed = {"_raw": row, "任务类型": row}
    elif isinstance(row, dict):
        parsed = dict(row)
    else:
        parsed = {"_raw": str(row), "任务类型": str(row)}

    raw = str(parsed.get("_raw") or "").strip() or json.dumps(row, ensure_ascii=False, default=str)
    task = _pick_key(parsed, TASK_KEYS)
    period_raw = _pick_key(parsed, PERIOD_KEYS)
    limit_raw = _pick_key(parsed, LIMIT_KEYS)

    task_type = str(task).strip() if task is not None else ""
    period_code, period_label, period_key = normalize_period(period_raw, default_period)
    limit_value, limit_problem = parse_limit(limit_raw)

    problems: list[dict[str, str]] = []
    if not task_type:
        problems.append({
            "code": "MISSING_TASK_TYPE", "field": "任务类型",
            "message": f"第 {index} 行缺少任务类型，无法核对配额",
        })
    if limit_problem:
        problems.append({
            "code": "INVALID_LIMIT", "field": "最大调用",
            "message": f"第 {index} 行「{task_type or '未知任务'}」{limit_problem}",
        })
    elif limit_value is not None and limit_value < 0:
        problems.append({
            "code": "NEGATIVE_LIMIT", "field": "最大调用",
            "message": f"任务 {task_type} 的额度 {limit_value} 无效：周期配额次数不能为负数，该行已拒绝",
        })

    return {
        "index": index,
        "raw": raw,
        "task_type": task_type,
        "period_type": period_code,
        "period_label": period_label,
        "period_key": period_key,
        "limit": limit_value,
        "limit_raw": None if limit_raw is None else str(limit_raw).strip(),
        "problems": problems,
        "valid": not problems,
    }


def fingerprint_rows(normalized: list[dict[str, Any]]) -> str:
    lines = []
    for row in normalized:
        limit = row["limit"] if row["limit"] is not None else (row["limit_raw"] or "")
        lines.append("\x1f".join([
            row["task_type"].strip().casefold(),
            row["period_type"],
            str(limit),
        ]))
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 持久化引擎
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS qr_batch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no TEXT NOT NULL UNIQUE,
    table_no TEXT,
    fingerprint TEXT NOT NULL UNIQUE,
    file_name TEXT,
    imported_by TEXT,
    source TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    accepted INTEGER NOT NULL DEFAULT 0,
    rejected INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '{}',
    note TEXT
);
CREATE TABLE IF NOT EXISTS qr_row (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    row_index INTEGER NOT NULL,
    raw TEXT,
    task_type TEXT,
    period_type TEXT,
    period_label TEXT,
    period_key TEXT,
    limit_value INTEGER,
    limit_raw TEXT,
    outcome TEXT NOT NULL,
    problem_code TEXT,
    problem_message TEXT,
    version_id INTEGER,
    corrected_from_row_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qr_row_batch ON qr_row(batch_id);
CREATE INDEX IF NOT EXISTS qr_row_task ON qr_row(task_type);
CREATE TABLE IF NOT EXISTS qr_version (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type TEXT NOT NULL,
    period_type TEXT NOT NULL,
    period_label TEXT,
    period_key TEXT,
    version_seq INTEGER NOT NULL,
    limit_value INTEGER NOT NULL,
    batch_id INTEGER NOT NULL,
    row_id INTEGER,
    source TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qr_version_task ON qr_version(task_type, id);
CREATE TABLE IF NOT EXISTS qr_voucher (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_no TEXT NOT NULL UNIQUE,
    dispatch_no TEXT,
    lease_id INTEGER,
    task_type TEXT NOT NULL,
    version_id INTEGER NOT NULL,
    period_type TEXT NOT NULL,
    period_key TEXT,
    amount INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT '待回执',
    receipt_source TEXT,
    receipt_at TEXT,
    report_payload TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qr_voucher_dispatch ON qr_voucher(dispatch_no);
CREATE INDEX IF NOT EXISTS qr_voucher_version ON qr_voucher(version_id);
CREATE TABLE IF NOT EXISTS qr_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER,
    task_type TEXT,
    period_type TEXT,
    period_key TEXT,
    dispatch_no TEXT,
    voucher_no TEXT,
    kind TEXT NOT NULL,
    result TEXT NOT NULL,
    amount INTEGER NOT NULL DEFAULT 0,
    balance_after INTEGER,
    message TEXT,
    ref_batch_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qr_ledger_version ON qr_ledger(version_id);
CREATE INDEX IF NOT EXISTS qr_ledger_dispatch ON qr_ledger(dispatch_no);
"""


class ReconcileEngine:
    """周期核对表、周期版本、凭条与台账的全部领域操作。"""

    def __init__(self, db_path: str | Path | None = None, clock: Callable[[], datetime] | None = None):
        if db_path is None:
            db_path = Path(store.path).parent / "quota_reconcile.sqlite3"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or datetime.now
        self._init_schema()

    # ----- 基础设施 -------------------------------------------------------

    def _now(self) -> str:
        return self._clock().strftime("%Y-%m-%d %H:%M:%S")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with sqlite3.connect(str(self.db_path), timeout=10) as conn:
            conn.executescript(_SCHEMA)

    def reset(self, db_path: str | Path | None = None) -> None:
        """测试辅助：切换到新的数据库并重建表结构。"""
        if db_path is not None:
            self.db_path = Path(db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self.db_path), timeout=10) as conn:
            for table in ("qr_ledger", "qr_voucher", "qr_version", "qr_row", "qr_batch"):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
        self._init_schema()

    @staticmethod
    def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    @staticmethod
    def _row_view(row: dict[str, Any]) -> dict[str, Any]:
        """补充面向调用方的稳定别名字段（code/message/problem）。"""
        view = dict(row)
        if row.get("outcome") == "rejected":
            view["code"] = row.get("problem_code")
            view["message"] = row.get("problem_message")
            view["problem"] = {
                "code": row.get("problem_code"),
                "field": "最大调用",
                "message": row.get("problem_message"),
            }
        return view

    def _batch_to_dict(self, conn: sqlite3.Connection, batch_id: int) -> dict[str, Any]:
        batch = self._dict(conn.execute("SELECT * FROM qr_batch WHERE id=?", (batch_id,)).fetchone())
        if batch is None:
            raise ReconcileError(f"核对批次 {batch_id} 不存在", "BATCH_NOT_FOUND")
        batch["rows"] = [
            dict(r) for r in conn.execute(
                "SELECT * FROM qr_row WHERE batch_id=? ORDER BY row_index, id", (batch_id,)
            ).fetchall()
        ]
        try:
            batch["payload"] = json.loads(batch.get("payload") or "{}")
        except json.JSONDecodeError:
            pass
        return batch

    # ----- 导入 -----------------------------------------------------------

    def import_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收 HTTP/服务层的宽松请求体，提取行与文件文本后导入。"""
        if not isinstance(payload, dict):
            return self.import_table(rows=payload if isinstance(payload, list) else [payload])
        rows = None
        for key in ROW_LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list) and value:
                rows = value
                break
        content = None
        for key in CONTENT_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                content = value
                break
        default_period = str(payload.get("period_type") or payload.get("周期类型") or "每日")
        kwargs = dict(
            table_no=payload.get("table_no") or payload.get("batch_no") or payload.get("table_id")
            or payload.get("核对表编号") or payload.get("批次号"),
            file_name=payload.get("file_name") or payload.get("文件名") or payload.get("核对文件"),
            imported_by=payload.get("imported_by") or payload.get("imported_by_name")
            or payload.get("交班人") or payload.get("负责人") or payload.get("operator"),
            source=payload.get("source") or "api",
            default_period=default_period,
        )
        if rows is not None:
            return self.import_table(rows=rows, **kwargs)
        if content is not None:
            return self.import_table(content=content, **kwargs)
        # 可能整个 payload 就是单行字典
        if any(k in payload for k in TASK_KEYS + PERIOD_KEYS + LIMIT_KEYS):
            return self.import_table(rows=[payload], **kwargs)
        raise ReconcileError("导入请求缺少核对行（rows）或核对文件内容（content）", "EMPTY_IMPORT")

    def import_table(
        self,
        rows: list[Any] | None = None,
        content: str | None = None,
        *,
        table_no: str | None = None,
        file_name: str | None = None,
        imported_by: str | None = None,
        source: str = "service",
        default_period: str = "每日",
    ) -> dict[str, Any]:
        if content is not None and not (rows):
            rows = parse_text_rows(content, default_period)
        if rows is None:
            rows = []
        normalized = [
            normalize_row(row, index=i + 1, default_period=default_period)
            for i, row in enumerate(rows)
        ]
        fingerprint = fingerprint_rows(normalized)
        valid_rows = [r for r in normalized if r["valid"]]
        invalid_rows = [r for r in normalized if not r["valid"]]

        with self._connect() as conn:
            # 同一张核对表（内容指纹相同）只生效一次配额变更
            existing = conn.execute(
                "SELECT id FROM qr_batch WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
            if existing is not None:
                batch = self._batch_to_dict(conn, existing["id"])
                return self._replay_result(batch, fingerprint, conn=conn)

            if table_no:
                dup_no = conn.execute(
                    "SELECT id, fingerprint FROM qr_batch WHERE table_no=?", (str(table_no),)
                ).fetchone()
                if dup_no is not None and dup_no["fingerprint"] != fingerprint:
                    raise ReconcileError(
                        f"核对表编号「{table_no}」已用于另一张内容不同的核对表",
                        "TABLE_NO_CONFLICT",
                        {"table_no": table_no},
                    )

            batch_no = table_no or self._generate_batch_no(conn)
            status = "已验收" if not invalid_rows else ("部分接受" if valid_rows else "已拒绝")
            cur = conn.execute(
                """INSERT INTO qr_batch
                   (batch_no, table_no, fingerprint, file_name, imported_by, source,
                    created_at, status, total, accepted, rejected, payload, note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    batch_no, str(table_no) if table_no else None, fingerprint,
                    file_name, imported_by, source, self._now(), status,
                    len(normalized), len(valid_rows), len(invalid_rows),
                    json.dumps({"default_period": default_period}, ensure_ascii=False),
                    None,
                ),
            )
            batch_id = cur.lastrowid

            accepted_versions: list[dict[str, Any]] = []
            for row in normalized:
                problem = row["problems"][0] if row["problems"] else None
                if row["valid"]:
                    seq = conn.execute(
                        "SELECT COALESCE(MAX(version_seq),0)+1 AS seq FROM qr_version WHERE task_type=?",
                        (row["task_type"],),
                    ).fetchone()["seq"]
                    row_cur = conn.execute(
                        """INSERT INTO qr_row
                           (batch_id, row_index, raw, task_type, period_type, period_label,
                            period_key, limit_value, limit_raw, outcome, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            batch_id, row["index"], row["raw"], row["task_type"],
                            row["period_type"], row["period_label"], row["period_key"],
                            row["limit"], row["limit_raw"], "accepted", self._now(),
                        ),
                    )
                    row_id = row_cur.lastrowid
                    period_key = row["period_key"] or self._current_period_key(row["period_type"])
                    vcur = conn.execute(
                        """INSERT INTO qr_version
                           (task_type, period_type, period_label, period_key, version_seq,
                            limit_value, batch_id, row_id, source, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (
                            row["task_type"], row["period_type"], row["period_label"],
                            period_key, seq, row["limit"], batch_id, row_id, source, self._now(),
                        ),
                    )
                    version_id = vcur.lastrowid
                    conn.execute("UPDATE qr_row SET version_id=? WHERE id=?", (version_id, row_id))
                    conn.execute(
                        """INSERT INTO qr_ledger
                           (version_id, task_type, period_type, period_key, kind, result,
                            amount, balance_after, message, ref_batch_id, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            version_id, row["task_type"], row["period_type"], period_key,
                            "核对表导入", "版本生效", row["limit"], row["limit"],
                            f"核对表 {batch_no} 验收：{row['task_type']} {row['period_label']} "
                            f"额度 {row['limit']} 次（周期版本 V{version_id}）",
                            batch_id, self._now(),
                        ),
                    )
                    accepted_versions.append(self.get_version(version_id, conn=conn) or {})
                else:
                    conn.execute(
                        """INSERT INTO qr_row
                           (batch_id, row_index, raw, task_type, period_type, period_label,
                            period_key, limit_value, limit_raw, outcome, problem_code,
                            problem_message, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            batch_id, row["index"], row["raw"], row["task_type"] or None,
                            row["period_type"], row["period_label"], row["period_key"],
                            row["limit"], row["limit_raw"], "rejected",
                            problem["code"] if problem else "INVALID_ROW",
                            problem["message"] if problem else "行无效",
                            self._now(),
                        ),
                    )

            batch = self._batch_to_dict(conn, batch_id)

        rejected_rows = [self._row_view(r) for r in batch["rows"] if r["outcome"] == "rejected"]
        problems = [
            {"row_id": r["id"], "row_index": r["row_index"], "task_type": r["task_type"],
             "code": r["problem_code"], "field": "最大调用", "message": r["problem_message"]}
            for r in rejected_rows
        ]
        message = (
            f"核对表 {batch_no} 导入完成：共 {batch['total']} 行，"
            f"接受 {batch['accepted']} 行，拒绝 {batch['rejected']} 行"
        )
        if invalid_rows:
            message += "；无效行未生成可用额度，可更正后重新导入"
        accepted_row_views = [self._row_view(r) for r in batch["rows"] if r["outcome"] == "accepted"]
        return {
            "ok": True,
            "success": not invalid_rows,
            "idempotent": False,
            "message": message,
            "batch_no": batch_no,
            "fingerprint": fingerprint,
            "batch": batch,
            "accepted": accepted_versions,
            "accepted_versions": accepted_versions,
            "accepted_rows": accepted_row_views,
            "rejected": rejected_rows,
            "rejected_rows": rejected_rows,
            "invalid_rows": rejected_rows,
            "failed_rows": rejected_rows,
            "problems": problems,
            "errors": [p["message"] for p in problems],
            "summary": {
                "total": batch["total"], "accepted": batch["accepted"],
                "rejected": batch["rejected"], "status": status,
            },
        }

    def _replay_result(self, batch: dict[str, Any], fingerprint: str,
                       conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        rejected_rows = [self._row_view(r) for r in batch["rows"] if r["outcome"] == "rejected"]
        accepted = []
        for row in batch["rows"]:
            if row["outcome"] == "accepted" and row.get("version_id"):
                version = self.get_version(row["version_id"], conn=conn) if conn is not None \
                    else self.get_version(row["version_id"])
                if version:
                    accepted.append(version)
        problems = [
            {"row_id": r["id"], "row_index": r["row_index"], "task_type": r["task_type"],
             "code": r["problem_code"], "field": "最大调用", "message": r["problem_message"]}
            for r in rejected_rows
        ]
        return {
            "ok": True,
            "success": not rejected_rows,
            "idempotent": True,
            "message": f"核对表 {batch['batch_no']} 已导入过，重复导入只生效一次配额变更，本次未重复变更",
            "batch_no": batch["batch_no"],
            "fingerprint": fingerprint,
            "batch": batch,
            "accepted": accepted,
            "accepted_versions": accepted,
            "accepted_rows": [self._row_view(r) for r in batch["rows"] if r["outcome"] == "accepted"],
            "rejected": rejected_rows,
            "rejected_rows": rejected_rows,
            "invalid_rows": rejected_rows,
            "failed_rows": rejected_rows,
            "problems": problems,
            "errors": [p["message"] for p in problems],
            "summary": {
                "total": batch["total"], "accepted": batch["accepted"],
                "rejected": batch["rejected"], "status": batch["status"],
            },
        }

    def _generate_batch_no(self, conn: sqlite3.Connection) -> str:
        for _ in range(5):
            candidate = f"QB{self._clock().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
            if conn.execute("SELECT 1 FROM qr_batch WHERE batch_no=?", (candidate,)).fetchone() is None:
                return candidate
        return f"QB{self._clock().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}"

    def _current_period_key(self, period_code: str) -> str:
        now = self._clock()
        if period_code == "daily":
            return now.strftime("%Y-%m-%d")
        if period_code == "hourly":
            return now.strftime("%Y-%m-%dT%H")
        if period_code == "weekly":
            iso = now.isocalendar()
            return f"{iso.year}-W{iso.week:02d}"
        if period_code == "monthly":
            return now.strftime("%Y-%m")
        return now.strftime("%Y-%m-%d")

    # ----- 无效行更正 ------------------------------------------------------

    def correct_invalid_row(
        self,
        row_id: int,
        *,
        limit: Any = None,
        max_calls: Any = None,
        period_type: Any = None,
        task_type: str | None = None,
        corrected_by: str | None = None,
        source: str = "correction",
    ) -> dict[str, Any]:
        limit_value = limit if limit is not None else max_calls
        with self._connect() as conn:
            original = conn.execute("SELECT * FROM qr_row WHERE id=?", (row_id,)).fetchone()
            if original is None:
                raise ReconcileError(f"核对行 {row_id} 不存在", "ROW_NOT_FOUND")
            if original["outcome"] != "rejected":
                raise ReconcileError(
                    f"核对行 {row_id} 不是被拒绝的无效行，无需更正", "ROW_NOT_REJECTED"
                )
            new_task = (task_type or original["task_type"] or "").strip()
            new_period = period_type if period_type is not None else original["period_type"]
            normalized = normalize_row(
                {
                    "任务类型": new_task,
                    "周期类型": new_period,
                    "最大调用": limit_value if limit_value is not None else original["limit_raw"],
                },
                index=1,
                default_period=original["period_type"] or "每日",
            )
            if not normalized["valid"]:
                problem = normalized["problems"][0]
                raise ReconcileError(problem["message"], problem["code"], {"row_id": row_id, "problem": problem})

            corr_no = f"QB-CORR-{self._clock().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
            cur = conn.execute(
                """INSERT INTO qr_batch
                   (batch_no, table_no, fingerprint, file_name, imported_by, source,
                    created_at, status, total, accepted, rejected, payload, note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    corr_no, None, f"correction:{row_id}:{secrets.token_hex(4)}",
                    original["raw"], corrected_by, source, self._now(), "更正验收",
                    1, 1, 0,
                    json.dumps({"corrected_from_row_id": row_id}, ensure_ascii=False),
                    f"更正无效行 {row_id}",
                ),
            )
            batch_id = cur.lastrowid
            seq = conn.execute(
                "SELECT COALESCE(MAX(version_seq),0)+1 AS seq FROM qr_version WHERE task_type=?",
                (normalized["task_type"],),
            ).fetchone()["seq"]
            row_cur = conn.execute(
                """INSERT INTO qr_row
                   (batch_id, row_index, raw, task_type, period_type, period_label,
                    period_key, limit_value, limit_raw, outcome, corrected_from_row_id, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    batch_id, original["row_index"], normalized["raw"], normalized["task_type"],
                    normalized["period_type"], normalized["period_label"], normalized["period_key"],
                    normalized["limit"], normalized["limit_raw"], "accepted", row_id, self._now(),
                ),
            )
            new_row_id = row_cur.lastrowid
            period_key = normalized["period_key"] or self._current_period_key(normalized["period_type"])
            vcur = conn.execute(
                """INSERT INTO qr_version
                   (task_type, period_type, period_label, period_key, version_seq,
                    limit_value, batch_id, row_id, source, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    normalized["task_type"], normalized["period_type"], normalized["period_label"],
                    period_key, seq, normalized["limit"], batch_id, new_row_id, source, self._now(),
                ),
            )
            version_id = vcur.lastrowid
            conn.execute("UPDATE qr_row SET version_id=? WHERE id=?", (version_id, new_row_id))
            conn.execute(
                """INSERT INTO qr_ledger
                   (version_id, task_type, period_type, period_key, kind, result, amount,
                    balance_after, message, ref_batch_id, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    version_id, normalized["task_type"], normalized["period_type"], period_key,
                    "无效行更正", "版本生效", normalized["limit"], normalized["limit"],
                    f"更正行 {row_id} 后生效：{normalized['task_type']} {normalized['period_label']} "
                    f"额度 {normalized['limit']} 次（周期版本 V{version_id}）",
                    batch_id, self._now(),
                ),
            )
            batch = self._batch_to_dict(conn, batch_id)
            version = self.get_version(version_id, conn=conn)

        return {
            "ok": True,
            "message": f"无效行 {row_id} 已更正并生成新周期版本 V{version_id}",
            "batch": batch,
            "row": self._row_view(next(r for r in batch["rows"] if r["id"] == new_row_id)),
            "version": version,
            "row_id": row_id,
            "version_id": version_id,
        }

    # ----- 查询 ------------------------------------------------------------

    def list_batches(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM qr_batch ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_batch(self, batch_no: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM qr_batch WHERE batch_no=? OR table_no=?", (batch_no, batch_no)
            ).fetchone()
            if row is None:
                raise ReconcileError(f"核对表 {batch_no} 不存在", "BATCH_NOT_FOUND")
            return self._batch_to_dict(conn, row["id"])

    def list_versions(self, task_type: str | None = None, period_type: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM qr_version WHERE 1=1"
        params: list[Any] = []
        if task_type:
            sql += " AND task_type=?"
            params.append(task_type.strip())
        if period_type:
            sql += " AND period_type=?"
            params.append(period_type.strip())
        sql += " ORDER BY id DESC"
        with self._connect() as conn:
            versions = [dict(r) for r in conn.execute(sql, params).fetchall()]
            return [self._version_summary(conn, v) for v in versions]

    def latest_version(self, task_type: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM qr_version WHERE task_type=? ORDER BY id DESC LIMIT 1",
                (task_type.strip(),),
            ).fetchone()
            if row is None:
                return None
            return self._version_summary(conn, dict(row))

    def get_version(self, version_id: int, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
        if conn is not None:
            row = conn.execute("SELECT * FROM qr_version WHERE id=?", (version_id,)).fetchone()
            return self._version_summary(conn, dict(row)) if row else None
        with self._connect() as c:
            row = c.execute("SELECT * FROM qr_version WHERE id=?", (version_id,)).fetchone()
            return self._version_summary(c, dict(row)) if row else None

    @staticmethod
    def _version_summary(conn: sqlite3.Connection, version: dict[str, Any]) -> dict[str, Any]:
        used = conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS used, COUNT(*) AS vouchers FROM qr_voucher "
            "WHERE version_id=? AND status!='已作废'",
            (version["id"],),
        ).fetchone()
        receipted = conn.execute(
            "SELECT COUNT(*) AS n FROM qr_voucher WHERE version_id=? AND status='已回执'",
            (version["id"],),
        ).fetchone()["n"]
        version["used"] = used["used"]
        version["voucher_count"] = used["vouchers"]
        version["receipted_count"] = receipted
        version["remaining"] = max(int(version["limit_value"]) - int(used["used"]), 0)
        return version

    def period_ledger(
        self,
        version_id: int | None = None,
        task_type: str | None = None,
        period_key: str | None = None,
    ) -> dict[str, Any]:
        """周期台账：按周期版本汇总用量并列出每笔凭条与台账流水。"""
        with self._connect() as conn:
            if version_id is not None:
                version = self.get_version(version_id, conn=conn)
                if version is None:
                    raise ReconcileError(f"周期版本 {version_id} 不存在", "VERSION_NOT_FOUND")
                vids = [version_id]
            else:
                sql = "SELECT * FROM qr_version WHERE 1=1"
                params: list[Any] = []
                if task_type:
                    sql += " AND task_type=?"
                    params.append(task_type.strip())
                if period_key:
                    sql += " AND period_key=?"
                    params.append(period_key)
                sql += " ORDER BY id ASC"
                versions = [self._version_summary(conn, dict(r)) for r in conn.execute(sql, params).fetchall()]
                return {
                    "task_type": task_type, "period_key": period_key,
                    "versions": versions,
                    "used_total": sum(v["used"] for v in versions),
                    "entries": self._ledger_entries(conn, task_type=task_type, period_key=period_key),
                }
            entries = self._ledger_entries(conn, version_id=version_id)
            vouchers = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM qr_voucher WHERE version_id=? ORDER BY id", (version_id,)
                ).fetchall()
            ]
            return {
                "version": version,
                "task_type": version["task_type"],
                "period_type": version["period_type"],
                "period_key": version["period_key"],
                "limit": version["limit_value"],
                "used": version["used"],
                "remaining": version["remaining"],
                "voucher_count": version["voucher_count"],
                "vouchers": vouchers,
                "entries": entries,
            }

    @staticmethod
    def _ledger_entries(
        conn: sqlite3.Connection,
        version_id: int | None = None,
        task_type: str | None = None,
        period_key: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM qr_ledger WHERE 1=1"
        params: list[Any] = []
        if version_id is not None:
            sql += " AND version_id=?"
            params.append(version_id)
        if task_type:
            sql += " AND task_type=?"
            params.append(task_type.strip())
        if period_key:
            sql += " AND period_key=?"
            params.append(period_key)
        sql += " ORDER BY id ASC"
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_vouchers(
        self,
        task_type: str | None = None,
        version_id: int | None = None,
        status: str | None = None,
        dispatch_no: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM qr_voucher WHERE 1=1"
        params: list[Any] = []
        if task_type:
            sql += " AND task_type=?"
            params.append(task_type.strip())
        if version_id is not None:
            sql += " AND version_id=?"
            params.append(version_id)
        if status:
            sql += " AND status=?"
            params.append(status.strip())
        if dispatch_no:
            sql += " AND dispatch_no=?"
            params.append(dispatch_no.strip())
        sql += " ORDER BY id DESC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_voucher_by_dispatch(self, dispatch_no: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM qr_voucher WHERE dispatch_no=? ORDER BY id DESC LIMIT 1",
                (str(dispatch_no).strip(),),
            ).fetchone()
            return dict(row) if row else None

    def get_voucher(self, voucher_no: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM qr_voucher WHERE voucher_no=?",
                (str(voucher_no).strip(),),
            ).fetchone()
            return dict(row) if row else None

    # ----- 租约登记时的配额核对与签发 -------------------------------------

    def allocate(
        self,
        task_type: str,
        dispatch_no: str | None = None,
        lease_id: int | None = None,
        *,
        amount: int = 1,
        operator: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """登记租约时核对周期核对表并签发凭条、回写台账。

        同一派发编号重复登记时返回原凭条（幂等），不重复占用。
        """
        task = str(task_type or "").strip()
        if not task:
            raise ReconcileError("租约缺少任务类型，无法核对周期核对表", "MISSING_TASK_TYPE")
        if amount <= 0:
            raise ReconcileError("租约占用额度必须为正整数", "INVALID_AMOUNT")
        ts = (at or self._clock()).strftime("%Y-%m-%d %H:%M:%S")

        with self._connect() as conn:
            if dispatch_no:
                existing = conn.execute(
                    "SELECT * FROM qr_voucher WHERE dispatch_no=? ORDER BY id DESC LIMIT 1",
                    (str(dispatch_no).strip(),),
                ).fetchone()
                if existing is not None:
                    voucher = dict(existing)
                    version = self.get_version(voucher["version_id"], conn=conn)
                    return self._allocation_result(
                        granted=True, duplicated=True, voucher=voucher, version=version,
                        message=f"派发编号 {dispatch_no} 已签发凭条 {voucher['voucher_no']}，沿用原周期版本",
                    )

            version_row = conn.execute(
                "SELECT * FROM qr_version WHERE task_type=? ORDER BY id DESC LIMIT 1", (task,)
            ).fetchone()
            if version_row is None:
                conn.execute(
                    """INSERT INTO qr_ledger
                       (version_id, task_type, period_type, period_key, dispatch_no, kind,
                        result, amount, message, created_at)
                       VALUES (NULL,?,?,?,?,?,?,?,?,?)""",
                    (task, None, None, str(dispatch_no or ""), "租约登记", "未受理", amount,
                     f"任务类型 {task} 没有已验收的周期核对版本，无法核对配额", ts),
                )
                return {
                    "granted": False, "duplicated": False, "code": "NO_ACCEPTED_VERSION",
                    "message": f"任务类型 {task} 尚无已验收的周期核对表，租约未占用周期额度",
                    "voucher": None, "version": None, "remaining_after": None,
                }

            version = self._version_summary(conn, dict(version_row))
            if version["remaining"] < amount:
                conn.execute(
                    """INSERT INTO qr_ledger
                       (version_id, task_type, period_type, period_key, dispatch_no, kind,
                        result, amount, balance_after, message, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        version["id"], task, version["period_type"], version["period_key"],
                        str(dispatch_no or ""), "租约登记", "拒受", amount, version["remaining"],
                        f"任务 {task} 的{version['period_label']}周期配额已用尽"
                        f"（版本 V{version['id']}，上限 {version['limit_value']} 次，已用 {version['used']} 次）", ts,
                    ),
                )
                return {
                    "granted": False, "duplicated": False, "code": "QUOTA_EXHAUSTED",
                    "message": f"任务 {task} 的{version['period_label']}周期配额已用尽"
                               f"（上限 {version['limit_value']} 次）",
                    "voucher": None, "version": version,
                    "remaining_after": version["remaining"],
                }

            voucher_no = f"QP-{secrets.token_hex(5).upper()}"
            vcur = conn.execute(
                """INSERT INTO qr_voucher
                   (voucher_no, dispatch_no, lease_id, task_type, version_id, period_type,
                    period_key, amount, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    voucher_no, str(dispatch_no).strip() if dispatch_no else None, lease_id,
                    task, version["id"], version["period_type"], version["period_key"],
                    amount, "待回执", ts,
                ),
            )
            voucher_id = vcur.lastrowid
            remaining_after = version["remaining"] - amount
            conn.execute(
                """INSERT INTO qr_ledger
                   (version_id, task_type, period_type, period_key, dispatch_no, voucher_no,
                    kind, result, amount, balance_after, message, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    version["id"], task, version["period_type"], version["period_key"],
                    str(dispatch_no or ""), voucher_no, "额度凭条签发", "受理", amount,
                    remaining_after,
                    f"租约 {dispatch_no or voucher_no} 依据周期版本 V{version['id']} 签发凭条 "
                    f"{voucher_no}，占用 {amount} 次", ts,
                ),
            )
            voucher = self._dict(conn.execute("SELECT * FROM qr_voucher WHERE id=?", (voucher_id,)).fetchone())
            version = self.get_version(version["id"], conn=conn)
            return self._allocation_result(
                granted=True, duplicated=False, voucher=voucher, version=version,
                message=f"已按 {version['period_label']} 周期版本 V{version['id']} 签发额度凭条 {voucher_no}",
            )

    @staticmethod
    def _allocation_result(*, granted: bool, duplicated: bool, voucher: dict[str, Any] | None,
                           version: dict[str, Any] | None, message: str) -> dict[str, Any]:
        return {
            "granted": granted,
            "duplicated": duplicated,
            "code": "GRANTED" if granted else "DENIED",
            "message": message,
            "voucher_no": voucher["voucher_no"] if voucher else None,
            "voucher": voucher,
            "version_id": version["id"] if version else None,
            "version": version,
            "period_type": version["period_type"] if version else None,
            "period_key": version["period_key"] if version else None,
            "remaining_after": version["remaining"] if version else None,
        }

    # ----- 执行器补报回执（按原派发编号核对周期） --------------------------

    def supplement_receipt(
        self,
        *,
        dispatch_no: str | None = None,
        voucher_no: str | None = None,
        receipt_status: str | None = None,
        reported_by: str | None = None,
        report: dict[str, Any] | str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        ts = (at or self._clock()).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            voucher = None
            if dispatch_no:
                voucher = conn.execute(
                    "SELECT * FROM qr_voucher WHERE dispatch_no=? ORDER BY id DESC LIMIT 1",
                    (str(dispatch_no).strip(),),
                ).fetchone()
            if voucher is None and voucher_no:
                voucher = conn.execute(
                    "SELECT * FROM qr_voucher WHERE voucher_no=?", (str(voucher_no).strip(),)
                ).fetchone()
            if voucher is None:
                raise ReconcileError(
                    f"未找到派发编号 {dispatch_no or voucher_no} 对应的额度凭条，无法补报回执",
                    "VOUCHER_NOT_FOUND",
                    {"dispatch_no": dispatch_no, "voucher_no": voucher_no},
                )
            voucher = dict(voucher)
            already = voucher["status"] == "已回执"
            report_payload = report if isinstance(report, str) else json.dumps(
                report or {"receipt_status": receipt_status or "已使用"}, ensure_ascii=False
            )
            conn.execute(
                "UPDATE qr_voucher SET status='已回执', receipt_source=?, receipt_at=?, "
                "report_payload=? WHERE id=?",
                ("执行器补报" if not already else voucher.get("receipt_source") or "执行器补报",
                 voucher["receipt_at"] or ts, report_payload, voucher["id"]),
            )
            version = self.get_version(voucher["version_id"], conn=conn)
            conn.execute(
                """INSERT INTO qr_ledger
                   (version_id, task_type, period_type, period_key, dispatch_no, voucher_no,
                    kind, result, amount, message, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    version["id"], voucher["task_type"], voucher["period_type"],
                    voucher["period_key"], voucher.get("dispatch_no"), voucher["voucher_no"],
                    "回执补报核对", "已回执", voucher["amount"],
                    f"执行器按原派发编号 {voucher.get('dispatch_no')} 补报：该凭条使用的是 "
                    f"{version['period_label']} 周期版本 V{version['id']}"
                    f"（周期键 {version['period_key']}），占用仍按原周期核算", ts,
                ),
            )
            updated = self._dict(conn.execute("SELECT * FROM qr_voucher WHERE id=?", (voucher["id"],)).fetchone())
            return {
                "ok": True,
                "duplicate_report": already,
                "message": f"补报已核对：派发编号 {voucher.get('dispatch_no')} 属于 "
                           f"{version['period_label']} 周期 V{version['id']}，用量计入原周期",
                "voucher": updated,
                "period": {
                    "version_id": version["id"],
                    "task_type": version["task_type"],
                    "period_type": version["period_type"],
                    "period_label": version["period_label"],
                    "period_key": version["period_key"],
                    "limit_value": version["limit_value"],
                    "used": version["used"],
                },
            }

    # ----- 总览 ------------------------------------------------------------

    def overview(self) -> dict[str, Any]:
        with self._connect() as conn:
            def scalar(sql: str, params: tuple[Any, ...] = ()) -> int:
                return int(conn.execute(sql, params).fetchone()[0])
            return {
                "batch_count": scalar("SELECT COUNT(*) FROM qr_batch"),
                "accepted_batch_count": scalar("SELECT COUNT(*) FROM qr_batch WHERE status!='已拒绝'"),
                "rejected_row_count": scalar("SELECT COUNT(*) FROM qr_row WHERE outcome='rejected'"),
                "version_count": scalar("SELECT COUNT(*) FROM qr_version"),
                "voucher_count": scalar("SELECT COUNT(*) FROM qr_voucher"),
                "pending_receipt_count": scalar("SELECT COUNT(*) FROM qr_voucher WHERE status='待回执'"),
                "ledger_count": scalar("SELECT COUNT(*) FROM qr_ledger"),
                "tasks": [
                    dict(r) for r in conn.execute(
                        "SELECT task_type, MAX(id) AS latest_version_id, COUNT(*) AS version_count "
                        "FROM qr_version GROUP BY task_type ORDER BY task_type"
                    ).fetchall()
                ],
            }


# 全局单例：QuotaService 与路由共享同一领域引擎。
reconcile = ReconcileEngine()

/** 配额周期核对表（值班交接导入）专用接口封装。 */
import { request } from './client'

export type ProblemRow = {
  id?: number
  row_index?: number
  raw?: string
  task_type?: string | null
  period_type?: string
  period_label?: string
  limit_value?: number | null
  outcome?: string
  problem_code?: string
  problem_message?: string
  code?: string
  message?: string
  version_id?: number | null
  corrected_from_row_id?: number | null
}

export type QuotaVersion = {
  id: number
  task_type: string
  period_type: string
  period_label?: string
  period_key?: string | null
  version_seq: number
  limit_value: number
  used: number
  remaining: number
  voucher_count: number
  receipted_count: number
  batch_id: number
  created_at: string
}

export type QuotaVoucher = {
  id: number
  voucher_no: string
  dispatch_no: string | null
  lease_id?: number | null
  task_type: string
  version_id: number
  period_type: string
  period_key?: string | null
  amount: number
  status: string
  receipt_source?: string | null
  receipt_at?: string | null
  created_at: string
}

export type LedgerEntry = {
  id: number
  version_id?: number | null
  task_type?: string
  dispatch_no?: string | null
  voucher_no?: string | null
  kind: string
  result: string
  amount: number
  balance_after?: number | null
  message?: string
  created_at: string
}

export type ImportResult = {
  ok: boolean
  success?: boolean
  idempotent?: boolean
  message: string
  batch_no?: string
  fingerprint?: string
  summary?: { total: number; accepted: number; rejected: number; status: string }
  accepted_versions?: QuotaVersion[]
  rejected_rows?: ProblemRow[]
  problems?: { code: string; message: string; task_type?: string; row_index?: number }[]
  errors?: string[]
}

export type LedgerView = {
  version: QuotaVersion
  used: number
  remaining: number
  voucher_count: number
  vouchers: QuotaVoucher[]
  entries: LedgerEntry[]
}

async function readJson<T>(response: Response): Promise<T> {
  const data = (await response.json()) as T & { message?: string }
  if (!response.ok) {
    throw new Error(data.message || `请求失败（${response.status}）`)
  }
  return data
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  return readJson<T>(response)
}

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path)
  return readJson<T>(response)
}

export const quotaHandoverApi = {
  /** 以结构化行导入核对表：{ rows: [{任务类型, 周期类型, 最大调用}] } */
  importRows(rows: Record<string, unknown>[], meta: { tableNo?: string; importedBy?: string } = {}) {
    return postJson<ImportResult>('/api/quota/import', {
      rows,
      table_no: meta.tableNo || undefined,
      imported_by: meta.importedBy || undefined,
    })
  },

  /** 以核对文件文本导入（支持 Q-A,每日,20 与 Q-A=20 等写法） */
  importText(content: string, meta: { tableNo?: string; importedBy?: string; fileName?: string } = {}) {
    const query = new URLSearchParams()
    if (meta.fileName) query.set('file_name', meta.fileName)
    if (meta.tableNo) query.set('table_no', meta.tableNo)
    if (meta.importedBy) query.set('imported_by', meta.importedBy)
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return request(`/api/quota/import${suffix}`, {
      method: 'POST',
      body: content,
      headers: { 'Content-Type': 'text/csv; charset=utf-8' },
    }).then((response) => readJson<ImportResult>(response))
  },

  /** 更正被拒绝的无效行 */
  correctRow(
    rowId: number,
    values: { limit: number; periodType?: string; taskType?: string; correctedBy?: string },
  ) {
    return postJson<{ ok: boolean; message: string; version: QuotaVersion }>(
      `/api/quota/rows/${rowId}/correct`,
      {
        最大调用: values.limit,
        周期类型: values.periodType || undefined,
        任务类型: values.taskType || undefined,
        corrected_by: values.correctedBy || undefined,
      },
    )
  },

  listVersions() {
    return getJson<{ items: QuotaVersion[]; total: number }>('/api/quota/versions')
  },

  listVouchers() {
    return getJson<{ items: QuotaVoucher[]; total: number }>('/api/quota/vouchers')
  },

  versionLedger(versionId: number) {
    return getJson<LedgerView>(`/api/quota/periods/${versionId}/ledger`)
  },

  supplementReceipt(dispatchNo: string, reportedBy: string) {
    return postJson<{ ok: boolean; message: string; period: { version_id: number; period_type: string } }>(
      '/api/quota/receipts',
      { dispatch_no: dispatchNo, reported_by: reportedBy },
    )
  },
}

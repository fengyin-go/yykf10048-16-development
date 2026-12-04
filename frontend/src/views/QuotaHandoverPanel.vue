<template>
  <section class="handover-panel" data-testid="quota-handover-panel">
    <div class="handover-head">
      <h3>值班交接 · 周期核对表导入</h3>
      <p>
        导入核对文件后按任务类型生成周期版本；无效行（如负数额度）会被拒绝并返回输入问题，
        不会变成可用额度。同一核对表重复导入只生效一次。
      </p>
    </div>

    <div class="handover-grid">
      <!-- 导入卡片 -->
      <article class="handover-card" data-testid="handover-import-card">
        <h4>1. 导入核对文件</h4>
        <div class="import-meta">
          <label>
            <span>核对表编号（可选，用于幂等）</span>
            <input v-model="tableNo" data-testid="handover-table-no" placeholder="如 HANDOVER-1204" />
          </label>
          <label>
            <span>交班人</span>
            <input v-model="importedBy" data-testid="handover-by" placeholder="如 交班人甲" />
          </label>
        </div>
        <textarea
          v-model="fileText"
          class="check-textarea"
          data-testid="handover-text"
          rows="6"
          placeholder="每行一条：Q-A,每日,20&#10;Q-B,每小时,4&#10;也支持简写：Q-A=20（周期默认每日）"
        ></textarea>
        <div class="import-actions">
          <input
            ref="fileInput"
            type="file"
            accept=".csv,.txt,text/csv,text/plain"
            class="file-input"
            data-testid="handover-file"
            @change="onPickFile"
          />
          <button class="btn" type="button" data-testid="handover-pick-file" @click="pickFile">选择文件</button>
          <button class="btn ghost" type="button" @click="fillExample">填入示例</button>
          <button
            class="btn primary"
            type="button"
            data-testid="handover-submit"
            :disabled="importing || !fileText.trim()"
            @click="submitImport"
          >
            {{ importing ? '导入中…' : '导入核对表' }}
          </button>
        </div>

        <p v-if="importError" class="error-text" data-testid="handover-error">{{ importError }}</p>

        <div v-if="result" class="import-result" data-testid="handover-result">
          <p class="result-line" :class="{ warn: result.summary && result.summary.rejected > 0 }">
            {{ result.message }}
            <span v-if="result.idempotent" class="idempotent-tag">重复导入，未重复变更</span>
          </p>

          <div v-if="result.rejected_rows && result.rejected_rows.length" class="reject-block">
            <h5>被拒绝的无效行（可更正后生效）</h5>
            <table class="mini-table" data-testid="handover-rejected-table">
              <thead>
                <tr><th>行</th><th>任务类型</th><th>输入问题</th><th>更正</th></tr>
              </thead>
              <tbody>
                <tr v-for="row in result.rejected_rows" :key="row.id ?? row.row_index">
                  <td>{{ row.row_index }}</td>
                  <td>{{ row.task_type || '—' }}</td>
                  <td class="problem-msg">{{ row.problem_message || row.message }}</td>
                  <td>
                    <div class="correction">
                      <input
                        v-model="drafts[row.id!].limit"
                        type="number"
                        min="0"
                        step="1"
                        :data-testid="`correct-limit-${row.id}`"
                        placeholder="正确次数"
                        class="correct-input"
                      />
                      <select v-model="drafts[row.id!].period" :data-testid="`correct-period-${row.id}`">
                        <option value="每日">每日</option>
                        <option value="每小时">每小时</option>
                        <option value="每周">每周</option>
                        <option value="每月">每月</option>
                      </select>
                      <button
                        class="btn primary small"
                        type="button"
                        :data-testid="`correct-submit-${row.id}`"
                        :disabled="drafts[row.id!].busy || drafts[row.id!].done"
                        @click="submitCorrection(row)"
                      >
                        {{ drafts[row.id!].done ? '已更正' : drafts[row.id!].busy ? '…' : '更正' }}
                      </button>
                    </div>
                    <p v-if="drafts[row.id!].error" class="error-text tiny">{{ drafts[row.id!].error }}</p>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div v-if="result.accepted_versions && result.accepted_versions.length" class="accept-block">
            <h5>本次生效的周期版本</h5>
            <ul class="version-chips">
              <li v-for="v in result.accepted_versions" :key="v.id">
                <strong>{{ v.task_type }}</strong>
                {{ v.period_label || v.period_type }} · 上限 {{ v.limit_value }} 次 ·
                版本 V{{ v.id }}
              </li>
            </ul>
          </div>
        </div>
      </article>

      <!-- 周期台账卡片 -->
      <article class="handover-card" data-testid="handover-ledger-card">
        <div class="card-title-row">
          <h4>2. 周期版本与台账</h4>
          <button class="btn small" type="button" data-testid="handover-refresh" @click="loadAll">刷新</button>
        </div>
        <p v-if="listError" class="error-text">{{ listError }}</p>
        <div class="table-scroll">
          <table class="data-table compact" data-testid="handover-versions-table">
            <thead>
              <tr>
                <th>任务类型</th><th>周期</th><th>版本</th><th>周期键</th>
                <th>上限</th><th>已用</th><th>剩余</th><th>凭条</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="v in versions" :key="v.id" :data-testid="`version-row-${v.id}`">
                <td>{{ v.task_type }}</td>
                <td>{{ v.period_label || v.period_type }}</td>
                <td>V{{ v.id }}（第{{ v.version_seq }}版）</td>
                <td>{{ v.period_key || '—' }}</td>
                <td>{{ v.limit_value }}</td>
                <td>{{ v.used }}</td>
                <td :class="{ exhausted: v.remaining === 0 }">{{ v.remaining }}</td>
                <td>{{ v.voucher_count }}（回执 {{ v.receipted_count }}）</td>
                <td>
                  <button class="link" type="button" :data-testid="`ledger-toggle-${v.id}`" @click="toggleLedger(v.id)">
                    {{ expandedVersion === v.id ? '收起台账' : '查看台账' }}
                  </button>
                </td>
              </tr>
              <tr v-if="!versions.length">
                <td colspan="9" class="empty-state">尚未导入任何周期核对表</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="ledgerLoading" class="muted tiny">台账加载中…</div>
        <div v-else-if="ledger" class="ledger-detail" data-testid="handover-ledger-detail">
          <h5>
            {{ ledger.version.task_type }} · {{ ledger.version.period_label || ledger.version.period_type }}
            V{{ ledger.version.id }} 台账：已用 {{ ledger.used }} / 上限 {{ ledger.version.limit_value }}
          </h5>
          <table class="mini-table">
            <thead>
              <tr><th>派发编号</th><th>凭条号</th><th>状态</th><th>回执来源/时间</th><th>签发时间</th></tr>
            </thead>
            <tbody>
              <tr v-for="voucher in ledger.vouchers" :key="voucher.id">
                <td>{{ voucher.dispatch_no || '—' }}</td>
                <td>{{ voucher.voucher_no }}</td>
                <td>
                  <span class="status-badge" :class="voucher.status === '已回执' ? 'ok' : 'pending'">
                    {{ voucher.status }}
                  </span>
                </td>
                <td>{{ voucher.receipt_source || '—' }}{{ voucher.receipt_at ? ` / ${voucher.receipt_at}` : '' }}</td>
                <td>{{ voucher.created_at }}</td>
              </tr>
              <tr v-if="!ledger.vouchers.length">
                <td colspan="5" class="empty-state">该周期版本暂无凭条</td>
              </tr>
            </tbody>
          </table>
          <details class="ledger-entries">
            <summary>台账流水（{{ ledger.entries.length }} 条）</summary>
            <ul>
              <li v-for="e in ledger.entries" :key="e.id">
                <span class="muted">{{ e.created_at }}</span> · {{ e.kind }} / {{ e.result }}
                <template v-if="e.dispatch_no"> · 派发 {{ e.dispatch_no }}</template>
                <template v-if="e.message"> · {{ e.message }}</template>
              </li>
            </ul>
          </details>
        </div>
      </article>

      <!-- 补报卡片 -->
      <article class="handover-card" data-testid="handover-receipt-card">
        <h4>3. 执行器补报回执（按原派发编号核对周期）</h4>
        <div class="receipt-form">
          <input
            v-model="receiptDispatch"
            data-testid="handover-receipt-dispatch"
            placeholder="原派发编号 / 租约编号，如 DISP-QB-OLD-LATE"
          />
          <input v-model="receiptBy" data-testid="handover-receipt-by" placeholder="补报执行器" />
          <button
            class="btn primary"
            type="button"
            data-testid="handover-receipt-submit"
            :disabled="receiptLoading || !receiptDispatch.trim()"
            @click="submitReceipt"
          >
            {{ receiptLoading ? '核对中…' : '补报并核对周期' }}
          </button>
        </div>
        <p v-if="receiptMessage" class="receipt-msg" :class="receiptOk ? 'ok-text' : 'error-text'" data-testid="handover-receipt-msg">
          {{ receiptMessage }}
        </p>

        <h5>额度凭条</h5>
        <div class="table-scroll">
          <table class="data-table compact" data-testid="handover-vouchers-table">
            <thead>
              <tr><th>凭条号</th><th>派发编号</th><th>任务类型</th><th>周期版本</th><th>状态</th><th>回执时间</th></tr>
            </thead>
            <tbody>
              <tr v-for="v in vouchers" :key="v.id">
                <td>{{ v.voucher_no }}</td>
                <td>{{ v.dispatch_no || '—' }}</td>
                <td>{{ v.task_type }}</td>
                <td>V{{ v.version_id }}（{{ v.period_type }}）</td>
                <td>
                  <span class="status-badge" :class="v.status === '已回执' ? 'ok' : 'pending'">{{ v.status }}</span>
                </td>
                <td>{{ v.receipt_at || '回执迟到/未补报' }}</td>
              </tr>
              <tr v-if="!vouchers.length">
                <td colspan="6" class="empty-state">暂无凭条：租约登记核对周期表后自动签发</td>
              </tr>
            </tbody>
          </table>
        </div>
      </article>
    </div>
  </section>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import {
  quotaHandoverApi,
  type ImportResult,
  type LedgerView,
  type ProblemRow,
  type QuotaVersion,
  type QuotaVoucher,
} from '@/api/quota-handover'

const fileInput = ref<HTMLInputElement | null>(null)
const fileText = ref('')
const tableNo = ref('')
const importedBy = ref('')
const importing = ref(false)
const importError = ref('')
const result = ref<ImportResult | null>(null)

const versions = ref<QuotaVersion[]>([])
const vouchers = ref<QuotaVoucher[]>([])
const listError = ref('')

const expandedVersion = ref<number | null>(null)
const ledger = ref<LedgerView | null>(null)
const ledgerLoading = ref(false)

const receiptDispatch = ref('')
const receiptBy = ref('')
const receiptLoading = ref(false)
const receiptMessage = ref('')
const receiptOk = ref(false)

type Draft = { limit: string; period: string; busy: boolean; done: boolean; error: string }
const drafts = reactive<Record<number, Draft>>({})

function ensureDraft(row: ProblemRow) {
  const id = row.id
  if (id != null && !drafts[id]) {
    drafts[id] = {
      limit: row.limit_value == null ? '' : String(row.limit_value < 0 ? '' : row.limit_value),
      period: ['每日', '每小时', '每周', '每月'].includes(row.period_label || '')
        ? (row.period_label as string)
        : (row.period_type === 'hourly' ? '每小时' : '每日'),
      busy: false,
      done: false,
      error: '',
    }
  }
}

function fillExample() {
  fileText.value = 'Q-A,每日,20\nQ-B,每小时,4\n'
  importError.value = ''
}

function pickFile() {
  fileInput.value?.click()
}

async function onPickFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  try {
    fileText.value = await file.text()
    if (!tableNo.value) tableNo.value = file.name.replace(/\.[^.]+$/, '')
  } catch {
    importError.value = '文件读取失败，请改用粘贴文本'
  } finally {
    input.value = ''
  }
}

async function submitImport() {
  importing.value = true
  importError.value = ''
  try {
    const text = fileText.value.trim()
    const parsedRows = text
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => line)
    // 文本统一走文件内容接口，服务端支持 CSV / 简写解析与指纹幂等。
    const data = await quotaHandoverApi.importText(text, {
      tableNo: tableNo.value.trim() || undefined,
      importedBy: importedBy.value.trim() || undefined,
    })
    result.value = data
    ;(data.rejected_rows || []).forEach(ensureDraft)
    await loadAll()
    if (parsedRows.length && !data.summary?.rejected) {
      fileText.value = ''
    }
  } catch (error) {
    importError.value = error instanceof Error ? error.message : '导入失败'
  } finally {
    importing.value = false
  }
}

async function submitCorrection(row: ProblemRow) {
  const id = row.id
  if (id == null) return
  const draft = drafts[id]
  const limit = Number(draft.limit)
  draft.error = ''
  if (!Number.isInteger(limit) || limit < 0) {
    draft.error = '请输入非负整数次数'
    return
  }
  draft.busy = true
  try {
    await quotaHandoverApi.correctRow(id, {
      limit,
      periodType: draft.period,
      taskType: row.task_type || undefined,
      correctedBy: importedBy.value.trim() || undefined,
    })
    draft.done = true
    await loadAll()
  } catch (error) {
    draft.error = error instanceof Error ? error.message : '更正失败'
  } finally {
    draft.busy = false
  }
}

async function loadVersions() {
  const data = await quotaHandoverApi.listVersions()
  versions.value = data.items
}

async function loadVouchers() {
  const data = await quotaHandoverApi.listVouchers()
  vouchers.value = data.items
}

async function loadAll() {
  listError.value = ''
  try {
    await Promise.all([loadVersions(), loadVouchers()])
  } catch (error) {
    listError.value = error instanceof Error ? error.message : '核对数据读取失败'
  }
}

async function toggleLedger(versionId: number) {
  if (expandedVersion.value === versionId) {
    expandedVersion.value = null
    ledger.value = null
    return
  }
  expandedVersion.value = versionId
  ledger.value = null
  ledgerLoading.value = true
  try {
    ledger.value = await quotaHandoverApi.versionLedger(versionId)
  } catch (error) {
    listError.value = error instanceof Error ? error.message : '台账读取失败'
  } finally {
    ledgerLoading.value = false
  }
}

async function submitReceipt() {
  receiptLoading.value = true
  receiptMessage.value = ''
  try {
    const data = await quotaHandoverApi.supplementReceipt(
      receiptDispatch.value.trim(),
      receiptBy.value.trim() || '执行器补报',
    )
    receiptOk.value = true
    receiptMessage.value = data.message
    await loadAll()
    if (expandedVersion.value != null) {
      ledger.value = await quotaHandoverApi.versionLedger(expandedVersion.value)
    }
  } catch (error) {
    receiptOk.value = false
    receiptMessage.value = error instanceof Error ? error.message : '补报失败'
  } finally {
    receiptLoading.value = false
  }
}

onMounted(loadAll)
</script>

<style scoped>
.handover-panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin: 12px 0 18px;
}
.handover-head h3 { margin: 0 0 4px; font-size: 16px; }
.handover-head p { margin: 0 0 12px; color: var(--muted); font-size: 12.5px; line-height: 1.6; }
.handover-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 14px; }
.handover-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 14px;
  background: #fbfcfe;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}
.handover-card h4 { margin: 0; font-size: 14px; }
.handover-card h5 { margin: 6px 0; font-size: 13px; }
.card-title-row { display: flex; justify-content: space-between; align-items: center; }
.import-meta { display: flex; gap: 10px; flex-wrap: wrap; }
.import-meta label { flex: 1; min-width: 180px; display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.import-meta input,
.check-textarea,
.receipt-form input,
.correct-input,
.correction select {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 7px 9px;
  font-size: 13px;
  font-family: inherit;
  background: #fff;
  color: #1f2937;
}
.check-textarea { width: 100%; resize: vertical; line-height: 1.6; }
.file-input { display: none; }
.import-actions, .receipt-form { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.receipt-form input { flex: 1; min-width: 160px; }
.btn.small { padding: 3px 10px; font-size: 12px; }
.import-result { border-top: 1px dashed var(--border); padding-top: 10px; }
.result-line { font-size: 13px; margin: 0 0 8px; }
.result-line.warn { color: #b54708; }
.idempotent-tag {
  display: inline-block; margin-left: 8px; padding: 1px 8px; border-radius: 999px;
  background: #ecfdf3; color: #027a48; font-size: 12px; border: 1px solid #abefc6;
}
.mini-table { width: 100%; border-collapse: collapse; background: #fff; }
.mini-table th, .mini-table td { border: 1px solid var(--border); padding: 6px 8px; font-size: 12.5px; text-align: left; vertical-align: top; }
.problem-msg { color: #b42318; }
.correction { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
.correct-input { width: 84px; padding: 4px 7px; }
.correction select { padding: 4px 6px; }
.tiny { font-size: 12px; margin: 4px 0 0; }
.version-chips { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; }
.version-chips li { background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 6px; padding: 5px 9px; }
.data-table.compact th, .data-table.compact td { padding: 6px 8px; font-size: 12.5px; white-space: nowrap; }
.data-table td.exhausted { color: #b42318; font-weight: 600; }
.status-badge { padding: 1px 8px; border-radius: 999px; font-size: 12px; border: 1px solid var(--border); }
.status-badge.ok { background: #ecfdf3; color: #027a48; border-color: #abefc6; }
.status-badge.pending { background: #fffaeb; color: #b54708; border-color: #fedf89; }
.ledger-detail { border-top: 1px dashed var(--border); padding-top: 10px; display: flex; flex-direction: column; gap: 8px; }
.ledger-entries { font-size: 12.5px; }
.ledger-entries ul { margin: 6px 0 0; padding-left: 18px; display: flex; flex-direction: column; gap: 3px; max-height: 220px; overflow: auto; }
.muted { color: var(--muted); }
.ok-text { color: #027a48; font-size: 13px; }
.receipt-msg { margin: 0; font-size: 13px; }
</style>

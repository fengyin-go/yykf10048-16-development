# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、失败阈值、半开探测 |

## 配额交接周期核对（值班导入）

配额模块在通用 CRUD 之外，内置面向值班交接的「周期核对表」能力
（领域逻辑见 `backend/app/services/quota_reconcile.py`，接口见
`backend/app/routers/quota_reconcile.py`，前端在配额工作台顶部的
`QuotaHandoverPanel.vue`）。

- 导入核对表：`POST /api/quota/import`
  - JSON：`{"rows":[{"任务类型":"Q-A","周期类型":"每日","最大调用":20}, ...]}`，
    也支持 `{"content":"Q-A,每日,20\nQ-B,每小时,4\n"}` 或直接以 `text/csv`
    请求体提交；`POST /api/quota/import-file` 支持 multipart 文件。
  - 行格式兼容 `Q-A,每日,20`、`Q-A 每日 20 次`、`Q-A=20`（周期取默认）等写法。
  - 逐行校验：负数、非整数、缺任务类型等无效行被拒绝，返回结构化输入问题
    （`rejected_rows[].code/message/problem`），**不会生成可用额度**；
    合法行照常验收并生成新的周期版本。
  - 幂等：按核对表内容指纹（或显式 `table_no`）去重，重复导入同一张核对表
    只生效一次配额变更，返回 `idempotent: true`，不重复建版本、不返还占用。
- 更正无效行：`POST /api/quota/correct` 或
  `POST /api/quota/rows/{row_id}/correct`（`{"最大调用":4,"周期类型":"每小时"}`），
  更正后生成新周期版本；仍非法时返回 400 输入问题。
- 周期版本与台账：`GET /api/quota/versions`、
  `GET /api/quota/periods/{version_id}/ledger`、`GET /api/quota/ledger`。
  每次验收导入生成一份周期版本，租约登记时签发的额度凭条永久钉在当时版本上，
  因此导入新版后，旧周期用量仍按原版本/原派发编号核算。
- 租约登记核对：`POST /api/lease`（通用登记）与
  `POST /api/quota/allocations`（登记+核对一体化）都会在登记请求中核对最新
  已验收版本，签发凭条并把受理/拒受结果回写周期台账；额度用尽时租约标记异常。
- 迟到回执补报：`POST /api/quota/receipts`
  （`{"dispatch_no":"原派发编号","reported_by":"执行器"}`），或通过通用
  `POST /api/callback` 登记「关联租约=派发编号」的回执；系统按原派发编号
  找到凭条所属周期并回写台账。回执丢失/迟到不影响签发时已占用的额度，
  重复导入不会返还该占用。
- 凭条查询：`GET /api/quota/vouchers`、
  `GET /api/quota/vouchers/dispatch/{dispatch_no}`；
  批次查询：`GET /api/quota/batches`、`GET /api/quota/batches/{batch_no}`；
  总览：`GET /api/quota/summary`。

验收场景测试见 `backend/tests/test_quota_handover.py`（25 项全部通过），
覆盖「Q-A=20、Q-B=-1 拒绝 Q-B」「旧周期用 3 次后导入新版仍核到 3」
「丢失回执凭条在重复导入后不返还占用、新周期额度仍可发出」
「补报按原派发编号核对周期、更正后的 Q-B 用于新租约」等完整链路。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

# clawhunt-2742-test-data-seed

S4-E2E-003 的测试环境场景灌数与按批次清理工具：`e2e/tools/seed.py` 按场景写入一套可离线复跑的
业务数据，`e2e/tools/cleanup.py` 按批次号先走业务软删、再走测试环境专属硬删。全部数据为虚构
示例（`示例会员空间` / `循环线索企业001` / `@example.test` 邮箱），不指向任何真实客户。

- **运行期仅 Python 3.11 标准库**：`seed.py` / `cleanup.py` / 桩后端不需要任何第三方包。
  复核期才用 `PyYAML==6.0.2`（`requirements-dev.txt`）驱动 `scripts/crosscheck.py`，用另一套成熟
  解析器交叉验证仓库自带的零依赖 YAML 子集解析器；未安装 PyYAML 时该脚本打印跳过提示，其余功能不受影响。
- 显式 `external_key` 幂等（跨批次去重）+ 批次内 `Idempotency-Key` 幂等（重试去重）：同一场景重复执行不新增对象，只记 `skipped`。
- 数据只经业务接口写入；只有两处「后端没有业务接口」的激活动作走管理接口，并在报告里单列
  `fallback` 计数，`--strict-business` 可让它们直接失败。
- `E2E_ENV=prod`（及 `production/live/prd`）在建立连接之前就以退出码 3 拒绝运行。

## 目录结构

```
e2e/
  lib/            场景模型、计划生成、seed/cleanup 引擎、HTTP 客户端、YAML 子集解析器
  mock/           参考桩后端（SQLite + http.server），实现被调用的 S2-CRM/IAM/SPACE 接口
  scenarios/      baseline.yaml + loop1..loop4.yaml + sales.yaml
  tools/          seed.py、cleanup.py 两个命令行入口
tests/            51 条 unittest（进程内桩，无需外部数据库）
scripts/          crosscheck.py（YAML 交叉校验）、run-local-e2e.ps1（一键本地演练）
docs/evidence/    实测日志（灌数、幂等、生产守卫、批次清理、单元测试）
```

## 快速开始

```powershell
python -m e2e.mock --db .\stub.sqlite --port 18321            # 桩后端（真实环境换成真网关）
$env:E2E_API_BASE = "http://127.0.0.1:18321"
$env:E2E_API_TOKEN = "e2e-stub-token"

python -m e2e.tools.seed --scenario baseline                  # 781 条基线数据
python -m e2e.tools.seed --scenario loop1                     # 招商链路（依赖 baseline）
python -m e2e.tools.cleanup --run-id seed-loop1-<digest>      # 只清这一个批次
```

`--list` 列出全部场景；`--dry-run` 只读地列出将要写入/删除的对象；`--json`、`--report PATH`
输出机器可读结果。

## 场景与规模

| 场景 | 内容 | 记录数 | 依赖 | 实测耗时（桩后端） |
| --- | --- | ---: | --- | ---: |
| `baseline` | 1 组织 / 1 场地 / 3 层 / 40 独立办公室 / 6 开放工位区共 300 工位 / 100 会员企业 / 300 联系人 / 7 类角色各 2 人（14 员工 + 14 角色分配）/ 价格规则 v1 / 标签字典 v1 | 781 | — | 7.8 s |
| `loop1` | 招商主链路：线索 20 / 拜访 40 / 商机 20 / 报价 20 / 成交 8 | 108 | baseline | 0.9 s |
| `loop2` | 入会链路：入会申请 12 / 租约 12 / 企业联系人 12 | 36 | baseline | 0.5 s |
| `loop3` | 资源对接：供给 10 / 需求 10 / 撮合记录 20 | 40 | baseline | 0.6 s |
| `loop4` | 知识与配置：知识文档 12 / SOP 模板 6 / 价格规则 v2 / 标签字典 v2 | 20 | baseline | 0.4 s |
| `sales` | 端到端销售：线索 30 / 拜访 60 / 商机 30 / 报价 30 / 成交 15 | 165 | baseline | 1.4 s |

重复执行 `baseline` 只产生 2 次写请求（两个激活动作），其余 779 条全部 `skipped`，耗时 0.2 s：
见 `docs/evidence/02-baseline-reseed.log` 的 `created=0 skipped=781 failed=0`。

## 幂等与批次

写入幂等由两层组成，解决的问题不同：

- **`external_key`（业务唯一键，跨批次去重，工单要求）**：由「场景 + 集合 + 序号」拼成，例如
  `e2e:baseline:office/017`、`e2e:sales:quote/030`；显式 `--run-id` 时前缀换成该批次，即
  `e2e:<run-id>:<集合>/<序号>`。重复执行同一场景/批次时，已存在对象返回
  409 `DUPLICATE_EXTERNAL_KEY`，统一记为 `skipped`，不算失败。
- **`Idempotency-Key`（请求幂等键，批次内重试去重）**：每个写请求携带
  `sha256("<scenario>:<run_id>:<object_type>:<external_key>")`。同批次的网络重试或并发重复提交
  只落一条数据；不同批次因 `run_id` 不同而得到不同 key，因此不会互相吞掉写入。
- 两者互不替代：`external_key` 决定「对象是否已存在」，`Idempotency-Key` 决定「这次请求是否已执行」。
  `tests/test_batch_isolation.py` 对两者分别断言：同批次重跑 `created=0 skipped=781`（仅 2 次激活动作）；
  批次 A、B 的请求 key 互不相同；清理 A 之后 B 的 783 条对象与 id 集合完全不变，二次清理 A 新增删除为 0。
- `run_id` 默认由「场景名 + 计划摘要」派生（`seed-<scenario>-<sha1 前 8 位>`），场景文件微调后
  重跑仍落在同一批次；显式 `--run-id` 可让同一场景并存多个独立批次（`e2e:<run-id>:` 命名空间），
  此时组织业务编码自动加批次后缀，避免两个租户抢同一个全局编码。
- 对没有 `run_id` 字段的历史对象，清理按 `external_key` 前缀 `e2e:<run-id>:` 匹配。

## 清理语义

1. 读取整批对象（含已软删），按依赖倒序（叶子先删）逐条调用业务 `DELETE`。
2. 仍被其它存活对象引用的返回 409，记为 `blocked` 并打印引用方；这就是「批次之间不会互相
   拆台」的保证：只清 A 批次时 B 批次对象数和内容不变。
3. 未被阻塞的软删完成后，再调用测试环境专属 `POST /api/v1/_test/cleanup` 硬删本批次，
   并把 `purged` 计数回填。
4. 结束时重新按批次统计，`remaining` 必须为 0，否则退出码 1。`--dry-run` 只列对象、零写入，
   且不因「批次非空」判失败。

## 生产守卫与退出码

`E2E_ENV` 只接受 `test/testing/staging/stage/local/dev`；`prod/production/live/prd` 一律
退出码 3 且不发出任何请求；未知值退出码 2，确实要跑自建环境时用 `--allow-env NAME` 显式承担
（仍会拒绝生产别名）。

| 退出码 | seed.py | cleanup.py |
| --- | --- | --- |
| 0 | 全部 created/skipped，verify 通过 | 批次已清空 |
| 1 | 有 failed 或 verify 不符 | 仍有剩余或被阻塞 |
| 2 | 配置/参数错误 | 配置/参数错误 |
| 3 | 目标像生产环境，零请求 | 目标像生产环境，零请求 |
| 4 | 依赖场景未灌入（如未跑 baseline） | — |

## 本地验证

```powershell
python -m unittest discover -s tests        # 51 条，约 4 分钟，进程内桩
python scripts\crosscheck.py                # 自研 YAML 子集解析器 vs PyYAML + 场景期望值
powershell -ExecutionPolicy Bypass -File scripts\run-local-e2e.ps1   # 一键演练，证据落 docs\evidence
```

`run-local-e2e.ps1` 会依次：灌 baseline → 重灌 baseline（幂等）→ 灌 loop1..loop4 与 sales →
检查生产守卫 → 在 loop 数据仍引用 baseline 时尝试清理 baseline（必须被阻塞）→ 依次清理各批次 →
确认存活对象为 0。全部通过后打印 `local rehearsal PASS`。

### 证据索引（`docs/evidence/`）

| 文件 | 内容 |
| --- | --- |
| `00-scenario-crosscheck.log` | 6 个场景的 YAML 解析结果与 PyYAML 完全一致、期望条数全部 ok |
| `01-baseline-seed.log` | baseline 781 条：新增 781 / 跳过 0 / 失败 0，逐类 verify PASS |
| `02-baseline-reseed.log` | 二次执行：`created=0 skipped=781 failed=0` |
| `03-seed-*.log` | loop1..loop4、sales 各自的计数与 verify |
| `04-stats-after-seed.log` | 灌完后存活对象总数 |
| `05-prod-guard.log` | `E2E_ENV=prod` 退出码 3，前后统计不变（零写入） |
| `06-baseline-cleanup-blocked.log` | 被 loop 数据引用时清理 baseline：非零退出并列明 blocked 引用方 |
| `07-cleanup-*.log` | 各批次清理明细（found / soft-deleted / blocked / purged / remaining） |
| `08-baseline-cleanup.log` | 依赖清空后 baseline 正常清空 |
| `09-stats-after-cleanup.log` | 存活对象 `total: 0` |
| `10-unittest.log` | 51 条单测全绿 |
| `11-batch-isolation.log` | 双批次隔离的可复算计数：A 删除 781 / B 保留 783 / A 二次删除 0，请求 key 按批次区分 |

## 验收对照

| 验收点 | 覆盖 | 证据 |
| --- | --- | --- |
| AC1 baseline 后企业 100 / 联系人 300 / 工位 300 | `tests/test_seed_baseline.py` + 真实 CLI 跑桩后端 | `01-baseline-seed.log` 的 verify 表 |
| AC2 连跑两次计数不变、无新增 | `test_second_run_sends_no_create_requests`（写请求数只差 2 次激活） | `02-baseline-reseed.log` |
| AC3 `E2E_ENV=prod` 非零退出且零请求 | `tests/test_prod_guard.py`（子进程退出码 3 + 桩后端请求数前后一致） | `05-prod-guard.log` |
| AC4 `cleanup --run-id A` 后 A 为 0、B 不变 | `tests/test_cleanup.py` + `tests/test_batch_isolation.py`（A 781 / B 783，二次清理 0 新增删除） | `06`/`07`/`08`/`09`/`11` |

## 已知限制

- 交付内的 `e2e/mock` 是**参考桩**：它按本单需要的字段与错误码实现接口，用于离线复跑与单测；
  接入真实环境时以真网关为准，桩里的 `_test/*` 路由只应在测试环境存在。
- 硬删依赖测试环境专属接口 `POST /api/v1/_test/cleanup`；若目标环境没有该路由，软删仍会完成，
  但会以退出码 1 报告剩余对象，需人工确认。
- 唯一走管理接口的是两个激活动作（价格规则、标签字典）；后端若补业务激活接口，删掉 `via: admin`
  即可，无需改代码。
- 幂等以 `external_key` 为唯一依据：若在两次执行之间手工改过某个对象的业务字段，工具不会覆盖它
  （只跳过），需要改数据时用新的 `--run-id`。
- 并发保护依赖批次内 `Idempotency-Key` 与 409 回查；两个进程同时灌同一批次时，后到的进程计入 `skipped`，
  不同批次各有自己的 key，不会互相覆盖。
- Windows 上大量短连接会耗尽动态端口（WinError 10048），客户端已改为 keep-alive 复用单条连接；
  桩后端使用 HTTP/1.1 + `Content-Length`，与真实网关行为一致。

## 字体与素材

仓库不含任何字体文件、图片或第三方素材，终端表格用等宽字体渲染；全部业务数据为虚构示例。

## 许可证

MIT，见 `LICENSE`。

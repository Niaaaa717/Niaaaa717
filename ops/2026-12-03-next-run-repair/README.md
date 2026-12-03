# 2026-12-03｜修调度库 next_run 停滞（54 条 ACTIVE 恢复可派发）

> 本仓为派活桥仓库；实际运行物在部署机本地
> `C:\Users\hezheng\.workbuddy\workbuddy.db`（WorkBuddy 5.11.3 本地自动化库）。
> 本文件记录本次运维改动点与验证证据，便于交接与回滚。

## 0. 结论

- **直接病灶已修**：`automations.next_run_at` 里 54 条 ACTIVE 任务是 **ISO 文本**
  （schema 是 INTEGER），WorkBuddy 本地调度器 `LocalAutomationScheduler` 的
  `decide()` 只认 `typeof nextRunAt === "number"`，对文本行直接 `skip` 且不打日志
  ⇒ 这 54 条自 2026-12-02 09:00 起**从未被派发**，`next_run` 也不再推进。
- **已按 App 的 `computeNextRunAt` 同款语义写回整数 epoch 毫秒**：未来档期原样保留，
  已过期档期从 now 重算下一次。回读 54/54 一致；ACTIVE 中非整数 `next_run_at` 54 → **0**；
  过期 55 → **5**（这 5 条都正在 `IN_PROGRESS`，由调度器正常收尾后自行推进）。
- **不是"平台批量写坏"**：本轮 37→54 条停滞的**直接原因**是本机 2026-12-02 08:56 的
  修复脚本把 `next_run_at` 写成了文本（`strftime("%Y-%m-%d %H:%M:%S")`），
  不是派发侧批量回填。2026-12-01 16:13 那次批量写的是 `prompt/updated_at`，
  没有写 `next_run_at`（见 §2.3）。

## 1. 边界

- 只写 `workbuddy.db` 的 `automations.next_run_at`（单列、单事务），
  **不改** `rrule/status/prompt/updated_at/last_run_at`，不动其它表，不删任何文件。
- 跳过了仍有 `IN_PROGRESS/QUEUED` 运行的任务，避免与调度器抢写。
- 写前整行备份（54 行，416 KB）：
  `C:\Users\hezheng\.workbuddy\backups\automations_next_run_text_20261203_093032.json`。

## 2. 根因（可复核）

### 2.1 调度器只认数字

`D:\workbuddy\resources\app.asar` 内 `LocalAutomationScheduler.decide()`：

```js
let r = e.nextRunAt;
if (typeof r !== "number" || !Number.isFinite(r) || r > n || ...) return `skip`;
```

`rowToAutomation` 把 `next_run_at` 原样映射为 `nextRunAt`。文本值 `typeof` 为
`"string"` → 永远 `skip`；而 `logSkipDueOnce` 也只在 `typeof nextRunAt === "number"`
时打印，所以**文本行完全静默**，表面看像"调度器没跑"。

### 2.2 谁把 54 条写成文本

2026-12-02 08:56 的本地修复脚本 `D:\workbuddy工作空间\_scratch\r482c_fix_stale.py`
第 81 行：

```python
c.execute("update automations set next_run_at=? where id=?", (new, pid))
```

而 `new` 是 `n.strftime("%Y-%m-%d %H:%M:%S")` 生成的**字符串**（第 73/78 行）。
它把 58 条过期行中的 54 条写成了文本（另 4 条因有活跃 run 跳过，仍是整数）。
该脚本只改 `next_run_at` 不改 `updated_at`，所以这 54 行的 `updated_at` 至今仍停在
2026-12-01 16:13 附近，与"16:13 批量写坏 next_run"的猜测只是时间上的巧合。

### 2.3 12-01 16:13 那次批量写不是 next_run

`q_r422_apply.py`（R422 提示词统一）只执行：

```python
con.execute("update automations set prompt=?, updated_at=? where id=?", ...)
```

没有写 `next_run_at`。因此 12-01 的 37 条过期与 12-02 之后的 54 条停滞是**两件事**：
前者是 12-01 已有的调度问题（本文件不宣称已定位），后者是 12-02 本地修复的类型写错，
本次已修。

### 2.4 量化证据

| 指标 | 修复前（09:24） | 修复后（09:30） |
|---|---|---|
| ACTIVE 且未删 | 103 | 103 |
| `next_run_at` 类型 | integer 49 / text 54 | **integer 103 / text 0** |
| 已过期 | 55（其中 52 条非忙碌） | **5（全部 IN_PROGRESS）** |
| 12-02 09:00 后 54 条文本任务的 run 行 | **0** | 待观测（首个档期 10:30） |
| 每日 run 数（12-01 / 12-02 / 12-03 至 09:30） | 118 / 43 / 13 | — |

## 3. 改动点

### 3.1 新增脚本 `repair_next_run.py`

- `--verify`：只校验（ACTIVE 的 `next_run_at` 是否全为 integer、列出过期行），
  非整数存在时退出码非 0，可直接接巡检。
- 默认 dry-run：打印将改写的清单与目标时间。
- `--apply`：备份 → `BEGIN IMMEDIATE` 单事务写回整数毫秒 → 逐行回读校验。
- `--restore <backup.json>`：只恢复 `next_run_at`。
- `--selftest`：不碰库的 rrule 算法自检（7/7 PASS）。
- 算法与 App `computeNextRunAt` 对齐：DAILY/WEEKLY 用 BYHOUR/BYMINUTE + BYDAY +
  INTERVAL；MONTHLY 用 BYMONTHDAY（月末夹取）；HOURLY 用 `max(now, validFrom)+ INTERVAL 小时`
  （与 App 一致，不看 BYMINUTE）；未来值原样换毫秒，仅过期值重算。

### 3.2 生产库写入

- 54 行 `next_run_at` 文本 → 整数（例如
  `'2026-12-02 20:05:00'` → `1765022...`（2026-12-03 20:05:00）；
  `'2027-01-01 18:10:00'` 等未来档期原样保留）。
- 未改 `updated_at`，避免触发按 `updated_at` 的合并/覆盖。
- 备份与回滚：`--restore C:\Users\hezheng\.workbuddy\backups\automations_next_run_text_20261203_093032.json`。

## 4. 验证

| 验证 | 结果 |
|---|---|
| 算法自检 `--selftest` | **7/7 PASS**（DAILY 当日/次日、WEEKLY 工作日/周日、MONTHLY、HOURLY） |
| dry-run 清单 | 54 行，档期合理（今日 10:30–23:45 与次日 00:05–08:30、2027-01 月度） |
| 写入行数 / 回读 | **UPDATE 54 / 回读一致 54 / 不符 0** |
| 修复后类型 | ACTIVE 中 integer 103，text 0 |
| 修复后过期 | 09:30 首次校验 5 条（均 `IN_PROGRESS`）；11:11 复核 8 条，均为**已到期、但因同来源串行在排队**（见 §4.1） |
| 调度器识别（关键证据） | 修复前这 54 个 id **从不出现在** `automation.log`；修复后 10:30 起日志出现 `skip same-source automation automation-1785418566416 (...): sourceKey=e437bd83 already active ... keep due for next tick` ⇒ 调度器已把它们当 due 处理，只剩执行层串行/容量约束 |
| 六个点名任务 | 主线识别 20:05 / 政策与消息面 20:00 / 行动引擎 20:10 / 环境判断收盘 16:45 / 知识编织层 19:35 / 持仓快照验证 22:40（及 16:00）现均为 **integer**，档期为今日原定时刻；不再有 12-01 11:31 同值 |

### 4.1 剩余未跑不是 next_run 的问题

11:11 复核时 8 条「已过期未跑」全部是**已到期、正在排队**：`decision()` 已判定为 due，
但 `sourceKey=e437bd83` 的另一条任务正在跑（`【持仓】持仓快照验证` 10:42 起跑，
单条 90 分钟上限），同来源串行（max 1）只能等它释放。这是执行层容量/串行约束，
不是本次修的 `next_run` 类型问题；本机改库无法增加该来源的并发。


## 5. 限制与未决

1. **12-01 的原始 37 条过期**是另一层问题，本文件不宣称已定位；本次修的是 12-02
   本地修复引入的类型错误（54 条）与由此造成的静默停派。若原始批量写方仍存在，
   需另行定位。
2. **执行层硬约束未变**：单条 run 90 分钟上限、并发 3、**同来源（sourceKey）串行 max 1**、
   高峰（8/9/10/14 点）派发抖动 20 分钟。修复只恢复"可被派发"，不增加执行容量；
   积压时仍会出现 due 排队、missed/超时。是否缩减 ACTIVE、拆分工作区（改 sourceKey）
   或提高执行配额，属产品/容量决策，不在本 PR 内代拍。
3. 本地调度器以 `automations.next_run_at` 为输入（每 tick 从库读取），因此本次写入
   **无需重启 App** 即可生效；首个实派观测见 §4。
4. 本脚本只处理非整数行；整数行的过期由 App 的 missed/peak 逻辑自行推进，不代跑。

## 6. 证据位置（部署机）

- 备份：`C:\Users\hezheng\.workbuddy\backups\automations_next_run_text_20261203_093032.json`
- 调度器日志：`C:\Users\hezheng\.workbuddy\logs\automation.log`
- 写入前后回读输出：本次 ticket 工作目录 `repair_apply.txt`、`repair_dryrun.txt`

---
**Note**: 本记录由自动代（Niaaaa717 账号）生成于 2026-12-03。

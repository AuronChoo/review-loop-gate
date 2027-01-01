# review-loop-gate（公开模板）

> 本 repo 是 gate 代码、workflow 与测试的唯一正典，没有别处的源稿。改动经 PR 合入 `main`；任何内容都不得含密钥、接收端地址或内部名称。

## 做什么

一个只有 `workflow_call` 的可复用 workflow。调用方在 PR 事件（`pull_request`、`issue_comment`、`workflow_run`）上调用它；它按完整 SHA 取回 gate 代码，判断「当前 head 的自动审阅已完成且 CI 已出结果」时，向接收端发一次带签名的 POST，并在 PR head 上写一个 commit status 记录 `event_id`，同一事件不重发。

模板不含密钥、接收端地址或任何组织内部名称：这些全部由调用方通过 inputs 与具名 secret 传入。判断逻辑在 `ops/review-loop-gate/`，只用 Python 标准库。

## 文件

| 路径 | 内容 |
|---|---|
| `.github/workflows/review-loop-gate.yml` | 可复用 workflow（仅 `workflow_call`） |
| `examples/caller.yml` | 调用方示例 |
| `.github/workflows/review-loop-sweep.yml` | 定时兜底 sweep（仅 `workflow_call`，见下文） |
| `examples/sweep-caller.yml` | sweep 调用方示例（`schedule` + `workflow_dispatch`） |
| `.github/workflows/review-loop-dependabot-merge.yml` | Dependabot PR 自动合并（仅 `workflow_call`，见下文） |
| `examples/dependabot-merge-caller.yml` | 自动合并调用方示例 |
| `.github/workflows/review-loop-auto-merge.yml` | 一般 PR（L0／L1／L2）按路径贴标与自动合并，L3 等人批准（仅 `workflow_call`，见下文） |
| `examples/auto-merge-caller.yml` | 贴标与自动合并调用方示例 |
| `.github/workflows/review-loop-branch-cleanup.yml` | 删除已合并 PR 留下的 head 分支（可选；仅 `workflow_call`，在 `examples/sweep-caller.yml` 里作为第二个 job，见下文） |
| `ops/review-loop-gate/review_loop_gate/linked_issues.py` | 合并后关闭 PR 关联的 issue（由 auto-merge job 调用，见下文） |
| `ops/review-loop-gate/review_loop_gate/claude_review.py` | 审查模式 `review_mode`：读 Claude 审查的结果，决定谁的审查算合并条件（见「审查模式」） |
| `ops/review-loop-gate/review_loop_gate/path_rules.json` | 路径规则（哪些路径算 L3、哪些贴 `infra`）的唯一数据源 |
| `SECURITY.md` | 威胁模型、必要条件、剩余风险 |
| `ops/review-loop-gate/` | gate 运行代码（`run_gate.py` 与 `review_loop_gate/`，只用 Python 标准库） |
| `tests/` | 运行代码的单元测试，加 workflow 与示例的文本契约测试 |
| `.github/workflows/tests.yml` | 在 PR 与 `main` 上跑 `tests/`（只读，不用 secret） |
| `.github/workflows/claude-pr-review.yml` | 本 repo 自用（调用方不要引用）：Claude 审本 repo PR 的每个 head，各留 1 则留言；fork PR 不跑，不用 secret。它的结果步骤是「审查模式」读取的格式。repo variable `CLAUDE_REVIEW_FEDERATION_RULE_ID` 为空时跳过并写 warning |
| `REVIEW.md` | 审查规则：威胁模型、P1 规则、不用报的事 |
| `DESENSE-SCAN.txt` | 去敏扫描记录（不含内部名称） |

## 测试

在 repo 根目录执行：

```sh
python3 -I -S -B -m unittest discover -s tests -p 'test_*.py'
```

`tests/test_publishable.py` 拦截白名单以外的主机名（带 scheme 的 URL，以及不带 scheme、以常见后缀结尾的名称）、IP 地址、home 路径与电邮地址。它认不出其他形式的名称。内部名称清单不能公开，所以不在本 repo；维护者在提 PR 前用私有清单另扫一次。

## 用法

1. 复制 `examples/caller.yml` 到调用方 repo 的 `.github/workflows/review-loop.yml`。
2. 按完整 40 位 SHA 钉住模板：`uses: <TEMPLATE_REPOSITORY>/.github/workflows/review-loop-gate.yml@<TEMPLATE_SHA_40_HEX>`。不要用 `@main`、分支名或 tag。
3. `gate_repository`／`gate_ref`：gate 代码所在 repo 与完整 commit SHA，均为必填、无默认值。调用方的 `github.token` 必须读得到 `gate_repository`（通常是调用方自己的 repo，或同 owner 且已允许访问的 repo）。gate 代码须在 `ops/review-loop-gate/run_gate.py` 提供 `decide`／`deliver` 两个子命令。本仓库自带这份运行时（`ops/review-loop-gate/`，仅 Python 标准库），可把 `gate_repository` 设为本仓库、`gate_ref` 设为与 `uses:` 相同的完整 SHA。
   `owner`：接收通知的人的 slug（`^[a-z][a-z0-9-]{0,31}$`），通知时必填；缺失或格式不对时 gate 记 `owner_unknown` 并跳过。`cc`：可选，逗号分隔的 slug；每段只去掉首尾空白，空段或结尾逗号按格式不对处理（`owner_unknown`）。两者只进 Decide 一步，原样出现在 payload 的 `owner`／`cc`。
   `own_workflows`：调用方自己的 workflow 名（逗号分隔），既是 `workflow_run` 的递归防护，也在判断「repo 有没有 CI」时被排除。
4. 在调用方 repo 设置三个 Actions secret，并只按名字传入：

   - `REVIEW_LOOP_WEBHOOK`：接收端 URL。
   - `REVIEW_LOOP_WEBHOOK_KEY`：接收端自己生成的 webhook secret，只作为 `Authorization: Bearer` 发送。
   - `REVIEW_LOOP_SIGNING_KEY`：HMAC 信封密钥，只用于签名，不作为任何头发送。

   ```yaml
   secrets:
     REVIEW_LOOP_WEBHOOK: ${{ secrets.REVIEW_LOOP_WEBHOOK }}
     REVIEW_LOOP_WEBHOOK_KEY: ${{ secrets.REVIEW_LOOP_WEBHOOK_KEY }}
     REVIEW_LOOP_SIGNING_KEY: ${{ secrets.REVIEW_LOOP_SIGNING_KEY }}
   ```

   不要写 `secrets: inherit`。

## 选择 runner

三个可复用 workflow（gate、sweep、dependabot-merge）都接受可选输入 `runs_on`：一个 JSON 值，经 `fromJSON` 用作 job 的 `runs-on`。默认 `'"ubuntu-24.04"'`（GitHub 托管 runner），现有调用方无需任何改动。

改用 self-hosted runner 时传入标签数组，例如 `runs_on: '["self-hosted","linux"]'`。该 runner 须具备：`/usr/bin/python3`、`git`、`bash`，以及到 `api.github.com`、`github.com` 和接收端 URL 所在主机的出站 HTTPS。

## 必要条件

- 调用方触发器只用 `pull_request`、`issue_comment`、`workflow_run`，**不用 `pull_request_target`**；模板不检出 PR 代码。
- 模板按完整 SHA 钉住；gate 代码也按完整 SHA 钉住。
- 只传具名 secret，不用 `secrets: inherit`。
- job 权限：`actions: read`（读 workflow 列表，判断 repo 是否有 CI）、`contents: read`、`pull-requests: read`、`issues: read`、`checks: read`、`statuses: write`。调用方 job 给同样的权限。唯一写权限是 `statuses: write`（去重记录）；顶层 `permissions: {}`。
- 设置了 `REVIEW_LOOP_WEBHOOK` 就必须同时设置 `REVIEW_LOOP_WEBHOOK_KEY` 与 `REVIEW_LOOP_SIGNING_KEY`，否则 Deliver 一步拒绝发送并失败。

## 没有 CI 的 repo

head 上除本 gate 外没有任何 check／status 时，gate 读 repo 的 Actions workflow 列表：

- 除 `own_workflows` 与 `path` 以 `dynamic/dependabot/` 开头的 Dependabot 托管 workflow 外还有 `active` 的 workflow：视为 CI 尚未开始，跳过（`ci_pending`），之后的结果照常处理。CodeQL default setup 等其他 `dynamic/` workflow 会在 PR 上运行，照常计入。
- 列表反映的是默认分支，所以 gate 还会读 PR 改动的文件：任一文件路径以 `.github/workflows/` 开头（PR 可能正在加入第一个 workflow）时同样跳过（`ci_pending`）。
- 以上都没有（disabled 的 workflow 不算）：`ci: "none"`，与 CI 通过一样发 `notify_owner`；不会因此发失败通知。之后同一 head 上出现 green 时，`event_id` 不同，会再通知一次。
- 列表或 PR 文件读不到：跳过（`ci_unknown`，fail closed）。

剩余风险：CI 只由外部 app 提供（没有 Actions workflow）的 repo，在该 app 首次回报前可能被提前通知一次。

## 投递格式与签名

POST 正文是签名信封（`review-loop-signed.v1`），按键名排序、紧凑分隔、UTF-8：

```json
{"payload":"<payload JSON，作为字符串>","schema":"review-loop-signed.v1","signature":"sha256=<64 位十六进制>","timestamp":"<Unix 秒>"}
```

- `signature`：`sha256=` 加 `HMAC-SHA256(REVIEW_LOOP_SIGNING_KEY, timestamp + "." + payload 的 UTF-8 字节)` 的小写十六进制。
- 请求头：`Content-Type: application/json`、`User-Agent`、`X-Review-Loop-Event-Id`、`X-Review-Loop-Timestamp`／`X-Review-Loop-Signature`（与信封相同），以及 `Authorization: Bearer <REVIEW_LOOP_WEBHOOK_KEY>`：适用于用自己生成的 webhook secret 鉴权、且只把正文交给处理方的接收端。签名密钥与 webhook key 是两把不同的密钥；签名密钥从不出现在任何头或正文里，用 webhook key 验签必然失败。
- 接收端校验：`REVIEW_LOOP_SIGNING_KEY=<key> python3 run_gate.py verify --envelope --body <原始正文文件>`，只打印原因码，`ok` 才 exit 0。原因码闭集：`ok`、`missing_key`、`bad_body`、`missing_timestamp`、`missing_signature`、`bad_timestamp`、`expired`、`bad_signature`、`bad_envelope`。非 UTF-8、坏 JSON、重复键、多余键、schema 不对、payload 不是字符串都是 `bad_envelope`；时间戳与当前时间相差超过 300 秒（`abs(now - timestamp) > 300`）是 `expired`；签名用常数时间比较。通过后再按 `event_id` 去重。
- gate 代码的 `deliver` 对每个 POST 签名；设置了 webhook 却没有签名密钥（`unsigned_refused`）、没有 webhook key（`unauthenticated_refused`）或两把 key 相同（`keys_not_distinct`）时，在任何网络调用之前拒绝发送（job 失败）。所有请求都不跟随 HTTP 重定向：3xx 按失败处理，`Authorization` 不会被带到别的主机。接收端应直接调用 gate 代码的校验（`run_gate.py verify --envelope` 或 `signature.unwrap()`），不要自行实现。

## 合并与关闭自动合并的通知

除上面两类（`kind` 为 `codex_done`／`notice`），gate 还在下面两种 `pull_request` 事件上各发一次通知。payload 仍是 `review-loop-webhook.v1`，只多了两个 `kind` 值和一个字段，只校验 schema 的接收端照常接受。

| 事件 | decision | `kind` | reason | 去重 key（进 `event_id` 摘要） |
|---|---|---|---|---|
| `closed` 且 `pull_request.merged == true` | `notify_merged` | `merged` | `pr_merged` | 合并 commit（`merge_commit_sha`） |
| `auto_merge_disabled` | `notify_auto_merge_disabled` | `auto_merge_disabled` | `pr_auto_merge_disabled` | 事件里的 `pull_request.updated_at` |

- 不看 Codex 标记，也不看 CI：只用事件本身加一次 PR 读取（是否已合并／仍 open）。head 取事件里的 `pull_request.head.sha`（完整 40 位，转小写），不取读到的当前 head。payload 的 `ci` 固定为 `"n/a"`（不是 CI 状态），`findings` 为 `{}`。
- 新字段 `pr_event`（只出现在这两类）：`action`（`merged`／`auto_merge_disabled`）、`actor`（合并者 `merged_by.login`，没有时用事件的 `sender.login`；关闭自动合并时是 `sender.login`）、`at`（`merged_at`／`updated_at`）、`merge_commit_sha`（仅合并）、`reason`（仅关闭自动合并，GitHub 给的原因文本，最多 200 字符）。`summary` 写明合并 commit 与操作者。不含任何 secret。
- `event_id` 仍是 `rl1:<decision>:<pr>:<head12>:<digest20>`。`event_id` 由事件的 head 算出，所以同一事件的 workflow 重跑得到同一个 id（PR 之后推了新 head 也一样）；同一 head 上先后两次关闭自动合并是两个事件。
- 跳过：`closed` 但未合并仍是 `pr_closed`；fork PR 是 `pr_from_fork`；合并事件读到的 PR 不是已合并状态是 `pr_not_merged`，关闭自动合并时 PR 已不是 open 是 `pr_closed`；事件缺合并 commit、`updated_at` 或完整的 head SHA 是 `pr_event_incomplete`。`owner`／`cc`、`owner_unknown`、`webhook_unconfigured` 与其他通知相同。
- 投递：去重记录同样是 commit status，写在事件的 head 上，context 为 `review-loop/notify_merged`／`review-loop/notify_auto_merge_disabled`。投递前再读一次 PR：合并通知要求 PR 已合并且 head 未变；关闭自动合并要求 PR 仍 open 且 head 未变；否则 `stale`，不发。所以 head 变了之后重跑原 workflow 不会再发一次。
- 调用方的 `pull_request` 触发类型要包含 `closed` 与 `auto_merge_disabled`（见 `examples/caller.yml`）。
- 限制：用 workflow 自己的 `GITHUB_TOKEN` 完成的合并**不会触发**新的 workflow 运行（GitHub 的防递归规则），所以 repo 自己的自动化（例如定时的自动合并 job）做的合并不会产生 `merged` 通知。

## 定时兜底 sweep

事件驱动的 gate 只在 PR 事件发生时判断。下面这些情况没有任何事件会再来，PR 就会停住，所以另有一个定时 sweep：调用方用 `schedule`（建议每 1–2 小时）与 `workflow_dispatch` 调用 `review-loop-sweep.yml`。它列出所有 open PR，每个 PR 每次运行最多发一个带签名的事件（与 gate 同一信封、同一签名、同三个具名 secret）。

先补发：gate 对当前 head 会通知、但 head 上没有它的去重记录（例如 Codex 先完成、CI 后完成，或上次投递失败），sweep 用同一 `event_id` 补发 gate 的 `review-loop-webhook.v1` 正文；接收端按 `event_id` 去重。

否则按下表规划一个 `review-loop-sweep.v1` 事件（`kind: "sweep"`，`type` 为下表之一，`audience` 为 `owner`／`supervisor`／`escalate`）：

| type | 条件（非 draft，除 `draft_idle`） | audience | 次数 |
|---|---|---|---|
| `codex_request` | 当前 head 没有 Codex 审查，距 head 提交或最近一次 `@codex review` 超过 `codex_wait_minutes`；或 Codex 状态卡住／失败 | owner（请 owner 在 PR 上留言 `@codex review`） | 每个 head 一次 |
| `codex_unresponsive` | 已发过 `codex_request`，再过 `codex_wait_minutes` 仍没审完 | owner | 提醒 |
| `findings_unaddressed` | Codex 审完当前 head、有未解决发现，超过 `findings_hours` | owner | 提醒 |
| `round_cap_reached` | 已到轮数上限、有未解决发现但没有 P1，且 CI 绿或无 CI（CI 红或没有结果时先按 `ci_red_stale`／`ci_stuck` 处理） | owner（按 owner-accepted 收尾） | 提醒 |
| `ci_red_stale`／`ci_stuck` | Codex 审完后 CI 红超过 `ci_red_hours`／没有结果超过 `ci_stuck_hours` | owner | 提醒 |
| `merge_conflict` | 审完、CI 绿，但 PR 合不进 base，超过 `conflict_hours` | owner | 提醒 |
| `rebase_required` | 审完、CI 绿、`mergeable` 不是 false，但 head 落后 base，且 base 自分岔点后改过的文件与本 PR 改的文件有交集（见下），超过 `conflict_hours`；这时不发 `ready_unmerged`／`approval_needed` | owner（先更新 base：rebase 或把 base merge 进来，再让闸门对新 head 重跑） | 提醒 |
| `claude_review_missing` | 只在 `review_mode` 为 `both`／`claude`：当前 head 没有可用的 Claude 审查（没有运行、失败、还在跑、读不到，或 PR 改了能影响自己审查的文件），超过 `codex_wait_minutes` | owner | 提醒 |
| `claude_p1_open` | 只在 `review_mode` 不是 `codex`：最近一次 Claude 审查有 P1，超过 `findings_hours`（已到轮数上限时改发 `round_cap_p1`） | owner | 提醒 |
| `claude_findings_open` | 只在 `claude_block_on` 为 `any`，且 `review_mode` 不是 `codex`：Claude 对当前 head 的最新结果没有 P1、但有其他发现，超过 `findings_hours`（已到轮数上限时改发 `round_cap_reached`） | owner | 提醒 |
| `ready_unmerged` | 审完、无未解决发现（`claude_block_on` 为 `p1` 时，Claude 的 P2、P3 不算）、CI 绿或无 CI，超过 `ready_hours`，等级不在 `approval_tiers` | owner | 提醒 |
| `draft_idle` | draft 超过 `draft_hours` 没有更新 | owner | 提醒 |
| `round_cap_p1` | 已到上限，还有未解决的 Codex P1（任何一轮） | escalate | 每个 head 一次 |
| `round_cap_new_head` | 已到上限又推了新 head、等着再审（sweep 不会再请 Codex） | escalate | 每个 head 一次 |
| `over_round_cap` | Codex 审过的不同 commit 数超过上限 | escalate | 每个 head 一次 |
| `breaker_line_bloat` | 计入的文件（见下）改动行数（增加与删除之和）超过 `max_total_lines` | escalate | 每个 head 一次 |
| `breaker_fix_round_bloat` | 修复轮（见下）在计入的文件里增加的行数超过 `max_fix_round_lines` | escalate | 每个 head 一次 |
| `breaker_new_files` | 修复轮新增的计入文件数超过 `max_new_files_per_round` | escalate | 每个 head 一次 |
| `breaker_non_convergence` | 最近 `nonconverging_rounds` 轮的 Codex 发现数没有下降（见下） | escalate | 每个 head 一次 |
| `approval_needed` | 同 `ready_unmerged`，但等级在 `approval_tiers` | escalate | 每个 head 一次 |
| `dependabot_behind` | Dependabot PR 的 head 落后于 base 分支（compare API 的 `behind_by` > 0），且没有交给 coding agent（见下文 `ci_failed`／`conflicted`） | owner | 提醒 |
| `dependabot_unresponsive` | 非 bot 用户留言 `@dependabot rebase`／`@dependabot recreate` 超过 `dependabot_response_hours`，之后既没有新 head 也没有 Dependabot 的回复 | owner | 提醒 |
| `dependabot_stale` | Dependabot PR 创建超过 `dependabot_stale_days` 天 | owner | 提醒 |
| `dependabot_ci_failed` | Dependabot PR 当前 head 的 CI 红（`ci` 为 `red`），距 head 推送超过 `ci_red_hours` | owner（不等 Dependabot，交给 coding agent 修复失败的 check；非 Dependabot 的推送之后 Dependabot 自动合并不再落地该 PR，之后按该 PR 正常的审查与合并规则收尾：重新确认最新 head 的审查结论和未解决的 P1，规则要求时由人决定） | 提醒 |
| `dependabot_conflicted` | Dependabot PR 合不进 base（`mergeable` 为 `false`），距 head 推送超过 `conflict_hours` | owner（不等 Dependabot，交给 coding agent rebase 或解决冲突；非 Dependabot 的推送之后 Dependabot 自动合并不再落地该 PR，之后按该 PR 正常的审查与合并规则收尾：重新确认最新 head 的审查结论和未解决的 P1，规则要求时由人决定） | 提醒 |
| `owner_unresponsive` | 某类提醒已发满 `max_reminders` 次，再过 `remind_every_hours` 仍没变化 | supervisor | 每个 head 每类一次 |

- 共用文件的后合并者（`rebase_required`）：对每个 open、非 draft、非 Dependabot 的 PR，sweep 读一次 `GET compare/{head}...{base_ref}`：其 `ahead_by` 记为 `behind_by`（base 有、head 没有的 commit 数；base 已 rebase 或 merge 进 head 时为 0），其 `files` 是 base 自分岔点后改过的文件，与 PR 的文件列表（`pulls/{n}/files`，分页）取交集，改名前后的路径都比对。只落后、没有交集不提醒（否则每次合并后几乎所有 PR 都要重跑）。compare 最多列 300 个文件：达到 300 个或回应不可用时交集记为未知，sweep 不因未知提醒，由自动合并挡下（`base_overlap_unknown`）。`mergeable` 为 false 时仍按 `merge_conflict` 处理。更新 base 后是新 head：账本清空、Codex 重审，多一轮审查可能碰到轮数上限（`round_cap_new_head`）。Dependabot PR 仍用自己的 `dependabot_behind`。
- 审完但结论未知：Codex 审完了当前 head（PR review 或回执），但 head 上没有可用的状态标记（看不出发现是否已解决）时，sweep 不发任何收尾类事件（`ready_unmerged`、`approval_needed`、`round_cap_reached`），也不发 CI 类提醒；只有独立读到的未解决 P1 仍按 P1 规则处理。
- 断路器：review loop 不收敛时请人决定。四个都是可选的，阈值默认 `0`，即关闭；不设阈值时 sweep 的行为与以前完全相同。
  - 计入的文件：不算 `docs/` 或 `tests/` 开头的路径，不算路径里含 `/tests/`、`/test/`、`.test.`、`.spec.` 的文件，不算 `.md` 文件，也不算锁文件（`package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、`poetry.lock`、`uv.lock`、`Cargo.lock`、`go.sum`）。三个规模类断路器（新文件计数也一样）只用这一条规则。
  - 修复轮：从最后一个 Codex 审过的 PR commit 到还没审过的当前 head，读 `GET /repos/{repo}/compare/{base}...{head}`。只有 `max_fix_round_lines` 或 `max_new_files_per_round` 打开时才读，Dependabot PR 不读。当前 head 已审过、之前没有审过的 PR commit、两者之间有 merge commit，或读取失败时不计量，也不发事件；读取失败不计入 `read_errors`。compare API 最多列 300 个文件，所以很大的一轮按下限计量。
  - 不收敛：Codex 的发现是 Codex 写的顶层行内 review comment（回复不算），按 `original_commit_id` 归到 Codex 审过的 PR commit，一个 commit 一轮。最近 N 轮（N = `nonconverging_rounds`）的发现数逐轮不降，且最后一轮不是 0 时触发。审过的 commit 已不在 PR 里（例如 force push 之后），或某条 Codex 发现对不上任何一轮时，不判断。
  - Dependabot PR 与 draft PR 永远不触发。触发后排在轮数上限三类之后，并取代这个 head 上所有发给 owner 的事件，它自己那一次发过之后也一样；`approval_needed` 与轮数上限三类照旧。发过之后以 head 上的 commit status `review-loop/sweep-breaker_*` 为准。即使计量后来不再超过阈值，这个 head 也不再发 owner 事件（含 `draft_idle` 与 `owner_unresponsive`）。例如 Codex 审完了这个 head，修复轮不再计量。推了新 head 才重新开始。把某个断路器的阈值设回 `0`，它的这条记录也不再起作用。事件新增字段 `breaker`：`{"name": 阈值名, "value": 实测值, "threshold": 阈值}`，其他事件为 `null`；`summary` 末尾也写上这三个值。
- Dependabot 标记：只看作者通过 `dependabot[bot]`／`Bot` 精确校验的 open PR，五种情况互相独立（一个 PR 可同时有多种）：
  - `behind`：`GET /repos/{repo}/compare/{base_ref}...{head_sha}` 的 `behind_by` > 0。只对 Dependabot PR 读取；读不到按「未知」处理，不算落后。
  - `rebase_unanswered`：非 bot 用户的 PR 留言里有 `@dependabot rebase` 或 `@dependabot recreate`（不分大小写，作为命令），超过 `dependabot_response_hours` 后，head 推送时间仍不晚于该留言，且 Dependabot 之后没有留言。draft 的 Dependabot PR 同样读取 head 推送时间，所以之后的新 commit（即使 Dependabot 没有留言）也算已回应；其他 draft PR 照旧不读 commit 列表。
  - `stale_30d`：PR 创建超过 `dependabot_stale_days` 天。
  - `ci_failed`：当前 head 的 CI 为 `red`（已完成且失败的 check）。`pending`、`unknown`、`none` 都不算。
  - `conflicted`：PR 的 `mergeable` 为 `false`。GitHub 还没算出结果（`null`）不算。
  `dependabot_behind`／`dependabot_unresponsive`／`dependabot_stale` 排在所有原有候选之后：同一 PR 有更高优先级的事件时仍由它占用本次唯一的名额。`dependabot_ci_failed`／`dependabot_conflicted`（`ci_failed`／`conflicted` 持续到距 head 推送超过 `ci_red_hours`／`conflict_hours`；读不到推送时间不发）排在所有 owner 候选之前（`round_cap_p1`、`over_round_cap` 等 escalate 候选仍排在它们前面，免得新 head 推上来后人漏看）：Dependabot 自己不会修，否则 `codex_request`／`codex_unresponsive` 等会长期占着名额；只要 Dependabot PR 处于 `ci_failed`／`conflicted`（即使还在宽限期内、或读不到推送时间），就不发同一情况的 `ci_red_stale`／`merge_conflict`，不会再有第二条提醒链。coding agent 推到 PR 后 PR 里有非 Dependabot 的 commit，`dependabot-merge` 会报 `foreign_commits`、不再自动合并，之后按该 PR 正常的审查与合并规则收尾（重新确认最新 head 的审查结论和未解决的 P1，规则要求时由人决定），不绕过 P1／轮数上限等规则。Codex 审完当前 head 但结论未知（见上条）且没有未解决的 P1 时，同样不发这两类；Codex 还没审当前 head 时照常发。draft 的 Dependabot PR 不发这两类（draft 由 `draft_idle` 处理，也不读取其审查情况），其余三类照常。Dependabot PR 处于 `ci_failed` 或 `conflicted` 时不发 `dependabot_behind`（不和「交给 coding agent 修复」冲突，包括 `dependabot_ci_failed` 提醒间隔内；`behind` 计数不变）；但 draft 或审完但结论未知时这两类不适用，`dependabot_behind` 照常发。非 Dependabot PR 的行为不变。提醒、间隔和 `owner_unresponsive` 规则与其他提醒相同。Dependabot PR 不需要人工批准，这五类事件都只发给 owner。事件里新增字段 `dependabot`：Dependabot PR 为 `{"behind": true|false|null, "rebase_unanswered": bool, "stale_30d": bool, "ci_failed": bool, "conflicted": bool}`，其他 PR 为 `null`。
- Dependabot 计数：每次 sweep-plan 按本次读取到的全部 open PR（不只是有事件的 PR）计数，固定在 stdout 与 step summary 各输出一行 `dependabot: open=N behind=B unresponsive=U stale_30d=S`（为 0 也输出；`behind` 只计确认落后的），plan JSON 里有同样计数的 `dependabot` 对象。
- Claude 状态读不到：`review_mode` 不是 `codex` 时，Claude 的结果是 `unknown` 会压住 `ready_unmerged` 等收尾提醒。所以 sweep 为每个这样的 PR 多输出一行 `pr=N head=… claude=unknown why=<原因类别>`，最后一行 `claude_unknown=K`（stdout 与 step summary 都有），plan JSON 多一个 `claude_unknown`。没有这种 PR 时，这些都不输出。原因类别：`pr_facts`（PR 自己的数据不全）、`runs_http_<状态码>`／`jobs_http_<状态码>`（读运行记录／读 job 时 API 回错误；`runs_http_404` 通常是 repo 没有 `claude-pr-review.yml`）、`runs_no_answer`／`jobs_no_answer`（超时、断线或回应不是 JSON）、`runs_bad_payload`／`jobs_bad_payload`（回应格式不对、结果有歧义或页数过多）。它不计入 `read_errors`，也不改变 exit code、提醒与合并的判断。
- 提醒：同一 head 同一类最多 `max_reminders` 次，间隔至少 `remind_every_hours`；之后只给 `supervisor` 发一次 `owner_unresponsive`（未设 `supervisor` 就不发）。只有 `escalate` 的八类（轮数上限三类、`approval_needed`、四个断路器）会请人决定。
- 轮数：Codex 审完的不同 commit 数（Codex 的 PR review、`Reviewed commit` 回执、已完成的状态标记，以及 Codex 总结评论编辑历史里每个标为 `completed` 的版本；短 SHA 按前缀合并）。编辑历史读不全时轮数只是下限：sweep 不发 `codex_request`、`round_cap_reached`、`ready_unmerged`（auto-merge 记 `review_rounds_unknown`），`over_round_cap`、`round_cap_p1`、`round_cap_new_head`、`approval_needed` 照发。「当前 head 是否审完」只看 PR 上现有的 review、回执和标记，不看编辑历史。上限 L0=1、L1=2、L2=3、L3=3。等级：PR 标签 `risk:Lx` 决定基准（可以调低），没有标签时用 `default_tier`；PR 正文的 `risk_tier: Lx` 与已勾选的风险分级选项框（`- [x] L3：…`）只能调高；改动（含重命名前的旧路径）命中任一 L3 路径规则（见下文「路径规则」，含调用方的 `l3_paths`）一律 L3，标签调不低。未解决的 P1：Codex 开的、还没 resolve 的 P1 review thread（任何一轮都算，经 GraphQL 分页读取，最多 10 页、每页 100 个），加上当前 head 上 Codex review 正文里的 P1 标记。只要存在未解决的 P1，不论 Codex 状态标记怎么写（甚至没有标记），都按「有未解决发现」处理：没到上限发 `findings_unaddressed`，到上限发 `round_cap_p1`，绝不发 `ready_unmerged` 或 `approval_needed`。任何一页读不到、页数用尽或分页信息不完整时，不使用部分计数，改为 Codex 所有轮次的行内 P1 都算（宁可升级，不让 owner 直接收尾）。只认 Codex 自己写的内容。
- 去重与上限：每发出一个事件（POST 2xx 之后）在 PR head 写一个 commit status，context 为 `review-loop/sweep-<slot>`，description 为 `event_id`。新 head 从零开始。`event_id` 由 repo、PR、head、slot、第几次决定，两个并发运行算出同一个 id，接收端去重。gate 的 CI 判断忽略 `review-loop/` 开头的 status。
- 不会成环：sweep 只读 PR、只写 commit status；commit status 不会触发调用方的 workflow；sweep 自己从不留言、不重新触发 Codex 或 CI。
- 阈值（`thresholds` 输入，`key=整数` 逗号分隔，越界即失败）：`codex_wait_minutes=45`、`findings_hours=3`、`ci_red_hours=3`、`ci_stuck_hours=6`、`conflict_hours=6`、`ready_hours=4`、`draft_hours=48`、`remind_every_hours=12`、`max_reminders=2`、`max_events=20`（每次运行最多发几个，其余下次）、`dependabot_response_hours=6`（1–168）、`dependabot_stale_days=30`（1–365）、`max_total_lines=0`（1–99999）、`max_fix_round_lines=0`（1–99999）、`max_new_files_per_round=0`（1–200）、`nonconverging_rounds=0`（2–10）。这四个断路器阈值也接受 `0`，即关闭。讨论过的取值（`max_total_lines=600`、`max_fix_round_lines=150`、`max_new_files_per_round=3`、`nonconverging_rounds=2`）不是默认值；要用的 repo 自己在 `thresholds` 里设。
- open PR 超过 50 个时按创建顺序分成每组 50 个的窗口，本次处理第 `运行序号 % 窗口数` 组，`dropped_prs` 只计本组以外的 PR。运行序号是调用方 sweep workflow 的 `GITHUB_RUN_NUMBER`：每次运行（定时或手动）加 1，重跑（re-run）不变。所以不论定时间隔多长、中间有没有手动触发，连续「窗口数」次运行内每个 open PR 都会被处理一次。没有 `GITHUB_RUN_NUMBER`（例如本地试跑）时改用 `当前 Unix 秒 // 3600`，这时只有每小时运行才能轮到每个窗口。
- 权限与 gate 相同，唯一写权限是 `statuses: write`。Plan 一步不拿任何 webhook secret；Deliver 一步投递前再读一次 PR，head 变了或 PR 关了就不发。单个 PR 读取或投递出错只记一笔，不影响其他 PR（job 最后标红）。「head 推上来的时间」取 commit 的 committer 时间与该 head 第一个 check run 开始时间中较晚者（rebase 或 cherry-pick 会保留旧的 committer 时间）。
- `own_workflows` 默认 `Review Loop,Review Loop Sweep,Dependabot Merge,Auto Merge`：gate、sweep、Dependabot 合并与自动合并四个 workflow 都不算 CI。四个可复用 workflow 的默认值相同；只升其中一个的调用方，在没有其他 CI 的 repo 上会一直是 `ci_pending`，所以要一起升。
- 本地试跑：`GITHUB_REPOSITORY=<owner/name> GH_TOKEN=<只读 token> REVIEW_LOOP_OWNER=<OWNER_SLUG> python3 run_gate.py sweep-plan --out plan.json`，只读，不发任何东西。

## Dependabot 自动合并

gate 与 sweep 只发通知；合并是单独的可复用 workflow `review-loop-dependabot-merge.yml`（子命令 `run_gate.py dependabot-merge`）。规则：Dependabot 的 PR 在 **CI 绿** 且 **没有未解决的 Codex P1** 时自动合并，不受「只有 L0／L1 自动合并」的限制，也不需要 L2／L3 的人工批准（sweep 对 Dependabot PR 也不再发 `approval_needed`，按 `ready_unmerged` 处理）。

- 作者只认 GitHub API 返回的 PR `user`：`login == "dependabot[bot]"` 且 `type == "Bot"`，精确比较。标题、标签、分支名、正文一律不看。
- 以下全部成立才合并，否则记 `skip:<原因>`：PR open、不是 fork、不是 draft、head 是完整 SHA、base 是 repo 默认分支、`mergeable` 为 true（计算中按 `mergeability_unknown` 跳过，下次再看）；恰好一条 Codex 状态标记，`status` 为 `completed` 且针对当前 head（`codex_review: optional` 时，没有标记也算通过，见下一条）；CI 为 `green`；未解决的 P1 计数为 0（读法与 sweep 相同：GraphQL review thread 加 head 上 Codex review 正文；读不全时按保守口径计数）。
- `codex_review`：`required`（默认，即上面的规则）或 `optional`。`optional` 用于 Codex 不审 Dependabot PR 的 repo：PR 上没有任何 `chatgpt-codex-connector[bot]` 写的状态标记留言时，不再记 `no_codex_review`，其余条件照旧。只放宽这一种情况：标记存在时检查与 `required` 完全相同（多于一条或解析不了记 `ambiguous_marker`，针对旧 head 记 `codex_review_stale_head`，未完成记 `codex_review_in_progress`）；未解决的 P1 计数、CI、提交来源、作者等条件一条不少。留言列表没读到（不是列表）时仍记 `no_codex_review`；读留言出错是 `read_failed`。`optional` 且没有标记时，`block_on: any` 没有可读的 `has_unresolved_findings`，不挡。注意：repo 开了 Codex 自动审查时，`optional` 可能让 PR 在 Codex 开始审之前就合并；这种 repo 用 `required`。每次运行的汇总行末尾带 `codex_review=<值>`。
- `block_on`：`p1`（默认，只有未解决的 P1 挡住合并，即上面的规则）或 `any`（标记里 `has_unresolved_findings` 不是 false 也挡住）。
- **没有 PR CI 的 repo 永远不会自动合并**：`ci` 为 `none`、`pending`、`unknown`、`red` 都不算绿。本 job 自己的 check（`review-loop-dependabot-merge`）不算 CI。
- 提交来源：PR 的每一个 commit 都必须是 API 作者 `dependabot[bot]`、committer `web-flow`、签名 `verified` 且 reason 为 `valid`；缺少或有人手工推过 commit，记 `foreign_commits`／`commits_unknown`，不自动合并。
- 合并调用 `PUT /repos/{repo}/pulls/{n}/merge`，带上评估时的 head SHA 与 `merge_method`（`squash`／`merge`／`rebase`，默认 `squash`），提交信息用 GitHub 默认值。评估后 head 变了，GitHub 拒绝合并。405／409／403／422（不可合并、head 已变、token 无权合并，例如 PR 改了 workflow 文件、校验失败）记 `merge_failed:<状态码>`，不算 job 失败；读 GitHub 失败才 exit 1。每个 PR 一行：`review-loop-dependabot: pr=N head=<12 位> result=merged|skip:<原因>|merge_failed:<状态码>|dry_run_would_merge|read_failed`。
- 用 workflow 的 `github.token` 完成的合并**不会触发**由 `push` 触发的 workflow（GitHub 的防递归规则）。默认分支上依赖 `push` 的部署或发布需要另行触发。
- 由 Dependabot 触发的运行（例如 Dependabot PR 上 CI 完成后的 `workflow_run`）可能只拿到只读 token，此时合并记 `merge_failed:403`；定时触发会在下一轮合并。
- 权限：`actions: read`、`checks: read`、`contents: write`、`issues: read`、`pull-requests: write`、`statuses: read`；不需要任何 secret。branch protection 的必需审阅或必需检查仍然有效，不满足时 GitHub 拒绝合并（`merge_failed:405`）。

接入：复制 `examples/dependabot-merge-caller.yml` 到调用方 repo 的 `.github/workflows/dependabot-merge.yml`，按完整 SHA 钉住 `uses:` 与 `gate_ref`，把 `<CI_WORKFLOW_NAME>` 换成调用方的 CI workflow 名。触发：Codex 留言（`issue_comment`，job 的 `if` 只放行 `chatgpt-codex-connector[bot]` 在 PR 上的留言）、CI 完成（`workflow_run`）、每 2 小时的 `schedule`、手动 `workflow_dispatch`（可勾选 `dry_run`，只评估不合并）。`pr_number` 为空时检查所有 open 的 Dependabot PR（最多 50 个）。workflow 名保持 `Dependabot Merge`（在 `own_workflows` 默认值里）。gate 与 sweep 的 `own_workflows` 默认值不含这个名字：在没有其他 CI 的 repo 上加入本 workflow 后，要把 `Dependabot Merge` 也加进 gate 与 sweep 的 `own_workflows`，否则它们会把它当成尚未开始的 CI（`ci_pending`）。

## L2／L3 自动合并与按路径贴标

可复用 workflow `review-loop-auto-merge.yml`（子命令 `run_gate.py auto-merge`）对每个 open PR 做两件事：按改动路径贴标，并把**不是 L3** 的一般 PR 在条件满足时自动合并。L3 一律等人批准，本 job 从不合并 L3。

### 分级

等级与 sweep 用同一套规则（`sweep.tier_of`）：`risk:Lx` 标签定基准（可调低），没有标签用 `default_tier`（默认 L2）；正文 `risk_tier: Lx` 与**已勾选的风险分级选项框**（`- [x] L3：…`，见下文「待决项与风险分级选项框」）只能调高，勾了多个取最高；改动命中任一 L3 路径规则一律 L3。勾 `L0`～`L2` 不会把路径规则、标签或 `default_tier` 算出的等级调低；勾 `L3` 即按 L3 处理（`skip:tier_l3`，贴审批标签）。

**路径白名单（`l0_paths`／`l1_paths`／`l2_paths`，可选）**：三个输入都为空时按上面的规则（现行行为不变）。任一不为空即开启白名单：

- 每个改动文件（含重命名前的旧路径）取它命中的白名单中最高的等级；**不在任何白名单上的文件算 L3**。PR 的路径等级是所有改动文件的最大值。同一文件命中多个白名单时取最高的。
- `l3_paths` 与内置 L3 路径规则照旧：命中即 L3，白名单盖不掉。
- `risk:Lx` 标签**只能调高，不能调低**（白名单关闭时标签仍可调低）；正文 `risk_tier: Lx` 照旧只能调高。
- `default_tier` 只在 PR 没有任何改动文件时作基准。
- 模式语法与 `l3_paths` 相同（见下文「路径规则」），逗号或换行分隔，每个输入最多 100 条；不合法的模式是配置错误（exit 2）。
- 例：`l0_paths: "docs/,*.md"`、`l1_paths: "tests/"`、`l2_paths: "src/"`：只改 `tests/` 的 PR 是 L1；同时改了 `scripts/x.sh`（不在白名单）就是 L3，等人批准。
- 白名单目前只在 auto-merge；sweep 仍按 `risk:Lx` 标签与 `default_tier` 分级，两边对同一 PR 的等级可能不同（sweep 只发通知，不合并）。

| 等级 | 例子 | 处理 |
|---|---|---|
| L0／L1／L2（一般） | 文档、测试、一般跨模块功能、重构、dev 脚本、业务代码 | 贴 `auto-merge`；条件满足时自动合并，合并后在 PR 上发摘要 |
| L3 | `.github/workflows/`、gate 规则、DB migration、公开 API／认证契约、生产部署、Terraform／IAM、密钥、费用、固件烧录，以及调用方 `l3_paths` | 贴审批标签（`approval_label`）；从不自动合并。调用方设 `merge_l3: true` 时，按一般等级处理（见下文） |

混合 PR（同时改一般文件与 L3 路径）按 L3 处理。Dependabot PR 仍由 `review-loop-dependabot-merge.yml` 按它自己的规则合并（作者与 commit 来源校验）；本 job 只给它贴标，不合并（`skip:dependabot_pr`）。

### 自动合并条件

以下全部成立才合并，否则记 `skip:<原因>`（每个 PR 一行，`reasons` 全部列出，第一个写进结果）：

- PR open、不是 fork、不是 draft、head 是完整 SHA、base 是默认分支、`mergeable` 为 true。
- 等级不是 L3（`tier_l3`；调用方设 `merge_l3: true` 时不检查这一项）；PR 上没有审批标签（`approval_label`）；没有 `hold_labels` 中的标签（`hold_label`，默认 `do-not-merge,needs-decision,blocked,hold,wip`，不分大小写）。
- **没有待决项**（`open_decision_items`）：PR 正文里没有未勾选的任务项（`- [ ]`、`* [ ]`、`1. [ ]`，HTML 注释与代码块里的不算，PR 模板的风险分级选项框也不算，见下文）。要把待决事项挂在 PR 上，就写成未勾选的任务项或贴 hold 标签。
- （`review_mode` 为默认的 `codex` 时；其他模式见「审查模式」）恰好一条 Codex 状态标记，`completed` 且针对当前 head；Codex 审过的不同 commit 数不超过该等级的轮数上限（`over_round_cap`）。轮数除了 Codex 的 PR review、`Reviewed commit` 回执和总结评论当前的标记，还读总结评论的**编辑历史**（GraphQL `userContentEdits`）：Codex 没有发现时只原地改写总结评论，下一次改写会抹掉上一轮，所以历史里每个标为 `completed` 的 commit 都算一轮。编辑历史读不到、分页不完整，或与评论本身对不上（有编辑记录但不含当前正文；没有编辑记录但评论的 `updated_at` 不等于 `created_at`）时不合并（`review_rounds_unknown`），绝不按不完整的轮数做决定。结果行带 `rounds=`（读不全时为 `unknown`）和 `cap=`。
- **CI 绿**（`none`、`pending`、`unknown`、`red` 都不算；没有 CI 的 repo 永远不会自动合并）。
- **未解决的 Codex P1 为 0**（读法与 sweep、dependabot-merge 相同；读不全时按保守口径）。`block_on: any` 时标记里 `has_unresolved_findings` 不是 false 也挡（`either` 模式里标记为 `failed` 时例外，见「审查模式」）。
- **共用文件已更新 base**：head 落后 base 且 base 自分岔点后改过的文件与本 PR 有交集时不合并（`base_overlap`），先更新 base（rebase 或 merge 皆可）再让闸门重跑；落后但交集未知（compare 读不到，或 base 改了 300 个以上文件）也不合并（`base_overlap_unknown`）。只落后、没有交集照常合并；base 已并入 head（`behind_by` 为 0）视为已更新。读法与 sweep 的 `rebase_required` 相同。

合并调用 `PUT /repos/{repo}/pulls/{n}/merge`，带评估时的 head SHA 与 `merge_method`；head 变了 GitHub 会拒绝。合并成功后在 PR 上发一条以 `<!-- review-loop-auto-merge:v1 -->` 开头的**事后摘要**（等级、head、合并 commit、CI、P1 数、轮数、base 是否落后、命中的路径规则），同样写进 job summary。注意：用 `github.token` 的合并不会触发 `push` workflow，也不会触发 gate 的 `merged` 通知（见上文限制），所以摘要由本 job 自己发。同样，这种合并不会关闭只在 PR 正文里用关键字关联的 issue；本 job 在合并后自己关（见「合并后关闭关联 issue」）。

### 待决项与风险分级选项框

规则在 `review_loop_gate/body_items.py`（纯函数）。

- **风险分级选项**：任务项的文字以 `L0`～`L3` 开头（不分大小写，可包在 `**`、`__` 或反引号里），紧接着的字符不是字母、数字或 `_`：`L0：只动文件`、`L3: deploy`、`l2 共用脚本`、`**L1**`、`L3` 都是；`请 owner 确认 L3 范围`（不以等级开头）、`L30`、`L3x` 都不是。全角、半角冒号都可以。
- **选项组**：一串连续的任务项（中间只允许空行），其中至少两个风险分级选项、且等级互不相同。这正是 PR 模板「风险分级」下四个互斥的框，作者只勾一个。组内**未勾选**的风险分级选项不算待决项。
- 保守边界：单独一个 `- [ ] L3 …`（不成组）照样算待决；同一串里等级重复（例如模板四个框旁边再加 `- [ ] L3 范围待定`）整串都不排除；组内的普通任务项（`- [ ] 请 owner 确认`）照样算。
- 已勾选的风险分级选项（成不成组都算）是等级声明，只能调高等级（见「分级」）。

**待决项留言**：因 `open_decision_items` 不合并时，本 job 在 PR 上留**一则**留言列出待决项（序号、正文行号、原文；`@` 会加零宽字符免得 @ 到人，`<` 转义，每项最多 200 字、最多列 50 项）。去重：留言第一行是隐藏标记 `<!-- review-loop-open-items:v1 digest=<16 hex> -->`，digest 是各待决项「行号 + 原文」的 SHA-256 前 16 位。最新一则 Bot 账号写的标记留言 digest 相同就不写；不同就**编辑**那则留言（`PATCH /repos/{repo}/issues/comments/{id}`），没有才新发。待决项清空后不再发、也不删旧留言。只认 Bot 账号写的标记，人贴一个标记压不掉通知。`dry_run` 不写，只在日志里写 `would be written`。留言读写失败只打印 `warning: pr=N open-items comment not written (...)`、计入汇总行的 `notice_warnings`，不改变判定结果，也不让 job 失败。

权限：留言用 `issues: write`（或 `pull-requests: write`）。`review-loop-auto-merge.yml` 的 job 与 `examples/auto-merge-caller.yml` 的 `permissions` 本来就有 `issues: write` 和 `pull-requests: write`（发合并摘要用），按示例接入的调用方不用改；自己裁剪过权限的调用方要补回 `issues: write`，否则只会看到 `notice_warnings`。

### 贴标

| 标签（输入名，默认值） | 何时贴 | 何时摘 |
|---|---|---|
| `auto_merge_label`，`auto-merge` | 不是 L3，且 PR 上没有审批标签 | PR 变成 L3 或有了审批标签 |
| `approval_label`，`needs-approval` | L3 | 从不：只能由人摘（摘掉后若仍是 L3，下次运行会贴回） |
| `infra_label`，`infra` | 命中任一 `infra: true` 的规则 | 从不 |

- 合并判断**只看分级，不看标签**：标签缺失、被人摘掉或手工加上 `auto-merge` 都不会让 L3 PR 被合并；手工加上审批标签则会挡住合并。
- **标签不存在时**：先 `GET /repos/{repo}/labels/{name}`；404 且 `create_labels: true`（默认）时用固定颜色与说明创建；创建被拒（例如 token 没有权限）或 `create_labels: false` 时打印 `warning: label ... not applied`，跳过这一个标签，继续处理（不让 `POST /issues/{n}/labels` 隐式建标签）。选择「能建就建，不能建就警告继续」的原因：标签只是给人看的，合并判断不依赖它，所以缺标签不该让 gate 失败或挡住其他 PR；而自动创建让新接入的 repo 不需要人工预建标签。标签读写的任何错误都不会让 job 失败，只计入汇总行的 `label_warnings`。
- 审批标签的名字是调用方输入（模板只用通用默认值）；要用特定的人名标签，在调用方填 `approval_label`。
- `delete_head_branch`（默认 `false`）：设为 `true` 时，合并成功后删除 PR 的 head 分支。用 `github.token` 合并时，GitHub 的「自动删除 head 分支」设置不生效，所以由本 job 删除。只删同一 repo 的分支（fork 不删），不删 base 与默认分支。另一个 open PR 以该分支为 base（堆叠 PR）或 head 时也不删，记 `kept:in_use`；查询失败时同样保留，记 `failed:<状态码>`。删除用一次原子的 GraphQL `updateRefs`（`beforeOid` = 被合并的 head）：分支只要被 push 移动过，GitHub 就拒绝，分支保留，所以合并后再 push 的提交不会丢。被拒后重读分支分类：确实不存在才记 `gone`，仍指向 head 记 `failed:refused`。每个 PR 打印一行 `head branch deleted|gone|kept:<原因>|failed:<状态码>`；`failed` 计入 `label_warnings`，不影响 exit code。这里保留下来的分支，由「合并后残留分支的清理」在之后的运行中删除。
- `merge_l3`（默认 `false`）：设为 `true` 时，L3 PR 也按上面的条件自动合并。它贴 `auto-merge` 标签，不贴审批标签。人手工贴审批标签或 hold 标签，仍会挡住合并。除此之外没有别的东西挡 L3：`github.token` 可以合并改了 workflow 文件的 PR（2026-12-21 在一个私有调用方实测：1 个 PR 改了 `.github/workflows/auto-merge.yml`，由本 job 合并）。所以开了 `merge_l3`，gate 可以修改并合并自己的调用方与 pin；要挡就贴 hold 或审批标签。用 `merge_l3` 时，把 sweep 的 `approval_tiers` 设成 `""`，sweep 就不再对 L3 发 `approval_needed`。

### 路径规则

唯一数据源：`ops/review-loop-gate/review_loop_gate/path_rules.json`（`risk_paths.py` 读取，自动合并与 sweep 共用）。每条规则有 `id`、`tier`（`"L3"` 或 `null`：只贴标）、`infra`、`why` 和 `paths`。调用方用输入 `l3_paths`（auto-merge 与 sweep 都有，两边填同一个值）、`infra_paths`（只在 auto-merge）追加规则，逗号或换行分隔，最多 100 条；调用方只能加，不能删或放宽内置规则。私有的红线（只有某个 repo 才有的目录，如某个 bot 的核心代码或某种设备的烧录工具）写在调用方的 `l3_paths` 里，不进本模板。

模式语法（路径是相对 repo 根、用 `/` 的路径，**不分大小写**，换个大小写绕不过规则）：

- `*` 匹配一个路径段内的任意字符，`?` 一个字符，`**` 任意多层目录。
- 不含 `/`（结尾的 `/` 除外）的模式在任意深度匹配文件名：`*.tf`、`Dockerfile`。
- 以 `/` 结尾的模式匹配该目录下的一切：`.github/workflows/`；要任意深度用 `**/migrations/`。
- 其他模式从 repo 根锚定：`.github/labeler.yml`。
- `[`、`]`、`{`、`}`、`\`、`..`、开头的 `/`、控制字符以及能匹配一切的模式（`*`、`**`）被拒绝（配置错误，exit 2）。
- 重命名的文件按新旧两个路径都算：把 migration 移出 `migrations/` 仍是 L3。

| 规则 id | L3 | infra | 路径（摘要，完整见 JSON） |
|---|---|---|---|
| `workflows` | 是 | 是 | `.github/workflows/`、`.github/actions/` |
| `review_gate_rules` | 是 | 是 | `ops/review-loop-gate/`、`.github/review-loop*`、`.github/labeler.yml`、`CODEOWNERS` |
| `db_migration` | 是 | 否 | `**/migrations/`、`**/migration/`、`**/db/migrate/`、`**/alembic/`、`**/flyway/`、`**/liquibase/` |
| `public_api_contract` | 是 | 否 | `openapi*`、`swagger*`、`*.proto`、`*.graphql`、`**/public-api/`、`**/api/public/` |
| `auth_contract` | 是 | 否 | `**/auth/`、`**/authn/`、`**/authz/`、`**/oauth/`、`**/oidc/`、`**/sso/` |
| `prod_deploy` | 是 | 是 | `**/deploy/`、`**/prod/`、`**/production/`、`**/helm/`、`**/k8s/`、`wrangler.toml`、`app.yaml`、`cloudbuild*` 等 |
| `cloud_iac` | 是 | 是 | `**/terraform/`、`*.tf`、`*.tfvars`、`.terraform.lock.hcl`、`**/iam/` |
| `secrets` | 是 | 是 | `.env`、`.env.*`、`**/secrets/`、`*.pem`、`*.key`、`.sops.yaml` |
| `billing` | 是 | 是 | `**/billing/`、`**/budget/`、`**/budgets/` |
| `hardware_flash` | 是 | 否 | `**/firmware/`、`**/flash/`、`platformio.ini`、`sdkconfig*`、`partitions*.csv` |
| `infra` | 否 | 是 | `.github/`、`ops/`、`infra/`、`.devcontainer/`、Dockerfile 与 compose 文件 |

规则偏保守：误判成 L3 的代价是等人批准，漏判的代价是自动合并高风险改动。

### 审查模式

输入 `review_mode` 决定谁的审查算合并条件。`review-loop-auto-merge.yml` 与 `review-loop-sweep.yml` 都有这个输入，两边填同一个值。不认识的值是配置错误（exit 2），不合并。

| `review_mode` | 当前 head 需要谁审完 | 谁的未解决 P1 挡住合并 |
|---|---|---|
| `codex`（默认） | Codex | Codex |
| `either` | Codex 或 Claude 任一方 | 两方 |
| `both` | Codex 与 Claude | 两方 |
| `claude` | Claude | Claude（不看 Codex 的发现） |

默认的 `codex` 与加入这个输入之前完全相同，也不多读任何 API。其他条件（CI、等级、标签、待决项、base、轮数上限）在四个模式里都一样。Dependabot PR 与 `review-loop-gate.yml` 的通知不受影响，仍只看 Codex。

各种情况的结果（其他条件都成立时）：

| 当前 head 的状态 | `codex` | `either` | `both` | `claude` |
|---|---|---|---|---|
| 两方审完，都没有 P1 | 合并 | 合并 | 合并 | 合并 |
| Codex 审完，Claude 还在跑 | 等 CI（见下） | 等 Claude（`claude_review_in_progress`） | 等 | 等 |
| Codex 审完，Claude 失败或没有运行 | 合并 | 合并 | 挡（`claude_review_failed`／`no_claude_review`） | 挡 |
| Claude 审完，Codex 没审完或没有回应 | 挡 | 先等 `either_wait_minutes`（`codex_review_wait`），之后合并 | 挡 | 合并 |
| Claude 审完，Codex 的标记针对当前 head 且 `status` 是 `failed` | 挡 | 合并，不等 | 挡 | 合并 |
| 两方都没审完 | 挡 | 挡 | 挡 | 挡 |
| Codex 有未解决的 P1 | 挡 | 挡 | 挡 | 不看 |
| Claude 有 P1 | 不看 | 挡（`claude_unresolved_p1`） | 挡 | 挡 |
| Claude 的结果读不到、格式不对，或 repo 没有 `claude-pr-review.yml`（404） | 不看 | 挡（`claude_review_unknown`） | 挡 | 挡 |

「等 CI」：Claude 的 job 本身是一个 check。它没有结束时，CI 不算绿（`ci_pending`）。

Claude 的 check 只能挡住合并，不能代替 CI：在 `either`／`both`／`claude` 模式里，auto-merge 与 sweep 都不把它的成功算作 CI 绿。没有其他 check 或 status 时，结果是 `ci_none` 或 `ci_pending`，不合并。sweep 补发 gate 通知时仍用 gate 看到的 CI 状态，所以不会重复通知。`codex` 模式的 CI 判断没有改动：那里它与其他 check 一样计入，所以没有 CI 的 repo 若装了这个 workflow，CI 会算绿。

`either` 的等待：

- Claude 有运行记录，所以 gate 知道它是否还在跑，会一直等到它结束。
- Codex 没有运行记录。gate 分不出「还没开始」与「停机」，只能等一段固定时间：`either_wait_minutes`（0–1440，默认 60）。
- 例外：Codex 的标记针对当前 head 且 `status` 是 `failed` 时，Codex 已经结束而没有审，所以不等。没有标记、标记针对别的 commit、或是其他 `status` 时照旧等。未解决的 Codex P1 与 Claude 的条件不变。之后若有人要求 Codex 重审，gate 在标记改变之前不会等它。
- 计时从以下最晚的时间开始：head 推上来、PR 创建、这个 head 最新一次 Claude 运行创建。任何一个时间不知道，就一直等。
- 等待期间 Codex 审完了，gate 立即按它的结果决定，不必等满。
- 等满之后没有新事件。下一次定时运行才合并，所以每小时运行的调用方最多再等约 1 小时。
- 取舍：等得短，Codex 停机时合并快，但漏掉它稍后报告的 P1 的机会大；等得长则相反。Codex 在合并之后才报告的 P1 不会撤销合并，要有人另外处理。

Claude 的结果从哪里读：

- 只读 GitHub Actions 的运行记录：调用方 `.github/workflows/claude-pr-review.yml` 的 `pull_request` 运行，名为 `claude-pr-review` 的 job，以及 job 里哪一个结果步骤成功。留言与 check 都不读，因为调用方的任何 workflow 都能用 `github-actions[bot]` 写它们。
- 三个结果步骤，名称必须完全相同，审完时恰好一个成功：`Result: reviewed, no findings`、`Result: reviewed, no P1`、`Result: reviewed, P1 found`。没有审完时一个都不能成功。job 之后变成 `cancelled` 或 `failure` 时，已成功的 `P1 found` 仍然算，另外两个不算。审查找到 P1 但留言失败时，`P1 found` 仍要成功，否则 `either` 会漏掉这个 P1。写法见本 repo 的 `claude-pr-review.yml`。
- 运行必须属于这个 PR：同一 repo 的分支、分支名相同、运行标题（`run-name`）是 `Claude PR Review #<PR 编号>`、在 PR 创建之后，而且 `head_sha` 等于当前 head 的完整 SHA。旧 head 的审查不算审完。
- 当前 head 有多个结果时，以最新的为准。所以误报的 P1 可以重跑审查来更新。重跑失败时，先前的 P1 仍然算。
- 只有对当前 head 的审查能清除 P1。当前 head 还没有结果时，任何旧 head 报过的 P1 都仍然挡住合并，即使中间某个 head 的审查没有 P1。
- PR 改了能影响自己审查的文件时，Claude 的「没有 P1」不可信。这些文件是 `.github/workflows/`、`.github/actions/`，以及任何目录里的 `CLAUDE.md`、`CLAUDE.local.md`、`AGENTS.md`、`.claude/`、`.gitattributes`、`.gitmodules`。这时 Claude 的结果不算审完（`claude_review_untrusted`），但 P1 仍然算，之后的「没有 P1」也不能清除它。`either` 要靠 Codex（有过 P1 时要由人合并，或先撤回这些文件的改动）；`both` 与 `claude` 要由人合并。
- 轮数上限：`either`／`both` 计两方审过的不同 commit；`claude` 只计 Claude 审过的。
- P1 以外的发现是否挡住合并，由两个输入分开决定（见下表）。`block_on: any` 时，`either` 只凭 Claude 合并的 PR，Codex 标记若写明有未解决发现，或多于一条，仍然挡。例外是下一条。
- Codex 标记的 `status` 是 `failed`（例如用量已满，没有执行审查）时，`either` 加 `block_on: any` 不采信它的 `has_unresolved_findings`，不论值是什么，也不论标记针对哪个 commit。改数 PR 上由 Codex 开启、未解决的 review thread，所有轮次、所有等级都算：1 个以上就挡（`unresolved_findings`）；0 个就按 Claude 的结果决定；thread 读不到、读不全，或有 thread 看不出是否已解决、由谁开启，就挡（`codex_findings_unknown`）。其他 `status`、`codex` 与 `both` 模式不变。
- sweep 没有 `block_on`，所以在 `either` 模式、标记为 `failed` 时一律看这个数，调用方的 `block_on` 是 `p1` 时也是。有未解决的 thread 或读不到时，按「有未解决发现」处理：发 `findings_unaddressed`（已到轮数上限时按上限的规则），不发 `ready_unmerged`；文字写明未解决的 thread 数或读不到。Claude 有 P1 时先提醒 P1（`claude_p1_open`）。

`block_on` 与 `claude_block_on`：

| 输入 | 管谁的发现 | 值 | 不设时 |
|---|---|---|---|
| `block_on`（auto-merge 有，sweep 没有） | Codex | `p1`：只有 P1 挡。`any`：任何未解决发现都挡（`unresolved_findings`；`either` 里标记为 `failed` 时数 thread，见上文） | `p1` |
| `claude_block_on`（auto-merge 与 sweep 都有） | Claude | `p1`：只有 P1 挡。`any`：结果必须是 `no findings`（`claude_unresolved_findings`） | auto-merge：与 `block_on` 相同。sweep：`p1` |

- Claude 的 P1 一律挡，两个值都不能关掉它。
- 不认识的值是配置错误（exit 2），不合并。`review_mode: codex` 时这个输入没有作用，但仍会检查它的值。
- gate 只知道「没有发现」「没有 P1」「有 P1」，分不出 P2 与 P3。
- sweep 没有 `block_on`，所以它不知道 auto-merge 的 `block_on` 是什么。auto-merge 设了 `block_on: any` 时，两边都写明 `claude_block_on`，填同一个值。否则 sweep 可能对 auto-merge 挡住的 PR 发 `ready_unmerged`。
- 例：Codex 的任何未解决发现都挡，Claude 只有 P1 挡：auto-merge 设 `block_on: any` 与 `claude_block_on: p1`，sweep 设 `claude_block_on: p1`。

调用方改用其他模式之前要先做：

1. 让 `claude-pr-review.yml` 在每次 push 时也跑（`synchronize`、`reopened`），并加上 `run-name` 与三个结果步骤。
2. 审查规则（`REVIEW.md`）从 merge base 读，不从 PR 读。
3. auto-merge 的 `workflow_run` 清单加上 `Claude PR Review`。不要把它放进 `own_workflows`。
4. `uses:` 与 `gate_ref` 两个 SHA 一起升级，再设 `review_mode`。只升一个时，新输入可能不起作用。

回滚：把 `review_mode` 改回 `codex`，或删掉这一行。

### 接入

复制 `examples/auto-merge-caller.yml` 到调用方 repo 的 `.github/workflows/auto-merge.yml`，按完整 SHA 钉住 `uses:` 与 `gate_ref`，填 `<CI_WORKFLOW_NAME>`、`l3_paths`、`approval_label`，以及可选的 `l0_paths`／`l1_paths`／`l2_paths`（不用就填 `""`）。workflow 名保持 `Auto Merge`（在 `own_workflows` 默认值里）。触发：PR 事件（含 `edited`、`labeled`、`unlabeled`，正文或标签变化立即重算）、Codex 留言、CI 完成、每小时的 `schedule`（`pr_number` 为空时每次处理一个 50 个 open PR 的窗口。窗口号是 `(当前 Unix 秒 // 3600) % 窗口数`，与 sweep 的运行序号规则不同：本 workflow 的运行序号也随 PR 事件增加，不能用来轮替。所以 open PR 超过 50 个的 repo 必须每小时运行，否则有的窗口永远轮不到）、手动 `workflow_dispatch`（`dry_run` 只评估，不写标签不合并）。`merge: false` 只贴标不合并，适合先观察。同时把 sweep 的 `approval_tiers` 改成 `L3`（L2 不再等人），并给 sweep 填同样的 `l3_paths`。

权限：`actions: read`、`checks: read`、`contents: write`、`issues: write`（建标签、发摘要、关闭关联 issue）、`pull-requests: write`、`statuses: read`；不需要任何 secret。branch protection 的必需审阅或检查仍然有效（GitHub 拒绝时记 `merge_failed:<状态码>`）；`github.token` 可以合并改了 workflow 文件的 PR（2026-12-21 在一个私有调用方实测），这类 PR 不会因为 token 权限而被挡；L3 默认仍贴审批标签、不自动合并。fork PR 上的 `pull_request` 运行只有只读 token，贴标会记警告；定时运行会补上。每行输出：`review-loop-auto-merge: pr=N head=<12 位> tier=Lx labels=+<加> -<摘> rounds=<轮数|unknown> cap=<上限> result=merged|skip:<原因>|merge_failed:<状态码>|dry_run_would_merge|label_only_would_merge|read_failed`（`rounds=unknown`：Codex 的审查历史没有读全；读不到 PR 时 `tier`、`labels`、`rounds`、`cap` 都是 `-`，另有一行 `pr=N read_failed status=<状态码|none> error=<类名>`）。

### 实测（验收）

合并本 PR 并让调用方钉住新 SHA 后：

1. 开一个只改 `src/` 或文档的一般 PR：几分钟内被贴上 `auto-merge`；Codex 审完、CI 绿、无 P1、无待决项后自动合并，PR 上出现事后摘要。
2. 开一个改 `.github/workflows/` 或 `migrations/` 的 PR：被贴上审批标签（和 `infra`，若命中），job 输出 `result=skip:tier_l3`，不会合并，直到人批准并手动合并。
3. 想先不合并时，用 `workflow_dispatch` 勾 `dry_run`，或调用方设 `merge: false`。

## 合并后关闭关联 issue

`review-loop-auto-merge.yml` 的 job 在处理完 PR 之后，关闭已合并 PR 以关闭关键字关联、但仍然 open 的 issue（输入 `close_linked_issues`，默认 `true`；代码在 `review_loop_gate/linked_issues.py`）。

为什么需要：用 `github.token` 合并、而关闭关键字（`Fixes #N`、`Closes #N`、`Resolves #N` 等）只写在 PR 正文里时，GitHub 不会自己关闭 issue（squash 合并的 commit 信息默认取各 commit 的信息，不含 PR 正文）。由有权限的用户账号合并时 GitHub 会自己关。

两种合并来源都处理，用同一段代码：

| 合并来源 | 怎么发现 | 多久之后关 |
|---|---|---|
| 本 job 用 `github.token` 合并的 PR | 合并成功后立即按 PR 号读它的关联 issue | 同一次运行 |
| 人或其他工具（任何账号）合并的 PR | 每次运行读一次「最近更新的 50 个已合并 PR」 | Auto Merge 下一次运行：任何 PR 事件、Codex 留言、CI 完成，最迟是每小时的 `schedule` |

- **关联关系只取 GitHub 的答案**：GraphQL `PullRequest.closingIssuesReferences`（PR 正文与 commit 信息里的关闭关键字，加上在 PR 侧栏手工关联的 issue）。它对已合并的 PR 同样返回结果。gate 不自己解析正文，所以 `Refs #N`、`See #N` 这类非关闭性的提及不会被关。
- 只处理**合并进默认分支**的 PR（GitHub 自己的规则：关闭关键字只在默认分支上生效）。
- 只关**同一 repo** 的 issue。跨 repo 关联的 issue（`owner/repo#N`）不动，只计入 `cross_repo`；`github.token` 本来也没有别的 repo 的权限。
- 只关 **open** 的 issue。已关闭的不动、不留言，所以重跑不会重复留言（幂等）。
- **合并之后被人重新打开的 issue 不再关**（`kept_open:reopened_after_merge`）：比较 issue 最后一次 reopen 的时间与 PR 的合并时间。否则 sweep 会把人故意重开的 issue 每小时关一次。
- 先关闭（`PATCH /repos/{repo}/issues/{n}`，`state_reason: completed`），再留言。留言第一行是 `<!-- review-loop-issue-closed -->`，写明 PR 号与合并 commit 的完整 SHA。关闭成功而留言失败时 issue 保持关闭、不补留言（`closed:comment_failed:<状态码> error=<类名>`）。
- 每个 PR 读前 100 个关联 issue（GraphQL 一页）；每次运行最多关 20 个，其余记 `deferred`，下次运行再关。关联超过 100 个的 PR，超出的部分不会被读到，记 `pr=N issue=- unread:<数量>` 并计入警告，需要人工处理。
- **失败不影响合并**：这一步在所有合并做完之后才运行，任何失败都不改变 PR 的 `result=merged`，不重试合并，也不改变 exit code。失败时每个 issue 打印一行，另有 `::warning::` 注解，job summary 里有内容相同的 `[!WARNING]` 块；读取失败、意外中断、合并后的步骤失败各用一条，只有最后一种写「合并已成功」（读取失败不能说明有没有合并）；计入汇总行的 `issue_close_warnings`。没关成的 issue 在下一次运行由 sweep 再试。
- 权限不足（`403`）：记 `failed:403 error=<类名>`，本次运行不再尝试其他 issue（记 `deferred`），警告里提示需要 `issues: write`。
- `dry_run: true` 只列出 `would_close`，不关闭也不留言。`merge: false`（只贴标）时仍然关闭别人合并的 PR 所关联的 issue；不要这一步就设 `close_linked_issues: false`。
- 输出：每个处理过的 issue 一行 `review-loop-issue-close: pr=N issue=M closed|would_close|closed:comment_failed:<状态码> error=<类名>|failed:<状态码> error=<类名>|kept_open:reopened_after_merge|unread:<数量>`，读取失败是 `pr=N issue=- read_failed:<状态码> error=<类名>`（没有 HTTP 状态码时是 `none`；类名是例外的类别名称，例如 `URLError/TimeoutError`，不含错误文字）；最后一行是计数 `prs= closed= already_closed= cross_repo= kept_open= failed= deferred= dry_run=`。已关闭与跨 repo 的 issue 只计数。

**权限与升级**：只用到 `review-loop-auto-merge.yml` 的 job 本来就有的 `issues: write`（关闭、留言）与 `issues: read`／`pull-requests: read`（GraphQL 读取）。按 `examples/auto-merge-caller.yml` 接入的调用方升级 pin 时**不用改任何权限或触发**。gate（`review-loop-gate.yml`）、sweep、dependabot-merge 的权限不变，仍是 `issues: read`。自己把 auto-merge 调用方的 `issues` 裁成 `read` 的调用方要补回 `issues: write`，否则只会看到 `failed:403` 警告（合并不受影响）。

可选：想让人工合并的 PR 立即关 issue（不等下一次运行），调用方可以在 `auto-merge.yml` 的 `pull_request` 触发类型里加 `closed`。不加也会在下一次运行时关。

注意：

- 第一次升级后，窗口内（最近更新的 50 个已合并 PR）以前漏关的 issue 会被补关，每次运行最多 20 个。想先看清单，用 `workflow_dispatch` 勾 `dry_run`。
- 更早合并、已经不在窗口里的 PR 不会被补关。
- Dependabot PR 由 `review-loop-dependabot-merge.yml` 合并，那个 job 自己不关 issue；同一个 repo 有 Auto Merge 时由它的 sweep 补关。
- 没有接入 Auto Merge 的 repo 不会有这个功能。

## 合并后残留分支的清理

可复用 workflow `review-loop-branch-cleanup.yml`（子命令 `run_gate.py branch-cleanup`）删除已合并 PR 留下的 head 分支。它补上 `delete_head_branch` 当时保留的分支（`kept:in_use`、`failed:<状态码>`），也补上没开 `delete_head_branch` 时合并的 PR。可选，默认不启用。

- 接入：在调用方的 sweep workflow 里加第二个 job（见 `examples/sweep-caller.yml` 的 `review-loop-branch-cleanup`），与 sweep 同一个定时。权限只要 `contents: write`、`pull-requests: read`；不需要 secret。sweep 本身的权限不变。
- 范围：每次读最近更新的 100 个已关闭 PR。只看已合并的 PR；同一分支有多个已合并 PR 时，只看合并时间（`merged_at`）最晚的那个，不看列表顺序。更早关闭的 PR 留下的分支不处理。
- 只删同时满足下列条件的分支：属于本 repo（fork 不删）；不是 base 或默认分支；没有受保护；仍指向合并时的 head（合并后再 push 过的分支不删）；没有 open PR 以它为 base 或 head。查询失败时保留。
- 删除与 `delete_head_branch` 相同：一次原子的 GraphQL `updateRefs`（`beforeOid` = 合并时的 head）。
- 每次运行最多删 20 个，其余记 `deferred`，下次再删。
- 输出：每个处理过的分支一行 `review-loop-branch-cleanup: pr=N branch=<名称> deleted|gone|kept:<原因>|failed:<状态码>|would_delete`；最后一行是计数 `checked= deleted= absent= moved= kept= failed= deferred= dry_run=`。已经不存在（`absent`）或已移动（`moved`）的分支只计数，不逐行打印。
- exit code：读已关闭 PR 列表失败是 1；其他失败只计入 `failed`，exit 0。
- `dry_run: true` 只列出 `would_delete`，不删除。
- 不适用：故意保留已合并分支的 repo（例如以 PR 合并的长期分支）。这类 repo 不要加这个 job，或先给要保留的分支开启 branch protection。

## Claude 审查的认证（本 repo 自用）

`claude-pr-review.yml` 不用 secret。它用 GitHub 签发的 OIDC 身份换短期 token（Workload Identity Federation）。规则在 Claude Console 里，规则 id 存在 repo variable `CLAUDE_REVIEW_FEDERATION_RULE_ID`。

- 规则比对这些 claim：`repository`、`repository_owner`、`repository_id`、`repository_owner_id`，以及 `event_name` 等于 `pull_request`。
- 规则不比对 `sub`。本 repo 启用了 immutable subject，所以 `sub` 是 `repo:<owner>@<owner_id>/<repo>@<repo_id>:pull_request`，不是旧格式 `repo:<owner>/<repo>:pull_request`。只写旧格式的规则不会匹配。
- 两个数字 id 不随改名而变。repo 改名或转移后，名称类 claim 会变，要同步更新规则。
- 查看本 repo 的 `sub` 前缀：`gh api repos/<owner>/<repo>/actions/oidc/customization/sub`。
- 审查在 PR 的 `opened`、`reopened`、`synchronize`（每次 push）与 `ready_for_review` 时开始。新的 push 会取消旧 head 的审查。改了规则后要再试一次，重跑该次运行即可。
- 换 token 失败时 check 仍是绿色。原因写在该次运行的 warning 里。

## 仓库设置

- 默认分支开启 branch protection：禁止 force push 与删除，合并需审阅。
- Settings → Actions：本 repo 不需要运行任何 workflow；关闭来自 fork 的 PR 运行 workflow（或整体禁用 Actions）。
- 调用方只引用审阅过的 commit SHA；升级时先审 diff，再改 SHA。

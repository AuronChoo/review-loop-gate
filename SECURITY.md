# 安全说明

## 威胁模型

| 威胁 | 缓解 |
|---|---|
| 模板被篡改（恶意 commit、改 tag／分支） | 调用方只按完整 40 位 SHA 引用；默认分支 branch protection；升级前审 diff。已钉住的 SHA 不受后续 commit 影响。 |
| 密钥泄漏 | 模板不含任何密钥或接收端地址；只接收三个具名 secret（`REVIEW_LOOP_WEBHOOK`、`REVIEW_LOOP_WEBHOOK_KEY`、`REVIEW_LOOP_SIGNING_KEY`），不用 `secrets: inherit`；三者只进 Deliver 一步，Decide 只拿布尔值；不检出 PR 代码，不用 `pull_request_target`，fork PR 拿不到 secret。 |
| 伪造或重放请求 | 每个 POST 的正文是带 HMAC-SHA256 签名与时间戳的信封；接收端用 `run_gate.py verify --envelope` 常数时间比较校验签名、拒收与当前时间相差超过 300 秒的时间戳、拒收重复键或多余键的信封，并按 `event_id` 去重。未设签名密钥或 webhook key、或两者相同时拒绝发送。 |
| 鉴权头泄漏 | `Authorization: Bearer` 只携带接收端自己的 webhook key（`REVIEW_LOOP_WEBHOOK_KEY`），只发往 HTTPS 接收端，且所有请求都不跟随重定向（3xx 按失败处理），webhook key 与 GitHub token 不会被带到别的主机；签名密钥从不出现在任何头或正文里，所以看得到请求头的一方无法伪造签名。gate 的错误与日志只含闭集代码、异常类名、HTTP 状态码，从不含任一密钥、`Authorization` 值或接收端地址。 |
| 提前通知 | 没有任何 check／status、没有其他 active workflow（只排除 Dependabot 托管的）、且 PR 未改动 `.github/workflows/` 时才按「无 CI」通知；workflow 列表或 PR 文件读不到时跳过（fail closed）。 |
| 架构泄露 | 公开内容只有 workflow 骨架、签名方案和 gate 入口路径约定；判断逻辑、接收端、组织与成员名称不在本 repo。 |
| sweep 成环或刷屏 | sweep 只读 PR、只写 commit status（不触发 workflow），从不留言或重触发 Codex／CI；每个 head 每类事件有次数上限，`escalate` 与 `codex_request` 每个 head 一次；每次运行最多 `max_events` 个。 |
| PR 内容伪造 sweep 输入 | Codex 状态标记、回执与 P1 只认 `chatgpt-codex-connector[bot]` 写的内容；其他人能影响的只有「最近一次 `@codex review` 的时间」（只会推迟 `codex_request`）；等级只能用标签调低（加标签需要 repo 写权限），正文只能调高，改动 `.github/workflows/` 的 PR 一律 L3。 |
| 自动合并放过高风险改动 | 只有不是 L3 的 PR 会被合并；L3 由路径规则（`path_rules.json` 加调用方 `l3_paths`，按新旧路径、不分大小写）、`risk:L3` 标签或 `risk_tier: L3` 决定，标签调不低路径 L3；合并判断不读本 job 写的标签，手工加 `auto-merge` 无效，审批标签与 hold 标签只会挡住合并。另需 CI 绿、Codex 审完当前 head、P1 为 0、无未勾选任务项；合并钉住评估时的 head SHA。 |
| 过滤通知让稽核轨迹消失 | 「无需动作」过滤只有一条决定性规则（`quiet.py`，不调用模型），只作用于合并通知；任何读取失败或不确定都照发（fail-open）；每一笔不发的通知先写 `review-loop/quiet-notify_merged` commit status（写不成功就照发），并写日志与 step summary。 |
| 第一级自动合并放过跳过测试或供应链风险 | `tier1` 只收 `docs/reviews/`（不含 `AGENTS.md`／`SKILL.md`）、新增且无 skip 标记的测试、npm／pip 的 semver patch（Dependabot 签名 commit 里的 update-type）并有冷却期；GitHub Actions 更新与敏感清单永不收；默认 dry-run，只记录不合并。 |
| 供应链：所有者账号被盗 | 已钉住的 SHA 不变，攻击者无法改动现有调用方实际运行的模板；但可诱导调用方升级到恶意 SHA。缓解：账号开启 2FA／passkey，升级必须审 diff。 |

## 必要条件

1. 调用方按完整 SHA 钉住模板与 gate 代码，不用 `@main`。
2. 调用方只传具名 secret，不用 `secrets: inherit`。
3. 调用方不用 `pull_request_target`。
4. 设置 `REVIEW_LOOP_WEBHOOK` 时必须同时设置 `REVIEW_LOOP_WEBHOOK_KEY` 与 `REVIEW_LOOP_SIGNING_KEY`，且两者是不同的值。
5. 本 repo 默认分支开启 branch protection，并关闭 fork PR 的 Actions 运行。

## 剩余风险

- 架构泄露：公开后，任何人都能看到存在一个由 PR 审阅事件驱动、带签名的 webhook 流程，以及 gate 代码的入口路径约定。
- 供应链：所有者账号被盗时，新 commit 不会影响已钉住的调用方，但升级环节可被利用；调用方的 `statuses: write` 与 secret 的暴露面以调用方实际运行的 SHA 为界。
- 接收端平台：平台持有 webhook key，能看到 `Authorization`，但看不到签名密钥，因此无法伪造签名；签名密钥只在调用方 secret 与接收端校验处。
- 外部 CI：CI 只由外部 app 提供（只发 status／check、没有 Actions workflow）的 repo，在该 app 首次回报前会被当作「无 CI」提前通知一次；之后同一 head 的失败或通过仍会通知（`event_id` 含 CI 状态）。
- 未解决的 P1 以独立收集的计数为准，不依赖 Codex 状态标记；review thread 分页读不完整时按保守口径（所有轮次的行内 P1）计数。
- sweep 的提醒在 owner 与 supervisor 都不处理时会停在上限，不再发送；之后只有 head 变化才会重新开始。
- sweep 依赖 GitHub 的定时触发，可能延迟；repo 长期无活动时 GitHub 会停用定时 workflow。
- 自动合并的 `contents: write`、`pull-requests: write`、`issues: write` 让 job 能合并 PR、改标签、建标签、留言，以及在合并后关闭 PR 关联的 issue（只关 GitHub 的 `closingIssuesReferences` 列出的、同一 repo 的 open issue；能在 PR 里写关闭关键字并让 PR 合并的人本来就能让 GitHub 关这些 issue）；只在调用方 repo 内，且没有 secret。路径规则是启发式的：没有列出的高风险目录需要调用方在 `l3_paths` 里加上，否则按一般 PR 处理。
- `actions: read` 让 job 能读调用方 repo 的 workflow 列表与运行记录（只读）。
- 残留分支清理（可选 job）的 `contents: write` 让 job 能删除分支；只在调用方 repo 内，且没有 secret。只删已合并 PR 的 head 分支，且分支仍指向合并时的 head（原子 `updateRefs`，`beforeOid` 校验），所以合并后再 push 的提交不会丢。故意保留已合并分支的 repo 不要启用，或给这些分支开启 branch protection。

## 报告问题

请勿在公开 issue 中贴出任何密钥或接收端地址。

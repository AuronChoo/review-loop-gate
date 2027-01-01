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
| 自动合并放过高风险改动 | 只有不是 L3 的 PR 会被合并；L3 由路径规则（`path_rules.json` 加调用方 `l3_paths`，按新旧路径、不分大小写）、`risk:L3` 标签或 `risk_tier: L3` 决定，标签调不低路径 L3；合并判断不读本 job 写的标签，手工加 `auto-merge` 无效，审批标签与 hold 标签只会挡住合并。另需 CI 绿、当前 head 已按 `review_mode` 审完（默认：Codex）、P1 为 0、无未勾选任务项；合并钉住评估时的 head SHA。 |
| 伪造 Claude 的审查结果（`review_mode` 不是 `codex` 时） | 不读留言，也不读 check：两者都能由调用方的任何 workflow 以 `github-actions[bot]` 写出。只读固定路径的 workflow 的 `pull_request` 运行，与固定名称的 job 与步骤的结果；运行的 head 必须是当前 head 的完整 SHA，来源必须是同一 repo 的同一分支。PR 改了能影响自己审查的文件（`.github/workflows/`、`.github/actions/`、`CLAUDE.md`、`CLAUDE.local.md`、`AGENTS.md`、`.claude/`、`.gitattributes`、`.gitmodules`）时，结果不算审完，但其中的 P1 仍然挡。读不到或格式不对时不合并。fork PR 从不合并，它的运行也不算。 |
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
- 本 repo 自用的 `claude-pr-review.yml` 会检出 PR head，但不执行其中的代码：Claude 只有 `Read`、`Grep`、`Glob`，且限制在 checkout 内。fork PR 不跑；job 不读任何 secret，用 GitHub 的 OIDC 身份换短期 token；写权限只有 `pull-requests: write`（留言）与 `id-token: write`。能向本 repo 推分支的人可以在 PR 里改这个 workflow，所以这项限制防不住有写权限的人。PR 内容可能影响审查意见（见下一条）。
- `review_mode` 不是 `codex` 时，Claude 的审查成为合并条件，以下风险仍在：
  - PR 内容可能误导 Claude，使它不报告 P1（prompt injection）。代码注释、文档与 commit message 都来自 PR，都能对 Claude 下提示。`claude` 只靠这一次审查合并；`either` 在 Codex 于 `either_wait_minutes`（默认 60 分钟）内没有审查，或它的标记写明在当前 head 上失败（`status` 为 `failed`，不等）时也是。`both` 仍需 Codex。L3、CI 与标签的条件不变。
  - `claude_block_on` 为 `p1`（`block_on` 为默认的 `p1` 时，不设也是这样）时，Claude 的 P2、P3 不挡合并。严重程度由 Claude 判断，PR 内容可能误导它把 P1 写成 P2。`any` 会挡住每个有发现的结果，但挡不住「没有发现」的误判。Claude 报的 P1 不受这个输入影响；值不合法时不合并。
  - 有 repo 写权限的人可以绕过：例如用同一分支对另一个含恶意 workflow 的 base 开 PR，或删除有 P1 的运行记录。
  - 改了 PR 的 base 之后，同一 head 先前的审查仍然算。Codex 的审查也是这样。
  - 名称是图片、字体或 PDF（清单在 `claude-pr-review.yml`），而且前 8000 字节里有 NUL 的文件，在给 Claude 的 diff 里只有一行 `Binary files … differ`（大小在 `commits.txt`）。这种文件里若藏了脚本，内容不会出现在 diff。执行它的那一行只有在同一个 PR 里新增或改动时才会出现（那一行也在这种文件里时除外）。base 已有载入程序时（例如 `bash x.png`，或用 glob 载入整个目录），PR 只换或只加这种文件，diff 就只有 `Binary files … differ` 那一行。prompt 要求 Claude 也检查没有改动的程序，但这靠模型遵守，不是强制。其他名称的文件一律以文本输出，包括含 NUL 的脚本与 UTF-16 文本。
  - workflow 的来源只按 PR 当前的改动文件判断。堆叠 PR（base 是另一个 PR 的分支）的审查 workflow 可能来自那个 base，而不在本 PR 的改动文件里。base 改回默认分支后，同一 head 在旧 base 上得到的结果仍然算。
  - `REVIEW.md` 从 merge base 读，而作者能选分叉点。从较旧的 commit 分叉，就会用较旧的规则审查。
  - 对同一个 head 重跑审查，或关闭再重开 PR，得到「没有 P1」就会清除先前的 P1，不需要改代码。这是设计：误报要能这样清除。但模型每次结果可能不同，反复重跑也可能清除真的 P1。
  - `either` 模式下，Codex 只写在旧 head 的 review 正文里（没有 review thread）的 P1，在新 head 上不计。所以它挡不住「只有 Claude 审过新 head」的合并。Codex 的 P1 review thread 不受影响，解决前一直挡。
  - `either` 在等满 `either_wait_minutes` 之后可以只凭 Claude 合并；Codex 的标记写明在当前 head 上失败时不等。Codex 在合并之后才报告的 P1 不会撤销合并。
  - `claude` 模式不看 Codex 的 P1。

## 报告问题

请勿在公开 issue 中贴出任何密钥或接收端地址。

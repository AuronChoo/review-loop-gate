# review-loop-gate（公开模板）

> 本目录是公开模板 repo 内容的源稿。改动经审阅后再同步到公开 repo；任何内容都不得含密钥、接收端地址或内部名称。

## 做什么

一个只有 `workflow_call` 的可复用 workflow。调用方在 PR 事件（`pull_request`、`issue_comment`、`workflow_run`）上调用它；它按完整 SHA 取回 gate 代码，判断「当前 head 的自动审阅已完成且 CI 已出结果」时，向接收端发一次带签名的 POST，并在 PR head 上写一个 commit status 记录 `event_id`，同一事件不重发。

模板本身不含判断逻辑、密钥、接收端地址或任何组织内部名称：这些全部由调用方通过 inputs 与具名 secret 传入。

## 文件

| 路径 | 内容 |
|---|---|
| `.github/workflows/review-loop-gate.yml` | 可复用 workflow（仅 `workflow_call`） |
| `examples/caller.yml` | 调用方示例 |
| `SECURITY.md` | 威胁模型、必要条件、剩余风险 |
| `DESENSE-SCAN.txt` | 本目录的去敏扫描记录（不含内部名称；完整私有记录在上一层） |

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

## 仓库设置

- 默认分支开启 branch protection：禁止 force push 与删除，合并需审阅。
- Settings → Actions：本 repo 不需要运行任何 workflow；关闭来自 fork 的 PR 运行 workflow（或整体禁用 Actions）。
- 调用方只引用审阅过的 commit SHA；升级时先审 diff，再改 SHA。

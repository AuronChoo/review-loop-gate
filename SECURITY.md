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
- `actions: read` 让 job 能读调用方 repo 的 workflow 列表与运行记录（只读）。

## 报告问题

请勿在公开 issue 中贴出任何密钥或接收端地址。

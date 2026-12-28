# REVIEW.md

给写手和审查器看。本文件只写审查规则；行为说明见 `README.md`，完整威胁模型见 `SECURITY.md`。

## 威胁模型

- 本 repo 是多个私有 repo 的合并闸门。调用方按完整 SHA 钉住这里的 workflow 与 gate 代码，并在自己的 repo 里给它写权限（合并 PR、改标签、关 issue、删分支、写 commit status）。
- 所以一个缺陷的影响范围是所有升级到该 SHA 的调用方。最坏的结果是合并了不该合并的 PR。
- 本 repo 公开：任何人都能读代码、开 fork PR、留言。PR 标题、正文、留言、分支名与文件路径都是不可信输入。
- 只有维护者能推分支与合并。前提是「维护者自己提交了恶意代码」的情境不算 P1。

## 什么算 P1

- 一般流程下，gate 会合并不该合并的 PR：没有按调用方 `review_mode` 审完的 head（默认：Codex）、CI 未绿、仍有未解决的 P1、带 hold 或审批标签、或 L3（调用方没有开 `merge_l3`）。
- 事实读不到、分页读不完整或格式不对时，结果是「可以合并」。读不到必须 fail closed。
- 合并、删分支或关 issue 没有钉住评估时的 head SHA，或作用到别的 PR、别的 repo。
- 信任了不该信任的写入者：例如把 `chatgpt-codex-connector[bot]` 以外的留言当成 Codex 的结果，或让 PR 正文调低风险等级。
- 密钥、`Authorization` 值或接收端地址进入日志、留言、commit status 或错误信息。
- 使用 `pull_request_target`、`secrets: inherit`，在有 secret 的 job 里检出或执行 PR 代码，或让 fork PR 拿到写权限、OIDC token 或 self-hosted runner。
- 把不可信输入直接展开进 `run:` 脚本（应经 `env:` 传入）。
- 改动了输入、默认值或 payload，使已有的调用方升级后静默改变合并行为，而 `README.md` 没有写明。
- 公开内容里出现密钥、内部名称、内部主机名、home 路径或电邮地址。

## 不用报

- `SECURITY.md`「剩余风险」已列的项目。
- 需要维护者自己写入恶意 workflow、或账号被盗才成立的情境。
- `examples/` 里的 `<…>` 占位符，以及测试里的假 token、假主机名。
- `claude-pr-review.yml` 里的 `ANTHROPIC_*` id：它们是识别码，不是密钥。
- 测试已经检查的格式问题；纯风格、命名、措辞偏好。

## 报告格式

- 每条写明文件、行号，以及会出错的具体情况。同类问题并成一条。
- P1：合并前必须修。P2：真实但影响有限的缺陷。P3：小问题，最多 3 条。
- 没有发现时直接说没有发现。

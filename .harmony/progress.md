<!-- harmony-progress v1 -->
### Progress - har-261-webhook-prefilter-investigate
- **Goal:** Investigate where review-loop-gate and sweep send webhook events, which events need no model action, and where a deterministic pre-filter should run (HAR-261).
- **Done so far:** Read run_gate.py, decide.py, deliver.py, payload.py, model.py, sweep.py, sweep_facts.py, both reusable workflows and the caller examples. Ran the full test suite (342 tests, OK). Recommendation: filter on the receiver, after signature verification and before the model wakes, with a ledger row for every event. No code changed; no PR opened, because the filter belongs in receiver code that is not in this repository.
- **Next step:** Auron decides on the receiver-side filter. Run it in shadow mode against the 305 events from 2026-12-07 to 2026-12-14, then switch it on.
- **Blockers / open questions:** (1) The gate-dev-deploy and pr-opened/pr-pushed/pr-merged events are not sent by this repository; their sender and field names need confirming on the receiver. (2) Does an owner such as 伊伊 get codex_done events any way other than through 滿滿? If not, those events must keep waking the model. (3) Gate payloads carry no risk tier, so L0/L1 and L2/L3 cannot be told apart deterministically yet.
- **Last commit:** 6f0b5f883ea5bed10e30ea93857b92d6350c777d (origin/main, unchanged)
- **Updated:** 2026-12-14 08:43 SGT

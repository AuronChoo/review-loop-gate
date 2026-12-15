<!-- harmony-progress v1 -->
### Progress - t-manman-rlg-decision-items-1
- **Goal:** Find why auto-merge skipped OPC #426/#425 with open_decision_items; recommend one fix; relate to #21.
- **Done so far:** Root cause found at ops/review-loop-gate/review_loop_gate/auto_merge.py:82 (_OPEN_ITEM_RE) and :148-153 (open_decision_items): the three unchecked risk-tier option boxes (- [ ] L0 / L1 / L3) in the OPC PR template are counted as decision items. The prose line 9 of #426 and line 13 of #425 do not match at all. Reproduced locally: both bodies return 3, and still 3 with the "Auron" line removed. Report delivered in session; no PR opened (L3 gate logic, needs owner decision on checked-L3-box semantics and caller templates).
- **Next step:** Owner decides; then an L3 PR: exclude risk-tier option boxes from open items, let a checked "- [x] L3" box raise the tier, one deduped PR comment listing open items on skip, tests.
- **Blockers / open questions:** Could not read caller repos (community-platform #430 template, agents, Motorise, space-arena): session scope is this repo only.
- **Last commit:** 4a9f661 (origin/main, investigated)
- **Updated:** 2026-12-15 20:30 SGT

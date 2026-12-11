# Worker benchmark on odyssey

Phase 1 was measured on 2026-12-12 using disposable projects with `gpt-6.2-sol` at `xhigh`.
Both inherited profiles passed both scripted calls. Each case had three trials per mode,
with up to three independent trials running concurrently. The inventory fixture had 56
Python files. The review fixture had two seeded correctness regressions. The arithmetic
fixture required exactly `7`. The trial data used only generated source.

Each cell for an agent shows rounds, input, cached input, and output tokens, in that order.
Wall time excludes fixture setup. Correctness is the number of requested facts or regressions
found, or whether the arithmetic answer exactly matched. A failed or interrupted run can still
have recorded tokens.

| Case | Mode | Trial | Seconds | Score | Parent | Workers |
| --- | --- | ---: | ---: | ---: | --- | --- |
| repo | single | 1 | 5.04 | 0/4 | 2/4584/1932/161 (failed) | — |
| repo | single | 2 | 12.18 | 4/4 | 3/11564/5482/691 | — |
| repo | single | 3 | 5.57 | 0/4 | 2/4711/1928/210 (failed) | — |
| repo | orchestrated | 1 | 30.24 | 4/4 | 5/28269/18211/1431 | intake-default 2/2016/0/46 (failed)<br>shipping-basename 1/958/0/56 (failed)<br>ledger-receipt 2/2041/0/55 (failed)<br>member-expiry 4/4545/1049/114 (failed) |
| repo | orchestrated | 2 | 33.24 | 4/4 | 4/22434/12193/1679 | intake_default 3/3500/0/172<br>shipping_workspace 3/3478/0/169<br>ledger_receipt 3/3574/0/236<br>members_expiry 4/4747/1029/204 |
| repo | orchestrated | 3 | 40.09 | 4/4 | 6/40408/29149/1753 | intake-default 3/3549/0/152<br>shipping-workspace 3/3512/0/153<br>ledger-receipt 3/3566/0/246<br>members-expiry 3/3546/0/155 |
| review | single | 1 | 14.35 | 2/2 | 5/17084/11213/606 | — |
| review | single | 2 | 15.52 | 2/2 | 3/10483/5537/799 | — |
| review | single | 3 | 15.87 | 2/2 | 4/15382/9300/836 | — |
| review | orchestrated | 1 | 28.12 | 2/2 | 6/29027/20550/1314 | — |
| review | orchestrated | 2 | 20.93 | 2/2 | 4/18023/10648/1070 | — |
| review | orchestrated | 3 | 20.14 | 2/2 | 5/19741/12321/879 | — |
| trivial | single | 1 | 1.05 | 1/1 | 1/1738/0/5 | — |
| trivial | single | 2 | 1.05 | 1/1 | 1/1743/0/5 | — |
| trivial | single | 3 | 1.30 | 1/1 | 1/1745/0/5 | — |
| trivial | orchestrated | 1 | 1.46 | 1/1 | 1/2180/0/5 | — |
| trivial | orchestrated | 2 | 1.26 | 1/1 | 1/2188/0/5 | — |
| trivial | orchestrated | 3 | 5.37 | 1/1 | 1/2186/0/5 | — |

All three opted-in arithmetic runs completed without workers. The opted-in code-review
runs found both regressions directly. In repository trial 1 the parent recovered all four
answers after all four workers failed. The other two delegated trials completed with distinct
per-package scopes. Two single-agent repository trials failed with a generic runtime error.
The guidance now tells the parent to reuse available worker evidence and independently recover
only unresolved findings after a partially failed batch.

## Phase 2 write tier

The selected production model had changed to `gpt-6.3-astra` at `xhigh`. Both profiles inherited
that selection and passed 2 of 2 scripted calls. The two-module fixture checks both changes
and confirms the check script remained unchanged.

The first opt-in comparison gave both modes the same goal. The model handled these small
edits itself in all six trials. Three additional trials explicitly requested one write worker
per module to exercise worktree commits, serialized integration and cleanup. The harness
recorded two applied and cleaned branches in each of those trials.

| Mode | Trial | Seconds | Score | Parent | Workers | Branches applied |
| --- | ---: | ---: | ---: | --- | --- | ---: |
| Single | 1 | 13.95 | 1/1 | 4/13373/8407/479 | — | 0 |
| Single | 2 | 13.73 | 1/1 | 4/12630/7943/410 | — | 0 |
| Single | 3 | 14.97 | 1/1 | 4/13400/8427/484 | — | 0 |
| Opt-in | 1 | 14.06 | 1/1 | 4/15354/9324/437 | — | 0 |
| Opt-in | 2 | 11.81 | 1/1 | 4/15302/9284/434 | — | 0 |
| Opt-in | 3 | 13.47 | 1/1 | 4/15371/9324/436 | — | 0 |
| Explicit delegation | 1 | 40.13 | 1/1 | 7/40119/30183/1039 | shipping 6/9787/5930/606<br>discount 6/9674/5854/520 | 2 |
| Explicit delegation | 2 | 40.80 | 1/1 | 8/43874/33407/1030 | shipping 6/9730/5893/557<br>discount 6/9806/6971/549 | 2 |
| Explicit delegation | 3 | 43.75 | 1/1 | 8/44229/33742/1077 | shipping_threshold 6/9714/5887/572<br>price_discount 6/9624/5806/572 | 2 |

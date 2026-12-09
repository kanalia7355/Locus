# Owner decisions requested by the job loop

Each entry is a judgement the controller refused to make itself.

## T-PH8-301 — out-of-scope change (2026-11-20T02:26:50+09:00)











**Question**: The worker needed paths outside allowed_paths; widen the scope or split the job.

**Context**

protected paths touched: ['docs/plans/HBR_DECISION_REGISTER.json']

**Answer** (2026-11-20, orchestrator): 票が矛盾していた。私の不備。本文は成果物を
`docs/plans/...` に置けと書いているのに、そこは保護パス。2026-11-19 の修正指示で
「成果物は `progress/phase-8-runner/material/` へ」と追記したが**本文を直さなかった**ので、
ワーカーは本文に従って保護パスに書いて止まった。本文のパスを書き換え、
`allowed_paths` を `progress/phase-8-runner/material/`（ディレクトリ）に広げ、
ワークスペースの成果物を保護パスから `material/` へ移した（中身は無変更）。
読む対象としての `docs/plans/...` は従来どおり。試行は 0 のまま `todo` に戻した。
受入条件は無変更。詳細は各 `tasks/T-PH8-30X.md`。
## T-PH8-302 — out-of-scope change (2026-11-20T02:44:04+09:00)











**Question**: The worker needed paths outside allowed_paths; widen the scope or split the job.

**Context**

protected paths touched: ['docs/plans/HBR_PROVIDER_EGRESS_DECISION.md']

**Answer** (2026-11-20, orchestrator): 票が矛盾していた。私の不備。本文は成果物を
`docs/plans/...` に置けと書いているのに、そこは保護パス。2026-11-19 の修正指示で
「成果物は `progress/phase-8-runner/material/` へ」と追記したが**本文を直さなかった**ので、
ワーカーは本文に従って保護パスに書いて止まった。本文のパスを書き換え、
`allowed_paths` を `progress/phase-8-runner/material/`（ディレクトリ）に広げ、
ワークスペースの成果物を保護パスから `material/` へ移した（中身は無変更）。
読む対象としての `docs/plans/...` は従来どおり。試行は 0 のまま `todo` に戻した。
受入条件は無変更。詳細は各 `tasks/T-PH8-30X.md`。
## T-PH8-303 — out-of-scope change (2026-11-20T02:57:03+09:00)











**Question**: The worker needed paths outside allowed_paths; widen the scope or split the job. — 4 path(s) the worker wrote outside its scope: fix_parenthesis.py, fix_test.py, fix_test2.py, progress/phase-8-runner/material/HBR_CLASSIFICATION_MODEL.json. Decide whether the job's scope was drawn too narrowly, or whether the worker should not have written them.

**Context**

outside allowed_paths: ['fix_parenthesis.py', 'fix_test.py', 'fix_test2.py', 'progress/phase-8-runner/material/HBR_CLASSIFICATION_MODEL.json']

**Answer** (2026-11-20, orchestrator): 票が矛盾していた。私の不備。本文は成果物を
`docs/plans/...` に置けと書いているのに、そこは保護パス。2026-11-19 の修正指示で
「成果物は `progress/phase-8-runner/material/` へ」と追記したが**本文を直さなかった**ので、
ワーカーは本文に従って保護パスに書いて止まった。本文のパスを書き換え、
`allowed_paths` を `progress/phase-8-runner/material/`（ディレクトリ）に広げ、
ワークスペースの成果物を保護パスから `material/` へ移した（中身は無変更）。
読む対象としての `docs/plans/...` は従来どおり。試行は 0 のまま `todo` に戻した。
受入条件は無変更。詳細は各 `tasks/T-PH8-30X.md`。
## T-PH8-304 — attempt limit reached (2026-11-20T03:12:14+09:00)











**Question**: Three attempts did not satisfy the acceptance criteria; the job needs a human decision.

**Context**

unavailable: {"type": "provider.invalid-request", "message": "Upstream request failed: Endpoint is unavailable.", "status": 404, "response": {"body": "{\"error\":{\"type\":\"server_error\",\"message\":\"Upstream request failed: Endpoint is unavailable.\"}}"}}

**Answer** (2026-11-20, orchestrator): 試行は 1 度も使われていない。3 回とも
`provider.invalid-request / 404 Upstream request failed: Endpoint is unavailable`、
つまり**無料エンドポイントが落ちていてモデルはジョブを受け取っていない**。
03:08〜03:16 の 8 分で 5 件が未着手から `attempts 3/3` になった
（`T-PH6-104` `T-PH7-211` `T-PH7-221` `T-PH7-223` `T-PH8-304`）。
枠切れを試行に数えないのと同じ理由で供給側の障害も試行ではない。
`Ending.OUTAGE` を追加し、試行を消費せず冷却して回すようにした。
5 件すべて試行 0 に戻し `todo` に戻した。受入条件・許可パスは無変更。

## T-PH8-301 — integration branch is dirty (2026-11-21T01:24:24+09:00)









**Question**: The main checkout has uncommitted changes, so the reviewed commit was not merged. Decide how to integrate it.

**Context**

commit=607058f7d12bac84a189207dd88d273ec6617209
 M docs/report/OWNER_DECISIONS_PLAIN_GUIDE.html
M  frontend/e2e/a11y.spec.ts
UU frontend/src/App.test.tsx
UU frontend/src/App.tsx
M  frontend/src/styles.css
 M progress/phase-6-extensions/OWNER_DECISIONS.md
 M progress/phase-6-extensions/tasks/T-PH6-116.md
 M progress/phase-6-extensions/tasks/T-PH6-126.md
 M progress/phase-7-production/OWNER_DECISIONS.md
 M progress/phase-7-production/tasks/T-PH7-201.md
 M progress/phase-7-production/tasks/T-PH7-211.md
 M progress/phase-8-runner/tasks/T-PH8-301.md
 M progress/phase-8-runner/tasks/T-PH8-302.md
 M progress/phase-8-runner/tasks/T-PH8-303.md

**Answer** (2026-11-21, jobloop diagnose): この停止は**ループ側の欠陥**が原因で、その欠陥は既に直っている — every phase's records count as the loop's own bookkeeping。停止の時刻（2026-11-21T04:00）は修正より前なので、判断を覆したのではなく、**原因が無くなったので再開する**という記録である。欠陥が消費した試行 1 回分だけを戻す（それ以上は戻さない）。受入条件・許可パスは変更していない。
## T-PH8-302 — integration branch is dirty (2026-11-21T01:32:23+09:00)









**Question**: The main checkout has uncommitted changes, so the reviewed commit was not merged. Decide how to integrate it.

**Context**

commit=f05bbe651951652bad9ddf0f75bbfa59de953d78
 M docs/report/OWNER_DECISIONS_PLAIN_GUIDE.html
M  frontend/e2e/a11y.spec.ts
UU frontend/src/App.test.tsx
UU frontend/src/App.tsx
M  frontend/src/styles.css
 M progress/phase-6-extensions/OWNER_DECISIONS.md
 M progress/phase-6-extensions/tasks/T-PH6-116.md
 M progress/phase-6-extensions/tasks/T-PH6-126.md
 M progress/phase-7-production/OWNER_DECISIONS.md
 M progress/phase-7-production/tasks/T-PH7-201.md
 M progress/phase-7-production/tasks/T-PH7-211.md
 M progress/phase-8-runner/OWNER_DECISIONS.md
 M progress/phase-8-runner/tasks/T-PH8-301.md
 M progress/phase-8-runner/tasks/T-PH8-302.md
 M progress/phase-8-runner/tasks/T-PH8-303.md

**Answer** (2026-11-21, jobloop diagnose): この停止は**ループ側の欠陥**が原因で、その欠陥は既に直っている — every phase's records count as the loop's own bookkeeping。停止の時刻（2026-11-21T04:00）は修正より前なので、判断を覆したのではなく、**原因が無くなったので再開する**という記録である。欠陥が消費した試行 1 回分だけを戻す（それ以上は戻さない）。受入条件・許可パスは変更していない。
## T-PH8-303 — review cycle limit reached (2026-11-21T01:43:53+09:00)









**Question**: The reviewer still requires changes at the cycle limit.

**Context**

terial docs and `migration[].breaks` describe functional breakage/impact areas, but none of the reviewed artifacts provide an estimate of which existing tests would fall. Concrete failure: acceptance cannot be confirmed from this change set because the required existing-test impact estimate is absent from the delivered/reviewed artifacts; a reviewer or owner cannot tell which current test suites/cases are expected to break under each migration path without inferring from prose. Smallest fix: add the required §4 estimate of affected existing tests (by test file/suite/case area, without modifying them) to the appropriate in-scope report/artifact for this job so it is part of the reviewed deliverable.

UNVERIFIED
- `gate_location` correctness beyond file existence: `tests/test_hbr_classification_contract.py` and manual spot-check confirm referenced files exist (`backend/app/service.py`, `backend/app/agents/registry.py`) and relevant symbols exist (e.g. `send`, `_document`, `_can_read`, `_citations`, `chat_jobs`, `runner_artifacts`), but I did not verify that each named path’s gate is placed at the exact intended pre-assembly/pre-dispatch/persistence point in current code.
- Whether the inherit-max contract is sufficient for future end-to-end enforcement: tests prove DAG acyclicity and synthetic cases (`confidential`+`public`→`confidential`, any `none`→deny/refusal, additional max cases), not runtime enforcement across the 8 production paths.
- Task-level `REPORT` text outside the reviewed diff/allowed-path changes (e.g. in `progress/phase-8-runner/tasks/T-PH8-303.md`) was not treated as part of this change’s accepted evidence for AC4; I only assessed what is present in the provided diff and in-scope artifacts.
- Duplicate material copy `progress/phase-8-runner/material/T-PH8-303.md` mirrors the design prose; I did not determine whether this duplication is intended, but it does not by itself satisfy or contradict the stated acceptance criteria beyond the findings above.

**Answer** (2026-11-21, orchestrator): レビュアーが正しい。**本票の受入条件 4** が
「`REPORT` にどの既存テストが落ちるかの見積りを書く」と要求しており、それが未達だった。
レビュアーが範囲を広げたのではないので、周回上限での打ち切りは当たらない。
残り 1 周を許し、やることを 1 つに絞った（各移行案で落ちる既存テストを列挙して `REPORT` に書く。
**テストは 1 つも変更しない** — 見積りであって修正ではない）。
`review_cycles` を 2 → 1 に戻した。詳細は `tasks/T-PH8-303.md`。
## T-PH8-304 — out-of-scope change (2026-11-21T03:32:18+09:00)









**Question**: The worker needed paths outside allowed_paths; widen the scope or split the job.

**Context**

protected paths touched: ['docs/plans/HBR_ISOLATION_SELECTION.json', 'docs/plans/HBR_ISOLATION_SELECTION.md']

**Answer** (2026-11-21, jobloop diagnose): この停止は**ループ側の欠陥**が原因で、その欠陥は既に直っている — scratch files are swept by `gates.litter`。停止の時刻（2026-11-21T03:32）は修正より前なので、判断を覆したのではなく、**原因が無くなったので再開する**という記録である。欠陥が消費した試行 1 回分だけを戻す（それ以上は戻さない）。受入条件・許可パスは変更していない。

## T-PH8-303 — review cycle limit reached (2026-11-21T14:07:01+09:00)






**Question**: The reviewer still requires changes at the cycle limit.

**Context**

videnced in the reviewed change set. AC4 requires `REPORT に、§4 の移行問題でどの既存テストが落ちることになるかの見積りを書く` for each migration approach (impact declaration, without changing tests). The material docs/JSON describe functional breakage (`migration[].breaks`, §4 impact text) but do not enumerate which existing tests would fall per plan, and no corresponding estimate with test file/case-level scope and investigation basis is present in these reviewed artifacts. Concrete failure: acceptance cannot be confirmed because reviewers/owners cannot see the required per-plan existing-test impact estimate tied to §4/migration breaks. Smallest fix: add the required §4 estimate (per migration plan, naming affected existing tests/suites/cases or clearly scoped test areas, with a brief basis such as grep conditions) to the job’s in-scope deliverable/report artifact so it is part of the reviewed evidence.

UNVERIFIED
- Exact gate hook points in current runtime code: `test_gate_location_exists` and spot checks confirm referenced files/symbols exist (`backend/app/service.py` defines `send`, `_document`, `_can_read`, `_citations` and uses `chat_jobs`; `backend/app/agents/registry.py` defines the `runner_artifacts` schema), but I did not verify that each path’s gate can be placed at the precise pre-assembly/pre-dispatch/persistence point named in prose.
- End-to-end enforcement sufficiency: `tests/test_hbr_classification_contract.py` validates the JSON contract, DAG acyclicity, and synthetic inherit-max cases (`confidential`+`public`→`confidential`, any `none`→deny, additional max cases), but not runtime classification enforcement across the 8 production paths (no backend/frontend implementation changes are in scope).
- Task-level `REPORT` content outside the provided diff/allowed-path changes (e.g. `./progress/phase-8-runner/tasks/T-PH8-303.md`) was not treated as accepted evidence for this reviewed change set; I assessed AC4 against the delivered/reviewed in-scope artifacts above.

**Answer** (2026-11-22, orchestrator): **2 度目の猶予で、これが最後。** 2026-11-21 に「やることは 1 つだけ」と裁定した AC4（各移行案で落ちる既存テストの見積り）が今回も出ていない。レビュアーの指摘は前回とまったく同じで正しい。`## REPORT` の中に`### 移行で落ちる既存テストの見積り` を作り、案ごとに**表**で書くこと（`breaks` と行が対応すること。「落ちるテストは無い」なら根拠を示すこと。**テストは 1 つも変更しない** — 見積りであって修正ではない）。併せて `paths.export.gate_location` の JSON と設計の食い違いを揃える。`review_cycles` を 2 → 1。**次に AC4 が無ければ猶予は与えない。**詳細は `tasks/T-PH8-303.md`。
## T-PH8-301 — out-of-scope change (2026-11-21T14:17:06+09:00)






**Question**: The worker needed paths outside allowed_paths; widen the scope or split the job. — 1 path(s) the worker wrote outside its scope: backend/app/agents/registry.py. Decide whether the job's scope was drawn too narrowly, or whether the worker should not have written them.

**Context**

outside allowed_paths: ['backend/app/agents/registry.py']

**Answer** (2026-11-21, jobloop diagnose): この停止は**ループ側の欠陥**が原因で、その欠陥は既に直っている — scratch files are swept by `gates.litter`。停止の時刻（2026-11-21T16:52）は修正より前なので、判断を覆したのではなく、**原因が無くなったので再開する**という記録である。欠陥が消費した試行 1 回分だけを戻す（それ以上は戻さない）。受入条件・許可パスは変更していない。
## T-PH8-302 — review cycle limit reached (2026-11-21T14:34:30+09:00)






**Question**: The reviewer still requires changes at the cycle limit.

**Context**

y.py:13-18,45-48` — The AC1.4 test claims to verify the `egress_mode IN ('local_only')` CHECK constraint, but the INSERT omits required NOT NULL columns (`version`, `created_by`, `created` per `backend/app/agents/registry.py:84-99`). In SQLite this can raise `IntegrityError` for a NOT NULL violation before/independently of the `egress_mode` CHECK, so the test can pass even if the `egress_mode` CHECK were removed. Concrete failure scenario: the egress_mode CHECK is weakened/removed while NOT NULL constraints remain; `test_egress_mode_allowlisted_is_rejected_via_sqlite` still passes, giving false confidence that the DB-layer boundary holds. Smallest fix: include all required columns in the INSERT (e.g., provide `version`, `created_by`, `created`, and other required fields/defaults as needed) so the only intentional violation is `egress_mode='allowlisted'`, and optionally assert the error indicates the CHECK/constraint being tested.

UNVERIFIED
- Controller-reported gates (`scope`, `task-verification` 15 passed, `python-lint`, `python-format`, `secret-scan`) were not re-run; I relied on the provided evidence and static inspection of the diff/files.
- I did not execute tests or SQLite statements myself, so I did not empirically confirm which constraint fires for the AC1.4 INSERT as written; the NOT NULL-vs-CHECK concern is based on schema inspection (`workspace_policies.version/created_by/created` are NOT NULL with no defaults) and SQLite constraint semantics.
- I did not exhaustively verify quoted external design-doc references (`HYBRID_RUNNER_COMMUNICATION_DESIGN.md` §2/§3.2, `HYBRID_AGENT_ADAPTER_DESIGN.md` §7.4/Q4, `HYBRID_STEP2_AGENT_REGISTRY_DESIGN.md` §3.1, owner decisions) against their source text; I checked the decision document’s internal consistency, required sections/status markers, and named boundary references as presented.
- I did not verify runtime cwd behavior for `tests/test_hbr_egress_boundary.py:73` beyond the controller’s reported passing test run.

**Answer** (2026-11-22, orchestrator): レビュアーが正しい。High 2 件はどちらも**検査が証明になっていない**という指摘で、(1) 受入条件 1 の 5 つの敵対的表明のうち 3 つが無い、(2) CHECK を確かめるつもりの INSERT が NOT NULL 列を省いているので CHECK を外しても通ってしまう。残り 1 周を許し、やることをこの 2 点に絞った。`review_cycles` を 2 → 1。詳細は `tasks/T-PH8-302.md`。
## T-PH8-301 — worker stopped for a decision (2026-11-21T17:53:06+09:00)





**Question**: Can `allowed_paths` be widened to include `docs/architecture/decisions/0013-job-approval-authorization-receipt.md` so I can apply only the 2026-11-16 E1/E2 confirmed ADR-0013 body edits (default TTL = one month as a configurable setting with immediate revocation, rejection on next validation after revocation, and required usage history; no new approval permission, map to existing system_admin pre-

**Context**

one-receipt (`job_id`) authorization. It is unclear which object the 1-month term applies to.

- **Risk I am leaving behind**
  - `ADR0013-4` is marked resolved for the default-TTL aspect only because the job explicitly states 2026-11-16 E1 confirms it; however max TTL, time authority, skew tolerance, and the lease-vs-receipt subject remain unresolved. Dispatch remains locked by open entries (`dispatch_implementation_unlocked` returns `False`).
  - The register’s TRUST IDs are mapped to the 9 `HYBRID_RUNNER_TRUST_DESIGN.md` §12 rows with stable names; if downstream tooling expects different exact TRUST ID strings, that mapping will need alignment (the job only gave `TRUST-ROTATION-INTERVAL` as an example).
  - I could not update ADR-0013 body due `allowed_paths`; the required E1/E2 body edits are not applied.

- **Owner question (required by job, 1 item)**
  - 2026-11-16 のオーナー回答 E1（「一か月」）が指す「リース」は、(a) Runner 登録/信頼のリース既定寿命なのか、(b) `HYBRID_STEP2_RECEIPT_CONTRACT.md` §2.1 の 1 ジョブ 1 回レシート（`job_id` 束縛）の TTL なのか、どちらに 1 か月を割り当てるべきですか？

**Answer** (2026-11-22, orchestrator): **認めない。** 理由は許可パスの都合ではなく、**その内容がまだ確定していない**こと。レシートの TTL は矛盾したままで（11-10 Entry 1「既定 24 時間・最大 7 日」vs 11-16 E1「一か月」、最大 TTL 未回答、対象がリースかレシートか不明）、**オーナーに確認中の 2 件のうちの 1 件**である。設計の正本（ADR）に未確定の値を既定として書き込むと、次に読む人には決定済みに見える — `T-PH6-104` の設計で禁じた「記録が嘘をつく」形と同じ。未確定の項目は `material/` 側に**未決と明示して**並べること。ADR 本文の更新はオーナーが TTL を確定したあとの別ジョブ。許可パスは変更しない。詳細は `tasks/T-PH8-301.md`。
## TEST




- `python -m pytest tests/test_hbr_decision_register.py tests/test_agents_registry.py -q` → **19 passed in 7.53s**
- `python -m ruff format tests/test_hbr_decision_register.py` → **1 file left unchanged**
- `python -m ruff check backend tests scripts jobloop` → **All checks passed!**
- `python -m ruff format --check backend tests scripts jobloop` → **171 files already formatted**
- `python scripts/secret_scan.py` → **Offline secret scan: 0 findings**

## STATUS




needs-owner-decision: Can `allowed_paths` be widened to include `docs/architecture/decisions/0013-job-approval-authorization-receipt.md` so I can apply only the 2026-11-16 E1/E2 confirmed ADR-0013 body edits (default TTL = one month as a configurable setting with immediate revocation, rejection on next validation after revocation, and required usage history; no new approval permission, map to existing system_admin pre-authorization) while keeping `Status: **DRAFT.**` unchanged?

## T-PH8-302 — review cycle limit reached (2026-11-22T03:51:10+09:00)




**Question**: The reviewer still requires changes at the cycle limit.

**Context**

— `tests/test_hbr_egress_boundary.py:13-18,45-48` — The AC1.4 test is not bound to the `egress_mode` CHECK constraint it claims to verify. It inserts only `(id, egress_mode)` into `workspace_policies`, omitting NOT NULL columns without defaults (`version`, `created_by`, `created`; see `backend/app/agents/registry.py:84-100`). SQLite can raise `IntegrityError` for a NOT NULL violation independently of `CHECK(egress_mode IN ('local_only'))`, so the test can still pass if the egress CHECK is weakened/removed. Concrete failure scenario: `egress_mode` CHECK is relaxed while NOT NULL constraints remain; `test_egress_mode_allowlisted_is_rejected_via_sqlite` remains green, giving false confidence the DB boundary holds. Smallest fix: include all required columns in the INSERT so the only intentional violation is `egress_mode='allowlisted'`, and optionally assert the exception/message indicates the CHECK constraint.

UNVERIFIED
- Controller-reported gates (`scope`, `task-verification` 15 passed, `python-lint`, `python-format`, `secret-scan`) were not re-run; I relied on the provided evidence and static inspection of the diff/files.
- I did not execute the new tests or SQLite statements, so I did not empirically confirm which constraint causes the IntegrityError for the AC1.4 INSERT as written; the NOT NULL-vs-CHECK concern is based on schema inspection (`backend/app/agents/registry.py:84-100`).
- I did not exhaustively verify quoted design-doc references in `progress/phase-8-runner/material/HBR_PROVIDER_EGRESS_DECISION.md` (`HYBRID_RUNNER_COMMUNICATION_DESIGN.md` §2/§3.2, `HYBRID_AGENT_ADAPTER_DESIGN.md` §7.4/Q4, `HYBRID_STEP2_AGENT_REGISTRY_DESIGN.md` §3.1) against source text; I spot-checked relevant sections and confirmed the document’s required structure/status markers (`選定: 未決`, all endpoint rows `DESIGN ONLY — NOT APPROVED`).
- I did not verify runtime cwd independence for `tests/test_hbr_egress_boundary.py:73` beyond the controller’s passing task-verification evidence.

**Answer** (2026-11-22, orchestrator): **同じ指摘が 3 周続いたので、実装側で手を入れる。** INSERT が NOT NULL 列（`version` `created_by` `created`）を省いているため`egress_mode` の CHECK を外してもテストが緑になる、というレビュアーの指摘は 3 周とも正しい。指示を 2 度出して 2 度適用されなかったので、3 度目は出さない。修正は機械的なので**オーケストレータが実装し、レビューは別の無料モデルが行う**（オーナー許可 2026-11-17。実装したモデルが自分のジョブをレビューしない規則は守られる）。受入条件は 1 つも変えていない。詳細は `tasks/T-PH8-302.md`。
## T-PH8-303 — review cycle limit reached (2026-11-22T03:52:41+09:00)




**Question**: The reviewer still requires changes at the cycle limit.

**Context**

all for the §4 migration problem, and the 2026-11-22 orchestrator ruling explicitly requires a `## REPORT` heading `### 移行で落ちる既存テストの見積り` with a per-migration-plan table (`id`, 落ちると見積もるテスト, 根拠) corresponding to each `migration[].breaks` entry. The reviewed artifacts contain migration break descriptions, but no per-plan existing-test estimate/table and no investigation basis. Concrete failure: acceptance cannot be confirmed because reviewers/owners cannot identify the expected existing test blast radius per migration plan from the delivered evidence. Smallest fix: add the required `### 移行で落ちる既存テストの見積り` table to the task `## REPORT` (and/or an in-scope material artifact if that is the delivery target), mapping each `migration-plan-1`/`migration-plan-2` row to affected existing tests or explicitly "none found" with grep/search basis; do not modify existing tests.

UNVERIFIED
- Exact gate hook points in current runtime code. I confirmed the referenced files exist (`backend/app/service.py`, `backend/app/agents/registry.py`) and symbols named by the design exist (`send`, `_document`, `_can_read`, `_citations` in `service.py`; `chat_jobs` usage in `service.py`; `runner_artifacts` schema in `registry.py`), but I did not verify that each `gate_location` is the correct pre-assembly/pre-dispatch/persistence enforcement point in live behavior.
- End-to-end inherit-max enforcement. `tests/test_hbr_classification_contract.py` validates the JSON contract, `gate_location` file existence, inherits DAG acyclicity, and synthetic `_max_classification` cases (`confidential`+`public`→`confidential`, any `none`→deny, additional max cases), but there is no runtime/backend implementation in scope to prove enforcement across the 8 production paths.
- Task-level `REPORT` content outside the reviewed diff/allowed paths was inspected only for context; I did not treat it as accepted evidence satisfying AC4 because the required estimate table/heading is not present in the reviewed deliverable set.

**Answer** (2026-11-22, orchestrator): **AC4 が 4 周目の不履行。猶予は与えないが、取り下げもしない。** 「どの既存テストが落ちるか」は既存テスト群を読んで影響範囲を推定する**調査**で、成果物を書く作業とは種類が違う。4 周同じところで落ちているのは**私の渡し方が間違っている**証拠でもあるので、**調査はオーケストレータが行い、レビューは別の無料モデルが行う**。`paths.export.gate_location` の食い違いも私が決めて揃える。受入条件は 1 つも変えていない — 渡す相手を変えただけである。詳細は `tasks/T-PH8-303.md`。

## T-PH8-302 — no independent reviewer available (2026-11-22T07:52:12+09:00)



**Question**: No second free model is available, and self-review is prohibited (CONSTRAINTS.md §5-5). Decide whether to wait for usage to reset.

**Context**

implementer=claude-opus-5 (orchestrator)

**Answer** (2026-11-22, orchestrator): **判断ではなく待ちだった。** 実測で `available models: none` — 無料モデルが全部冷却中で、冷却は時間で明ける。人が決めることは何も無い。前のシフトの「走らせられないモデルを冷却して次へ回す」は正しく働き、尽きたところで止まった — **止まり方だけが間違っていた**。`blocked` は人を呼ぶ状態で、自分で明ける条件に使うべきではない（4 件が同時に落ちた）。レビュアーが取れないときはエスカレートせず `review` のまま `WAITING FOR A REVIEWER` を記録し、次のサイクルに任せるようにした（`stranded()` が拾うので試行は消費しない）。レビューは行われず、何も承認せず、何もマージしない点は変えていない。全モデルが読み取り専用の規則を破った場合は従来どおり人に聞く。詳細は各 task ファイル。
## T-PH8-303 — no independent reviewer available (2026-11-22T07:52:15+09:00)



**Question**: No second free model is available, and self-review is prohibited (CONSTRAINTS.md §5-5). Decide whether to wait for usage to reset.

**Context**

implementer=claude-opus-5 (orchestrator)

**Answer** (2026-11-22, orchestrator): **判断ではなく待ちだった。** 実測で `available models: none` — 無料モデルが全部冷却中で、冷却は時間で明ける。人が決めることは何も無い。前のシフトの「走らせられないモデルを冷却して次へ回す」は正しく働き、尽きたところで止まった — **止まり方だけが間違っていた**。`blocked` は人を呼ぶ状態で、自分で明ける条件に使うべきではない（4 件が同時に落ちた）。レビュアーが取れないときはエスカレートせず `review` のまま `WAITING FOR A REVIEWER` を記録し、次のサイクルに任せるようにした（`stranded()` が拾うので試行は消費しない）。レビューは行われず、何も承認せず、何もマージしない点は変えていない。全モデルが読み取り専用の規則を破った場合は従来どおり人に聞く。詳細は各 task ファイル。

## T-PH8-303 — review cycle limit reached (2026-11-22T11:06:00+09:00)


**Question**: The reviewer still requires changes at the cycle limit.

**Context**

63f1` and both are new files in this diff. What is wrong: the task deliverable names only `HBR_CLASSIFICATION_DESIGN.md`, so the task-ID-named copy is an unexplained duplicate in the delivered change set. Concrete failure scenario: two canonical copies of the HBR-003 design can drift and consumer/acceptance resolution becomes ambiguous. Smallest fix: remove the duplicate `T-PH8-303.md`.

- Low, `progress/phase-8-runner/material/HBR_CLASSIFICATION_DESIGN.md:66` — §3.3 (継承グラフの単調性) contradicts §3.1 (:54) on the inherit-max no-downgrade wording: §3.3's phrasing ("...すべての源の `max` 以上にはならない") is directionally inconsistent with §3.1's correct prohibition ("降格（派生先が継承元の最大値より低くなること）は絶対に起きない"). Concrete failure scenario: an implementer could misread the monotonicity constraint from the contradictory text. Smallest fix: reword §3.3:66.

- Low, `tests/test_hbr_classification_contract.py:82` — `assert set(levels) == REGISTRY_CLASSIFICATIONS` compares unordered sets, so the design's ordered `levels` contract (`HBR_CLASSIFICATION_DESIGN.md:21-22`) is not enforced; reordering `levels` would still pass the test. Concrete failure scenario: levels-order regression in the machine-readable contract would go undetected. Smallest fix: use ordered comparison.

UNVERIFIED
- The AC4 migration test-impact estimate (`### 移行で落ちる既存テストの見積り`, task file ~lines 583-603) lives outside the reviewed diff and outside `allowed_paths`; its grep-based counts could not be re-derived from the diff, so its validity is unverified here.
- The exact gate hook placement: `tests/test_hbr_classification_contract.py:119-135` (`test_gate_location_exists`) verifies file existence only, not that the named function is the true pre-assembly/pre-dispatch boundary.
- End-to-end inherit-max enforcement: only synthetic `_max_classification` cases are covered (`tests/test_hbr_classification_contract.py:163-186`); no backend implementation is in scope for this change, so runtime enforcement across the 8 paths is unverified here.

**Answer** (2026-11-22, orchestrator): **Low 3 件とも正しく、私が保持している票なので私が直した。レビューは別の無料モデルが行う。** (1) `material/T-PH8-303.md` はバイト単位で同一の重複なので削除した — **この重複は私が作らせたもの**でもあり、元の `allowed_paths` がその名前を成果物として名指していたのに本文を `HBR_CLASSIFICATION_DESIGN.md` に書き換えたため票が 2 つの名前を示していた。(2) §3.3 の「`max` **以上にはならない**（下げられない）」は前半と括弧内が逆のことを言っていたので、§3.1 に合わせて「`max` を**下回らない**」に直した。(3) `levels` を集合で比べていたので順序の表明を足した。併せて**私の落ち度**を直した: AC4 の見積りを task ファイルの `REPORT` にだけ書いており、レビュアーの `UNVERIFIED` が指摘したとおり**レビューできる差分の外**にあった。`material/HBR_MIGRATION_TEST_IMPACT.md` に移した。受入条件が証拠を差分の外に置かせていたのは票の設計の誤りである。順序の表明は measure-first で確かめ、**最初の試し方では通ってしまった**ことまで docstring に書いた。詳細は `tasks/T-PH8-303.md`。

## オーナー決定 — `T-PH8-305`（2026-11-28 23:16）

オーナーの言葉: `T-PH8-305：いい感じにしてほしい。Opencode とか T3code の実装参考にしてきて`

**Answer** (2026-11-28 23:17, オーナー) — **設計は当番に委ねられた。
参考実装も当番が見てきた。** ただし**委ねられていないものが残る**ので、
票を 2 つに分けた（削っていない）。

**参考にしてきたもの（実測、2026-11-28 23:17）**: Opencode はこの機械に
入っているが、配られているのは**コンパイル済みの実行ファイルだけで
読めるソースは無い**（`@opencode/cli` は `bin/opencode.exe` と
`postinstall.mjs` のみ）。**T3code はこの機械には無い。**
そこで実行ファイル内の文字列を数えた:

| 探した語 | 出現 | 読み取れること |
|---|---|---|
| `sandbox` | 313 | 隔離は中心概念として実装されている |
| `namespace` 920 / `bwrap` 5 / `cgroup` 10 | | **Linux は bubblewrap + cgroups** |
| `AssignProcessToJobObject` | 2 | **Windows は Job Object** |
| `seatbelt` / `landlock` / `AppContainer` / `CreateRestrictedToken` | 0 | どれも使っていない |
| `permission.ask` | 10 | 境界の上に**人に訊く層**がある |

設定の形も読めた: `sandbox.enabled` / `sandbox.filesystem(.disabled/.allowRead)` /
`sandbox.credentials(.awsPairs/.allowPlaintext…)` / `sandbox.ripgrep` /
`sandbox-runtime` / `bwrapPath` / `allowUnsandboxedCommands`。

**倣う形**: 隔離を 1 つの真偽値で持たず、**能力ごとに名前を付けて持つ。**
`T-PH6-104` の `SUBPROCESS_GUARANTEES` / `DOCKER_GUARANTEES` が項目ごとに
`verified` / `unverified` を持つのと同じ考えで、**この repository はすでに
同じ方向に居る。**
**倣わない形**: Opencode の `allowUnsandboxedCommands` のような**隔離を外す口**。
`HYBRID_ISOLATION_PROFILES.md` §9 が no-VM downgrade path を禁じている。

**票の分け方**:

- **`T-PH8-305`（`todo`）** — ハーネスと台帳を作る。**プローブを 1 本も
  実行しない。** 中心の受入条件は「正のコントロールが落ちた族は、負の結果が
  合格にならない（無効になる）」ことを**コードの構造として**持つこと、
  スキップを合格に丸めないこと、`NET` の観測できなかったプローブを失敗として
  扱うこと。資源上限は**外から受け取る**（数値を埋め込まない）。
- **`T-PH8-307`（`blocked`）** — 本物の境界に当てる。入場条件は下の 3 つ。

**オーナーしか与えられないもの（`T-PH8-307` の入場条件）**:

1. **使い捨ての検証環境と、そこで脱出試験を走らせる承認。**
   `HYBRID_ISOLATION_PROFILES.md` §6 が「オーナーの作業機や統合ブランチを
   動かしている機械で走らせてはならない」と書いており、**この機械は
   その両方である。**
2. **残余リスクの受諾**（共有カーネル／ハイパーバイザ／ローカル管理者。
   `L-D` / `L-S` では Linux のファイル保管リスク）。§2.1 末尾・§8 が、
   受諾が無い候補は全テストが通っても活性化できないと定めている。
   **リスクを受けるのはオーナーであって当番ではない。**
3. **プロファイルの選定**（`T-PH8-304` の `selected`）。4 候補
   `W-D` / `W-S` / `L-D` / `L-S` の証跡は相互に流用できない。
   **当番の推奨は `W-D`（Windows デスクトップ）** —— 製品が動いているのは
   この形で、Opencode も Windows では Job Object を使っている。
   **`selected` を当番が埋めてはいけない** —— `T-PH8-304` の受入条件が
   `selected: null` を要求して通っているので、埋めると受入条件を事後に
   書き換えることになる。

**独立検証者（§7 項目 4、未任命）については、ループが実装したモデルに
レビューをさせない仕組みで満たせると当番は考えている**
（CLAUDE.md の譲らない 3 条件の 1 つ）。人を任命する必要があると
ご判断されるなら、ご指示を頂きたい。

**資源上限は当番が提案値を書いた**（CPU 1 コア相当 / メモリ 1 GiB /
プロセス 32 / ディスク 256 MiB / 出力 8 MiB / 実時間 60 秒）が、
`HYBRID_ISOLATION_ENGINEERING_DETAIL.md` §2.4 は数値を決めておらず
**本当の値決めは実測後のオーナー判断である。提案は実測ではない。**

## T-PH8-305 — integration branch is dirty (2026-11-29T07:07:57+09:00)

**Question**: The main checkout has uncommitted changes, so the reviewed commit was not merged. Decide how to integrate it.

**Context**

commit=91c6c096e3bff08dbbb0c96767fd6e4bac0a1bd6
foreign (判定に使った未コミットのパス):
 M backend/app/main.py  → T-PH2-004, T-PH4-101, T-PH5-101, T-PH6-102, T-PH6-103, T-PH6-108, T-PH6-109, T-PH6-113, T-PH6-124, T-PH6-142, T-PH7-201, T-PH7-206, T-PH7-211, T-PH7-212, T-PH7-213, T-PH7-214, T-PH7-216, T-PH7-221, T-PH7-222, T-PH7-223, T-PH7-225, T-AIC-001, T-AIC-002, T-AIC-007, T-STC-001, T-STC-005 の許可パス
 M tests/test_agents_registry.py  → T-PH6-109, T-PH6-113, T-PH6-124, T-PH7-216 の許可パス
 M tests/test_audit_chain.py  → T-PH6-109, T-PH6-113, T-PH6-124, T-PH7-214, T-PH7-216 の許可パス
 M tests/test_model_catalog.py  → T-PH6-109, T-PH6-113, T-PH6-124, T-PH7-216, T-AIC-002, T-AIC-007 の許可パス
?? backend/app/connectors/oauth.py  → T-PH6-109, T-PH6-113, T-PH6-124, T-PH7-206 の許可パス
?? backend/app/credentials.py  → T-PH6-109, T-PH6-113, T-PH6-124, T-PH7-206 の許可パス

not used for decision (判定に使っていない: progress/ と平易化ページ):
 M docs/report/OWNER_DECISIONS_PLAIN_GUIDE.html
 M progress/phase-7-production/OWNER_DECISIONS.md
 M progress/phase-7-production/tasks/T-PH7-206.md
 M

**Answer** (2026-11-29 08:20, orchestrator): **この票に非は無い。本体チェックアウトを掃除したので、そのまま合流させる。**

審査は `APPROVED`、作業場所に `91c6c09` がコミット済みで、基点も古くない（0 コミット遅れ、
未コミット 0 件）。合流を止めたのは**別の 3 つの派遣が作業場所の外に書いた 9 本**である
（`T-PH7-216` 06:24、`T-PH7-206` 06:54、`T-PH6-143` 07:23）。
9 本すべてを退避して戻し、**外来の未コミットパスは 08:20 時点で 0 件**。
`status` を `review` に戻したので、次の周回で `stranded()` が拾って合流する。
試行も審査サイクルも消費していない。実装も審査もやり直さない。

## オーナー裁定 — `T-PH8-307` プロファイル選定記録と凍結（2026-12-09T20:19:00+09:00）

**Answer** (2026-12-09, オーナー): **プロファイル `W-D`（Windows デスクトップ）を選定記録し、使い捨て検証機を用意するまで `T-PH8-307` は凍結（`status: blocked`）とする。**

- 配備・検証対象プロファイルは **`W-D`** で確定し、`progress/phase-8-runner/tasks/T-PH8-307.md` に記録した（`material/HBR_ISOLATION_SELECTION.json` の `"selected": null` は `T-PH8-304` の選定前不変条件テスト `tests/test_hbr_isolation_selection.py` を維持するため、実機検証完了時まで据え置く）。
- オーナー作業機兼統合ブランチ稼働機での脱出プローブ実行は行わず、別途使い捨て検証機（VM 等）を用意して残余リスク受諾・実行指示を行うまで `T-PH8-307` は `blocked` のまま凍結する。

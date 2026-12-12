---
id: T-AIC-008
phase: phase-ai-connect
status: done
assignee: opencode
model: opencode/deepseek-v4.1-flash-free
weight: heavy
updated: 2026-12-12T18:10:39+09:00
attempts: 2
depends_on:
allowed_paths: backend/app/provider_credentials.py, backend/app/service.py, backend/app/main.py, tests/test_user_provider_credentials.py
test_cmd: python -m pytest tests/test_user_provider_credentials.py tests/test_agents_registry.py tests/test_api.py tests/test_security.py -q
reviewer: opencode/iceman-free
review_cycles: 1
containment_stops: 0
---

# Task `T-AIC-008`: 利用者別プロバイダ API キー暗号化保管庫（`user_provider_credentials`）と機械的ガード 4 種の実装

## SCOPE — レビュアーはここを先に読むこと（2026-12-09 当番）

- **2026-12-09 オーナー裁定 4-② の前半として、`T-AIC-006` の承認済み設計書 `progress/phase-ai-connect/material/USER_CREDENTIAL_DESIGN.md` をそのままコードとテストに実装する票である。**
- 外部モデル送信（`Harness.send()` / `OpenAICompatibleModel` / `discover_models`）への配線切り替えは直後の `T-AIC-009`（`depends_on: T-AIC-008`）で行う。この票では **(A) プロバイダ API キーの DB 暗号化保管庫モジュール `backend/app/provider_credentials.py`、4 つの機械的ガード（§5a〜§5d）、利用者自身の鍵登録・一覧・失効 API、利用者削除時失効、KEK ローテーション、および検証項目（§6 VT-1〜VT-5 / NV-1〜NV-5）** を完成させる。
- **(B) エージェントの資格情報（`adapter_credentials` テーブルおよび `backend/app/agents/registry.py` の `credential_schema_is_presence_only()`）は 1 行も変更・緩和しない。**

## 設計仕様（正本: `progress/phase-ai-connect/material/USER_CREDENTIAL_DESIGN.md`）

1. **専用テーブル `user_provider_credentials`（§2.1）**:
   - 列集合 `PROVIDER_CREDENTIAL_COLUMNS` を次の 14 列に固定する:
     `id`, `owner_user_id`, `provider_id`, `display_label`, `secret_ciphertext`, `cipher_alg`, `kek_version`, `nonce`, `aad_scope`, `state`, `created_at`, `updated_at`, `revoked_at`, `last_used_at`。
   - `state` 列は `CHECK(state IN ('active','revoked','deleted_pending'))` を持つ。
   - 許可する `provider_id` はサーバが HTTP を出す (A) プロバイダ種別（例: `frozenset({"openai-compatible"})`）に限定し、`claude-code` や `codex` 等の (B) Runner エージェント CLI 種別はバリデーション（HTTP `422` / `ValueError`）で拒否する（NV-4）。
2. **外部 KEK 環境変数と AEAD 暗号化（§2.2, §2.3, §2.4）**:
   - KEK は DB の外（環境変数）から読み取る。例: `LOCUS_PROVIDER_KEK`（単一運用時の版 1、32 バイト = 256-bit の Base64 URL-safe または hex エンコード）およびローテーション用の版指定環境変数 `LOCUS_PROVIDER_KEK_V<N>` + `LOCUS_PROVIDER_KEK_ACTIVE_VERSION`（または `Mapping[int, bytes]` の注入可能プロバイダを併せ持ち、起動時は環境変数未設定でもローカル機能のみで起動でき、暗号化・復号呼び出し時に KEK 未設定または 32 バイト未満なら平文や固定既定鍵へフォールバックせず設定エラーで Fail-Closed 拒否する — NV-2）。
   - **リポジトリ内のいかなるファイルにも KEK の実値リテラルを書かないこと**（テストでは `os.urandom(32)` で実行時に動的生成して注入・`monkeypatch.setenv` する）。
   - 暗号化は `cryptography.hazmat.primitives.ciphers.aead.AESGCM`（`cipher_alg = "aes-256-gcm"`）を用い、書き込みごとに `os.urandom(12)` の新規 `nonce` を生成し、`aad_scope`（`owner_user_id`, `provider_id`, `id` を束縛する決定論的文字列）を AAD に渡す。
   - KEK ローテーション関数（§2.4 `rotate_provider_credentials`）を実装し、旧版 `N` で復号 → 新規 `nonce` と新版 `N+1` で再暗号化を 1 トランザクションで行えるようにする（VT-3）。
3. **4 つの機械的ガード（§5a〜§5d）**:
   - **§5a 起動時スキーマガード**: `provider_credential_schema_is_ciphertext_only(connection: sqlite3.Connection) -> bool` を実装し、(1) `PRAGMA table_xinfo(user_provider_credentials)` の列集合が `PROVIDER_CREDENTIAL_COLUMNS` と完全一致すること、(2) `secret_ciphertext` 以外の列名に禁止 marker（`"token"`, `"secret"`, `"password"`, `"credential"`, `"value"`, `"material"`, `"api_key"`, `"plaintext"`, `"raw"`）が含まれないこと、(3) テーブル DDL の `state` CHECK 値ドメインが `('active','revoked','deleted_pending')` と一致すること、の 3 点を検査する。`Service`（またはストア）初期化時にこれを呼び、偽なら `raise RuntimeError("user_provider_credentials schema is not ciphertext-only")` で即座に起動停止させる。
   - **§5b 復号経路の一点化と AST 静的検査**: 復号は `backend/app/provider_credentials.py` 内の **ただ 1 つの関数** `decrypt_user_provider_credential(connection, *, requester_user_id: str, credential_id: str | None = None, provider_id: str | None = None) -> str` に限定する。`requester_user_id` はデフォルト値なしの必須キーワード引数とし、空文字・`None`・`requester_user_id != row["owner_user_id"]`・`row["state"] != "active"` のすべてで AEAD 復号を呼ぶ前に認可例外を送出する（`system_admin` 引数やバイパス分岐を一切持たない）。さらに `tests/test_user_provider_credentials.py` に AST 静的検査を置き、`backend/app/` 配下で当該一点化関数以外が `AESGCM` の `.decrypt` 呼び出しや `secret_ciphertext` を含む SELECT を行っていないことを機械検査する。
   - **§5c `system_admin` でも他人の鍵を読めないこと**: 利用者 API（`GET /api/provider-credentials`, `POST /api/provider-credentials`, `DELETE /api/provider-credentials/{credential_id}`）および内部復号経路のすべてで、`system_admin=True` の主体であっても他人の `credential_id` の復号・失効・値取得は拒否（403/404 および監査 `denied`）され、一覧取得でも自分の presence metadata しか見えない（または管理者用 presence 一覧を設ける場合でも値・暗号文は一切返さない）ことを固定する。また `Service` で利用者が削除・無効化される際に当該利用者の `user_provider_credentials` を即座に失効（`state='revoked'`）させる（VT-4）。
   - **§5d ゼロ漏洩検査**: 合成キー `sk-synthetic-01-not-a-real-key` 〜 `sk-synthetic-04-not-a-real-key` を用い、正常系・異常系（他人/`system_admin` 拒否、不正 KEK、AAD 改竄、DB/監査エラー）の全経路を実行した後の全 API 応答 JSON、全 `audit` 行、全アプリログ（`caplog`）、全例外文字列に、(1) 平文合成キー、(2) `"secret_ciphertext"` 列名、(3) DB 内の暗号文実値（hex/base64）が **0 件**であることを assert する。また監査記録関数が失敗した際はトランザクションがロールバックされ未監査の鍵変更が残らないこと（NV-5）を検証する。

## Acceptance Criteria

1. `USER_CREDENTIAL_DESIGN.md` §5a, §5b, §5c, §5d の 4 つの機械的ガードがすべて実装され、「何をしたら落ちるか」の失敗条件と合格条件が `tests/test_user_provider_credentials.py` で網羅・PASS していること。
2. `USER_CREDENTIAL_DESIGN.md` §6.1（VT-1〜VT-5）および §6.2（NV-1〜NV-5）の全 10 検証項目に対応する自動テストが `tests/test_user_provider_credentials.py` に存在し、skip なしで全件 PASS すること。
3. 利用者向け API（`GET /api/provider-credentials`, `POST /api/provider-credentials`, `DELETE /api/provider-credentials/{credential_id}`）が認証・CSRF Origin 検査のもとで動作し、presence metadata（`id`, `provider_id`, `display_label`, `state`, `kek_version`, `created_at`, `updated_at`, `revoked_at`, `last_used_at` 等）のみを返し、平文・暗号文・KEK を一切返さないこと。
4. `tests/test_agents_registry.py`（`credential_schema_is_presence_only()` を含む）が無変更で全件 PASS すること。
5. `python -m mypy backend/app jobloop` が 0 errors、`scripts/secret_scan.py` が 0 findings、`test_cmd` が全件 PASS であること。

## REPORT

- Implemented by:
- Changed Files:
- Summary:

## ATTEMPT 1 — implementation by opencode/deepseek-v4.1-flash-free (2026-12-12T17:54:16+09:00)

[opencode-session session_id=ses_d969e7d13ffeDPW5XWcWu9UD2C db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-AIC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-AIC-008]

I'll start by reading the governance and design documents, then the existing code.Now I understand the codebase patterns. Let me write the new credential module.Now the test file covering VT-1..VT-5 and NV-1..NV-5 plus the four guards.I found a real leak: Pydantic's default 422 echoes the submitted `secret` on validation errors. I'll scrub validation input for this route and cover it in the zero-leak test.REPORT
- Added the per-user encrypted provider credential vault in `backend/app/provider_credentials.py`: dedicated `user_provider_credentials` table (14 columns), state `CHECK` guard, provider allowlist (`openai-compatible` only), KEK loading from `LOCUS_PROVIDER_KEK` / `LOCUS_PROVIDER_KEK_V<N>` / `LOCUS_PROVIDER_KEK_ACTIVE_VERSION`, AES-256-GCM with deterministic AAD binding owner/provider/credential id, a single decrypt path (`decrypt_user_provider_credential`), KEK rotation, metadata-only projection, and typed domain exceptions.
- Wired `backend/app/service.py`: schema creation plus startup ciphertext-only guard in `Service.__init__`, `create/list/revoke/decrypt_provider_credential`, and revocation of a user's active credentials on `set_user_enabled(..., False)`; audit-denied rows are committed before the 404 so the denial record survives rollback.
- Added `GET/POST/DELETE /api/provider-credentials` and `ProviderCredentialInput` in `backend/app/main.py`, plus a scoped `RequestValidationError` handler that strips `input`/`ctx` for those routes only. This was needed because Pydantic's default 422 body echoed the submitted `secret`; the design's zero-leak requirement and the framework default disagreed, and the code now follows the stricter requirement.
- No changes outside the four allowed paths; no commit or push performed.

TEST
- `python -m pytest tests/test_user_provider_credentials.py tests/test_agents_registry.py tests/test_api.py tests/test_security.py -q` → 78 passed (116.99s, run via `.venv/Scripts/python.exe`).
- `ruff check backend tests scripts jobloop` → all passed; `ruff format --check backend tests scripts jobloop` → 230 files already formatted.
- `mypy backend/app jobloop` → success, 41 source files.
- `scripts/secret_scan.py` on the four changed files → 0 findings.
- New file covers VT-1..VT-5, NV-1..NV-5, §5a schema guard, §5b signature/AST/single decrypt path, §5c admin bypass, §5d zero leak (API, audit log, logs, exceptions, AAD/wrong-KEK failures, and 422 validation echoes), auth/CSRF.

STATUS
ready-for-review

### Controller gates

- `scope`: green
- `task-verification`: green
- `python-lint`: green
- `python-format`: green
- `python-types`: green
- `secret-scan`: green

## REVIEW by opencode/iceman-free (2026-12-12T17:58:34+09:00)

[opencode-session session_id=ses_d968a3434ffe9AWvMIh8w29tet db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-AIC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-AIC-008]

VERDICT
- CHANGES_REQUIRED

FINDINGS
- Medium, `tests/test_user_provider_credentials.py:355` — The §5b AST guard only flags `AESGCM(...).decrypt(...)` when the `.decrypt()` receiver is a direct `AESGCM(...)` constructor call (`_is_aesgcm_receiver` requires a `Call` node). It misses an equivalent AESGCM decrypt path such as `gcm = AESGCM(key); gcm.decrypt(nonce, ct, aad)` placed in another `backend/app` module/function, so the “only one decrypt path / no AESGCM decrypt outside `decrypt_user_provider_credential`” mechanical guard (AC1/§5b) can be bypassed while the test still passes. Concrete scenario: add a helper in `backend/app/service.py` that constructs `AESGCM` into a local and calls `.decrypt()` to read `secret_ciphertext`; `test_only_one_decrypt_path_and_no_ciphertext_select_outside_it` passes, but a second decrypt path exists. Smallest fix: tighten the AST check to also reject any `AESGCM(...)` construction outside `backend/app/provider_credentials.py` (or outside the allowed function) and/or reject any `.decrypt(...)` attribute call outside the allowed function except an explicit allowlist for known non-AESGCM decrypt sites (currently `backend/app/credentials.py` Fernet).
- Low, `tests/test_user_provider_credentials.py:355` — The secret-column SQL guard only catches string constants containing both `SELECT` and the literal `secret_ciphertext`. A query that reads the row without naming the column (e.g. `SELECT * FROM user_provider_credentials WHERE id=?`) in `backend/app` outside `decrypt_user_provider_credential` would bypass the mechanical check while still exposing ciphertext bytes to application code. Concrete scenario: future code selects `*` for convenience and logs/returns the row; the AST test passes. Smallest fix: also flag `SELECT ... FROM user_provider_credentials` outside the allowed function unless the selected columns are an explicit metadata-only allowlist (or, minimally, flag any `SELECT *` from `user_provider_credentials` outside the decrypt function).

UNVERIFIED
- I did not execute tests, mypy, ruff, or the secret scan myself; I relied on the controller-reported command outcomes and static inspection of the diff/tests.
- I did not run the FastAPI app or exercise the routes at runtime; CSRF/origin and auth enforcement were verified by reading the new tests and existing route patterns, not by live request.
- I did not confirm PostgreSQL-specific behavior for the new schema/transaction paths (the storage/engine code inspected is the SQLite path); the controller evidence does not show a Postgres run.
- I did not verify KEK rotation end-to-end in a real multi-process/service-restart scenario; the test covers in-process version coexistence/retirement via env vars.

## ATTEMPT 2 — implementation by opencode/deepseek-v4.1-flash-free (2026-12-12T18:07:31+09:00)

[opencode-session session_id=ses_d968643f2ffe9da5lub2yrFvpg db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-AIC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-AIC-008]

I'll start by reading the governance docs and the existing code this job touches.Now I'll tighten the §5b AST guard to close both gaps the reviewer identified.REPORT
- `tests/test_user_provider_credentials.py` — closed the two §5b guard gaps from the review, and only that file changed this attempt.
  - Medium (aliased/indirect AES-GCM decrypt): the old check only recognised `.decrypt(...)` when the receiver was a literal `AESGCM(...)` call. The guard now also rejects (a) any `AESGCM` name/attribute reference outside `backend/app/provider_credentials.py`, (b) any such reference inside that module outside `encrypt_provider_secret`/`decrypt_user_provider_credential`, (c) any import of the `cryptography ... .aead` module or names `aead`/`AESGCM` outside that module, and (d) any `.decrypt(...)` attribute call outside the one decrypt function except the pre-existing Fernet site in `backend/app/credentials.py::get_token`, which is now an explicit allowlist entry. A local handle (`gcm = AESGCM(key); gcm.decrypt(...)`) in `service.py` now fails the guard.
  - Low (`SELECT *` / non-literal ciphertext read): the SQL check now flags any `SELECT` that names `secret_ciphertext` outside the decrypt function, and any `SELECT ... FROM user_provider_credentials` whose projection is not an explicit metadata-only column allowlist (so `*` and value-bearing columns are rejected). Metadata projections already used by `Service` remain valid.
  - Added regression tests that each failure mode actually trips the guard (aliased import, locally bound handle, foreign `.decrypt`, a second decrypt inside the vault module, `SELECT *`, explicit ciphertext column, subquery ciphertext), plus a test that a metadata-only projection passes. The real scan still asserts exactly one allowed decrypt call.
- `backend/app/provider_credentials.py`, `backend/app/service.py`, `backend/app/main.py` — inspected and left unchanged; the attempt-1 implementation already satisfies the design, and the review findings were confined to the mechanical guard.

Documentation/code inconsistencies found:
- `USER_CREDENTIAL_DESIGN.md` §5b requires the AST check to reject decrypt primitives outside the single function, but attempt 1's guard was narrower (only direct `AESGCM(...).decrypt(...)`); the test now matches the document.
- The design (§2.1, §5a) is written entirely in SQLite terms (`BLOB`, `PRAGMA table_xinfo`, `sqlite3.Connection`), while the repository now has a supported PostgreSQL engine (`backend/app/storage_postgres.py`). Its type translation only handles `REAL` (not `BLOB`/`BYTEA`), and `PRAGMA`/`table_xinfo` is SQLite-only, so the design and the multi-backend code disagree.
- Minor: the design's signature example omits an optional `provider_id` lookup, while the code adds it; the document says "例" so this is additive, not a conflict.

Risks left behind:
- PostgreSQL backend: the new table DDL uses `BLOB` and the startup guard uses `PRAGMA`, both SQLite-specific. On a Postgres-configured deployment the table creation/guard would fail closed at startup (misleading `ciphertext-only` error) rather than working. Fixing it properly needs `storage_postgres.py` type/introspection changes, which are outside this task's allowed paths; no Postgres instance was available to verify.
- The guard is AST/string-level defense-in-depth: dynamically assembled SQL, `getattr`/`__import__` access to AES-GCM, or a schema-qualified `SELECT * FROM main.user_provider_credentials` could evade it. It is not a substitute for review.
- The `.decrypt` allowlist is keyed to `backend/app/credentials.py::get_token`; renaming that function will make the guard fail (intended tightening, but a maintenance touch point).

TEST
- `.venv/Scripts/python.exe -m pytest tests/test_user_provider_credentials.py -q -k "guard or decrypt_path"` → 18 passed, 15 deselected.
- `.venv/Scripts/python.exe -m pytest tests/test_user_provider_credentials.py -q` → 33 passed.
- `.venv/Scripts/python.exe -m pytest tests/test_user_provider_credentials.py tests/test_agents_registry.py tests/test_api.py tests/test_security.py -q` → 86 passed in 110.02s.
- `.venv/Scripts/python.exe -m ruff check backend tests scripts jobloop` → All checks passed.
- `.venv/Scripts/python.exe -m ruff format --check backend tests scripts jobloop` → 230 files already formatted.
- `.venv/Scripts/python.exe scripts/secret_scan.py backend/app/main.py backend/app/provider_credentials.py backend/app/service.py tests/test_user_provider_credentials.py` → 0 findings.
- `.venv/Scripts/python.exe -m mypy backend/app jobloop` → Success: no issues found in 41 source files.
- `git status --short` → only `backend/app/main.py`, `backend/app/provider_credentials.py`, `backend/app/service.py`, `tests/test_user_provider_credentials.py`.
- Note: the project dependencies live in `.venv`; plain `python` on PATH is the system 3.10 interpreter, so I ran all checks with the venv interpreter.

STATUS
ready-for-review

### Controller gates

- `scope`: green
- `task-verification`: green
- `python-lint`: green
- `python-format`: green
- `python-types`: green
- `secret-scan`: green

## REVIEW by opencode/iceman-free (2026-12-12T18:10:38+09:00)

[opencode-session session_id=ses_d967e12f2ffe6FUf69bczQzSJO db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-AIC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-AIC-008]

VERDICT
- APPROVED

FINDINGS
- none

UNVERIFIED
- I did not execute pytest, mypy, ruff, or the secret scan myself; I relied on the controller-reported green outcomes and static inspection of the diff and tests.
- I did not run the FastAPI app or send live HTTP requests; auth/CSRF/origin behavior and the 422 validation scrubbing were verified by reading the middleware/handler and the new tests, not by runtime exercise.
- I did not verify PostgreSQL behavior. The new schema/guard use SQLite-specific `BLOB`/`PRAGMA table_xinfo`/`sqlite_master` (noted by the implementer), so on a Postgres-configured deployment the startup guard would fail closed rather than operate; this is outside the task’s stated SQLite-oriented design/acceptance but unverified in this environment.
- I did not confirm real multi-process/service-restart KEK rotation; the VT-3 test covers in-process version coexistence and retirement via environment variables only.
- I did not independently confirm the unchanged `tests/test_agents_registry.py` / `tests/test_api.py` / `tests/test_security.py` contents beyond the controller’s reported pass and the fact they are outside the diff.

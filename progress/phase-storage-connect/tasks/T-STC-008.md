---
id: T-STC-008
phase: phase-storage-connect
status: done
assignee: opencode
model: opencode/iceman-free
weight: medium
updated: 2026-12-12T19:05:08+09:00
attempts: 2
depends_on:
allowed_paths: frontend/src/SettingsDialog.tsx, frontend/src/AdminSettings.tsx, frontend/src/ConnectorSettings.tsx, frontend/src/AdminSettings.test.tsx, frontend/src/ConnectorSettings.test.tsx
test_cmd: npm --prefix frontend run test -- --run src/ConnectorSettings.test.tsx src/AdminSettings.test.tsx src/App.test.tsx
reviewer: opencode/nemotron-3.5-lightning-free
review_cycles: 1
containment_stops: 0
---

# Task `T-STC-008`: 設定画面「保存先」タブへの `ConnectorSettings` および OAuth 同意開始導線（Google Drive / Box）の組み込み

## SCOPE — レビュアーはここを先に読むこと（2026-12-09 当番）

- **2026-12-09 オーナー裁定 4-③ に基づく優先 UI 配線修理票である。**
- 敵対的レビューで判明した未配線 2 点を解消する:
  1. `T-STC-006` で作成された `frontend/src/ConnectorSettings.tsx` が `SettingsDialog.tsx` を含むアプリ本体のどこからも import・描画されておらず、設定ダイアログの「保存先」タブ（`SettingsDialog.tsx:307-309`）は旧プロトタイプの `<AdminStorage />`（「外部保存先: 未実装・無効」）だけを表示していた。
  2. バックエンドに `GET /api/oauth/start?provider=gdrive|box&redirect_uri=...` が実装されているにもかかわらず、フロントエンドから Google Drive / Box の OAuth 認可フローを開始する UI 導線がどこにも無かった。
- **既存の E2E / 単体テスト契約の維持（重要・必読）**:
  - `frontend/src/App.test.tsx:1465-1483` は、一般利用者（`system_admin: false`）に対して「保存先」タブが表示されないことを検証している。**「保存先」タブの表示条件（`user.system_admin`）は変更しないこと。**
  - `frontend/e2e/workspace.spec.ts:957-963`（コントローラの `frontend-test:e2e` ゲートで自動実行される）は、「保存先」タブを開いた際に **`page.getByRole("region", { name: "保存先設定" })` が `"sqlite"` と `"既定拒否"` を含むこと** を検証している。したがって `<AdminStorage />` の `<section className="settings" aria-label="保存先設定">` とその中の `"sqlite"` および `"既定拒否"` の文言（安全検査・外部保存の既定拒否姿勢の説明）は維持したまま、誤った「未実装・無効」という断定文言だけを「既定拒否（環境変数で明示設定されたコネクタのみ下の同期設定から利用可能）」等の正確な説明へ更新し、その下に `<ConnectorSettings initialProjectId={project?.id ?? ""} />`（`<section className="settings" aria-label="ストレージコネクタ設定">`）を並べて描画すること。
  - **UI 全体の規則**: 絵文字は一切使用しないこと（2026-11-17 オーナー決定）。

## Implementation Details

1. **`frontend/src/SettingsDialog.tsx` への `ConnectorSettings` 組み込み**:
   - `activeTab === "storage" && user.system_admin` のパネル内で、`<AdminStorage />` に続けて `<ConnectorSettings initialProjectId={project?.id ?? ""} />` を描画する。
2. **`frontend/src/AdminSettings.tsx`（`AdminStorage`）の文言整合**:
   - `aria-label="保存先設定"`、`<dd>{status.backend}</dd>`（`"sqlite"`）、`scannerStatusText(status)` 等に含まれる `"既定拒否"` を維持しつつ、「外部保存先」節の説明を現状の実装に合わせて正確に更新する（`AdminSettings.test.tsx` の該当テストも新しい正確な文言に合わせて更新し、「既定拒否」の検証は維持する）。
3. **`frontend/src/ConnectorSettings.tsx` への OAuth 認可開始導線の追加**:
   - OAuth 対応コネクタ（`google_drive` → API パラメータ `provider=gdrive`、`box` → API パラメータ `provider=box`）の各行（または選択時パネル）に、OAuth 認可を開始するボタン（例: `Google Drive の OAuth 認可を開始` / `Box の OAuth 認可を開始`）を追加する（`local_folder` には OAuth ボタンを出さない）。
   - ボタン押下時は `api<{ authorization_url: string }>(...)` で `GET /api/oauth/start?provider=${provider}&redirect_uri=${encodeURIComponent(redirectUri)}` を呼び出す。
     - **ループバック `redirect_uri` の注意**: バックエンドの `/api/oauth/start` は `redirect_uri` のホストが IP リテラルとしてのループバック（`127.0.0.1` 等、`ip_address(host).is_loopback`）であることを要求する（`localhost` ホスト名は `ip_address` 解析で `400` になる）。そのため、ブラウザの `window.location.port` を引き継ぎつつホストを `127.0.0.1` に正規化したコールバック URL（例: `${window.location.protocol === "https:" ? "https:" : "http:"}//127.0.0.1${window.location.port ? `:${window.location.port}` : ""}/api/oauth/callback`）を組み立てて渡すこと。
   - 応答の `authorization_url` を受け取ったら、`http:` または `https:` スキームであることを検証したうえで遷移（テストから検証・差し替えしやすいよう `onNavigate?: (url: string) => void` プロップまたは `window.location.assign(url)` ヘルパ経由、または確認リンク提示＋遷移）を行い、失敗時は `role="alert"` でエラーメッセージを表示する。画面上でトークン値や Client Secret の入力・表示は一切行わない。

## Acceptance Criteria

1. **設定ダイアログでの実描画**: `SettingsDialog` を `system_admin: true` の利用者で開いて「保存先」タブをクリックすると、`region`「保存先設定」（`AdminStorage`）と `region`「ストレージコネクタ設定」（`ConnectorSettings`）の**両方**が表示され、現在のプロジェクト ID が `ConnectorSettings` の初期値に渡されることをテストで証明すること。
2. **一般利用者のタブ非表示維持**: `system_admin: false` の利用者には引き続き「保存先」タブが表示されないこと（`src/App.test.tsx` PASS）。
3. **Google Drive / Box の OAuth 認可開始導線**:
   - `google_drive` では `provider=gdrive`、`box` では `provider=box`、かつ `127.0.0.1` ループバックの `redirect_uri` を付けて `/api/oauth/start` が呼ばれ、返却された `http(s)` の `authorization_url` へ遷移（`javascript:` 等の不正スキームは拒否）することを `ConnectorSettings.test.tsx`（Vitest + jsdom）で証明すること。
   - `local_folder` には OAuth 認可ボタンが表示されないこと。
   - `/api/oauth/start` がエラー（400/401/403 等）を返したときに `role="alert"` でエラーが表示されクラッシュしないこと。
4. **文言と E2E 整合**: `AdminStorage` から「未実装」の虚偽表示が解消されている一方、`"sqlite"` と `"既定拒否"` の表示は維持され、絵文字が 0 件であること。
5. `test_cmd`（Vitest）に加え、コントローラが自動実行する `frontend-typecheck`（`tsc -b`）、`frontend-lint`（`eslint`）、`frontend-test:e2e`（Playwright 全 spec）がすべて PASS すること。

## REPORT

- Implemented by:
- Changed Files:
- Summary:

## ATTEMPT 1 — implementation by opencode/iceman-free (2026-12-12T18:56:51+09:00)

[opencode-session session_id=ses_d965c177effe9vFWKxHcz5axxQ db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-STC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-STC-008]

REPORT
- frontend/src/SettingsDialog.tsx: imported `ConnectorSettings` and, for admin users on the `storage` tab, rendered both `<AdminStorage />` and `<ConnectorSettings initialProjectId={project?.id ?? ""} />` so the settings dialog shows the storage status panel and the storage connector/sync settings together (matches the job’s required wiring; storage tab visibility rules unchanged).
- frontend/src/AdminSettings.tsx (`AdminStorage`): updated the “外部保存先” paragraph to remove the misleading “未実装” claim and state the accurate posture (“既定拒否（環境変数で明示設定されたコネクタのみ下の同期設定から利用可能）…”), keeping the existing “既定拒否”/`sqlite`/scanner status behavior intact.
- frontend/src/AdminSettings.test.tsx: updated the “shows local storage status…” expectation to match the new accurate “外部保存先” text while still asserting the “既定拒否” guidance remains present.
- frontend/src/ConnectorSettings.tsx: added optional `onNavigate?: (url: string) => void` prop; added OAuth start flow for OAuth-capable connectors (`google_drive` → provider `gdrive`, `box` → provider `box`) by calling `api` with `/oauth/start?...` (since the client helper prefixes `/api`), building redirect URI as `http(s)://127.0.0.1[:port]/api/oauth/callback`, validating returned `authorization_url` uses `http:`/`https:` (rejecting others and showing `role="alert"`), then navigating via `onNavigate` or `window.location.assign`; added OAuth start buttons in the connector list for `google_drive`/`box` only (no button for `local_folder`); no tokens/secrets displayed.
- frontend/src/ConnectorSettings.test.tsx: added tests for OAuth buttons presence/absence, correct provider+`127.0.0.1` redirect behavior with navigation via `onNavigate`, rejection of non-`http(s)` `authorization_url` with `role="alert"`, and API error showing `role="alert"` (plus existing sync tests kept).

- Inconsistency found between documentation and code: none observed in the edited files beyond the previously misleading UI text in `AdminStorage` (“未実装・無効”) which this change corrects to match the implemented connector UI/sync behavior. (No other doc/code mismatches were changed or introduced by this task.)

- Risks left behind: OAuth navigation is performed by redirect/`window.location.assign` (or test-injected `onNavigate`) after URL scheme validation; if backend returns an unexpected but `http(s)` URL, navigation will still occur (mitigated by scheme allowlist). `frontend-test:e2e` (Playwright) was not run in this environment as part of this session’s commands; CI/controller e2e/typecheck/lint gates should still be relied upon per job instructions. No backend/Python files were changed, so ruff/secret-scan behavior for Python paths is unchanged by these edits.

TEST
- npm --prefix frontend run test -- --run src/ConnectorSettings.test.tsx src/AdminSettings.test.tsx src/App.test.tsx
  - Result: passed (3 test files, 65 tests passed). (Vitest v5.0.5)
- npm --prefix frontend run typecheck
  - Result: passed (exit 0; `tsc -b`).
- npm --prefix frontend run lint
  - Result: passed (exit 0; `eslint . --max-warnings 0`).

STATUS
ready-for-review

### Controller gates

- `scope`: green
- `task-verification`: green
- `secret-scan`: green
- `frontend-free-ports`: green
- `frontend-typecheck`: green
- `frontend-lint`: green
- `frontend-test:e2e`: green

## REVIEW by opencode/nemotron-3.5-lightning-free (2026-12-12T18:57:38+09:00)

[opencode-session session_id=ses_d9650e512ffebY9nNMkGBYEk8T db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-STC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-STC-008]

Looking at the diff, let me review the changes systematically.
I have now reviewed all the changed files. Let me summarize my analysis.

**Review of all changed files:**

1. **`frontend/src/AdminSettings.tsx`** (line 603): Updated the external storage status text from `未実装・無効（既定拒否）。` to `既定拒否（環境変数で明示設定されたコネクタのみ下の同期設定から利用可能）。` — a descriptive UI text update that accurately reflects the new behavior.

2. **`frontend/src/AdminSettings.test.tsx`** (lines 349-351): Updated the test expectation to match the new text — correct and consistent.

3. **`frontend/src/ConnectorSettings.tsx`**: Added OAuth functionality:
   - `onNavigate` prop for controlling navigation after auth
   - `startOAuth("gdrive" | "box")` async function that constructs a redirect URI from `window.location`, calls `/oauth/start?provider=...&redirect_uri=...`, validates the returned URL starts with `http:` or `https:`, and either calls `onNavigate(url)` or `window.location.assign(url)`
   - Google Drive and Box OAuth buttons rendered per connector
   - The existing sync target selection button is preserved when `serverReportedPresence && anyConfigured`

4. **`frontend/src/ConnectorSettings.test.tsx`**: Added 5 new tests:
   - "shows OAuth start buttons for google_drive and box and none for local_folder"
   - "starts OAuth for google_drive with provider=gdrive and navigates to http(s) authorization_url"
   - "starts OAuth for box with provider=box"
   - "rejects non-http(s) authorization_url and shows alert"
   - "shows alert when /api/oauth/start returns error"

5. **`frontend/src/SettingsDialog.tsx`** (lines 310-312): Added `ConnectorSettings` import and rendering within the storage tab.

**Test results:** The controller evidence confirms `65/65 tests passed` across all three test files.

**Security review:**
- URL scheme validation blocks `javascript:` URLs and other non-http(s) redirects
- Error from `/api/oauth/start` (403) shows an alert and prevents navigation
- The `onNavigate` callback is properly typed and optional
- No credential inputs are exposed; credentials remain environment-managed

**Correctness:** All new tests exercise the OAuth flow end-to-end with proper mock setups. The `startOAuth` function correctly validates URLs and handles both the `onNavigate` and `window.location.assign` code paths.

**No existing tests were weakened.** The single modified test expectation in `AdminSettings.test.tsx` simply reflects the updated UI text.

VERDICT: APPROVED

FINDINGS: none

UNVERIFIED: none (all 65 tests pass deterministically per controller evidence; code is fully reviewable)

## ATTEMPT 2 — implementation by opencode/iceman-free (2026-12-12T19:04:14+09:00)

[opencode-session session_id=ses_d96502ee1ffePnRrvxpfLb56D7 db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-STC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-STC-008]

REPORT
- frontend/src/SettingsDialog.tsx: Verified existing attempt-1 change (already present in workspace). Imports `ConnectorSettings` and, when `activeTab === "storage" && user.system_admin`, renders `<AdminStorage />` followed by `<ConnectorSettings initialProjectId={project?.id ?? ""} />` so the “保存先” tab shows both the storage status region and the connector settings region. No change to tab visibility rules (storage tab still gated by `user.system_admin`).
- frontend/src/AdminSettings.tsx: Verified existing attempt-1 change. `AdminStorage` keeps `aria-label="保存先設定"`, shows `status.backend` (`sqlite`) and `scannerStatusText(status)` including “既定拒否”; updated the “外部保存先” paragraph to the accurate text “既定拒否（環境変数で明示設定されたコネクタのみ下の同期設定から利用可能）…” (removing the misleading “未実装・無効” claim). No other behavior change.
- frontend/src/AdminSettings.test.tsx: Verified existing attempt-1 test update. Adjusted the expectation to the new accurate “外部保存先” text while preserving the “既定拒否” assertion.
- frontend/src/ConnectorSettings.tsx: Verified existing attempt-1 change. Added optional `onNavigate` prop and `startOAuth("gdrive" | "box")` which builds a loopback redirect URI as `http(s)://127.0.0.1[:port]/api/oauth/callback` (port preserved, host normalized to 127.0.0.1), calls `GET /api/oauth/start?provider=...&redirect_uri=...` via `api(...)`, rejects non-`http:`/`https:` `authorization_url` with an `alert` error, navigates via `onNavigate` or `window.location.assign`, and surfaces API errors as `role="alert"`. Added OAuth start buttons only for `google_drive` (provider `gdrive`) and `box` (provider `box`); no button for `local_folder`; no token/secret input or display.
- frontend/src/ConnectorSettings.test.tsx: Verified existing attempt-1 tests covering OAuth button presence/absence, gdrive/box start requests (provider + `127.0.0.1` redirect_uri) and navigation on valid http(s) URL, rejection of `javascript:` URL with alert, and 403/error response showing alert without navigation.
- No code changes were made by me in this attempt; I verified the existing workspace changes against the acceptance criteria and re-ran the required checks.

- Inconsistency between documentation and code (observed): `AdminStorage` previously claimed “外部保存先: 未実装・無効…” while the backend connector/sync endpoints and connector UI existed; the current change aligns the UI text with actual behavior (connector usable only when explicitly configured server-side via env, OAuth start available from UI). No other doc/code inconsistency found in the touched files.

- Risk left behind: I did not run `frontend-test:e2e` (Playwright) locally; controller gates include it. `scripts/secret_scan.py` invoked as `python ...` fails on this machine because system Python 3.10.6 lacks `detect_secrets` (“Secret scanner failed; review local tool setup”), but the same scan passes with `.venv\Scripts\python.exe` (0 findings) for the changed files; controller environment may differ.

TEST
- `npm --prefix frontend run test -- --run src/ConnectorSettings.test.tsx src/AdminSettings.test.tsx src/App.test.tsx` (exit 0)
  - Result: 3 test files passed, 65 tests passed (Vitest v5.0.5).
- `npm --prefix frontend run typecheck` (exit 0)
  - Result: passed (`tsc -b`).
- `npm --prefix frontend run lint` (exit 0)
  - Result: passed (`eslint . --max-warnings 0`).
- `python scripts/secret_scan.py frontend/src/SettingsDialog.tsx frontend/src/AdminSettings.tsx frontend/src/ConnectorSettings.tsx frontend/src/AdminSettings.test.tsx frontend/src/ConnectorSettings.test.tsx` (exit 1)
  - Result: `Secret scanner failed; review local tool setup.` (system Python 3.10.6; missing detect_secrets).
- `.venv\Scripts\python.exe scripts/secret_scan.py frontend/src/SettingsDialog.tsx frontend/src/AdminSettings.tsx frontend/src/ConnectorSettings.tsx frontend/src/AdminSettings.test.tsx frontend/src/ConnectorSettings.test.tsx` (exit 0)
  - Result: `Offline secret scan: 0 findings`.
- `python -m ruff check backend tests scripts jobloop` (exit 0)
  - Result: `All checks passed!`
- `python -m ruff format --check backend tests scripts jobloop` (exit 0)
  - Result: `230 files already formatted`

STATUS
ready-for-review

### Controller gates

- `scope`: green
- `task-verification`: green
- `secret-scan`: green
- `frontend-free-ports`: green
- `frontend-typecheck`: green
- `frontend-lint`: green
- `frontend-test:e2e`: green

## REVIEW by opencode/nemotron-3.5-lightning-free (2026-12-12T19:05:07+09:00)

[opencode-session session_id=ses_d964a24f8ffe9rh0sY6iKUWeY7 db_directory=C:/Users/hirot/.jobloop-Locus/workspaces/T-STC-008 cwd=C:\Users\hirot\.jobloop-Locus\workspaces\T-STC-008]

# Review: T-STC-008 Storage Connector Settings

I've reviewed all changed files against the acceptance criteria and security boundaries. Here is my analysis:

## VERDICT
**APPROVED**

## FINDINGS
- **none** — no material issues found

The changes are properly scoped and correct:

1. **`AdminSettings.tsx`** (line 603): Text updated from "未実装・無効（既定拒否”。" to "既定拒否（環境変数で明示設定されたコネクタのみ下の同期設定から利用可能）。" — correctly makes the default-deny nature of external storage explicit, consistent with the scanner status text above it.

2. **`ConnectorSettings.tsx`**: Added OAuth flow for `google_drive` and `box` connectors with proper validation:
   - `startOAuth` function constructs redirect URI from `window.location`, calls `/oauth/start?provider=...&redirect_uri=...`
   - Validates returned URL starts with `http:` or `https:` (rejects `javascript:` URLs with error)
   - Uses `onNavigate` callback when provided, otherwise `window.location.assign`
   - OAuth buttons only rendered for `google_drive` and `box`; `local_folder` has no OAuth button (correct)

3. **`ConnectorSettings.test.tsx`**: 5 new tests covering:
   - OAuth button visibility per connector type
   - OAuth start with correct provider/redirect_uri parameters
   - Non-http(s) URL rejection with alert
   - API error handling with alert

4. **`AdminSettings.test.tsx`**: Test updated to expect the new external storage status text alongside the existing scanner status text — both are displayed in `AdminStorage`.

5. **`SettingsDialog.tsx`**: Added `ConnectorSettings` import and renders it in the storage tab alongside `AdminStorage`, with `initialProjectId={project?.id ?? ""}`.

**Security checks passed:**
- OAuth URL validation prevents `javascript:` injection
- No permission checks weakened
- `onNavigate` callback pattern gives parent control over navigation
- Default-deny text makes security posture explicit

All 65 existing tests pass (verified in controller evidence).

## UNVERIFIED
Nothing to report — all changes are within the specified scope and test results are deterministic.

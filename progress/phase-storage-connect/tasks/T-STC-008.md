---
id: T-STC-008
phase: phase-storage-connect
status: todo
assignee: unassigned
model: -
weight: medium
updated: 2026-12-09T20:22:00+09:00
attempts: 0
depends_on:
allowed_paths: frontend/src/SettingsDialog.tsx, frontend/src/AdminSettings.tsx, frontend/src/ConnectorSettings.tsx, frontend/src/AdminSettings.test.tsx, frontend/src/ConnectorSettings.test.tsx
test_cmd: npm --prefix frontend run test -- --run src/ConnectorSettings.test.tsx src/AdminSettings.test.tsx src/App.test.tsx
reviewer: -
review_cycles: 0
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

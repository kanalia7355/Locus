---
id: T-AIC-008
phase: phase-ai-connect
status: todo
assignee: unassigned
model: -
weight: heavy
updated: 2026-12-09T20:22:00+09:00
attempts: 0
depends_on:
allowed_paths: backend/app/provider_credentials.py, backend/app/service.py, backend/app/main.py, tests/test_user_provider_credentials.py
test_cmd: python -m pytest tests/test_user_provider_credentials.py tests/test_agents_registry.py tests/test_api.py tests/test_security.py -q
reviewer: -
review_cycles: 0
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

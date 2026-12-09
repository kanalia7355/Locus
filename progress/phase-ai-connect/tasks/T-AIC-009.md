---
id: T-AIC-009
phase: phase-ai-connect
status: todo
assignee: unassigned
model: -
weight: heavy
updated: 2026-12-09T20:22:00+09:00
attempts: 0
depends_on: T-AIC-008
allowed_paths: backend/app/main.py, backend/app/harness.py, backend/app/model_catalog.py, backend/app/provider_openai_compatible.py, backend/app/provider_credentials.py, tests/test_harness_egress.py, tests/test_provider_openai_compatible.py, tests/test_model_catalog.py, tests/test_user_provider_credentials.py
test_cmd: python -m pytest tests/test_harness_egress.py tests/test_provider_openai_compatible.py tests/test_model_catalog.py tests/test_user_provider_credentials.py tests/test_local_model.py tests/test_hbr_egress_boundary.py -q
reviewer: -
review_cycles: 0
---

# Task `T-AIC-009`: 外部モデル送信への `Harness` 配線・送信先 allowlist（`is_outbound_allowed`）強制・利用者別暗号化鍵による実行解決

## SCOPE — レビュアーはここを先に読むこと（2026-12-09 当番）

- **2026-12-09 オーナー裁定 4-② の後半として、`T-AIC-005` で単体実装されたまま未配線だった `backend/app/harness.py`（`Harness.send`）と、`T-AIC-008` で実装された利用者別暗号化鍵保管庫（`user_provider_credentials`）、および `backend/app/deployment.py` の `is_outbound_allowed` を本番経路（`backend/app/main.py` / `model_catalog.py` / `provider_openai_compatible.py`）へ実際に結線する票である。**
- **既存の欠陥（本票で解消する対象）**:
  1. `backend/app/harness.py` が `main.py` から一度も import・使用されておらず、外部モデルへのチャット送信（通常・SSE ストリーム・待機列ドレイン）が `Harness.send()` のポリシー検査・監査（`harness.egress`）・利用者別鍵解決を完全に素通りしていた。
  2. `POST /api/admin/models/discover` が管理者の渡した平文 `api_key` を `remote_runtime._api_key` に保持し、別利用者（`alice` 等）のチャット送信がその共有メモリ上の管理者平文キーを使い回していた。
  3. `discover_models` と `OpenAICompatibleModel` が `deployment.py` の `is_outbound_allowed(host, deployment)`（`ALLOW_CLOUD_EGRESS` ホスト allowlist）を検査しておらず、また `configure_model` が `local_only_confirmed = True` をハードコードしてローカル専用検査を迂回していた。
  4. `T-AIC-007` レビュアー指摘（Medium）: リモートからローカル Ollama へ直接切り替えた際や未選択状態で無効化した際に `remote_runtime` の状態クリアが漏れていた。
- **既存テスト更新に関する明示事項（レビュアー必読）**:
  - `tests/test_provider_openai_compatible.py`（430 行以降のアプリ統合テスト）と `tests/test_model_catalog.py`（433 行以降の `test_disabling_remote_model_clears_endpoint_and_key`）は、旧プロトタイプ（`ALLOW_CLOUD_EGRESS` 未設定のまま外部 URL へ抜け、`remote_runtime._api_key` に共有平文キーを保持する挙動）を前提としていた。
  - 本票で (1) 外部送信先ホストに対する `DeploymentConfig(..., allowed_outbound_hosts=("api.example.invalid",))` の必須化、(2) `remote_runtime._api_key` への平文キー保持廃止（常に `None`）、(3) チャット送信利用者（`alice`）自身が登録した暗号化キー（`POST /api/provider-credentials`）の `Harness.send()` 経由での復号使用、へ移行するのに合わせて当該統合テストを更新することは**セキュリティ境界の本番配線そのものであり、テストの弱体化ではない**。
- **絶対に触らない境界**: `backend/app/agents/registry.py` の `workspace_policies` テーブル（`CHECK(egress_mode IN ('local_only'))` — Plane-R ハイブリッド Runner 用境界、`tests/test_hbr_egress_boundary.py` で固定）は変更しないこと（許可パス外）。

## Implementation Details

1. **外向き通信先 allowlist（`is_outbound_allowed`）の強制**:
   - `POST /api/admin/models/discover` で `"openai-compatible"` が選ばれ `base_url` が指定された場合、ソケットを開く前に `base_url` のホスト名を抽出し、`is_outbound_allowed(host, deployment)`（非ループバック宛先）を検査する。不許可なら HTTP 通信を一切行わずに `403`（`"外部送信は許可されていません"`）で拒否する。
   - `OpenAICompatibleModel` でも送信前に送信先ホストの `is_outbound_allowed`（または注入された egress 検査コールバック）が偽なら送信を拒否する。
2. **`remote_runtime._api_key` 平文保持の廃止と `configure` の整理**:
   - `discover_models` では、`data.api_key` が渡された場合はその場限りの `/models` 取得にのみ使い（省略時は `current.id` の `user_provider_credentials` に登録済みの `"openai-compatible"` 鍵があれば `decrypt_user_provider_credential` で復号して使用可）、**完了後に `remote_runtime._api_key` へ平文キーを保存しない（`remote_runtime._api_key = None` を維持）**。`remote_runtime._base_url`（非秘密の接続先 URL のみ）は保持してよいが、`PUT /api/admin/models/runtime` で無効化（`candidate_id is None`）またはローカル `runtime` への切り替えが起きた際は**無条件に** `remote_runtime.configure(None, False)` と `clear_remote_runtime_credentials()` を呼んで `_base_url` も消去する（`T-AIC-007` Medium 指摘の完全解消）。
   - `OpenAICompatibleModel.configure` の `local_only_confirmed = True` ハックを廃止し、リモート候補用の明示的な引数／検証（登録済み候補 ID 存在確認・モデル名正規表現検証・スロット/タイムアウト検証）に整理する。
   - `GET /api/admin/models/runtime` でリモートモデル有効時の `api_key_present` は、要求元の利用者（`user.id`）が `user_provider_credentials` に active な `"openai-compatible"` 鍵を登録済みかどうか（presence のみ、値は絶対に出さない）を返す。
3. **すべての外部モデルチャット送信への `Harness.send()` 配線と利用者別鍵解決**:
   - `chat_runtime.active is remote_runtime` のとき、通常送信（`POST /api/conversations/{id}/messages`）、SSE ストリーミング（`POST /api/conversations/{id}/messages/stream`）、および待機列からのバックグラウンド実行（`enqueue_chat` → worker ドレイン）のすべてが **`Harness.send(actor=user.id, workspace=project_id, model=model, text=text, citations=citations, on_delta=...)`** を必ず通過するように配線する。
   - `Harness` の `get_policy(workspace)` は、`remote_runtime._base_url` のホストが `is_outbound_allowed(host, deployment)` を満たしているときのみ `egress_mode="allowlisted"`（満たさないときは `"local_only"` → `Harness.send` が `403` + 監査 `reason=egress_denied` で拒否）を返し、`classification_ceiling` には当該プロジェクト／参照文書の機密区分（例: `"research_shared"` / `"personal"` / `"public"`）を渡す（`registry.py` の `workspace_policies` テーブルは書き換えない）。
   - `Harness` の `resolve_credential(actor)` は `decrypt_user_provider_credential(conn, requester_user_id=actor, provider_id="openai-compatible")` を呼び、**メッセージを送信した利用者本人の鍵だけ**を復号してアダプタへ渡す。本人が鍵を未登録（または失効済み）なら、管理者や他人が鍵を登録していても `credential_unavailable` として `403` で拒否され、`audit` テーブルに `harness.egress`（`denied`, `reason=credential_unavailable`）が記録される。

## Acceptance Criteria

1. **全外部チャット経路の `Harness.send` 通過と監査**: リモートモデル有効時、通常メッセージ送信・SSE ストリーム送信・待機列経由送信がいずれも `Harness.send` を通過し、許可時は `audit` に `operation='harness.egress'`, `outcome='allowed'` が、拒否時は `outcome='denied'` と理由カテゴリ（`egress_denied` / `credential_unavailable` 等）が記録され、質問本文・引用本文・API キー平文が監査やログに一切含まれないこと。
2. **利用者間の鍵隔離（他人の鍵で送信できないこと）**: `admin` がリモートモデルを discover & configure し、`alice` が自分の API キー（`sk-synthetic-01-not-a-real-key`）を `POST /api/provider-credentials` で登録している状態で、(a) `alice` のチャット送信は `alice` の鍵で成功し、(b) 鍵未登録の `bob`（同じプロジェクト所属）および鍵未登録の `admin` がチャット送信すると `403`（`credential_unavailable`）で拒否され外部 HTTP 送信が 1 度も起きないこと、(c) `bob` が別の鍵（`sk-synthetic-02-not-a-real-key`）を登録すれば `bob` の送信には `bob` の鍵が `Authorization: Bearer` に使われ `alice` の鍵と混ざらないこと、をテストで証明すること。
3. **送信先 allowlist（`is_outbound_allowed`）の強制**: `ALLOW_CLOUD_EGRESS`（`deployment.allowed_outbound_hosts`）に含まれないホストへの `POST /api/admin/models/discover`（`openai-compatible`）およびチャット送信が、HTTP リクエスト発行前に `403` で拒否されることをテストで証明すること。
4. **共有メモリ平文キーの不保持と切り替え時の完全クリア**: `discover_models` 実行直後から `remote_runtime._api_key is None` であり、リモートからローカル Ollama への直接切り替え時にも `remote_runtime.model is None` かつ `remote_runtime._base_url is None` にリセットされることをテストで証明すること。
5. ローカル Ollama 経路（`tests/test_local_model.py`）および Plane-R egress 境界（`tests/test_hbr_egress_boundary.py`）に一切の退行が無いこと。
6. `python -m mypy backend/app jobloop` が 0 errors、`scripts/secret_scan.py` が 0 findings、`test_cmd` が全件 PASS であること。

## REPORT

- Implemented by:
- Changed Files:
- Summary:

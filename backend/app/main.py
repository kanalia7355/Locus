"""Development and private-network production API with fail-closed startup validation."""

import asyncio
import contextvars
import json
import os
import queue
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, cast

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.agents.registry import AgentRegistry
from app.connectors.oauth import OAuthStateStore, exchange_code_from_redirect, start_oauth
from app.credentials import save_token
from app.deployment import (
    is_client_allowed,
    is_host_allowed,
    is_outbound_allowed,
    load_deployment_config,
)
from app.harness import Harness, destination_host
from app.local_model import LocalModel
from app.model_catalog import ModelCatalog
from app.provider_credentials import ProviderCredentialError, decrypt_user_provider_credential
from app.provider_openai_compatible import OpenAICompatibleModel
from app.scanner import scanner_from_environment
from app.service import (
    MAX_NAME_LENGTH,
    ChatCancelled,
    ModelBusy,
    Principal,
    Service,
    fail,
)
from app.storage_postgres import configured_database_url

COOKIE = "locus_session"
_ADMIN_API: contextvars.ContextVar[bool] = contextvars.ContextVar("admin_api", default=False)

_OAUTH_ENV_PREFIX = {"gdrive": "LOCUS_GDRIVE", "box": "LOCUS_BOX"}


def _oauth_setting(provider: str, suffix: str, default: str) -> str:
    """Resolve a provider-specific OAuth setting with a shared fallback.

    ``gdrive`` and ``box`` must be configurable at the same time, so each reads
    ``LOCUS_<PROVIDER>_<SUFFIX>`` first and only then the shared
    ``LOCUS_OAUTH_<SUFFIX>`` value used before per-provider support existed.
    """
    prefix = _OAUTH_ENV_PREFIX.get(provider)
    if prefix is not None:
        value = os.environ.get(f"{prefix}_{suffix}", "").strip()
        if value:
            return value
    shared = os.environ.get(f"LOCUS_OAUTH_{suffix}", "").strip()
    return shared or default


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Login(Input):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class Password(Input):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=14, max_length=128)


class AccountEnabled(Input):
    enabled: bool = Field(strict=True)


class Recovery(Input):
    username: str = Field(min_length=1, max_length=64)
    recovery_code: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class ProvisionUser(Input):
    username: str


class AdminProjectInput(Input):
    project_id: str = Field(min_length=1, max_length=64)
    org_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    owner_id: str | None = Field(default=None, min_length=1, max_length=64)


class ProjectMemberInput(Input):
    user_id: str = Field(min_length=1, max_length=64)
    role: str = Field(min_length=1, max_length=64)


class ProjectInput(Input):
    project_id: str = Field(min_length=1, max_length=64)


class ConnectorSyncInput(Input):
    project_id: str = Field(min_length=1, max_length=64)
    source: str = Field(default="", max_length=256)


# 10 MiB = 10,485,760 B -> Base64 4/3 = 13,981,016 chars; margin: 14 MiB = 14,680,064 chars.
MAX_UPLOAD_CONTENT_CHARS = 14_680_064
# JSON wrapper included HTTP request-body limit for POST /api/documents (15 MB).
MAX_UPLOAD_REQUEST_BYTES = 15_000_000
# Default HTTP request-body limit for other mutating endpoints.
DEFAULT_MAX_REQUEST_BYTES = 300_000


class Upload(ProjectInput):
    name: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=MAX_UPLOAD_CONTENT_CHARS)
    kind: str = "personal"
    conversation_id: str | None = Field(default=None, max_length=64)


class InventoryCandidate(Input):
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    size: int = Field(ge=0, strict=True)


class InventoryInput(Input):
    project_id: str = Field(min_length=1, max_length=64)
    candidates: list[InventoryCandidate] = Field(max_length=200)


class Message(Input):
    text: str = Field(min_length=1, max_length=4000)
    scope: str = "all"
    attachment_ids: list[str] = Field(default_factory=list, max_length=10)


class Role(Input):
    name: str = Field(min_length=1, max_length=64)
    permissions: list[str] = Field(max_length=10)
    denied_permissions: list[str] | None = Field(default=None, max_length=20)


class MembershipDenials(Input):
    denied_permissions: list[str] = Field(max_length=20)


class DelegationGrant(Input):
    project_id: str = Field(min_length=1, max_length=64)
    recipient_id: str = Field(min_length=1, max_length=64)
    permissions: list[str] = Field(min_length=1, max_length=4)
    ttl_seconds: int | None = Field(default=None, strict=True)


class Grant(Input):
    role: str = Field(max_length=64)
    operations: list[str] = Field(max_length=2)


class Publication(Input):
    grants: list[Grant] = Field(max_length=10)


class ModelRuntime(Input):
    candidate_id: str | None = Field(default=None, max_length=64)
    local_only_confirmed: bool = False
    timeout_seconds: int = Field(default=30, strict=True)
    # `None` keeps the configured slot count; the accepted range is enforced by
    # LocalModel.configure() together with its upper bound.
    slots: int | None = Field(default=None, strict=True)

    @field_validator("timeout_seconds")
    @classmethod
    def bounded_timeout(cls, value: int) -> int:
        if value not in {30, 120}:
            raise ValueError("待機時間は30秒または120秒です")
        return value


class ModelDiscovery(Input):
    sources: list[str] = Field(min_length=1, max_length=5)
    base_url: str | None = Field(default=None, max_length=256)
    api_key: str | None = Field(default=None, max_length=256)


class WorkspacePolicyInput(Input):
    classification_ceiling: str = "none"
    runner_types: list[str] = Field(default_factory=list, max_length=4)
    egress_mode: str = "local_only"
    filesystem_scope: str = "workspace"
    adapter_allowlist: list[str] = Field(default_factory=list, max_length=20)


class WorkspaceInput(Input):
    name: str = Field(min_length=1, max_length=128)
    policy: WorkspacePolicyInput = Field(default_factory=WorkspacePolicyInput)


class AdapterInput(Input):
    name: str = Field(min_length=1, max_length=128)
    adapter_type: str = Field(min_length=1, max_length=64)
    binary_identity: str = Field(min_length=1, max_length=512)
    version_pin: str = Field(min_length=1, max_length=128)
    catalog_ref: str = Field(min_length=1, max_length=256)
    capabilities: dict[str, Any] = Field(default_factory=dict)


class RunnerInstanceInput(Input):
    enrolled_os_principal_ref: str = Field(min_length=1, max_length=256)
    binary_identity: str = Field(min_length=1, max_length=512)
    transport_identity: str = Field(min_length=1, max_length=256)


class AdapterBindingInput(Input):
    runner_instance_id: str = Field(min_length=1, max_length=64)
    adapter_id: str = Field(min_length=1, max_length=64)


class ProviderCredentialInput(Input):
    provider_id: str = Field(min_length=1, max_length=64)
    display_label: str | None = Field(default=None, max_length=128)
    secret: str = Field(min_length=1, max_length=4096)


class RetentionConfigInput(Input):
    retention_days: int = Field(strict=True)


class RetentionDeleteInput(Input):
    document_ids: list[str] = Field(default_factory=list, max_length=200)
    conversation_ids: list[str] = Field(default_factory=list, max_length=200)


def _cookie_attrs(*, secure: bool) -> dict[str, Any]:
    return {
        "httponly": True,
        "samesite": "strict",
        "secure": secure,
        "path": "/api",
    }


class _HarnessTransport:
    """Transport-only remote adapter behind ``Harness.send``.

    The harness decides policy, resolves the sender's own credential and audits
    the outcome; this object only carries the already-approved send to the
    OpenAI-compatible adapter.
    """

    def __init__(
        self,
        runtime: OpenAICompatibleModel,
        base_url: str | None,
        timeout_seconds: int,
    ) -> None:
        self._runtime = runtime
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds

    def send(
        self,
        *,
        actor: str,
        workspace: str,
        model: str,
        text: str,
        citations: Any,
        on_delta: Callable[[str], None] | None,
        credential: str,
    ) -> Any:
        return self._runtime.generate(
            model,
            text,
            citations,
            timeout_seconds=self._timeout_seconds,
            on_delta=on_delta,
            base_url=self._base_url,
            api_key=credential,
        )


def cookie(response: Response, token: str, *, secure: bool = False) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=28800,
        **_cookie_attrs(secure=secure),
    )


def create_app(
    *,
    service: Service | None = None,
    start_worker: bool = True,
    model_catalog: ModelCatalog | None = None,
    local_model: LocalModel | None = None,
    remote_model: OpenAICompatibleModel | None = None,
) -> FastAPI:
    deployment = load_deployment_config()
    try:
        configured_database_url()
    except ValueError as exc:
        raise RuntimeError(str(exc)) from None
    owns_service = service is None
    svc = service or Service(
        Path(__file__).resolve().parents[2] / "storage" / "locus.sqlite3",
        scanner=scanner_from_environment(),
    )
    catalog = model_catalog or ModelCatalog()
    runtime = local_model or LocalModel()
    remote_runtime = remote_model or OpenAICompatibleModel()
    # The adapter stays transport-only, so the deployment allowlist is injected
    # here as a second layer behind the harness.
    remote_runtime.egress_allowed = lambda host: is_outbound_allowed(host, deployment)

    class _ChatRuntimeProxy:
        """Read-through handle to whichever adapter is currently active.

        Module sends never reach the remote adapter through this proxy: an
        external answer only leaves via ``Harness.send``.
        """

        def __init__(self, active: LocalModel | OpenAICompatibleModel) -> None:
            self.active = active

        def __getattr__(self, name: str) -> Any:
            return getattr(self.active, name)

    chat_runtime = _ChatRuntimeProxy(remote_model or runtime)

    def clear_remote_runtime_credentials() -> None:
        """Drop a discovered remote endpoint/key once the runtime is disabled.

        The disable path is the single turn-off entry, but the remote adapter
        keeps the discovered base_url/api_key on its instance, so forgetting them
        here is what keeps a disabled runtime from holding credentials in memory.
        """
        target: Any = remote_runtime
        with target.settings_lock:
            target._base_url = None
            target._api_key = None

    def outbound_allowed(url_or_host: str | None) -> bool:
        """Whether the deployment allowlist permits this outbound destination.

        Accepts either a full URL or a bare host name. An unparseable value has
        no host and is therefore denied.
        """
        host = destination_host(url_or_host)
        if host is None and isinstance(url_or_host, str) and url_or_host.strip():
            # Catalog passes an already-extracted host; accept the bare host too.
            candidate = url_or_host.strip()
            if "://" not in candidate and "/" not in candidate:
                host = candidate
        return is_outbound_allowed(host, deployment)

    def provider_key_present(db: Any, user_id: str) -> bool:
        """Presence only: the stored key value is never read or returned."""
        row = db.execute(
            "SELECT id FROM user_provider_credentials "
            "WHERE owner_user_id=? AND provider_id='openai-compatible' AND state='active' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return row is not None

    def user_provider_key(user_id: str) -> str | None:
        """Decrypt only the sender's own active key; there is no admin bypass."""
        with svc.db() as db:
            try:
                return decrypt_user_provider_credential(
                    db, requester_user_id=user_id, provider_id="openai-compatible"
                )
            except ProviderCredentialError:
                return None

    def record_egress(
        db: Any, actor: str, operation: str, target: str, outcome: str = "ok"
    ) -> None:
        # Harness audits carry identifiers only; question, citation and key text
        # never reach this target string.
        with svc.db() as conn:
            svc._audit(conn, actor, operation, target, outcome)

    def classification_ceiling(db: Any, citations: list[dict[str, Any]]) -> str:
        """Highest sensitivity among the referenced documents."""
        kinds: set[str] = set()
        for citation in citations:
            document_id = citation.get("document_id")
            if not isinstance(document_id, str):
                continue
            row = db.execute("SELECT kind FROM documents WHERE id=?", (document_id,)).fetchone()
            if row is not None:
                kinds.add(str(row["kind"]))
        if "personal" in kinds or "attachment" in kinds:
            return "personal"
        if "shared" in kinds:
            return "research_shared"
        return "public"

    def remote_answer(
        *,
        actor: Principal,
        conversation: str,
        model: str,
        text: str,
        citations: list[dict[str, Any]],
        timeout_seconds: int,
        on_delta: Callable[[str], None] | None,
    ) -> tuple[str, str]:
        """Send one external answer through the single harness egress gate."""
        base_url = remote_runtime._base_url
        with svc.db() as db:
            workspace = str(svc._conversation(db, actor, conversation)["project_id"])
            ceiling = classification_ceiling(db, citations)

        def get_policy(_workspace: str) -> dict[str, Any]:
            return {
                "classification_ceiling": ceiling,
                "egress_mode": "allowlisted" if outbound_allowed(base_url) else "local_only",
            }

        harness = Harness(
            get_policy=get_policy,
            adapter=_HarnessTransport(remote_runtime, base_url, timeout_seconds),
            resolve_credential=user_provider_key,
            audit=record_egress,
            db=svc.conn,
        )
        result = harness.send(
            actor=actor.id,
            workspace=workspace,
            model=model,
            text=text,
            citations=citations,
            on_delta=on_delta,
        )
        return cast("tuple[str, str]", result)

    stop = asyncio.Event()

    async def worker() -> None:
        while not stop.is_set():
            await asyncio.to_thread(svc.process_next)
            # Original-source sync cycle: one pass over the bound sources. It is
            # part of the same worker loop (no new thread) and driven per source by
            # the injectable scheduler clock/interval.
            for source_id in list(svc.source_connectors):
                if svc.source_scheduler.should_run(source_id):
                    try:
                        await asyncio.to_thread(svc.source_cycle, source_id)
                    except Exception:  # noqa: S110 — the cycle already audited the failure
                        # A failing destination must not kill the only worker
                        # loop: process_next/chat dispatch keep running. The
                        # cycle marked the run, so the next tick is not a tight
                        # retry.
                        pass
            # Advisory check only: slots taken between this probe and the next
            # pickup are handled by the queue's requeue path, not by failure.
            usage = chat_runtime.slot_usage()
            free = usage["total"] - usage["busy"]
            if free > 0:
                await asyncio.to_thread(svc.process_next_chat_batch, free)
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.25)
            except TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if start_worker:
            svc.recover_jobs()
        task = asyncio.create_task(worker()) if start_worker else None
        yield
        if task:
            stop.set()
            await task
        if owns_service:
            svc.close()

    app = FastAPI(
        title="Locus local prototype",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.service = svc

    @app.exception_handler(RequestValidationError)
    async def provider_credential_validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        # Pydantic echoes rejected values in ``input``/``ctx``. A submitted
        # provider secret must never come back out, so the credential routes
        # return the same 422 shape without those fields.
        path = request.url.path
        if path != "/api/provider-credentials" and not path.startswith(
            "/api/provider-credentials/"
        ):
            return await request_validation_exception_handler(request, exc)
        details = [
            {key: value for key, value in error.items() if key not in {"input", "ctx"}}
            for error in exc.errors()
        ]
        return JSONResponse({"detail": jsonable_encoder(details)}, status_code=422)

    def _registry_admin_authenticate(db: Any, token: str | None) -> Principal:
        try:
            return svc._authenticate(db, token)
        except HTTPException as exc:
            if exc.status_code == 401 and _ADMIN_API.get():
                fail(403, "管理権限が必要です")
            raise

    registry = AgentRegistry(
        # Transitional bridge: the registry port still speaks a concrete DB-API
        # connection while the engine owns the handle (T-PH7-212 migrates the typing).
        svc.conn,  # type: ignore[arg-type]
        svc.lock,
        authenticate=_registry_admin_authenticate,
        audit=svc._audit,
        limit=svc._limit,
    )
    app.state.agent_registry = registry
    app.state.deployment = deployment
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(deployment.trusted_hosts))

    @app.middleware("http")
    async def boundary(request: Request, call_next: Any) -> Response:
        path = request.url.path
        admin_token = _ADMIN_API.set(path == "/api/admin" or path.startswith("/api/admin/"))
        try:
            client_host = request.client.host if request.client else None
            if not is_client_allowed(client_host, deployment):
                return JSONResponse({"detail": "Loopback access only"}, status_code=403)
            if not is_host_allowed(request.headers.get("host"), deployment):
                return JSONResponse({"detail": "Invalid host"}, status_code=400)
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                if request.headers.get("origin") not in deployment.allowed_origins:
                    return JSONResponse(
                        {"detail": "許可された画面から操作してください"}, status_code=403
                    )
                max_request_bytes = (
                    MAX_UPLOAD_REQUEST_BYTES
                    if request.method == "POST" and path == "/api/documents"
                    else DEFAULT_MAX_REQUEST_BYTES
                )
                content = bytearray()
                async for part in request.stream():
                    content.extend(part)
                    if len(content) > max_request_bytes:
                        return JSONResponse(
                            {"detail": "送信サイズが上限を超えています"}, status_code=413
                        )
                request._body = bytes(content)
                request.scope.setdefault("state", {})["registry_request_body"] = bytes(content)
            response: Response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; frame-ancestors 'none'"
            )
            return response
        finally:
            _ADMIN_API.reset(admin_token)

    def actor(request: Request) -> Principal:
        return svc.authenticate(request.cookies.get(COOKIE))

    def admin_actor(request: Request) -> Principal:
        try:
            return svc.authenticate(request.cookies.get(COOKIE))
        except HTTPException as exc:
            if exc.status_code == 401:
                fail(403, "管理権限が必要です")
            raise

    def validated_agent_body(
        request: Request, model: type[BaseModel], *, exclude_unset: bool = False
    ) -> Callable[[], dict[str, Any]]:
        def validate() -> dict[str, Any]:
            try:
                body = request.scope["state"]["registry_request_body"]
                parsed = model.model_validate(json.loads(body))
            except ValidationError as exc:
                raise HTTPException(422, detail=exc.errors()) from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(422, detail="Request body is not valid JSON") from exc
            return parsed.model_dump(exclude_unset=exclude_unset)

        return validate

    Actor = Annotated[Principal, Depends(actor)]
    AdminActor = Annotated[Principal, Depends(admin_actor)]

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": deployment.mode}

    @app.post("/api/auth/recovery")
    def recover(data: Recovery) -> dict[str, bool]:
        svc.recover(data.username, data.recovery_code, data.new_password)
        return {"ok": True}

    @app.post("/api/auth/login")
    def login(data: Login, request: Request, response: Response) -> dict[str, Any]:
        token, user = svc.login(
            data.username,
            data.password,
            request.client.host if request.client else "unknown",
            request.headers.get("User-Agent"),
        )
        cookie(response, token, secure=deployment.cookie_secure)
        return user

    @app.get("/api/auth/me")
    def me(request: Request) -> dict[str, Any]:
        user = svc.authenticate(request.cookies.get(COOKIE), allow_rotation=True)
        return {
            "id": user.id,
            "username": user.username,
            "system_admin": user.system_admin,
            "must_rotate": user.must_rotate,
        }

    @app.post("/api/auth/password")
    def password(data: Password, request: Request, response: Response) -> dict[str, bool]:
        token = request.cookies.get(COOKIE)
        user = svc.authenticate(token, allow_rotation=True)
        cookie(
            response,
            svc.rotate(user, data.current_password, data.new_password, session_token=token),
            secure=deployment.cookie_secure,
        )
        return {"ok": True}

    @app.post("/api/auth/logout", status_code=204)
    def logout(request: Request, response: Response) -> None:
        svc.logout(request.cookies.get(COOKIE))
        response.delete_cookie(
            COOKIE,
            **_cookie_attrs(secure=deployment.cookie_secure),
        )

    @app.get("/api/provider-credentials")
    def list_provider_credentials(request: Request) -> list[dict[str, Any]]:
        return svc.list_provider_credentials(request.cookies.get(COOKIE))

    @app.post("/api/provider-credentials", status_code=201)
    def create_provider_credential(
        data: ProviderCredentialInput, request: Request
    ) -> dict[str, Any]:
        return svc.create_provider_credential(
            request.cookies.get(COOKIE),
            provider_id=data.provider_id,
            secret=data.secret,
            display_label=data.display_label,
        )

    @app.delete("/api/provider-credentials/{credential_id}")
    def revoke_provider_credential(credential_id: str, request: Request) -> dict[str, Any]:
        return svc.revoke_provider_credential(request.cookies.get(COOKIE), credential_id)

    @app.get("/api/projects")
    def projects(user: Actor) -> list[dict[str, Any]]:
        return svc.projects(user)

    @app.get("/api/documents")
    def documents(project_id: str, user: Actor, q: str | None = None) -> list[dict[str, Any]]:
        return svc.documents(user, project_id, q)

    @app.get("/api/formats")
    def formats(user: Actor) -> dict[str, Any]:
        return svc.formats(user)

    @app.post("/api/documents", status_code=201)
    def upload(data: Upload, user: Actor) -> dict[str, Any]:
        return svc.upload(
            user, data.project_id, data.name, data.content, data.kind, data.conversation_id
        )

    @app.post("/api/inventory")
    def inventory(data: InventoryInput, user: Actor) -> dict[str, Any]:
        # Names and byte counts only: the bodies stay in the browser until the
        # owner decides to upload.
        candidates = [candidate.model_dump() for candidate in data.candidates]
        return svc.inventory(user, data.project_id, candidates)

    @app.get("/api/documents/{document}")
    def document(document: str, user: Actor, conversation_id: str | None = None) -> dict[str, Any]:
        return svc.document(user, document, conversation_id)

    @app.get("/api/documents/{document}/chunks")
    def chunks(
        document: str, user: Actor, conversation_id: str | None = None
    ) -> list[dict[str, Any]]:
        return svc.chunks(user, document, conversation_id)

    @app.get("/api/documents/{document}/related")
    def related(
        document: str, user: Actor, conversation_id: str | None = None
    ) -> list[dict[str, Any]]:
        return svc.related(user, document, conversation_id)

    @app.delete("/api/documents/{document}", status_code=204)
    def delete_document(document: str, user: Actor) -> None:
        svc.delete_document(user, document)

    @app.post("/api/documents/{document}/cancel", status_code=204)
    def cancel(document: str, user: Actor) -> None:
        svc.cancel(user, document)

    @app.put("/api/documents/{document}/publication", status_code=204)
    def publish(document: str, data: Publication, user: Actor) -> None:
        svc.publish(user, document, [g.model_dump() for g in data.grants])

    @app.get("/api/conversations")
    def conversations(project_id: str, user: Actor) -> list[dict[str, Any]]:
        return svc.conversations(user, project_id)

    @app.post("/api/conversations", status_code=201)
    def new_conversation(data: ProjectInput, user: Actor) -> dict[str, Any]:
        return svc.new_conversation(user, data.project_id)

    @app.get("/api/conversations/{conversation}")
    def conversation(conversation: str, user: Actor) -> dict[str, Any]:
        return svc.conversation(user, conversation)

    @app.post("/api/conversations/{conversation}/messages")
    def message(conversation: str, data: Message, request: Request, user: Actor) -> Any:
        if not data.text.strip():
            fail(422, "メッセージを入力してください")
        with chat_runtime.settings_lock:
            model, version, seconds = (
                chat_runtime.model,
                chat_runtime.version,
                chat_runtime.timeout_seconds,
            )

        def generate(text: str, citations: list[dict[str, Any]]) -> tuple[str, str]:
            if not model:
                # Fail-closed: the callback is only ever passed when a model is
                # configured; the guard keeps that invariant enforced at the type level.
                fail(422, "ローカルモデルが有効になっていません")
            try:
                if chat_runtime.active is remote_runtime:
                    return remote_answer(
                        actor=user,
                        conversation=conversation,
                        model=model,
                        text=text,
                        citations=citations,
                        timeout_seconds=seconds,
                        on_delta=None,
                    )
                return cast(
                    "tuple[str, str]",
                    chat_runtime.generate(model, text, citations, timeout_seconds=seconds),
                )
            except HTTPException as exc:
                # Only the busy-slot signal becomes a queued dialogue; other
                # failures keep their existing synchronous behavior.
                if exc.status_code == 429 and exc.detail == "モデルは処理中です":
                    raise ModelBusy() from exc
                raise

        token = request.cookies.get(COOKIE)
        try:
            return svc.send(
                user,
                conversation,
                data.text,
                data.scope,
                data.attachment_ids,
                generate=generate if model else None,
                validate=(lambda: chat_runtime.validate(model, version, seconds))
                if model
                else None,
                token=token,
            )
        except ModelBusy:
            if token is None:
                fail(429, "モデルは処理中です")
            job_id = svc.enqueue_chat(
                user,
                conversation,
                data.text,
                data.scope,
                data.attachment_ids,
                token=token,
                generate=generate,
                validate=(lambda: chat_runtime.validate(model, version, seconds))
                if model
                else None,
            )
            return JSONResponse(
                {"job_id": job_id, "status": "queued", "text": data.text},
                status_code=202,
            )

    @app.post("/api/conversations/{conversation}/messages/stream")
    def message_stream(conversation: str, data: Message, request: Request, user: Actor) -> Response:
        """Answer inline over SSE, reusing the ordinary dialogue checks.

        Nothing is streamed before send() has passed its permission, attachment
        and citation checks, and the answer is still committed exactly once by
        send(). A caller that receives a non-streaming reply falls back to the
        ordinary request, which keeps the waiting line behaviour unchanged.
        """
        if not data.text.strip():
            fail(422, "メッセージを入力してください")
        with chat_runtime.settings_lock:
            model, version, seconds = (
                chat_runtime.model,
                chat_runtime.version,
                chat_runtime.timeout_seconds,
            )
        token = request.cookies.get(COOKIE)
        if not model or token is None or not chat_runtime.available():
            # Advisory check only: a slot taken right after it joins the waiting
            # line below, after the stream has already started.
            fail(409, "逐次表示は利用できません。通常の送信に切り替えます")
        job = svc.start_stream_chat(user, conversation, data.text, data.scope, data.attachment_ids)
        events: queue.Queue[tuple[str, Any]] = queue.Queue()
        checked = 0.0

        def on_delta(part: str) -> None:
            nonlocal checked
            now = time.monotonic()
            if now - checked >= 0.25:
                # Bounded polling: cancellation is cooperative and must not read
                # the database once per token.
                checked = now
                if svc.stream_stopped(job):
                    raise ChatCancelled()
            events.put(("delta", part))

        def model_call(
            text: str, citations: list[dict[str, Any]], fragments: bool
        ) -> tuple[str, str]:
            if not model:
                fail(422, "ローカルモデルが有効になっていません")
            try:
                if chat_runtime.active is remote_runtime:
                    return remote_answer(
                        actor=user,
                        conversation=conversation,
                        model=model,
                        text=text,
                        citations=citations,
                        timeout_seconds=seconds,
                        on_delta=on_delta if fragments else None,
                    )
                return cast(
                    "tuple[str, str]",
                    chat_runtime.generate(
                        model,
                        text,
                        citations,
                        timeout_seconds=seconds,
                        on_delta=on_delta if fragments else None,
                    ),
                )
            except HTTPException as exc:
                if exc.status_code == 429 and exc.detail == "モデルは処理中です":
                    raise ModelBusy() from exc
                raise

        def generate(text: str, citations: list[dict[str, Any]]) -> tuple[str, str]:
            return model_call(text, citations, True)

        def generate_later(text: str, citations: list[dict[str, Any]]) -> tuple[str, str]:
            # The worker answers a waiting question after this response is closed,
            # so it must not try to push fragments into a finished stream.
            return model_call(text, citations, False)

        def wait_in_line() -> tuple[str, Any]:
            """Queue the question the caller already paid for, instead of resending.

            send() charges the per-user dialogue budget before it reaches the
            model, so asking the browser to repeat the request would charge the
            same question twice. The waiting line is entered here instead, with
            the same no-extra-charge contract the worker's own retries use.
            """
            try:
                return (
                    "queued",
                    {
                        "job_id": svc.enqueue_chat(
                            user,
                            conversation,
                            data.text,
                            data.scope,
                            data.attachment_ids,
                            token=token or "",
                            generate=generate_later,
                            validate=lambda: chat_runtime.validate(model or "", version, seconds),
                        ),
                        "status": "queued",
                        "text": data.text,
                    },
                )
            except HTTPException as exc:
                return ("error", exc.detail if isinstance(exc.detail, str) else "送信できません")

        def answer() -> None:
            outcome: tuple[str, Any] = ("error", "対話の処理中に問題が発生しました")
            try:
                message = svc.send(
                    user,
                    conversation,
                    data.text,
                    data.scope,
                    data.attachment_ids,
                    generate=generate,
                    validate=lambda: chat_runtime.validate(model or "", version, seconds),
                    token=token,
                    chat_job_id=job,
                )
                outcome = ("message", message) if message else ("cancelled", None)
            except ChatCancelled:
                outcome = ("cancelled", None)
            except ModelBusy:
                outcome = ("busy", "モデルは処理中です")
            except HTTPException as exc:
                outcome = ("error", exc.detail if isinstance(exc.detail, str) else "送信できません")
            except Exception:  # noqa: BLE001 — the reader must always be released
                outcome = ("error", "対話の処理中に問題が発生しました")
            finally:
                if outcome[0] != "message":
                    state = svc.finish_stream_chat(
                        job,
                        outcome[1] if isinstance(outcome[1], str) else "質問を取り消しました",
                    )
                    if state == "cancelled":
                        # A requested cancellation outranks a busy slot: the
                        # question is dropped rather than queued.
                        outcome = ("cancelled", None)
                    elif outcome[0] == "busy":
                        outcome = wait_in_line()
                events.put(outcome)

        def frame(name: str, payload: Any) -> str:
            return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        def stream() -> Iterator[str]:
            reader = threading.Thread(target=answer, daemon=True)
            reader.start()
            yield frame("start", {"job_id": job})
            # The model call is already bounded; this only stops a reader that
            # never reports an outcome from holding the response open.
            deadline = time.monotonic() + seconds + 30
            while True:
                try:
                    kind, payload = events.get(timeout=1.0)
                except queue.Empty:
                    if time.monotonic() > deadline:
                        yield frame("error", {"detail": "応答が完了しませんでした"})
                        return
                    yield ": keep-alive\n\n"
                    continue
                if kind == "delta":
                    yield frame("delta", {"text": payload})
                    continue
                if kind == "message":
                    yield frame("message", payload)
                elif kind == "cancelled":
                    yield frame("cancelled", {"job_id": job})
                elif kind == "queued":
                    yield frame("queued", payload)
                else:
                    yield frame("error", {"detail": payload})
                return

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.get("/api/chat-jobs/{job}")
    def chat_job(job: str, user: Actor) -> dict[str, Any]:
        return svc.chat_job(user, job)

    @app.delete("/api/chat-jobs/{job}", status_code=204)
    def cancel_chat_job(job: str, user: Actor) -> None:
        svc.cancel_chat_job(user, job)

    @app.delete("/api/conversations/{conversation}", status_code=204)
    def delete_conversation(conversation: str, user: Actor) -> None:
        svc.delete_conversation(user, conversation)

    @app.get("/api/projects/{project}/roles")
    def roles(project: str, user: Actor) -> dict[str, Any]:
        return svc.roles(user, project)

    @app.get("/api/projects/{project}/members/{username}/roles")
    def membership_roles(project: str, username: str, user: Actor) -> dict[str, Any]:
        return svc.membership_roles(user, project, username)

    @app.post("/api/projects/{project}/members/{username}/roles/{role_id}", status_code=204)
    def add_membership_role(project: str, username: str, role_id: str, user: Actor) -> None:
        svc.add_role_holding(user, project, username, role_id)

    @app.delete("/api/projects/{project}/members/{username}/roles/{role_id}", status_code=204)
    def remove_membership_role(project: str, username: str, role_id: str, user: Actor) -> None:
        svc.remove_role_holding(user, project, username, role_id)

    @app.put("/api/projects/{project}/members/{username}/denials")
    def membership_denials(
        project: str, username: str, data: MembershipDenials, user: Actor
    ) -> dict[str, Any]:
        denied = svc.set_membership_denials(user, project, username, data.denied_permissions)
        return {"username": username, "project_id": project, "denied_permissions": denied}

    @app.post("/api/projects/{project}/roles", status_code=201)
    def role(project: str, data: Role, user: Actor) -> dict[str, Any]:
        if not data.name.strip():
            fail(422, "ロール名を入力してください")
        return svc.create_role(user, project, data.name, data.permissions, data.denied_permissions)

    @app.put("/api/projects/{project}/roles/{role_id}")
    def update_role(project: str, role_id: str, data: Role, user: Actor) -> dict[str, Any]:
        if not data.name.strip():
            fail(422, "ロール名を入力してください")
        return svc.update_role(
            user, project, role_id, data.name, data.permissions, data.denied_permissions
        )

    # 管理 API は未ログインも 403 に畳む（オーナー決定 2026-11-28）
    @app.get("/api/admin/projects")
    def admin_projects(user: AdminActor) -> list[dict[str, Any]]:
        return svc.admin_projects(user)

    @app.post("/api/admin/projects", status_code=201)
    def create_admin_project(
        data: AdminProjectInput, request: Request, _admin: AdminActor
    ) -> dict[str, Any]:
        if not data.project_id.strip() or not data.org_id.strip() or not data.name.strip():
            fail(422, "プロジェクトID・組織ID・名称を入力してください")
        return svc.create_admin_project(
            request.cookies.get(COOKIE),
            data.project_id,
            data.org_id,
            data.name,
            data.owner_id,
        )

    @app.put("/api/admin/projects/{project_id}/members")
    def set_project_member(
        project_id: str, data: ProjectMemberInput, request: Request, _admin: AdminActor
    ) -> dict[str, Any]:
        return svc.set_project_member(
            request.cookies.get(COOKIE), project_id, data.user_id, data.role
        )

    @app.delete("/api/admin/projects/{project_id}/members/{user_id}", status_code=204)
    def remove_project_member(
        project_id: str, user_id: str, request: Request, _admin: AdminActor
    ) -> None:
        svc.remove_project_member(request.cookies.get(COOKIE), project_id, user_id)

    @app.get("/api/admin/storage")
    def storage_status(user: AdminActor) -> dict[str, Any]:
        return svc.storage_status(user)

    @app.get("/api/admin/connectors")
    def admin_connectors(user: AdminActor) -> list[dict[str, Any]]:
        return svc.admin_connectors(user)

    @app.post("/api/admin/connectors/{connector_id}/sync")
    def sync_connector(
        connector_id: str, data: ConnectorSyncInput, user: AdminActor
    ) -> dict[str, Any]:
        return svc.sync_connector(user, connector_id, data.project_id, data.source)

    @app.get("/api/admin/load")
    def load_status(user: AdminActor) -> dict[str, Any]:
        usage = chat_runtime.slot_usage()
        return svc.load_status(
            user,
            model_busy=usage["busy"],
            model_slots=usage["total"],
            model_enabled=bool(chat_runtime.status()["enabled"]),
        )

    @app.get("/api/admin/models/sources")
    def model_sources(user: AdminActor) -> list[dict[str, str]]:
        if not user.system_admin:
            fail(403, "管理権限が必要です")
        return catalog.sources()

    @app.post("/api/admin/models/discover")
    def discover_models(data: ModelDiscovery, request: Request, user: AdminActor) -> dict[str, Any]:
        if not user.system_admin:
            fail(403, "管理権限が必要です")
        # A submitted key is used for this inventory call only. Without one the
        # requesting administrator's own registered key may be borrowed; either
        # way the plaintext never stays on the remote runtime.
        api_key = data.api_key
        if "openai-compatible" in data.sources and not api_key:
            api_key = user_provider_key(user.id)
        result = catalog.discover(
            data.sources,
            base_url=data.base_url,
            api_key=api_key,
            egress_allowed=outbound_allowed,
        )
        # Recheck after local I/O before returning privileged inventory metadata.
        try:
            current = svc.authenticate(request.cookies.get(COOKIE))
        except HTTPException as exc:
            if exc.status_code == 401:
                fail(403, "管理権限が必要です")
            raise
        svc.record_model_discovery(
            current, all(item["status"] == "complete" for item in result["sources"])
        )
        with runtime.settings_lock:
            registered = dict(getattr(runtime, "registered", {}) or {})
            registered_sources = dict(getattr(runtime, "registered_sources", {}) or {})
            # Replace entries for discovered sources; keep other sources intact.
            for source in data.sources:
                for model_id in [mid for mid, src in registered_sources.items() if src == source]:
                    registered.pop(model_id, None)
                    registered_sources.pop(model_id, None)
                if source == "openai-compatible":
                    # Remote candidates belong to the remote runtime only; a
                    # discovered external model must not enter the local registry.
                    continue
                for item in result["models"]:
                    if item["source_id"] == source:
                        model_name = item.get("identity", item["name"])
                        registered[item["id"]] = model_name
                        registered_sources[item["id"]] = source
                        registered_sources[model_name] = source
            runtime.registered = registered
            runtime.registered_sources = registered_sources
        if "openai-compatible" in data.sources:
            with remote_runtime.settings_lock:
                remote_registered = dict(getattr(remote_runtime, "registered", {}) or {})
                remote_sources = dict(getattr(remote_runtime, "registered_sources", {}) or {})
                for model_id in [
                    mid for mid, src in remote_sources.items() if src == "openai-compatible"
                ]:
                    remote_registered.pop(model_id, None)
                    remote_sources.pop(model_id, None)
                for item in result["models"]:
                    if item["source_id"] == "openai-compatible":
                        model_name = item.get("identity", item["name"])
                        remote_registered[item["id"]] = model_name
                        remote_sources[item["id"]] = "openai-compatible"
                        remote_sources[model_name] = "openai-compatible"
                remote_runtime.registered = remote_registered
                remote_runtime.registered_sources = remote_sources
                if data.base_url:
                    remote_runtime._base_url = data.base_url
                # The one-off inventory key is never retained in shared memory.
                remote_runtime._api_key = None
        return result

    @app.get("/api/admin/models/runtime")
    def model_runtime(user: AdminActor) -> dict[str, Any]:
        if not user.system_admin:
            fail(403, "管理権限が必要です")
        active = chat_runtime.active
        status = active.status()
        # Only add provider/api_key_present when a model is configured.
        # This preserves backward compatibility with existing tests that check
        # the exact response format when no model is configured.
        model = status.get("model")
        if model:
            registered_sources = getattr(active, "registered_sources", {}) or {}
            source = registered_sources.get(model)
            if not source and model in (getattr(active, "registered", {}) or {}):
                source = "ollama"
            provider = "openai-compatible" if source == "openai-compatible" else "ollama"
            status["provider"] = provider
            # api_key_present: whether the *requester* has an active key on file
            # for an external model. Presence only; the value is never returned.
            if provider == "openai-compatible":
                with svc.db() as db:
                    status["api_key_present"] = provider_key_present(db, user.id)
            else:
                status["api_key_present"] = False
        elif "api_key_present" in status:
            # Unconfigured: answer with the same item set a never-configured
            # runtime produces, for local and remote alike. The remote adapter
            # carries a fixed api_key_present flag, but it only means something
            # while a model is configured, so it must not surface unconfigured.
            status.pop("api_key_present")
        return status

    @app.put("/api/admin/models/runtime")
    def configure_model(data: ModelRuntime, request: Request, user: AdminActor) -> dict[str, Any]:
        with svc.db() as db:
            current = svc._authenticate_system_admin(db, request.cookies.get(COOKIE))
            # Determine the source of the candidate from registered models.
            all_sources: dict[str, str] = {}
            all_sources.update(getattr(runtime, "registered_sources", {}) or {})
            all_sources.update(getattr(remote_runtime, "registered_sources", {}) or {})
            source = all_sources.get(data.candidate_id) if data.candidate_id else None
            if not source and data.candidate_id in (getattr(runtime, "registered", {}) or {}):
                source = "ollama"
            if data.candidate_id is None:
                # Disable the currently active runtime and forget any remote
                # endpoint/key it discovered, so nothing privileged survives.
                target = chat_runtime.active
                if target is remote_runtime:
                    result = remote_runtime.configure(None, slots=data.slots)
                else:
                    result = runtime.configure(
                        None, data.local_only_confirmed, data.timeout_seconds, data.slots
                    )
                    # A remote endpoint discovered earlier must not outlive a
                    # switch back to (or a disable from) the local runtime.
                    remote_runtime.configure(None, slots=data.slots)
                clear_remote_runtime_credentials()
                if not result.get("model"):
                    # A disabled runtime answers with the unconfigured shape, the
                    # same item set a never-configured runtime produces.
                    result.pop("api_key_present", None)
                audit_target = (
                    "remote-model-runtime" if target is remote_runtime else "local-model-runtime"
                )
                svc._audit(db, current.id, "model.configure", audit_target)
                return result
            if source == "openai-compatible":
                if data.candidate_id not in (getattr(remote_runtime, "registered", {}) or {}):
                    fail(422, "候補が見つかりません。discovery で登録してください。")
                result = remote_runtime.configure(
                    data.candidate_id,
                    timeout_seconds=data.timeout_seconds,
                    slots=data.slots,
                )
                chat_runtime.active = remote_runtime
                svc._audit(db, current.id, "model.configure", "remote-model-runtime")
                if result.get("model"):
                    result["provider"] = "openai-compatible"
                    # Presence only, and only for the requesting admin's own
                    # vault entry: the value never leaves the vault.
                    result["api_key_present"] = provider_key_present(db, current.id)
                return result
            result = runtime.configure(
                data.candidate_id,
                data.local_only_confirmed,
                data.timeout_seconds,
                data.slots,
            )
            # Switching to a local model resets the remote adapter's discovered
            # endpoint and key so a later send cannot reuse them.
            remote_runtime.configure(None, slots=data.slots)
            clear_remote_runtime_credentials()
            chat_runtime.active = runtime
            svc._audit(db, current.id, "model.configure", "local-model-runtime")
            if result.get("model"):
                registered_sources = getattr(runtime, "registered_sources", {}) or {}
                src = registered_sources.get(result["model"], "ollama")
                result["provider"] = "openai-compatible" if src == "openai-compatible" else "ollama"
                result["api_key_present"] = (
                    provider_key_present(db, current.id)
                    if result["provider"] == "openai-compatible"
                    else False
                )
            return result

    @app.put("/api/admin/users/{user_id}/enabled")
    def set_user_enabled(
        user_id: str, data: AccountEnabled, request: Request, _admin: AdminActor
    ) -> dict[str, Any]:
        return svc.set_user_enabled(request.cookies.get(COOKIE), user_id, data.enabled)

    @app.put("/api/admin/users/{user_id}/unlock")
    def admin_unlock_user(user_id: str, user: AdminActor) -> dict[str, str]:
        svc.unlock(user_id, actor=user)
        return {"result": "unlocked"}

    @app.get("/api/admin/users")
    def users(user: AdminActor) -> list[dict[str, Any]]:
        return svc.users(user)

    @app.post("/api/admin/users", status_code=201)
    def provision_user(data: ProvisionUser, request: Request, user: AdminActor) -> dict[str, Any]:
        return svc.provision_web_user(
            user, data.username, session_token=request.cookies.get(COOKIE)
        )

    @app.get("/api/admin/audit")
    def audit(user: AdminActor) -> list[dict[str, Any]]:
        return svc.audit(user)

    @app.get("/api/admin/audit/integrity")
    def audit_integrity(user: AdminActor) -> dict[str, Any]:
        return svc.verify_audit_chain(user)

    @app.get("/api/admin/retention")
    def retention_status(request: Request) -> dict[str, Any]:
        return svc.retention_status(request.cookies.get(COOKIE))

    @app.put("/api/admin/retention")
    def configure_retention(request: Request) -> dict[str, Any]:
        validate = validated_agent_body(request, RetentionConfigInput)
        return svc.set_retention_days(
            lambda: int(validate()["retention_days"]),
            session_token=request.cookies.get(COOKIE),
        )

    @app.post("/api/admin/retention/delete")
    def delete_retention(request: Request) -> dict[str, Any]:
        return svc.delete_expired_retention(
            request.cookies.get(COOKIE),
            body=validated_agent_body(request, RetentionDeleteInput),
        )

    @app.get("/api/admin/login-history")
    def login_history(user: AdminActor, limit: int = 200) -> list[dict[str, Any]]:
        return svc.get_login_history(user, limit=limit)

    @app.post("/api/admin/workspaces", status_code=201)
    def create_agent_workspace(request: Request) -> dict[str, Any]:
        workspace_data = validated_agent_body(request, WorkspaceInput)

        def workspace_name() -> str:
            return str(workspace_data()["name"])

        def workspace_policy() -> dict[str, Any]:
            return dict(workspace_data()["policy"])

        return registry.create_workspace(
            request.cookies.get(COOKIE), name=workspace_name, policy=workspace_policy
        )

    @app.get("/api/admin/workspaces")
    def list_agent_workspaces(request: Request) -> list[dict[str, Any]]:
        return registry.list_workspaces(request.cookies.get(COOKIE))

    @app.put("/api/admin/workspaces/{workspace_id}/policy")
    def update_agent_workspace_policy(workspace_id: str, request: Request) -> dict[str, Any]:
        return registry.update_workspace_policy(
            request.cookies.get(COOKIE),
            workspace_id,
            validated_agent_body(request, WorkspacePolicyInput, exclude_unset=True),
        )

    @app.get("/api/admin/workspaces/{workspace_id}/policies")
    def list_agent_workspace_policies(workspace_id: str, request: Request) -> list[dict[str, Any]]:
        return registry.list_policy_versions(request.cookies.get(COOKIE), workspace_id)

    @app.delete("/api/admin/workspaces/{workspace_id}")
    def disable_agent_workspace(workspace_id: str, request: Request) -> dict[str, str]:
        return registry.disable_workspace(request.cookies.get(COOKIE), workspace_id)

    @app.post("/api/admin/agent-adapters", status_code=201)
    def register_agent_adapter(request: Request) -> dict[str, str]:
        return registry.register_adapter(
            request.cookies.get(COOKIE), validated_agent_body(request, AdapterInput)
        )

    @app.get("/api/admin/agent-adapters")
    def list_agent_adapters(request: Request) -> list[dict[str, Any]]:
        return registry.list_adapters(request.cookies.get(COOKIE))

    @app.delete("/api/admin/agent-adapters/{adapter_id}")
    def disable_agent_adapter(adapter_id: str, request: Request) -> dict[str, str]:
        return registry.disable_adapter(request.cookies.get(COOKIE), adapter_id)

    @app.post("/api/admin/runner-instances", status_code=201)
    def create_runner_instance(request: Request) -> dict[str, str]:
        return registry.create_runner_instance(
            request.cookies.get(COOKIE), validated_agent_body(request, RunnerInstanceInput)
        )

    @app.get("/api/admin/runner-instances")
    def list_runner_instances(request: Request) -> list[dict[str, Any]]:
        return registry.list_runner_instances(request.cookies.get(COOKIE))

    @app.delete("/api/admin/runner-instances/{runner_id}")
    def disable_runner_instance(runner_id: str, request: Request) -> dict[str, str]:
        return registry.disable_runner_instance(request.cookies.get(COOKIE), runner_id)

    @app.post("/api/admin/workspaces/{workspace_id}/adapter-bindings", status_code=201)
    def create_adapter_binding(workspace_id: str, request: Request) -> dict[str, str]:
        return registry.create_binding(
            request.cookies.get(COOKIE),
            workspace_id,
            validated_agent_body(request, AdapterBindingInput),
        )

    @app.get("/api/admin/workspaces/{workspace_id}/adapter-bindings")
    def list_adapter_bindings(workspace_id: str, request: Request) -> list[dict[str, Any]]:
        return registry.list_bindings(request.cookies.get(COOKIE), workspace_id)

    @app.delete("/api/admin/workspaces/{workspace_id}/adapter-bindings/{runner_id}/{adapter_id}")
    def disable_adapter_binding(
        workspace_id: str, runner_id: str, adapter_id: str, request: Request
    ) -> dict[str, str]:
        return registry.disable_binding(
            request.cookies.get(COOKIE), workspace_id, runner_id, adapter_id
        )

    @app.post("/api/workspaces/{workspace_id}/agent-dispatch-attempts")
    def reject_agent_dispatch(workspace_id: str, request: Request) -> None:
        registry.dispatch_attempt(request.cookies.get(COOKIE), workspace_id)

    @app.get("/api/admin/delegations/options")
    def delegation_options(request: Request, user: AdminActor) -> dict[str, Any]:
        return svc.delegation_options(user, request.cookies.get(COOKIE))

    @app.get("/api/admin/delegations")
    def delegations(request: Request, user: AdminActor) -> list[dict[str, Any]]:
        return svc.delegations(user, request.cookies.get(COOKIE))

    @app.post("/api/admin/delegations", status_code=201)
    def delegation(data: DelegationGrant, request: Request, user: AdminActor) -> dict[str, Any]:
        return svc.create_delegation(
            user,
            request.cookies.get(COOKIE),
            data.project_id,
            data.recipient_id,
            data.permissions,
            data.ttl_seconds,
        )

    @app.delete("/api/admin/delegations/{grant_id}")
    def revoke_delegation(grant_id: str, request: Request, user: AdminActor) -> dict[str, Any]:
        return svc.revoke_delegation(user, request.cookies.get(COOKIE), grant_id)

    @app.delete("/api/admin/delegations/{grant_id}/cancel")
    def cancel_delegation(grant_id: str, request: Request, user: AdminActor) -> dict[str, Any]:
        return svc.cancel_delegation(user, request.cookies.get(COOKIE), grant_id)

    # ---- OAuth flow (loopback only) ----
    oauth_states: OAuthStateStore = getattr(svc, "_oauth_state_store", None) or OAuthStateStore()
    svc._oauth_state_store = oauth_states  # type: ignore[attr-defined]

    @app.get("/api/oauth/start")
    def oauth_start(
        request: Request,
        provider: str = "gdrive",
        redirect_uri: str = "http://127.0.0.1:0",
        scope: str = "",
    ) -> dict[str, str]:
        """Initiate OAuth 2.0 authorization flow (loopback redirect only)."""
        from ipaddress import ip_address

        # Consent is the user's own operation: an unauthenticated caller must
        # not be able to issue (and evict) pending states in the bounded store.
        principal = svc.authenticate(request.cookies.get(COOKIE))

        allowed_providers = {"gdrive", "box"}
        if provider not in allowed_providers:
            fail(400, "unsupported provider")

        try:
            ru = redirect_uri
            if ru.startswith("http://"):
                ru2 = ru[7:]
            elif ru.startswith("https://"):
                ru2 = ru[8:]
            else:
                ru2 = ru
            host = ru2.split("/")[0].split(":")[0]
            addr = ip_address(host)
            if not addr.is_loopback:
                fail(400, "redirect_uri must be 127.0.0.1 loopback address")
        except HTTPException:
            raise
        except Exception:
            fail(400, "invalid redirect_uri")

        issued_state = oauth_states.issue(user_id=principal.id, provider=provider)

        auth_url = start_oauth(
            provider=provider,
            client_id=_oauth_setting(provider, "CLIENT_ID", "test-client-id"),
            redirect_uri=redirect_uri,
            auth_base_url=_oauth_setting(provider, "AUTH_BASE", "http://127.0.0.1"),
            scope=scope,
            state=issued_state,
        )
        return {"authorization_url": auth_url}

    @app.get("/api/oauth/callback")
    def oauth_callback(
        request: Request,
        code: str,
        state: str | None = None,
        redirect_uri: str = "http://127.0.0.1:0",
        provider: str = "gdrive",
    ) -> dict[str, Any]:
        """Handle OAuth loopback callback: exchange code, store refresh token."""
        from ipaddress import ip_address

        allowed_providers = {"gdrive", "box"}
        if provider not in allowed_providers:
            fail(400, "unsupported provider")

        try:
            ru = redirect_uri
            if ru.startswith("http://"):
                ru2 = ru[7:]
            elif ru.startswith("https://"):
                ru2 = ru[8:]
            else:
                ru2 = ru
            host = ru2.split("/")[0].split(":")[0]
            addr = ip_address(host)
            if not addr.is_loopback:
                fail(400, "redirect_uri must be 127.0.0.1 loopback address")
        except HTTPException:
            raise
        except Exception:
            fail(400, "invalid redirect_uri")

        # Consent is the user's own operation; fail closed before exchange/storage.
        principal = svc.authenticate(request.cookies.get(COOKIE))

        # Verify and consume server-issued CSRF state before exchanging code.
        if not oauth_states.consume(state=state, user_id=principal.id, provider=provider):
            fail(400, "invalid or expired oauth state")

        try:
            tokens = exchange_code_from_redirect(
                code=code,
                redirect_uri=redirect_uri,
                client_id=_oauth_setting(provider, "CLIENT_ID", "test-client-id"),
                client_secret=_oauth_setting(provider, "CLIENT_SECRET", "test-client-secret"),
                token_endpoint=_oauth_setting(provider, "TOKEN_ENDPOINT", "http://127.0.0.1/token"),
                destination=None,
                deployment=deployment,
            )
        except PermissionError:
            # Outbound token endpoints are denied unless the deployment
            # allowlist names the host; no token material is echoed back.
            fail(403, "outbound token endpoint is not allowed")
        rt = tokens.get("refresh_token")
        if rt:
            save_token(principal.id, provider=provider, refresh_token=rt)
        # AC2: no token material in API responses.
        return {"ok": True, "status": "connected"}

    return app

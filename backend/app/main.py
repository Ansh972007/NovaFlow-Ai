import asyncio
import os
import sys
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import ADMIN_PASSWORD, ADMIN_USER, DATA_DIR, DEMO_SEED, NOVAFLOW_ENV
from app.crypto import hash_password
from app.database import SessionLocal, User, init_db
from app.deps import get_current_user
from app.routers import (
    analytics,
    api_keys,
    credentials,
    assistant,
    auth_oauth,
    auth_saml,
    agents,
    chat_ws,
    emergency,
    evaluation,
    finetune,
    integrations,
    knowledge,
    llm,
    marketplace,
    model_lab,
    projects,
    user,
    user_management,
    workflow,
    workspace,
    notifications,
    node_library,
)
from app.workflow_intelligence.router import router as workflow_intelligence_router
from app.platform_intelligence.router import router as platform_intelligence_router
from app.conversation.router import router as conversation_router
from app.knowledge_os.router import router as knowledge_os_router
from app.agent_os.router import router as agent_os_router
from app.connectivity.router import router as connectivity_router
from app.eiap.router import router as eiap_router
from app.composer.kernel import router as aios_kernel_router
from app.platform_intelligence.tracing.middleware import TraceMiddleware
from app.schemas import ok
from app.security.config import (
    CORS_ALLOWED_ORIGINS,
    IS_PRODUCTION,
    assert_first_admin_password,
    assert_production_bootstrap_safe,
    require_secure_jwt_secret,
)
from app.security.middleware import SecurityHeadersMiddleware, GlobalErrorHandlerMiddleware
from app.services.demo_seed import seed_demo_data
from app.services.llm_providers import ensure_default_provider
from app.services.tenancy import ensure_personal_workspace
from app.services.workspace_settings import load_settings
from app.services.vector_store import init_vector_store, vector_backend

API_PREFIX = "/api/v1"

_startup_state = {"status": "initializing", "error": ""}
_startup_event: asyncio.Event | None = None


def _classify_startup_error(exc: Exception) -> str:
    msg = str(exc).lower()
    ename = type(exc).__name__
    if "network is unreachable" in msg or "cannot assign requested address" in msg:
        return f"{ename}: database network unreachable (use IPv4 pooler URL for Supabase)"
    if "could not translate host name" in msg or "name or service not known" in msg or "nodename nor servname" in msg:
        return f"{ename}: database hostname could not be resolved"
    if "timeout expired" in msg or "timed out" in msg:
        return f"{ename}: database connection timed out (instance may be paused)"
    if "connection refused" in msg:
        return f"{ename}: database connection refused"
    if "password authentication failed" in msg:
        return f"{ename}: database authentication failed"
    if "tenant or user not found" in msg:
        return f"{ename}: Supabase pooler tenant/user not found"
    if "does not exist" in msg and "database" in msg:
        return f"{ename}: target database does not exist"
    if "ssl" in msg or "eof detected" in msg or "closed the connection" in msg:
        return f"{ename}: database SSL/connection closed"
    return ename


def _run_startup_init() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        require_secure_jwt_secret()
        init_db()
        db = SessionLocal()
        try:
            if db.query(User).count() == 0:
                # STRICT: Always enforce strong password when creating the initial admin
                assert_production_bootstrap_safe(ADMIN_PASSWORD)
                assert_first_admin_password(ADMIN_PASSWORD)
                admin = User(
                    user_name=ADMIN_USER,
                    password=hash_password(ADMIN_PASSWORD),
                    role="admin",
                    email="novaflow85@gmail.com",  # STRICT: Gmail-only authentication
                    must_change_password=1 if IS_PRODUCTION else 0,
                    password_changed_at=None,
                )
                db.add(admin)
                db.commit()
                db.refresh(admin)
                ensure_personal_workspace(db, admin)
                print(
                    f"[NovaFlow] First admin created: {ADMIN_USER} "
                    "(must change password on next login)"
                )
            if DEMO_SEED:
                if IS_PRODUCTION:
                    raise RuntimeError(
                        "FATAL: NOVAFLOW_DEMO_SEED cannot be enabled in production."
                    )
                seed_demo_data(db)
            load_settings(db)
            ensure_default_provider(db)
            try:
                from app.services.workspace_integrations import apply_public_base_from_env

                applied = apply_public_base_from_env(db)
                if applied:
                    print(f"[NovaFlow] Public API base URL: {applied}")
            except Exception as exc:
                print(f"[NovaFlow] Public base URL sync skipped: {exc}")
        finally:
            db.close()
        try:
            init_vector_store()
        except Exception as exc:
            print(f"[NovaFlow] Vector store init fallback: {exc}")
        _startup_state["status"] = "ready"
        _startup_state["error"] = ""
    except Exception as exc:
        _startup_state["status"] = "degraded"
        _startup_state["error"] = _classify_startup_error(exc)
        print(f"[NovaFlow] Startup initialization error ({type(exc).__name__}): {exc}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _startup_event
    _startup_event = asyncio.Event()

    async def _init_and_signal():
        try:
            await asyncio.to_thread(_run_startup_init)
        finally:
            if _startup_event is not None:
                _startup_event.set()

    startup_task = None
    if "pytest" in sys.modules or os.getenv("NOVAFLOW_SYNC_INIT") == "1":
        _run_startup_init()
        _startup_event.set()
    else:
        startup_task = asyncio.create_task(_init_and_signal())

    from app.services.eval_scheduler import background_scheduler_loop

    stop_event = asyncio.Event()
    scheduler_task = asyncio.create_task(background_scheduler_loop(stop_event))
    yield
    stop_event.set()
    if startup_task and not startup_task.done():
        startup_task.cancel()
        try:
            await startup_task
        except asyncio.CancelledError:
            pass
    scheduler_task.cancel()
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="NovaFlow API", version="9.9.0", lifespan=lifespan)


@app.middleware("http")
async def _wait_for_startup_ready(request, call_next):
    path = request.url.path or ""
    if path not in {"/", "/health", "/api/health", "/api/v1/health"} and _startup_event is not None and not _startup_event.is_set():
        try:
            await asyncio.wait_for(_startup_event.wait(), timeout=25.0)
        except asyncio.TimeoutError:
            pass
    return await call_next(request)

# Order: outermost last added runs first for request. Trace + security first.
app.add_middleware(TraceMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GlobalErrorHandlerMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS or ["http://127.0.0.1:3000"],
    allow_origin_regex=r"^https?://.*",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Workspace-Id", "X-Api-Key", "Accept"],
)

app.include_router(user.router, prefix=API_PREFIX)
app.include_router(user_management.router, prefix=API_PREFIX)
app.include_router(auth_oauth.router, prefix=API_PREFIX)
app.include_router(auth_saml.router, prefix=API_PREFIX)
app.include_router(assistant.router, prefix=API_PREFIX)
app.include_router(agents.router, prefix=API_PREFIX)
app.include_router(knowledge.router, prefix=API_PREFIX)
app.include_router(llm.router, prefix=API_PREFIX)
app.include_router(workflow.router, prefix=API_PREFIX)
app.include_router(workflow_intelligence_router, prefix=API_PREFIX)
app.include_router(platform_intelligence_router, prefix=API_PREFIX)
app.include_router(conversation_router, prefix=API_PREFIX)
app.include_router(knowledge_os_router, prefix=API_PREFIX)
app.include_router(agent_os_router, prefix=API_PREFIX)
app.include_router(connectivity_router, prefix=API_PREFIX)
app.include_router(eiap_router, prefix=API_PREFIX)
app.include_router(aios_kernel_router, prefix=API_PREFIX)
app.include_router(marketplace.router, prefix=API_PREFIX)
app.include_router(api_keys.router, prefix=API_PREFIX)
app.include_router(analytics.router, prefix=API_PREFIX)
app.include_router(workspace.router, prefix=API_PREFIX)
app.include_router(emergency.router, prefix=API_PREFIX)
app.include_router(evaluation.router, prefix=API_PREFIX)
app.include_router(finetune.router, prefix=API_PREFIX)
app.include_router(model_lab.router, prefix=API_PREFIX)
app.include_router(projects.router, prefix=API_PREFIX)
app.include_router(integrations.router, prefix=API_PREFIX)
app.include_router(credentials.router, prefix=API_PREFIX)
app.include_router(node_library.router, prefix=API_PREFIX)
app.include_router(notifications.router, prefix=API_PREFIX)
app.include_router(chat_ws.router, prefix=API_PREFIX)
from app.routers import voice_ws
app.include_router(voice_ws.router, prefix=API_PREFIX)


@app.get("/health")
@app.get("/api/health")
@app.get("/api/v1/health")
def health():
    """Public liveness — no hosts, SQL, or internal metrics."""
    payload = {
        "service": "novaflow-api",
        "status": "ok",
        "version": "9.9.0",
        "startup_state": _startup_state["status"],
    }
    if _startup_state["error"]:
        payload["startup_error"] = _startup_state["error"]
    return ok(payload)


@app.get("/health/detail")
def health_detail(user: User = Depends(get_current_user)):
    """Authenticated diagnostics for operators (admin / super_admin)."""
    from fastapi import HTTPException

    from app.deps import effective_role

    role = effective_role(user)
    if role not in ("admin", "super_admin") and user.user_id != 1:
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.data import get_cache, get_engine_info, get_object_storage, get_vector_store
    from app.data.observability import get_db_metrics

    try:
        data_info = get_engine_info()
        # Never expose credentials in health — strip password from URL if present
        if isinstance(data_info, dict) and data_info.get("url"):
            url = str(data_info["url"])
            if "@" in url:
                data_info = {**data_info, "url": url.split("@", 1)[-1]}
    except Exception:
        data_info = {"dialect": "unknown"}
    try:
        vec = get_vector_store().name
    except Exception:
        vec = vector_backend()
    try:
        storage = get_object_storage().name
    except Exception:
        storage = "local"
    try:
        cache = get_cache().name
    except Exception:
        cache = "memory"
    metrics = get_db_metrics()
    # Drop slow SQL statement text from public-facing diagnostics payload
    if isinstance(metrics, dict) and metrics.get("slow_queries"):
        metrics = {
            **metrics,
            "slow_queries": [
                {k: v for k, v in (q or {}).items() if k != "statement"}
                for q in metrics["slow_queries"]
            ],
        }
    return ok(
        {
            "service": "novaflow-api",
            "status": "ok",
            "version": "9.9.0",
            "vector_backend": vec,
            "storage_backend": storage,
            "cache_backend": cache,
            "database": data_info,
            "db_metrics": metrics,
        }
    )


@app.get("/")
def root():
    return ok({"name": "NovaFlow API", "version": "9.9.0"})


if __name__ == "__main__":
    import uvicorn
    from app.config import PORT

    uvicorn.run("app.main:app", host="0.0.0.0", port=PORT, reload=False)


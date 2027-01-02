from fastapi import FastAPI, Depends, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import math
from src import log_safety
from src.config import get_settings
from src.api.routers import projects, tasks, notes, handoffs, changes, ideas, dashboard, events
from src.api.routers import idea_gates, idea_repos, idea_specs, project_removals
from src.api.routers import (approvals, change_requests, costs, docs, findings, gpu, hermes,
                             integrations, machine, scout, task_board)
from src.api.routers import (decisions, kill_score, prompt_archive, prototype_scores, reports,
                             reuse, search)
from src.api.routers import auth as auth_router
from src.api.routers import workflow
from src.api.routers import claude_tokens, credit_watchdog, gpu_backlog, ledger
from src.api.routers import (austin, connector, friction, grok, idea_intake, idea_scores,
                             images, nexus, venture_shop, ventures, weekly)
from src.connector import web as connector_web
from src.auth import get_current_user, get_current_user_bot_or_morpheus, get_current_user_or_bot
from src.images import reset_maker
from src.scheduler.service import scheduler_running

settings = get_settings()
# Scout's httpx requests log their URLs at INFO: keep that, and any bot token, out of the logs
log_safety.install()

@asynccontextmanager
async def lifespan(app: FastAPI):
    print(f"APEX Control starting — environment: {settings.environment}")
    if not settings.apex_internal_key:
        print("APEX_INTERNAL_KEY is not set: bot authentication is disabled")
    if not settings.apex_owner_bot_key:
        print("APEX_OWNER_BOT_KEY is not set: owner decisions come only from the dashboard")
    async with scheduler_running(), connector_web.listening():
        yield
    # After the scheduler, whose images job would start it again. An image being made lets go of the
    # GPU, and is made after the restart
    await reset_maker()
    print("APEX Control shutting down")

app = FastAPI(
    title="APEX Control API",
    description="Autonomous Project Execution and Control — backend API",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/api/docs" if settings.debug else None,
    redoc_url=None,
)

# Deeper input is cut off in 422 replies: writing it out would exceed the recursion limit
MAX_REPLY_DEPTH = 32

def _json_safe(value, depth=0):
    if depth > MAX_REPLY_DEPTH:
        return "..."
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):  # lone surrogates cannot be encoded
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, bytes):  # a body that was not sent as JSON
        return value.decode("utf-8", "replace")
    if isinstance(value, dict):
        return {_json_safe(k, depth + 1): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, depth + 1) for v in value]
    return value

@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # The 422 reply repeats the input, and some input cannot be written as JSON (a 500)
    return await request_validation_exception_handler(
        request, RequestValidationError(_json_safe(exc.errors())))

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "https://apex.lazerhal.dev", "https://api.lazerhal.dev"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Public routes
app.include_router(auth_router.router)
# Claude Code's metrics: its own key (APEX_CLAUDE_OTEL_KEY), checked by the route itself
app.include_router(claude_tokens.otel_router)
# Claude sessions on this PC: its own two keys (APEX_CONNECTOR_*_KEY), checked by the route itself
connector.add_to(app)

# Protected routes — require valid session token
# Before projects: /api/projects/removed is not a project's id
app.include_router(project_removals.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(projects.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(tasks.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(task_board.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(findings.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(notes.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(handoffs.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(changes.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(docs.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(decisions.router, dependencies=[Depends(get_current_user_or_bot)])
# Before ideas: /api/ideas/intake/due is not an idea's id
app.include_router(idea_intake.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(ideas.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(idea_specs.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(idea_repos.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(idea_gates.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(workflow.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(ventures.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(venture_shop.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(dashboard.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(costs.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(claude_tokens.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(credit_watchdog.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(gpu_backlog.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(ledger.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(integrations.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(events.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(change_requests.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(scout.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(idea_scores.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(reuse.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(prompt_archive.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(prototype_scores.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(search.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(reports.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(kill_score.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(hermes.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(austin.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(approvals.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(approvals.control_router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(machine.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(gpu.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(images.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(weekly.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(friction.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(grok.router, dependencies=[Depends(get_current_user_or_bot)])
app.include_router(nexus.router, dependencies=[Depends(get_current_user_or_bot)])
# The two routes the Windows agent's own key opens too: its readings and its GPU hold
app.include_router(machine.agent_router, dependencies=[Depends(get_current_user_bot_or_morpheus)])
app.include_router(gpu.agent_router, dependencies=[Depends(get_current_user_bot_or_morpheus)])

@app.get("/health")
async def health():
    return {"status": "ok", "environment": settings.environment}

@app.get("/api")
async def root():
    return {"message": "APEX Control API", "version": "0.1.0"}

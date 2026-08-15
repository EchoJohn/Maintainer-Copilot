"""FastAPI application entry point for Maintainer-Copilot."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status

from app import __version__
from app.api.webhook import router as webhook_router
from app.core.config import LLMProvider, Settings, get_settings
from app.core.dispatcher import ModelDispatcher
from app.services.delivery_tracker import DeliveryTracker
from app.services.github_service import GitHubService

logger = logging.getLogger(__name__)


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _llm_candidate_is_configured(settings: Settings, provider: LLMProvider) -> bool:
    """Local OpenAI-compatible servers may intentionally run without an API key."""

    return provider == LLMProvider.OPENAI_COMPATIBLE or bool(settings.provider_api_key(provider))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize and dispose of all outbound clients with the app lifecycle."""

    settings = get_settings()
    _configure_logging(settings.log_level)
    dispatcher = ModelDispatcher(settings)
    token = settings.github_token.get_secret_value().strip() if settings.github_token else None
    github = GitHubService(
        token,
        api_url=settings.github_api_url,
        user_agent=settings.github_user_agent,
    )
    delivery_tracker = DeliveryTracker()
    app.state.settings = settings
    app.state.dispatcher = dispatcher
    app.state.github_service = github
    app.state.delivery_tracker = delivery_tracker
    logger.info(
        "Maintainer-Copilot started environment=%s primary_provider=%s",
        settings.environment,
        settings.llm_primary_provider.value,
    )
    try:
        yield
    finally:
        await dispatcher.aclose()
        await github.aclose()
        logger.info("Maintainer-Copilot stopped")


def create_app() -> FastAPI:
    """Build the ASGI application."""

    application = FastAPI(
        title="Maintainer-Copilot",
        description="Multi-LLM GitHub PR review and issue triage service.",
        version=__version__,
        lifespan=lifespan,
    )
    application.include_router(webhook_router)

    @application.get("/healthz", tags=["system"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "Maintainer-Copilot", "version": __version__}

    @application.get("/readyz", tags=["system"])
    async def readyz(request: Request) -> dict[str, Any]:
        settings: Settings = request.app.state.settings
        github: GitHubService = request.app.state.github_service
        providers = [settings.llm_primary_provider]
        if settings.llm_fallback_provider and settings.llm_fallback_provider not in providers:
            providers.append(settings.llm_fallback_provider)
        llm_ready = any(_llm_candidate_is_configured(settings, provider) for provider in providers)
        if not github.is_configured or not llm_ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "github_configured": github.is_configured,
                    "llm_configured": llm_ready,
                },
            )
        return {
            "status": "ready",
            "github_configured": True,
            "llm_provider": settings.llm_primary_provider.value,
        }

    return application


app = create_app()

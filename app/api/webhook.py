"""GitHub webhook endpoint and asynchronous event handlers."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.chains.issue_triage import IssueContext, IssueTriage, IssueTriageError
from app.chains.pr_reviewer import PRReviewError, PRReviewer, PullRequestContext
from app.core.config import Settings
from app.core.dispatcher import ModelDispatchError, ModelDispatcher
from app.services.delivery_tracker import DeliveryTracker
from app.services.github_service import GitHubService, GitHubServiceError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/github", tags=["webhooks"])

PR_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})
ISSUE_ACTIONS = frozenset({"opened", "reopened", "edited"})


def _repository_from_payload(payload: dict[str, Any]) -> str:
    repository = payload.get("repository")
    if not isinstance(repository, dict) or not isinstance(repository.get("full_name"), str):
        raise HTTPException(status_code=400, detail="Webhook payload has no repository.full_name")
    full_name = repository["full_name"].strip()
    if not full_name or "/" not in full_name:
        raise HTTPException(status_code=400, detail="Webhook payload has an invalid repository name")
    return full_name


def _number_from_payload(resource: Any) -> int:
    if not isinstance(resource, dict) or isinstance(resource.get("number"), bool):
        raise HTTPException(status_code=400, detail="Webhook payload has no valid issue number")
    number = resource.get("number")
    if not isinstance(number, int) or number <= 0:
        raise HTTPException(status_code=400, detail="Webhook payload has no valid issue number")
    return number


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"Webhook payload has no valid {name} object")
    return value


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Read a chunked request without allowing unbounded memory growth."""

    content_length = request.headers.get("Content-Length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared_length > max_bytes:
            raise HTTPException(status_code=413, detail="Webhook body is too large")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="Webhook body is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_configured_bot_event(payload: dict[str, Any], settings: Settings) -> bool:
    configured_login = (settings.github_bot_login or "").strip().casefold()
    sender = payload.get("sender")
    sender_login = sender.get("login") if isinstance(sender, dict) else None
    return bool(configured_login and isinstance(sender_login, str) and sender_login.casefold() == configured_login)


async def _process_pull_request(
    payload: dict[str, Any],
    github: GitHubService,
    dispatcher: ModelDispatcher,
    settings: Settings,
) -> None:
    repository = _repository_from_payload(payload)
    pull_request = _require_dict(payload.get("pull_request"), "pull_request")
    number = _number_from_payload(pull_request)
    try:
        pull_request_data = await github.get_pull_request_data(
            repository,
            number,
            max_files=settings.pr_max_files,
            max_patch_characters=settings.pr_diff_max_characters,
        )
        context = PullRequestContext.model_validate(pull_request_data)
        result = await PRReviewer(dispatcher, settings).review(context)
        await github.comment_on_pull_request(repository, number, PRReviewer.format_markdown(context, result))
        logger.info("PR review posted repository=%s number=%d", repository, number)
    except (GitHubServiceError, ModelDispatchError, PRReviewError, ValidationError, ValueError) as exc:
        logger.error(
            "PR review workflow failed repository=%s number=%d error=%s",
            repository,
            number,
            str(exc),
        )


def _issue_labels(issue: dict[str, Any]) -> list[str]:
    values = issue.get("labels")
    if not isinstance(values, list):
        return []
    labels: list[str] = []
    for value in values:
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            labels.append(value["name"])
    return labels


async def _process_issue(
    payload: dict[str, Any],
    github: GitHubService,
    dispatcher: ModelDispatcher,
) -> None:
    repository = _repository_from_payload(payload)
    issue = _require_dict(payload.get("issue"), "issue")
    number = _number_from_payload(issue)
    try:
        context = IssueContext(
            repository=repository,
            number=number,
            title=str(issue.get("title") or ""),
            body=str(issue.get("body") or ""),
            author=(issue.get("user") or {}).get("login", "unknown")
            if isinstance(issue.get("user"), dict)
            else "unknown",
            existing_labels=_issue_labels(issue),
        )
        result = await IssueTriage(dispatcher).triage(context)
        await github.comment_on_issue(repository, number, result.github_comment())
        try:
            await github.add_issue_labels(repository, number, result.suggested_labels)
        except GitHubServiceError as exc:
            logger.error(
                "Issue labels could not be applied repository=%s number=%d error=%s",
                repository,
                number,
                str(exc),
            )
        logger.info("Issue triage posted repository=%s number=%d", repository, number)
    except (GitHubServiceError, ModelDispatchError, IssueTriageError, ValidationError, ValueError) as exc:
        logger.error(
            "Issue triage workflow failed repository=%s number=%d error=%s",
            repository,
            number,
            str(exc),
        )


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook(request: Request, background_tasks: BackgroundTasks) -> JSONResponse:
    """Authenticate, acknowledge, and enqueue supported GitHub events."""

    settings: Settings = request.app.state.settings
    raw_body = await _read_bounded_body(request, settings.webhook_max_body_bytes)
    signature = request.headers.get("X-Hub-Signature-256")
    if not GitHubService.verify_webhook_signature(
        raw_body,
        signature,
        settings.github_webhook_secret.get_secret_value(),
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Webhook body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Webhook body must be a JSON object")

    event = request.headers.get("X-GitHub-Event", "").strip().lower()
    action = payload.get("action")
    if event == "ping":
        return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ok", "event": "ping"})
    if _is_configured_bot_event(payload, settings):
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ignored", "reason": "configured bot sender"},
        )

    github: GitHubService = request.app.state.github_service
    dispatcher: ModelDispatcher = request.app.state.dispatcher
    tracker: DeliveryTracker = request.app.state.delivery_tracker
    if not github.is_configured and event in {"pull_request", "issues"}:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GitHub API is not configured")

    delivery_id = request.headers.get("X-GitHub-Delivery")
    if event == "pull_request" and action in PR_ACTIONS:
        pull_request = _require_dict(payload.get("pull_request"), "pull_request")
        _repository_from_payload(payload)
        _number_from_payload(pull_request)
        if not await tracker.claim(delivery_id):
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "duplicate", "event": event},
            )
        background_tasks.add_task(_process_pull_request, payload, github, dispatcher, settings)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"status": "queued", "event": event, "action": action},
        )

    if event == "issues" and action in ISSUE_ACTIONS:
        issue = _require_dict(payload.get("issue"), "issue")
        if "pull_request" in issue:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "ignored", "reason": "pull request issue event"},
            )
        _repository_from_payload(payload)
        _number_from_payload(issue)
        if not await tracker.claim(delivery_id):
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "duplicate", "event": event},
            )
        background_tasks.add_task(_process_issue, payload, github, dispatcher)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"status": "queued", "event": event, "action": action},
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"status": "ignored", "event": event or "unknown", "action": action},
    )

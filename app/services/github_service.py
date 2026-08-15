"""GitHub API integration and webhook signature verification."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Callable
from typing import Any

from github import Github
from github.GithubException import GithubException

logger = logging.getLogger(__name__)


class GitHubServiceError(RuntimeError):
    """A safe, application-level representation of a GitHub API failure."""


class GitHubService:
    """Small asynchronous facade over PyGithub's blocking client."""

    def __init__(
        self,
        token: str | None,
        *,
        api_url: str,
        user_agent: str,
    ) -> None:
        self._token = token.strip() if token else None
        self._github: Github | None = None
        if self._token:
            self._github = Github(
                login_or_token=self._token,
                base_url=api_url,
                timeout=30,
                user_agent=user_agent,
                per_page=100,
            )

    @property
    def is_configured(self) -> bool:
        """Whether API calls can be made with a configured GitHub token."""

        return self._github is not None

    @staticmethod
    def verify_webhook_signature(
        payload_body: bytes,
        signature_header: str | None,
        secret: str,
    ) -> bool:
        """Verify GitHub's ``sha256=...`` HMAC header in constant time."""

        if not signature_header or not secret:
            return False
        expected = "sha256=" + hmac.new(
            secret.encode("utf-8"),
            payload_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature_header.strip())

    async def _run(self, operation: Callable[[], Any]) -> Any:
        if self._github is None:
            raise GitHubServiceError("GITHUB_TOKEN is not configured")
        try:
            return await asyncio.to_thread(operation)
        except GithubException as exc:
            status = getattr(exc, "status", "unknown")
            logger.error("GitHub API request failed status=%s", status)
            raise GitHubServiceError(f"GitHub API request failed with status {status}") from exc
        except Exception as exc:
            logger.exception("Unexpected GitHub API client failure")
            raise GitHubServiceError("GitHub API request failed") from exc

    def _repository(self, full_name: str) -> Any:
        if not full_name or "/" not in full_name:
            raise GitHubServiceError("repository must use the owner/name format")
        if self._github is None:
            raise GitHubServiceError("GITHUB_TOKEN is not configured")
        return self._github.get_repo(full_name)

    async def get_pull_request_data(
        self,
        repository: str,
        number: int,
        *,
        max_files: int = 100,
        max_patch_characters: int = 200_000,
    ) -> dict[str, Any]:
        """Fetch bounded PR metadata and patches needed by the reviewer."""

        if max_files <= 0 or max_patch_characters <= 0:
            raise ValueError("PR fetch limits must be positive")

        def operation() -> dict[str, Any]:
            pull = self._repository(repository).get_pull(number)
            files: list[dict[str, Any]] = []
            patch_characters = 0
            diff_truncated = False
            truncation_marker = "\n...[file patch truncated by Maintainer-Copilot]..."
            for changed_file in pull.get_files():
                if len(files) >= max_files:
                    diff_truncated = True
                    break
                patch = changed_file.patch
                if isinstance(patch, str) and patch:
                    remaining = max_patch_characters - patch_characters
                    if remaining <= 0:
                        diff_truncated = True
                        break
                    if len(patch) > remaining:
                        if remaining <= len(truncation_marker):
                            patch = patch[:remaining]
                        else:
                            patch = patch[: remaining - len(truncation_marker)] + truncation_marker
                        diff_truncated = True
                    patch_characters += len(patch)
                files.append(
                    {
                        "filename": changed_file.filename,
                        "status": changed_file.status,
                        "additions": changed_file.additions,
                        "deletions": changed_file.deletions,
                        "changes": changed_file.changes,
                        "patch": patch,
                        "previous_filename": getattr(changed_file, "previous_filename", None),
                    }
                )
                if diff_truncated:
                    break
            return {
                "repository": repository,
                "number": pull.number,
                "title": pull.title or "",
                "body": pull.body or "",
                "author": pull.user.login if pull.user else "unknown",
                "base_ref": pull.base.ref,
                "head_ref": pull.head.ref,
                "files": files,
                "diff_truncated": diff_truncated,
            }

        return await self._run(operation)

    async def comment_on_pull_request(self, repository: str, number: int, body: str) -> None:
        """Post one review comment on a pull request conversation."""

        def operation() -> None:
            self._repository(repository).get_pull(number).create_issue_comment(body)

        await self._run(operation)

    async def comment_on_issue(self, repository: str, number: int, body: str) -> None:
        """Post an issue comment."""

        def operation() -> None:
            self._repository(repository).get_issue(number).create_comment(body)

        await self._run(operation)

    async def add_issue_labels(self, repository: str, number: int, labels: list[str]) -> None:
        """Add normalized labels to an issue while preserving model ordering."""

        normalized: list[str] = []
        seen: set[str] = set()
        for label in labels:
            clean = label.strip()
            key = clean.casefold()
            if clean and key not in seen:
                normalized.append(clean)
                seen.add(key)
        if not normalized:
            return

        def operation() -> None:
            self._repository(repository).get_issue(number).add_to_labels(*normalized)

        await self._run(operation)

    async def aclose(self) -> None:
        """Release the underlying PyGithub HTTP session if supported."""

        if self._github is None:
            return
        close = getattr(self._github, "close", None)
        if callable(close):
            await asyncio.to_thread(close)

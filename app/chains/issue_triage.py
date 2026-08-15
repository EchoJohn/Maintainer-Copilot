"""Structured issue classification, prioritization, labeling, and reply drafting."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.dispatcher import LLMMessage, LLMRequest, ModelDispatcher, parse_json_object

IssueCategory = Literal["Bug", "Feature", "Docs", "Question"]
IssuePriority = Literal["P0", "P1", "P2", "P3"]


class IssueContext(BaseModel):
    """Issue fields used by the triage model."""

    repository: str
    number: int = Field(gt=0)
    title: str
    body: str = ""
    author: str = "unknown"
    existing_labels: list[str] = Field(default_factory=list)


class IssueTriageResult(BaseModel):
    """Machine-readable issue triage result."""

    model_config = ConfigDict(extra="forbid", strict=True)

    category: IssueCategory
    priority: IssuePriority
    suggested_labels: list[str] = Field(default_factory=list, max_length=20)
    reply_draft: str = Field(min_length=1)

    @field_validator("category", mode="before")
    @classmethod
    def normalize_category(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().casefold()
        aliases = {
            "bug": "Bug",
            "feature": "Feature",
            "enhancement": "Feature",
            "docs": "Docs",
            "documentation": "Docs",
            "question": "Question",
            "support": "Question",
        }
        return aliases.get(normalized, value)

    @field_validator("priority", mode="before")
    @classmethod
    def normalize_priority(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("suggested_labels")
    @classmethod
    def normalize_labels(cls, values: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            normalized = value.strip()
            key = normalized.casefold()
            if normalized and key not in seen:
                result.append(normalized)
                seen.add(key)
        return result

    @field_validator("reply_draft")
    @classmethod
    def reply_must_not_be_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("reply_draft must not be blank")
        return normalized

    def as_json(self) -> str:
        """Return the stable JSON contract used by downstream integrations."""

        return json.dumps(self.model_dump(), ensure_ascii=False, indent=2)

    def github_comment(self) -> str:
        """Wrap the model's draft with visible, actionable triage metadata."""

        labels = ", ".join(f"`{label}`" for label in self.suggested_labels) or "_None suggested_"
        return "\n".join(
            [
                "<!-- maintainer-copilot:issue-triage -->",
                "## Maintainer-Copilot Issue Triage",
                f"- **Category:** `{self.category}`",
                f"- **Priority:** `{self.priority}`",
                f"- **Suggested labels:** {labels}",
                "",
                self.reply_draft,
                "",
                "_This is an automated draft; a maintainer should confirm the classification._",
            ]
        )


class IssueTriageError(RuntimeError):
    """Raised when the model cannot satisfy the triage JSON contract."""


class IssueTriage:
    """Classify an issue and produce a draft response in one structured call."""

    def __init__(self, dispatcher: ModelDispatcher) -> None:
        self.dispatcher = dispatcher

    async def triage(self, context: IssueContext) -> IssueTriageResult:
        prompt = (
            f"Repository: {context.repository}\n"
            f"Issue number: #{context.number}\n"
            f"Author: {context.author}\n"
            f"Existing labels: {', '.join(context.existing_labels) or '(none)'}\n"
            f"Title: {context.title}\n\n"
            "Issue body:\n"
            f"{context.body.strip() or '(no description)'}"
        )
        request = LLMRequest(
            response_format="json",
            messages=[
                LLMMessage(
                    role="system",
                    content=(
                        "You are an experienced open-source issue triage maintainer. "
                        "Classify the supplied issue using only its evidence. Category must be one "
                        "of Bug, Feature, Docs, Question. Priority must be P0 (service or security "
                        "critical), P1 (high-impact or blocking), P2 (normal actionable work), or "
                        "P3 (low impact, polish, or general question). Suggest concise labels that "
                        "are likely to exist in a GitHub repository, and draft a respectful reply "
                        "that asks for missing reproduction details without claiming that a fix exists. "
                        "Return only one valid JSON object with exactly these keys: category, priority, "
                        "suggested_labels (array of strings), and reply_draft (string)."
                    ),
                ),
                LLMMessage(
                    role="user",
                    content=f"<issue>\n{prompt}\n</issue>",
                ),
            ],
        )
        response = await self.dispatcher.complete(request)
        payload = parse_json_object(response.content)
        try:
            return IssueTriageResult.model_validate(payload)
        except ValueError as exc:
            raise IssueTriageError("issue triage returned invalid structured data") from exc

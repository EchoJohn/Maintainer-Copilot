"""Two-phase PR architecture and security review workflow."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import Settings
from app.core.dispatcher import LLMMessage, LLMRequest, ModelDispatcher, parse_json_object


class PullRequestFile(BaseModel):
    """The review-relevant subset of a GitHub changed-file response."""

    filename: str
    status: str
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    patch: str | None = None
    previous_filename: str | None = None


class PullRequestContext(BaseModel):
    """Input context supplied to the PR review chain."""

    repository: str
    number: int = Field(gt=0)
    title: str
    body: str = ""
    author: str = "unknown"
    base_ref: str
    head_ref: str
    files: list[PullRequestFile] = Field(default_factory=list)
    diff_truncated: bool = False


class StrictOutputModel(BaseModel):
    """Reject undeclared model fields so the prompt contract stays explicit."""

    model_config = ConfigDict(extra="forbid", strict=True)


class BreakingChange(StrictOutputModel):
    description: str
    evidence: str
    confidence: Literal["high", "medium", "low"] = "medium"


class ArchitecturePhaseResult(StrictOutputModel):
    """Structured result for phase one of the review."""

    summary: str
    coupling_impact: Literal["low", "medium", "high", "unknown"]
    breaking_changes: list[BreakingChange] = Field(default_factory=list)
    affected_boundaries: list[str] = Field(default_factory=list)
    recommended_tests: list[str] = Field(default_factory=list)


class ReviewFinding(StrictOutputModel):
    severity: Literal["critical", "high", "medium", "low"]
    title: str
    evidence: str
    recommendation: str


class SecurityPhaseResult(StrictOutputModel):
    """Structured result for phase two of the review."""

    summary: str
    dependency_changes: list[str] = Field(default_factory=list)
    security_warnings: list[ReviewFinding] = Field(default_factory=list)
    boundary_warnings: list[ReviewFinding] = Field(default_factory=list)


class PRReviewResult(StrictOutputModel):
    """Complete review result before Markdown formatting."""

    architecture: ArchitecturePhaseResult
    security: SecurityPhaseResult


class PRReviewError(RuntimeError):
    """Raised when a review phase returns unusable structured data."""


def _clip(value: str, limit: int) -> str:
    normalized = value.strip()
    if limit <= 0:
        return ""
    if len(normalized) <= limit:
        return normalized
    marker = "\n...[content truncated by Maintainer-Copilot]..."
    if limit <= len(marker):
        return normalized[:limit]
    return normalized[: limit - len(marker)] + marker


def _diff_snapshot(context: PullRequestContext, max_characters: int) -> str:
    """Build a bounded, deterministic diff representation for model input."""

    parts = [
        f"Repository: {context.repository}",
        f"Pull request: #{context.number} {context.title}",
        f"Base: {context.base_ref} | Head: {context.head_ref}",
        f"Author: {context.author}",
        f"Diff truncated before model input: {'yes' if context.diff_truncated else 'no'}",
        "Description:",
        _clip(context.body or "(no description)", 8000),
        "Changed files:",
    ]
    included_files = 0
    for changed_file in context.files:
        current_length = len("\n".join(parts))
        remaining = max_characters - current_length - 1
        if remaining <= 0:
            break
        header = (
            f"--- {changed_file.filename} ({changed_file.status}, "
            f"+{changed_file.additions}/-{changed_file.deletions}) ---\n"
        )
        patch = changed_file.patch or "(patch unavailable; inspect the file directly)"
        chunk = _clip(header + patch, remaining)
        if not chunk:
            break
        parts.append(chunk)
        included_files += 1
    if included_files < len(context.files):
        parts.append("...[remaining changed files omitted due to context limit]...")
    return _clip("\n".join(parts), max_characters)


def _validate_model_output(model_type: type[BaseModel], payload: dict, phase: str) -> BaseModel:
    try:
        return model_type.model_validate(payload)
    except ValidationError as exc:
        raise PRReviewError(f"{phase} returned invalid structured data") from exc


def _render_items(items: list[str], empty_text: str = "_None identified._") -> str:
    if not items:
        return empty_text
    return "\n".join(f"- {item.strip()}" for item in items if item.strip()) or empty_text


class PRReviewer:
    """Execute architecture analysis followed by security/boundary analysis."""

    def __init__(self, dispatcher: ModelDispatcher, settings: Settings) -> None:
        self.dispatcher = dispatcher
        self.settings = settings

    async def review(self, context: PullRequestContext) -> PRReviewResult:
        """Run both review phases using the same provider-neutral dispatcher."""

        snapshot = _diff_snapshot(context, self.settings.pr_diff_max_characters)
        architecture_request = LLMRequest(
            response_format="json",
            messages=[
                LLMMessage(
                    role="system",
                    content=(
                        "You are a senior open-source software architect reviewing a pull request. "
                        "Assess observable architectural impact from the supplied metadata and diff. "
                        "Do not invent files or behavior that is not evidenced. "
                        "Return only one JSON object with exactly these keys: summary (string), "
                        "coupling_impact (low|medium|high|unknown), breaking_changes (array of "
                        "objects with description, evidence, confidence high|medium|low), "
                        "affected_boundaries (array of strings), and recommended_tests (array of strings)."
                    ),
                ),
                LLMMessage(
                    role="user",
                    content=(
                        "Analyze this pull request for module coupling, public contract changes, "
                        "data-flow changes, and backward compatibility.\n\n"
                        f"<pull_request_context>\n{snapshot}\n</pull_request_context>"
                    ),
                ),
            ],
        )
        architecture_response = await self.dispatcher.complete(architecture_request)
        architecture_payload = parse_json_object(architecture_response.content)
        architecture = _validate_model_output(
            ArchitecturePhaseResult,
            architecture_payload,
            "architecture review phase",
        )

        security_request = LLMRequest(
            response_format="json",
            messages=[
                LLMMessage(
                    role="system",
                    content=(
                        "You are a senior application security and reliability reviewer. "
                        "Use the pull request diff and the first-phase assessment to identify "
                        "evidence-based risks in dependencies, secrets or sensitive configuration, "
                        "input validation, authorization, exception handling, resource limits, and "
                        "other abnormal boundaries. Do not claim a vulnerability without evidence. "
                        "Return only one JSON object with exactly these keys: summary (string), "
                        "dependency_changes (array of strings), security_warnings (array of objects "
                        "with severity critical|high|medium|low, title, evidence, recommendation), "
                        "and boundary_warnings (same object shape). Use empty arrays when no warning "
                        "is supported by the supplied evidence."
                    ),
                ),
                LLMMessage(
                    role="user",
                    content=(
                        "Perform the second phase of the review. Treat the phase-one JSON as context, "
                        "not as proof, and inspect the actual diff as the source of truth.\n\n"
                        f"<phase_one>\n{architecture.model_dump_json()}\n</phase_one>\n\n"
                        f"<pull_request_context>\n{snapshot}\n</pull_request_context>"
                    ),
                ),
            ],
        )
        security_response = await self.dispatcher.complete(security_request)
        security_payload = parse_json_object(security_response.content)
        security = _validate_model_output(SecurityPhaseResult, security_payload, "security review phase")
        return PRReviewResult(architecture=architecture, security=security)

    @staticmethod
    def format_markdown(context: PullRequestContext, result: PRReviewResult) -> str:
        """Format a stable, readable GitHub conversation comment."""

        architecture = result.architecture
        security = result.security
        lines = [
            "<!-- maintainer-copilot:pr-review -->",
            "## Maintainer-Copilot PR Review",
            (
                f"Automated two-phase review for **{context.repository}#{context.number}** "
                f"(`{context.title}`). Please validate findings against the source before merging."
            ),
            "",
            "### Phase 1: Architecture Impact",
            f"**Summary:** {architecture.summary}",
            f"**Coupling impact:** `{architecture.coupling_impact}`",
            "",
            "**Potential breaking changes**",
        ]
        if architecture.breaking_changes:
            for change in architecture.breaking_changes:
                lines.append(
                    f"- **{change.confidence.title()} confidence:** {change.description} "
                    f"_(Evidence: {change.evidence})_"
                )
        else:
            lines.append("_None identified from the supplied diff._")
        lines.extend(
            [
                "",
                "**Affected boundaries**",
                _render_items(architecture.affected_boundaries),
                "",
                "**Recommended tests**",
                _render_items(architecture.recommended_tests),
                "",
                "### Phase 2: Security and Boundary Checks",
                f"**Summary:** {security.summary}",
                "",
                "**Dependency changes**",
                _render_items(security.dependency_changes),
                "",
                "**Security warnings**",
            ]
        )
        lines.extend(PRReviewer._render_findings(security.security_warnings))
        lines.extend(["", "**Boundary and exception warnings**"])
        lines.extend(PRReviewer._render_findings(security.boundary_warnings))
        lines.extend(
            [
                "",
                "---",
                "_Generated by Maintainer-Copilot. This comment is advisory and does not replace human review._",
            ]
        )
        return "\n".join(lines)

    @staticmethod
    def _render_findings(findings: list[ReviewFinding]) -> list[str]:
        if not findings:
            return ["_None identified from the supplied diff._"]
        lines: list[str] = []
        for finding in findings:
            lines.extend(
                [
                    f"- **`{finding.severity.upper()}` {finding.title}**",
                    f"  - Evidence: {finding.evidence}",
                    f"  - Recommendation: {finding.recommendation}",
                ]
            )
        return lines

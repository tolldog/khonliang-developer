"""Review admission for Developer readiness and merge, using GitHub's formal reviews."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

import yaml
from khonliang_reviewer.review_integrity import (
    AuthorTrailer, ReviewReceiptV1, evaluate, extract_author_trailers, lineage_digest, load_policy,
)

from developer.config import ReviewGateConfig
from developer.github_client import GithubClient, GithubClientError

logger = logging.getLogger(__name__)
_UNKNOWN_LINEAGE = AuthorTrailer("unknown", "reviewer/1")
_COPILOT_REVIEWER = "copilot-pull-request-reviewer"
_NATIVE_REVIEWER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_RECEIPT_TAG = "khonliang-review-receipt"


@dataclass(frozen=True)
class ReviewAdmission:
    mode: str
    reasons: tuple[str, ...]
    head_sha: str
    base_sha: str
    receipt_id: int | None = None
    author_trailers: frozenset[AuthorTrailer] = frozenset()

    @property
    def admitted(self) -> bool:
        return not self.reasons

    def to_dict(self) -> dict:
        return {
            "admitted": self.admitted,
            "reasons": list(self.reasons),
            "mode": self.mode,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "receipt_id": self.receipt_id,
        }


async def evaluate_pr_admission(
    gh: GithubClient, repo: str, pr_number: int, pr: dict,
    config: ReviewGateConfig | None = None,
) -> ReviewAdmission:
    """Only current-head formal votes count; only an App receipt can admit."""
    config = config if config is not None else ReviewGateConfig()
    mode = config.mode_for(repo)
    head_sha, base_sha = pr.get("head_sha") or "", pr.get("base_sha") or ""
    if pr.get("merged") or pr.get("state") == "closed":
        return ReviewAdmission(mode, ("not_open",), head_sha, base_sha)

    reasons: set[str] = set()
    policy = None
    if config.policy_path is not None:
        try:
            with config.policy_path.open(encoding="utf-8") as stream:
                policy = load_policy(yaml.safe_load(stream))
            if policy.mode != "different_vendor":
                raise ValueError("Developer requires different_vendor policy")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            policy = None
            logger.warning("Could not load review policy: %s", exc)
    if policy is None:
        reasons.add("policy_unavailable")

    async def evidence(fetch, reason, fallback):
        try:
            return await fetch
        except GithubClientError as exc:
            logger.warning("Review evidence unavailable for %s#%s: %s", repo, pr_number, exc)
            reasons.add(reason)
            return fallback

    reviews, (merge_base_sha, messages) = await asyncio.gather(
        evidence(gh.list_pr_reviews(repo, pr_number), "reviews_unavailable", []),
        evidence(gh.compare_commit_messages(repo, base_sha, head_sha), "need_lineage", ("", {})),
    )
    manifest = {}
    trailers: set[AuthorTrailer] = set()
    for sha, message in messages.items():
        try:
            entries = extract_author_trailers(message)
        except (TypeError, ValueError):
            entries = ()
        manifest[sha] = entries or (_UNKNOWN_LINEAGE,)
        trailers.update(manifest[sha])
    author_trailers = frozenset(trailers or (_UNKNOWN_LINEAGE,))
    # No attestation verifier is configured; a trailer alone cannot prove a human author.
    authors = {_UNKNOWN_LINEAGE if entry.kind == "human" else entry for entry in author_trailers}
    if any(
        entry.kind == "unknown" or (policy is not None and policy.resolve(entry.model) is None)
        for entry in authors
    ):
        reasons.add("need_lineage")
    digest = lineage_digest(manifest) if manifest else None

    repo_id = pr.get("repo_id")
    author = (pr.get("author") or "").casefold()
    if type(repo_id) is not int or repo_id <= 0 or not author or author == "unknown":
        reasons.add("need_identity")
    author_id = pr.get("author_id")
    receipt_reasons: set[str] = set()
    latest: dict[int, tuple[datetime, int, str]] = {}
    for review in reviews:
        login = review.reviewer.casefold()
        account_id = review.reviewer_id
        bot_name = login.removesuffix("[bot]")
        if (
            not login or login == "unknown" or type(account_id) is not int or account_id <= 0
            or account_id == author_id or login == author or bot_name in config.authoring_bots
        ):
            continue
        trusted = config.receipt_issuers.get(login) == account_id and review.reviewer_type == "Bot"
        copilot = review.reviewer_type == "Bot" and bot_name == _COPILOT_REVIEWER
        native = (
            review.reviewer_type == "User" and not login.endswith("[bot]")
            and review.author_association in _NATIVE_REVIEWER_ASSOCIATIONS
        )
        if not (trusted or copilot or native):
            continue
        state = review.state.upper()
        has_receipt = trusted and state == "COMMENTED" and _RECEIPT_TAG in review.body
        if not (head_sha and review.commit_id == head_sha):
            if has_receipt:
                receipt_reasons.add("stale_receipt")
            continue
        if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"} and not has_receipt:
            continue
        try:
            submitted = datetime.fromisoformat(review.submitted_at or "")
            if submitted.utcoffset() is None or type(review.id) is not int or review.id <= 0:
                raise ValueError("undated or unidentified formal review")
        except (TypeError, ValueError):
            reasons.add("reviews_unavailable")
            continue

        if has_receipt:
            try:
                receipt = ReviewReceiptV1.from_block(review.body)
            except ValueError:
                receipt_reasons.add("invalid_receipt")
                continue
            if (receipt.repo_id, receipt.pr_number, receipt.head_sha, receipt.base_sha) != (
                repo_id, pr_number, head_sha, base_sha,
            ) or receipt.merge_base_sha != merge_base_sha or receipt.author_lineage_digest != digest:
                receipt_reasons.add("stale_receipt")
                continue
            if policy is None or receipt.policy_id != policy.policy_id:
                receipt_reasons.add("policy_mismatch")
                continue
            if receipt.disposition == "approved":
                if not receipt.coverage.complete or receipt.coverage.truncated or not receipt.coverage.expected_units:
                    receipt_reasons.add("incomplete_receipt")
                    continue
                state = "RECEIPT_APPROVED"
                if not evaluate(authors, (model.model_id for model in receipt.reviewer_models), policy).independent:
                    # A newer valid but non-independent verdict cannot leave an older
                    # receipt from the same reviewer in force.
                    state = "NOT_INDEPENDENT"
            elif receipt.disposition == "changes_requested":
                state = "CHANGES_REQUESTED"
            else:
                receipt_reasons.add("incomplete_receipt")
                continue

        order = (submitted, review.id)
        if account_id not in latest or order > latest[account_id][:2]:
            latest[account_id] = (*order, state)

    approvals = []
    for submitted, review_id, state in latest.values():
        if state == "CHANGES_REQUESTED":
            reasons.add("changes_requested")
        elif state == "RECEIPT_APPROVED":
            approvals.append((submitted, review_id))
        elif state == "NOT_INDEPENDENT":
            receipt_reasons.add("not_independent")
    if not approvals:
        reasons.add("need_receipt")
        reasons.update(receipt_reasons)
    return ReviewAdmission(
        mode, tuple(sorted(reasons)), head_sha, base_sha, max(approvals)[1] if approvals else None,
        author_trailers=author_trailers,
    )

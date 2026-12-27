"""Round-scoped PR review helpers (fr_khonliang-developer_c153a481).

The push -> re-review -> address -> push loop needs three mechanical
reads that sessions kept hand-rolling against raw GitHub endpoints:

- :func:`fetch_new_pr_comments` -- only the latest round's reviews and
  inline comments (scoped by commit or timestamp), not full history.
- :func:`detect_saturation` -- is the review on the current head clean,
  still missing, or carrying open findings?
- :func:`wait_for_pr_review_event` -- block (sleeping between polls,
  never spinning) until a fresh review lands on a given head SHA.

All three take a :class:`developer.github_client.GithubClient` (githubkit,
no ``gh`` subprocess) or any object with the same async methods.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from developer.github_client import GithubReview, GithubReviewComment

SATURATION_CLEAN = "clean"
SATURATION_NO_REVIEW = "no_review"
SATURATION_OPEN_FINDINGS = "open_findings"


def _ts(value: Any) -> Optional[datetime]:
    """Parse an ISO8601 string / datetime to an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class PrReviewRound:
    """Reviews + inline comments belonging to one scoped window."""

    reviews: list[GithubReview] = field(default_factory=list)
    comments: list[GithubReviewComment] = field(default_factory=list)


async def fetch_new_pr_comments(
    client: Any,
    repo: str,
    pr_number: int,
    *,
    since_commit: Optional[str] = None,
    since_ts: Any = None,
) -> PrReviewRound:
    """Return reviews and inline comments from the scoped round only.

    Exactly one scope is required:

    - ``since_commit``: reviews submitted against that commit SHA, their
      inline comments, and standalone thread replies (no review id)
      anchored to that commit and posted at or after the earliest of
      those reviews.
    - ``since_ts``: reviews submitted and comments created strictly after
      the timestamp (ISO8601 string or datetime).
    """
    if (since_commit is None) == (since_ts is None):
        raise ValueError("pass exactly one of since_commit or since_ts")

    reviews = await client.list_pr_reviews(repo, pr_number)
    comments = await client.list_pr_review_comments(repo, pr_number)

    if since_commit is not None:
        picked = [r for r in reviews if r.commit_id == since_commit]
        starts = [t for t in (_ts(r.submitted_at) for r in picked) if t]
        window_start = min(starts) if starts else None
        review_ids = {r.id for r in picked}
        picked_comments = [
            c for c in comments
            if c.pull_request_review_id in review_ids
            or (
                c.pull_request_review_id is None
                and c.commit_id == since_commit
                and window_start is not None
                and (_ts(c.created_at) or window_start) >= window_start
            )
        ]
        return PrReviewRound(reviews=picked, comments=picked_comments)

    cutoff = _ts(since_ts)
    return PrReviewRound(
        reviews=[
            r for r in reviews
            if (t := _ts(r.submitted_at)) is not None and t > cutoff
        ],
        comments=[
            c for c in comments
            if (t := _ts(c.created_at)) is not None and t > cutoff
        ],
    )


@dataclass
class SaturationResult:
    status: str                      # clean | no_review | open_findings
    head_sha: str
    review: Optional[GithubReview] = None   # most recent review on head
    findings: list[GithubReviewComment] = field(default_factory=list)
    # Each reviewer's latest review on head, oldest first.
    reviews: list[GithubReview] = field(default_factory=list)


async def detect_saturation(
    client: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: Optional[str] = None,
) -> SaturationResult:
    """Classify the review state of the current head, per reviewer.

    Only each reviewer's latest APPROVED, CHANGES_REQUESTED, or DISMISSED
    review determines whether they block across pushes. CHANGES_REQUESTED
    blocks; APPROVED and DISMISSED clear the block without reviving older
    decisions. COMMENTED reviews do not change the formal decision.

    - ``open_findings``: some reviewer has an outstanding change request,
      or their latest review on ``head_sha`` has inline comments.
    - ``no_review``: no submitted review targets ``head_sha`` yet and
      no change request is outstanding.
    - ``clean``: there is a review on head and neither condition for
      ``open_findings`` holds.

    ``findings`` holds inline comments from each reviewer's latest review
    on head, excluding dismissed reviews. Review bodies are not parsed.
    ``head_sha`` defaults to the PR's current head from ``get_pr``.
    """
    if head_sha is None:
        head_sha = (await client.get_pr(repo, pr_number))["head_sha"]
    ordered = sorted(
        await client.list_pr_reviews(repo, pr_number),
        key=lambda r: (_ts(r.submitted_at) or datetime.min.replace(tzinfo=timezone.utc), r.id),
    )
    change_requesters: set[str] = set()
    per_reviewer: dict[str, GithubReview] = {}
    for r in ordered:
        if r.state == "CHANGES_REQUESTED":
            change_requesters.add(r.reviewer)
        elif r.state in ("APPROVED", "DISMISSED"):
            change_requesters.discard(r.reviewer)

        if r.commit_id == head_sha:
            per_reviewer.pop(r.reviewer, None)  # re-insert keeps oldest-first order
            per_reviewer[r.reviewer] = r

    latest_reviews = list(per_reviewer.values())
    latest_ids = {r.id for r in latest_reviews if r.state != "DISMISSED"}
    findings = []
    if latest_ids:
        findings = [
            c for c in await client.list_pr_review_comments(repo, pr_number)
            if c.pull_request_review_id in latest_ids
        ]
    if findings or change_requesters:
        status = SATURATION_OPEN_FINDINGS
    elif not latest_reviews:
        status = SATURATION_NO_REVIEW
    else:
        status = SATURATION_CLEAN
    return SaturationResult(
        status=status, head_sha=head_sha,
        review=latest_reviews[-1] if latest_reviews else None,
        findings=findings, reviews=latest_reviews,
    )


async def wait_for_pr_review_event(
    client: Any,
    repo: str,
    pr_number: int,
    head_sha: str,
    timeout: float,
    *,
    poll_interval: float = 30.0,
    ignore_review_ids: Optional[set[int]] = None,
) -> Optional[GithubReview]:
    """Wait until a review lands on ``head_sha``; ``None`` on timeout.

    Reviews already on ``head_sha`` when the wait starts count as stale
    unless the caller passes ``ignore_review_ids`` explicitly (then only
    those ids are skipped). Polls with ``asyncio.sleep(poll_interval)``
    between reads. ``timeout`` bounds the whole wait, API calls included.
    """
    if poll_interval <= 0:
        raise ValueError("poll_interval must be > 0")
    try:
        async with asyncio.timeout(max(timeout, 0.0)):
            seen = ignore_review_ids
            while True:
                on_head = [
                    r for r in await client.list_pr_reviews(repo, pr_number)
                    if r.commit_id == head_sha
                ]
                if seen is None:
                    seen = {r.id for r in on_head}
                else:
                    fresh = [r for r in on_head if r.id not in seen]
                    if fresh:
                        return fresh[-1]
                await asyncio.sleep(poll_interval)
    except TimeoutError:
        return None

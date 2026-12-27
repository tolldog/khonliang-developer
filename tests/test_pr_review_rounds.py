"""Tests for developer.pr_review_rounds (fr_khonliang-developer_c153a481)."""

from __future__ import annotations

import asyncio

import pytest

from developer.github_client import GithubReview, GithubReviewComment
from developer.pr_review_rounds import (
    SATURATION_CLEAN,
    SATURATION_NO_REVIEW,
    SATURATION_OPEN_FINDINGS,
    detect_saturation,
    fetch_new_pr_comments,
    wait_for_pr_review_event,
)

REPO = "o/r"


def _review(rid, sha, at, state="COMMENTED", body="",
            reviewer="copilot-pull-request-reviewer[bot]"):
    return GithubReview(
        id=rid, pr_number=1, repo=REPO, reviewer=reviewer,
        state=state, body=body, submitted_at=at, commit_id=sha,
    )


def _comment(cid, review_id, at, sha="x"):
    return GithubReviewComment(
        id=cid, pr_number=1, repo=REPO, reviewer="bot", path="a.py", line=1,
        body="fix", created_at=at, pull_request_review_id=review_id, commit_id=sha,
    )


class FakeClient:
    def __init__(self, reviews, comments=(), head="h2", review_batches=None):
        self.reviews = list(reviews)
        self.comments = list(comments)
        self.head = head
        self.review_batches = review_batches
        self.review_calls = 0

    async def list_pr_reviews(self, repo, pr):
        self.review_calls += 1
        if self.review_batches:
            idx = min(self.review_calls - 1, len(self.review_batches) - 1)
            return list(self.review_batches[idx])
        return list(self.reviews)

    async def list_pr_review_comments(self, repo, pr):
        return list(self.comments)

    async def get_pr(self, repo, pr):
        return {"head_sha": self.head}


HISTORY_REVIEWS = [
    _review(1, "h1", "2026-05-30T10:00:00Z"),
    _review(2, "h2", "2026-05-30T11:00:00Z"),
]
HISTORY_COMMENTS = [
    _comment(10, 1, "2026-05-30T10:00:00Z"),
    _comment(20, 2, "2026-05-30T11:00:00Z"),
    _comment(21, None, "2026-05-30T11:05:00Z", sha="h2"),  # reply in round 2
    _comment(11, None, "2026-05-30T10:30:00Z", sha="h1"),  # reply in round 1
]


def test_fetch_by_commit_excludes_later_replies_on_other_commits():
    comments = HISTORY_COMMENTS + [_comment(31, None, "2026-05-30T13:00:00Z", sha="h3")]
    c = FakeClient(HISTORY_REVIEWS, comments)
    r = asyncio.run(fetch_new_pr_comments(c, REPO, 1, since_commit="h2"))
    assert sorted(x.id for x in r.comments) == [20, 21]


def test_wait_timeout_bounds_slow_api_call():
    class Slow(FakeClient):
        async def list_pr_reviews(self, repo, pr):
            await asyncio.sleep(5)
            return []

    got = asyncio.run(asyncio.wait_for(
        wait_for_pr_review_event(Slow([]), REPO, 1, "h2", 0.05), timeout=1,
    ))
    assert got is None


def test_fetch_by_commit_is_round_scoped():
    c = FakeClient(HISTORY_REVIEWS, HISTORY_COMMENTS)
    r = asyncio.run(fetch_new_pr_comments(c, REPO, 1, since_commit="h2"))
    assert [x.id for x in r.reviews] == [2]
    assert sorted(x.id for x in r.comments) == [20, 21]


def test_fetch_by_timestamp_excludes_older():
    c = FakeClient(HISTORY_REVIEWS, HISTORY_COMMENTS)
    r = asyncio.run(fetch_new_pr_comments(
        c, REPO, 1, since_ts="2026-05-30T10:30:00+00:00",
    ))
    assert [x.id for x in r.reviews] == [2]
    assert sorted(x.id for x in r.comments) == [20, 21]


@pytest.mark.parametrize("kw", [{}, {"since_commit": "h", "since_ts": "2026-01-01T00:00:00Z"}])
def test_fetch_requires_exactly_one_scope(kw):
    with pytest.raises(ValueError):
        asyncio.run(fetch_new_pr_comments(FakeClient([]), REPO, 1, **kw))


def test_saturation_no_review_on_head_despite_older_reviews():
    c = FakeClient([_review(1, "h1", "2026-05-30T10:00:00Z")], head="h2")
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_NO_REVIEW
    assert res.head_sha == "h2"


def test_saturation_open_findings():
    c = FakeClient(HISTORY_REVIEWS, HISTORY_COMMENTS, head="h2")
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_OPEN_FINDINGS
    assert [f.id for f in res.findings] == [20]


def test_saturation_other_reviewer_clean_does_not_mask_changes_requested():
    c = FakeClient([
        _review(3, "h2", "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED", reviewer="a"),
        _review(4, "h2", "2026-05-30T12:30:00Z", state="APPROVED", reviewer="b"),
    ])
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_OPEN_FINDINGS
    assert [r.id for r in res.reviews] == [3, 4]


def test_saturation_other_reviewer_clean_keeps_inline_findings():
    c = FakeClient(
        [
            _review(3, "h2", "2026-05-30T12:00:00Z", reviewer="a"),
            _review(4, "h2", "2026-05-30T12:30:00Z", reviewer="b"),
        ],
        [_comment(30, 3, "2026-05-30T12:00:00Z", sha="h2")],
    )
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_OPEN_FINDINGS
    assert [f.id for f in res.findings] == [30]


@pytest.mark.parametrize("inline", [False, True])
def test_saturation_same_reviewer_comment_does_not_clear_changes_requested(inline):
    c = FakeClient(
        [
            _review(3, "h2", "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED", reviewer="a"),
            _review(4, "h2", "2026-05-30T12:30:00Z", reviewer="a"),
        ],
        [_comment(40, 4, "2026-05-30T12:30:00Z", sha="h2")] if inline else [],
    )
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_OPEN_FINDINGS
    assert [f.id for f in res.findings] == ([40] if inline else [])


@pytest.mark.parametrize("request_head", ["h1", "h2"])
def test_saturation_same_reviewer_approval_supersedes_changes_requested(request_head):
    c = FakeClient([
        _review(3, request_head, "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED", reviewer="a"),
        _review(4, "h2", "2026-05-30T12:30:00Z", state="APPROVED", reviewer="a"),
    ])
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_CLEAN
    assert res.review.id == 4 and [r.id for r in res.reviews] == [4]


def test_saturation_dismissing_change_request_clears_it():
    request = _review(
        3, "h2", "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED", reviewer="a",
    )
    c = FakeClient([request], [_comment(30, 3, "2026-05-30T12:00:00Z", sha="h2")])
    assert asyncio.run(detect_saturation(c, REPO, 1)).status == SATURATION_OPEN_FINDINGS

    # GitHub updates the existing review's state when it is dismissed.
    request.state = "DISMISSED"
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_CLEAN
    assert res.findings == []


@pytest.mark.parametrize(
    ("latest_state", "status_before_dismissal"),
    [("CHANGES_REQUESTED", SATURATION_OPEN_FINDINGS), ("APPROVED", SATURATION_CLEAN)],
)
def test_saturation_dismissed_latest_review_does_not_revive_older_request(
    latest_state, status_before_dismissal,
):
    latest = _review(4, "h2", "2026-05-30T12:30:00Z", state=latest_state, reviewer="a")
    c = FakeClient([
        _review(3, "h1", "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED", reviewer="a"),
        latest,
    ])
    assert asyncio.run(detect_saturation(c, REPO, 1)).status == status_before_dismissal

    latest.state = "DISMISSED"
    assert asyncio.run(detect_saturation(c, REPO, 1)).status == SATURATION_CLEAN


def test_saturation_push_does_not_clear_changes_requested():
    c = FakeClient([
        _review(3, "h1", "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED", reviewer="a"),
    ])
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_OPEN_FINDINGS
    assert res.review is None


def test_saturation_commented_body_only_is_clean():
    c = FakeClient([_review(3, "h2", "2026-05-30T12:00:00Z", body="please fix X")])
    assert asyncio.run(detect_saturation(c, REPO, 1)).status == SATURATION_CLEAN


def test_saturation_changes_requested_without_inline_is_open():
    c = FakeClient([_review(3, "h2", "2026-05-30T12:00:00Z", state="CHANGES_REQUESTED")])
    assert asyncio.run(detect_saturation(c, REPO, 1)).status == SATURATION_OPEN_FINDINGS


def test_saturation_clean_when_latest_pass_on_head_has_no_comments():
    reviews = HISTORY_REVIEWS + [
        _review(3, "h2", "2026-05-30T12:00:00Z",
                body="Copilot reviewed 2 files and generated no new comments."),
    ]
    c = FakeClient(reviews, HISTORY_COMMENTS, head="h2")
    res = asyncio.run(detect_saturation(c, REPO, 1))
    assert res.status == SATURATION_CLEAN
    assert res.review.id == 3


def test_wait_returns_new_review_and_ignores_preexisting(monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("developer.pr_review_rounds.asyncio.sleep", fake_sleep)
    old = _review(1, "h2", "2026-05-30T10:00:00Z")
    new = _review(2, "h2", "2026-05-30T11:00:00Z")
    c = FakeClient([], review_batches=[[old], [old], [old, new]])
    got = asyncio.run(wait_for_pr_review_event(c, REPO, 1, "h2", 100, poll_interval=5))
    assert got.id == 2
    assert sleeps == [5, 5]


def test_wait_ignores_reviews_on_other_commits_and_times_out():
    c = FakeClient([], review_batches=[[], [_review(9, "other", "2026-05-30T10:00:00Z")]])
    got = asyncio.run(wait_for_pr_review_event(c, REPO, 1, "h2", 0.05, poll_interval=0.01))
    assert got is None
    # Sleeps between polls: bounded call count, not a spin loop.
    assert c.review_calls <= 10


def test_wait_with_explicit_ignore_set_returns_on_first_poll():
    c = FakeClient([_review(4, "h2", "2026-05-30T10:00:00Z")])
    got = asyncio.run(wait_for_pr_review_event(
        c, REPO, 1, "h2", 10, ignore_review_ids=set(),
    ))
    assert got.id == 4 and c.review_calls == 1

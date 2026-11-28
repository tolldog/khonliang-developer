"""Tests for developer.pr_review_loop (fr_developer_35fe69af).

Uses a real GitClient against a temp git repo (matching test_agent.py's
git_repo fixture pattern) with git.cmd.Git.push monkeypatched (no real
remote), and fake GithubClient-shaped objects injected via the
``github_client=`` param so no network / real GitHub call ever happens.
"""

from __future__ import annotations

import subprocess as _sub

import pytest

from developer.pr_review_loop import (
    PrReviewLoopError,
    maybe_update_pr,
    merge_pr_and_sync,
    parse_owner_repo_from_origin,
    parse_pr_url,
)


# -- parse helpers --


def test_parse_owner_repo_from_origin_ssh():
    assert parse_owner_repo_from_origin(
        "git@github.com:tolldog/khonliang-developer.git"
    ) == "tolldog/khonliang-developer"


def test_parse_owner_repo_from_origin_https():
    assert parse_owner_repo_from_origin(
        "https://github.com/tolldog/khonliang-developer.git"
    ) == "tolldog/khonliang-developer"


def test_parse_owner_repo_from_origin_https_no_dotgit():
    assert parse_owner_repo_from_origin(
        "https://github.com/tolldog/khonliang-developer"
    ) == "tolldog/khonliang-developer"


def test_parse_owner_repo_from_origin_https_with_token_userinfo():
    """Codex R2 on PR #88: token-authenticated HTTPS remotes (CI, PAT
    clones) commonly embed userinfo before the host — must not fail to
    parse just because the previous regex only matched bare
    ``https://github.com/...``.
    """
    assert parse_owner_repo_from_origin(
        "https://x-access-token:ghp_abc123@github.com/tolldog/khonliang-developer.git"
    ) == "tolldog/khonliang-developer"


def test_parse_owner_repo_from_origin_https_with_bare_username():
    assert parse_owner_repo_from_origin(
        "https://tolldog@github.com/tolldog/khonliang-developer.git"
    ) == "tolldog/khonliang-developer"


def test_parse_owner_repo_from_origin_ssh_url_form():
    """Codex R3 on PR #88: the ``ssh://git@github.com/owner/repo.git``
    form (optionally with a port) is a standard GitHub SSH remote shape
    distinct from the ``git@github.com:owner/repo.git`` shorthand — both
    must parse.
    """
    assert parse_owner_repo_from_origin(
        "ssh://git@github.com/tolldog/khonliang-developer.git"
    ) == "tolldog/khonliang-developer"
    assert parse_owner_repo_from_origin(
        "ssh://git@github.com:22/tolldog/khonliang-developer.git"
    ) == "tolldog/khonliang-developer"


def test_parse_owner_repo_from_origin_empty_raises():
    with pytest.raises(PrReviewLoopError, match="empty"):
        parse_owner_repo_from_origin("")
    with pytest.raises(PrReviewLoopError, match="empty"):
        parse_owner_repo_from_origin(None)


def test_parse_owner_repo_from_origin_unrecognized_raises():
    with pytest.raises(PrReviewLoopError, match="not a recognized"):
        parse_owner_repo_from_origin("https://gitlab.com/o/n.git")


def test_parse_pr_url_happy_path():
    repo, number = parse_pr_url("https://github.com/tolldog/khonliang-developer/pull/84")
    assert repo == "tolldog/khonliang-developer"
    assert number == 84


def test_parse_pr_url_rejects_garbage():
    with pytest.raises(PrReviewLoopError, match="not a recognized GitHub PR URL"):
        parse_pr_url("not a url")


# -- maybe_update_pr --


@pytest.fixture
def git_repo(tmp_path):
    repo_dir = tmp_path / "gitrepo"
    repo_dir.mkdir()

    def _g(*args):
        _sub.run(["git", *args], cwd=str(repo_dir), check=True,
                 stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)

    _g("init", "-b", "feat/x")
    _g("config", "user.email", "t@example.com")
    _g("config", "user.name", "T")
    _g("remote", "add", "origin", "git@github.com:tolldog/khonliang-developer.git")
    (repo_dir / "a.txt").write_text("first\n")
    _g("add", "a.txt")
    _g("commit", "-m", "initial")
    return repo_dir


@pytest.fixture
def no_op_push(monkeypatch):
    from git.cmd import Git as _GitCmd

    calls: list[tuple] = []

    def fake_push(self_git, *args, **kwargs):
        calls.append(args)
        return ""

    monkeypatch.setattr(_GitCmd, "push", fake_push, raising=False)

    # remote_branch_sha() does a real ls-remote round-trip against the
    # actual remote — tests use a real (but unreachable in CI) origin
    # url, so stub it too. Default: branch not found on the remote
    # (the common "brand new / never pushed" case); tests exercising
    # the ahead-detection path override this via monkeypatch directly.
    def fake_ls_remote(self_git, *args, **kwargs):
        return ""

    monkeypatch.setattr(_GitCmd, "ls_remote", fake_ls_remote, raising=False)
    return calls


class _FakeGithubClient:
    def __init__(self, *, existing_pr=None, requested=True, already_requested=False):
        self.existing_pr = existing_pr
        self._requested = requested
        self._already_requested = already_requested
        self.find_calls: list[tuple] = []
        self.create_calls: list[dict] = []
        self.request_calls: list[tuple] = []

    async def find_open_pr_for_branch(self, repo, branch):
        self.find_calls.append((repo, branch))
        return self.existing_pr

    async def create_pr(self, repo, *, title, body, head, base):
        self.create_calls.append(
            {"repo": repo, "title": title, "body": body, "head": head, "base": base}
        )
        return {"number": 101, "html_url": f"https://github.com/{repo}/pull/101"}

    async def request_copilot_review(self, repo, pr_number):
        self.request_calls.append((repo, pr_number))
        return {
            "requested": self._requested,
            "already_requested": self._already_requested,
            "pr_node_id": "PR_kw123",
        }


@pytest.mark.asyncio
async def test_maybe_update_pr_creates_pr_and_requests_review_for_dirty_repo(
    git_repo, no_op_push,
):
    from developer.git_client import GitClient
    from khonliang_reviewer.review_integrity import AuthorTrailer, extract_author_trailers

    author = AuthorTrailer("model", "omp/1", "anthropic/claude")
    (git_repo / "a.txt").write_text("second\n")
    fake_gh = _FakeGithubClient(existing_pr=None)

    result = await maybe_update_pr(
        str(git_repo), "feat/x", github_client=fake_gh,
        authors=[author.format()],
    )

    assert result["created"] is True
    assert result["committed"] is True
    assert result["repo"] == "tolldog/khonliang-developer"
    assert result["pr_number"] == 101
    assert result["review_requested"] is True
    assert fake_gh.create_calls[0]["head"] == "feat/x"
    assert fake_gh.request_calls == [("tolldog/khonliang-developer", 101)]
    assert extract_author_trailers(GitClient(git_repo).show("HEAD").full_message) == (author,)


@pytest.mark.asyncio
async def test_maybe_update_pr_commits_already_staged_changes(git_repo, no_op_push):
    """Codex R2 on PR #88: a caller that already ran `git add` before
    calling this helper (or a prior partial git_stage) must still get
    those changes committed — the API is documented as "stage+commit
    uncommitted changes," and staged-but-uncommitted is uncommitted.
    Previously only modified/untracked were checked, silently skipping
    pre-staged changes: no commit, no push, no review request.
    """
    (git_repo / "new_file.txt").write_text("brand new\n")
    _sub.run(["git", "add", "new_file.txt"], cwd=str(git_repo), check=True,
              stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)

    from developer.git_client import GitClient
    status = GitClient(str(git_repo)).status()
    assert status.staged == ["new_file.txt"]
    assert status.modified == [] and status.untracked == []  # sanity: pure staged case

    fake_gh = _FakeGithubClient(existing_pr=None)
    result = await maybe_update_pr(str(git_repo), "feat/x", github_client=fake_gh)

    assert result["committed"] is True
    assert result["review_requested"] is True
    log = _sub.run(["git", "log", "--oneline", "-1"], cwd=str(git_repo), check=True,
                    capture_output=True, text=True).stdout
    assert "sync feat/x" in log or "feat/x" in log  # default-generated commit message landed


@pytest.mark.asyncio
async def test_maybe_update_pr_commits_unstaged_deletion(git_repo, no_op_push):
    """Codex R3 on PR #88: a tracked file removed from disk but not yet
    `git rm`'d shows up only in status.deleted — status.modified and
    status.untracked both stay empty, so the old unstaged_paths
    computation silently skipped it: no commit, no push, no review
    request, even though the working tree is genuinely dirty.
    """
    (git_repo / "a.txt").unlink()

    from developer.git_client import GitClient
    status = GitClient(str(git_repo)).status()
    assert status.deleted == ["a.txt"]
    assert status.modified == [] and status.untracked == []  # sanity: pure deletion case

    fake_gh = _FakeGithubClient(existing_pr=None)
    result = await maybe_update_pr(str(git_repo), "feat/x", github_client=fake_gh)

    assert result["committed"] is True
    assert result["review_requested"] is True
    log = _sub.run(["git", "log", "--oneline", "-1"], cwd=str(git_repo), check=True,
                    capture_output=True, text=True).stdout
    assert "sync feat/x" in log or "feat/x" in log


@pytest.mark.asyncio
async def test_maybe_update_pr_reuses_existing_pr_no_commit_no_review(
    git_repo, no_op_push,
):
    # Clean working tree, PR already exists — nothing materially changed,
    # so no review request should fire.
    fake_gh = _FakeGithubClient(
        existing_pr={"number": 55, "html_url": "https://github.com/o/n/pull/55"},
    )

    result = await maybe_update_pr(
        str(git_repo), "feat/x", github_client=fake_gh,
    )

    assert result["created"] is False
    assert result["committed"] is False
    assert result["pr_number"] == 55
    assert result["review_requested"] is False
    assert fake_gh.request_calls == []


@pytest.mark.asyncio
async def test_maybe_update_pr_generates_default_commit_message(git_repo, no_op_push):
    (git_repo / "b.txt").write_text("new file\n")
    fake_gh = _FakeGithubClient(existing_pr=None)

    result = await maybe_update_pr(str(git_repo), "feat/x", github_client=fake_gh)

    assert result["committed"] is True
    # No explicit commit_message → PR title falls back to the branch name.
    assert fake_gh.create_calls[0]["title"] == "feat/x"


@pytest.mark.asyncio
async def test_maybe_update_pr_requests_review_for_unpushed_prior_commit(
    git_repo, no_op_push,
):
    """A commit already made (e.g. via a prior git_pr_commit_push) but
    never pushed still counts as "materially changed" even though this
    call itself makes no new commit — status.ahead > 0 gate.

    Simulates "committed but not yet pushed" with real refs: create a
    remote-tracking ref at the current HEAD, set it as upstream, then
    add one more local commit so the tracking branch reports ahead=1 —
    without needing an actual remote or a real push.
    """
    head_sha = _sub.run(
        ["git", "rev-parse", "HEAD"], cwd=str(git_repo), check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    _sub.run(["git", "update-ref", "refs/remotes/origin/feat/x", head_sha],
              cwd=str(git_repo), check=True, stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)
    _sub.run(["git", "branch", "--set-upstream-to=origin/feat/x", "feat/x"],
              cwd=str(git_repo), check=True, stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)
    _sub.run(["git", "commit", "--allow-empty", "-m", "pending"],
              cwd=str(git_repo), check=True, stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)

    from developer.git_client import GitClient
    assert GitClient(str(git_repo)).status().ahead == 1  # sanity-check the fixture

    fake_gh = _FakeGithubClient(
        existing_pr={"number": 55, "html_url": "https://github.com/o/n/pull/55"},
    )

    result = await maybe_update_pr(str(git_repo), "feat/x", github_client=fake_gh)

    assert result["committed"] is False
    assert result["review_requested"] is True


@pytest.mark.asyncio
async def test_maybe_update_pr_requests_review_for_unpushed_commit_without_tracking(
    git_repo, no_op_push, monkeypatch,
):
    """Codex R5 on PR #88: status.ahead is 0 whenever the branch has no
    configured tracking ref (e.g. a fresh worktree checked out with
    ``--no-track``) even though there's a genuinely unpushed local
    commit — the old ahead-only check silently skipped the review
    request for it. No local tracking ref is set up at all here;
    ground truth comes from ``remote_branch_sha`` (ls-remote), stubbed
    to report the pre-commit sha as the remote's current tip.
    """
    from git.cmd import Git as _GitCmd

    head_sha = _sub.run(
        ["git", "rev-parse", "HEAD"], cwd=str(git_repo), check=True,
        capture_output=True, text=True,
    ).stdout.strip()

    def fake_ls_remote(self_git, *args, **kwargs):
        return f"{head_sha}	refs/heads/feat/x"

    monkeypatch.setattr(_GitCmd, "ls_remote", fake_ls_remote, raising=False)

    _sub.run(["git", "commit", "--allow-empty", "-m", "pending"],
              cwd=str(git_repo), check=True, stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)

    from developer.git_client import GitClient
    assert GitClient(str(git_repo)).status().ahead == 0  # sanity: no tracking configured

    fake_gh = _FakeGithubClient(
        existing_pr={"number": 55, "html_url": "https://github.com/o/n/pull/55"},
    )

    result = await maybe_update_pr(str(git_repo), "feat/x", github_client=fake_gh)

    assert result["committed"] is False
    assert result["review_requested"] is True


@pytest.mark.asyncio
async def test_maybe_update_pr_refuses_branch_mismatch(git_repo, no_op_push):
    from developer.git_client import GitGuardError

    fake_gh = _FakeGithubClient(existing_pr=None)
    with pytest.raises(GitGuardError, match="branch"):
        await maybe_update_pr(str(git_repo), "some-other-branch", github_client=fake_gh)


@pytest.mark.asyncio
async def test_maybe_update_pr_skips_review_when_auto_request_review_false(
    git_repo, no_op_push,
):
    (git_repo / "a.txt").write_text("third\n")
    fake_gh = _FakeGithubClient(existing_pr=None)

    result = await maybe_update_pr(
        str(git_repo), "feat/x", github_client=fake_gh, auto_request_review=False,
    )

    assert result["committed"] is True
    assert result["review_requested"] is False
    assert fake_gh.request_calls == []


@pytest.mark.asyncio
async def test_maybe_update_pr_resolves_repo_from_pushed_remote_not_origin(
    git_repo, no_op_push,
):
    """Codex R1 on PR #88: passing remote='upstream' must resolve the
    target repo from *upstream*'s URL, not silently fall back to
    origin's. A caller with a second configured remote previously got
    the PR opened/reviewed against the wrong repo.
    """
    _sub.run(
        ["git", "remote", "add", "upstream",
         "git@github.com:someone-else/khonliang-developer.git"],
        cwd=str(git_repo), check=True, stdout=_sub.DEVNULL, stderr=_sub.DEVNULL,
    )
    (git_repo / "a.txt").write_text("fourth\n")
    fake_gh = _FakeGithubClient(existing_pr=None)

    result = await maybe_update_pr(
        str(git_repo), "feat/x", github_client=fake_gh, remote="upstream",
    )

    assert result["repo"] == "someone-else/khonliang-developer"
    assert fake_gh.find_calls == [("someone-else/khonliang-developer", "feat/x")]
    assert fake_gh.create_calls[0]["repo"] == "someone-else/khonliang-developer"


# -- merge_pr_and_sync --


class _FakeGithubClientForMerge:
    def __init__(self, *, title="fr_developer_1234abcd: thing", head="feat/x",
                 merged=True, sha="abc123",
                 head_repo="tolldog/khonliang-developer",
                 base_repo="tolldog/khonliang-developer", body="", merged_at=""):
        self._pr = {
            "title": title, "head": head, "body": body,
            "head_repo": head_repo, "base_repo": base_repo,
            "state": "open", "head_sha": "a" * 40, "base_sha": "b" * 40,
            "repo_id": 100, "author": "dev", "author_id": 1,
        }
        self._merge_result = {"merged": merged, "sha": sha}
        self._merged_at = merged_at
        self.merge_calls: list[tuple] = []
        self.delete_calls: list[tuple] = []
        self.get_pr_calls = 0

    async def get_pr(self, repo, pr_number):
        self.get_pr_calls += 1
        # Real GitHub only reports merged_at once the merge has actually
        # happened — the fake mirrors that so tests can distinguish the
        # pre-merge vs. post-merge fetch (Codex R7 on PR #93 fix).
        pr = dict(self._pr)
        if self.merge_calls:
            pr["merged_at"] = self._merged_at
        return pr

    async def list_pr_reviews(self, repo, pr_number):
        return []

    async def compare_commit_messages(self, repo, base_sha, head_sha):
        return base_sha, {head_sha: "feat: work"}

    async def merge_pr(self, repo, pr_number, *, method="squash", expected_head_sha, **commit):
        self.merge_calls.append((repo, pr_number, method, expected_head_sha))
        return dict(self._merge_result)

    async def delete_branch(self, repo, branch):
        self.delete_calls.append((repo, branch))
        return True


@pytest.mark.asyncio
async def test_merge_pr_and_sync_happy_path_deletes_branch_and_fires_hook():
    fake_gh = _FakeGithubClientForMerge()
    on_merged_calls = []

    async def fake_on_merged(repo, pr_number, title, body=""):
        on_merged_calls.append((repo, pr_number, title))

    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh,
        on_merged=fake_on_merged,
    )

    assert result["merged"] is True
    assert result["branch"] == "feat/x"
    assert result["branch_deleted"] is True
    assert result["note"] == ""
    assert fake_gh.merge_calls == [("tolldog/khonliang-developer", 84, "squash", "a" * 40)]
    assert fake_gh.delete_calls == [("tolldog/khonliang-developer", "feat/x")]
    assert on_merged_calls == [
        ("tolldog/khonliang-developer", 84, "fr_developer_1234abcd: thing")
    ]


@pytest.mark.asyncio
async def test_merge_pr_and_sync_passes_pr_body_to_on_merged():
    """fr_developer_cfe3001c: on_merged receives the PR's body (not just
    title) so reverse-link population can scan it for FR ids too."""
    fake_gh = _FakeGithubClientForMerge(body="Closes fr_developer_deadbeef")
    received = {}

    async def fake_on_merged(repo, pr_number, title, body=""):
        received["body"] = body

    await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, on_merged=fake_on_merged,
    )

    assert received["body"] == "Closes fr_developer_deadbeef"


@pytest.mark.asyncio
async def test_merge_pr_and_sync_refetches_real_merged_at_for_on_merged():
    """Codex R7 on PR #93: the pre-merge get_pr fetch has no real
    merged_at (the PR wasn't merged yet at that point) — merge_pr_and_sync
    must refetch post-merge so on_merged (and the reverse link it writes)
    records GitHub's actual merge timestamp."""
    fake_gh = _FakeGithubClientForMerge(merged_at="2026-05-01T00:00:00Z")
    received = {}

    async def fake_on_merged(repo, pr_number, title, body="", merged_at=""):
        received["merged_at"] = merged_at

    await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, on_merged=fake_on_merged,
    )

    assert received["merged_at"] == "2026-05-01T00:00:00Z"
    assert fake_gh.get_pr_calls == 3


@pytest.mark.asyncio
async def test_merge_pr_and_sync_backward_compatible_with_bare_3_arg_on_merged():
    """Codex R3 on PR #93: a pre-existing on_merged with the ORIGINAL
    bare (repo, pr_number, title) signature must still fire — not be
    silently skipped by a TypeError swallowed as "hook failed"."""
    fake_gh = _FakeGithubClientForMerge()
    calls = []

    async def legacy_on_merged(repo, pr_number, title):
        calls.append((repo, pr_number, title))

    await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, on_merged=legacy_on_merged,
    )

    assert calls == [("tolldog/khonliang-developer", 84, "fr_developer_1234abcd: thing")]


@pytest.mark.asyncio
async def test_merge_pr_and_sync_skips_branch_delete_for_fork_pr():
    """Codex R1 on PR #88: a fork-shaped PR (head repo != base repo)
    must not have its head branch deleted against the base repo — that
    branch lives in the fork, so deleting the same-named branch in the
    base repo would either no-op or delete something unrelated. This
    repo doesn't support fork PRs; the safe behavior is to skip the
    delete and say so, not merge normally then silently mishandle it.
    """
    fake_gh = _FakeGithubClientForMerge(
        head_repo="someone-else/khonliang-developer",
        base_repo="tolldog/khonliang-developer",
    )
    on_merged_calls = []

    async def fake_on_merged(repo, pr_number, title, body=""):
        on_merged_calls.append((repo, pr_number, title))

    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, on_merged=fake_on_merged,
    )

    # Merge itself still happens — only branch deletion is skipped.
    assert result["merged"] is True
    assert fake_gh.merge_calls == [("tolldog/khonliang-developer", 84, "squash", "a" * 40)]
    assert result["branch_deleted"] is False
    assert result["note"] == "fork_pr_unsupported"
    assert fake_gh.delete_calls == []
    # The FR auto-completion hook still fires — merge itself succeeded,
    # only the branch-delete side effect is what's unsupported.
    assert on_merged_calls == [
        ("tolldog/khonliang-developer", 84, "fr_developer_1234abcd: thing")
    ]


@pytest.mark.asyncio
async def test_merge_pr_and_sync_skips_branch_delete_when_head_repo_unknown():
    """Codex R2 on PR #88: an empty head_repo (GitHub doesn't report it —
    e.g. the source fork was deleted after merge) must NOT be treated as
    "same repo, safe to delete." An unconfirmed answer gets the same
    safe skip as a genuine fork mismatch, just with a different note so
    the two causes stay distinguishable.
    """
    fake_gh = _FakeGithubClientForMerge(
        head_repo="", base_repo="tolldog/khonliang-developer",
    )

    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh,
    )

    assert result["merged"] is True
    assert result["branch_deleted"] is False
    assert result["note"] == "head_repo_unknown"
    assert fake_gh.delete_calls == []


@pytest.mark.asyncio
async def test_merge_pr_and_sync_skips_side_effects_when_merge_not_confirmed():
    """Codex R4 on PR #88: gh.merge_pr() can return merged=false (e.g.
    a branch-protection check rejected the merge between pre-flight and
    the call). The old code proceeded to delete the head branch and
    fire on_merged regardless — deleting a live branch and marking the
    FR complete for work that never actually landed. Both must be
    skipped when the merge wasn't confirmed.
    """
    fake_gh = _FakeGithubClientForMerge(merged=False)
    on_merged_calls = []

    async def fake_on_merged(repo, pr_number, title, body=""):
        on_merged_calls.append((repo, pr_number, title))

    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, on_merged=fake_on_merged,
    )

    assert result["merged"] is False
    assert result["branch_deleted"] is False
    assert result["note"] == "merge_not_confirmed"
    assert fake_gh.delete_calls == []
    assert on_merged_calls == []


@pytest.mark.asyncio
async def test_merge_pr_and_sync_skips_branch_delete_when_disabled():
    fake_gh = _FakeGithubClientForMerge()

    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, delete_branch=False,
    )

    assert result["branch_deleted"] is False
    assert fake_gh.delete_calls == []


@pytest.mark.asyncio
async def test_merge_pr_and_sync_survives_on_merged_hook_failure():
    """A failing FR-sync hook must not un-report a merge that already
    succeeded — best-effort, logged, not raised.
    """
    fake_gh = _FakeGithubClientForMerge()

    async def raising_hook(repo, pr_number, title, body=""):
        raise RuntimeError("boom")

    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh, on_merged=raising_hook,
    )
    assert result["merged"] is True


@pytest.mark.asyncio
async def test_merge_pr_and_sync_survives_branch_delete_failure():
    from developer.github_client import GithubClientError

    class _FailingDelete(_FakeGithubClientForMerge):
        async def delete_branch(self, repo, branch):
            raise GithubClientError("already gone")

    fake_gh = _FailingDelete()
    result = await merge_pr_and_sync(
        "https://github.com/tolldog/khonliang-developer/pull/84",
        github_client=fake_gh,
    )
    assert result["merged"] is True
    assert result["branch_deleted"] is False

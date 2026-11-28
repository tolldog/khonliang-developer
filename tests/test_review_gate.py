"""Review gate tests at the real GithubClient projection / fake REST boundary."""

from dataclasses import replace
from types import SimpleNamespace as Row

import pytest

from developer.config import Config, ConfigError, ReviewGateConfig
from developer.github_client import GithubClient, GithubClientError
from developer.pr_review_loop import merge_pr_and_sync
from khonliang_reviewer.review_integrity import (
    AuthorTrailer, ReviewCoverage, ReviewerModel, ReviewReceiptV1, extract_author_trailers, lineage_digest,
)

REPO = "org/repo"
NUMBER = 42
URL = f"https://github.com/{REPO}/pull/{NUMBER}"
HEAD, BASE, MERGE_BASE, OTHER = (ch * 40 for ch in "abcd")
AUTHOR = AuthorTrailer("model", "omp/1", "anthropic/claude")
ISSUER = "review-app[bot]"


def receipt(**changes):
    value = ReviewReceiptV1(
        1, "run-123", 50, NUMBER, HEAD, BASE, MERGE_BASE,
        lineage_digest({HEAD: (AUTHOR,)}), "gate-v1",
        (ReviewerModel("ollama/gemma", "google", "gemma", ("diff",)),),
        "approved", ReviewCoverage(True, False, 1, 1, ()), "2026-04-13T00:00:00Z",
    )
    return replace(value, **changes).to_block()


def review(review_id=10, *, login=ISSUER, account_id=2, body=None, state="COMMENTED",
           commit_id=HEAD, submitted_at="2026-04-13T01:00:00Z", association="MEMBER"):
    account_type = "Bot" if login.endswith("[bot]") else "User"
    return Row(id=review_id, user=Row(login=login, id=account_id, type=account_type),
               state=state, body=receipt() if body is None else body,
               commit_id=commit_id, submitted_at=submitted_at, author_association=association)


class FakeREST:
    def __init__(self, reviews=()):
        self.reviews = list(reviews)
        self.issue_comments = []
        self.body = ""
        self.head, self.base, self.merge_base = HEAD, BASE, MERGE_BASE
        self.messages = {HEAD: f"feat: traced\n\n{AUTHOR.format()}"}
        self.pr_reads = 0
        self.move = None
        self.compare_calls = []
        self.merge_calls = []
        self.reject_on_put = False

    def client(self):
        client = GithubClient(token="fake")
        client._gh = Row(rest=Row(pulls=self, issues=self, repos=self))
        return client

    async def async_get(self, **_):
        self.pr_reads += 1
        head = OTHER if self.move == "head" and self.pr_reads > 1 else self.head
        base = OTHER if self.move == "base" and self.pr_reads > 1 else self.base
        repo = Row(id=50, full_name=REPO)
        return Row(parsed_data=Row(
            number=NUMBER, title="feature", body=self.body, state="open", draft=False,
            mergeable=True, mergeable_state="clean", user=Row(login="dev", id=1),
            head=Row(ref="feature", sha=head, repo=repo),
            base=Row(ref="main", sha=base, repo=repo), html_url=URL,
        ))

    async def async_list_reviews(self, *, page, per_page, **_):
        return Row(parsed_data=self.reviews[(page - 1) * per_page:page * per_page])

    async def async_list_review_comments(self, **_):
        return Row(parsed_data=[])

    async def async_list_comments(self, **_):
        return Row(parsed_data=self.issue_comments)

    async def async_compare_commits(self, *, basehead, page, per_page, **_):
        self.compare_calls.append((basehead, page, per_page))
        rows = [Row(sha=sha, commit=Row(message=message)) for sha, message in self.messages.items()]
        return Row(parsed_data=Row(
            base_commit=Row(sha=self.base), merge_base_commit=Row(sha=self.merge_base),
            total_commits=len(rows), commits=rows[(page - 1) * per_page:page * per_page],
        ))

    async def async_merge(self, **kwargs):
        self.merge_calls.append(kwargs)
        if self.reject_on_put:
            failure = RuntimeError("Head SHA changed")
            failure.response = Row(status_code=409)
            raise failure
        return Row(parsed_data=Row(merged=True, sha=OTHER, message="merged"))


@pytest.fixture
def blocking(tmp_path):
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "policy_id: gate-v1\nmode: different_vendor\naliases:\n"
        "  'anthropic/*': {vendor: anthropic, family: claude}\n"
        "  'ollama/gemma*': {vendor: google, family: gemma}\n"
    )
    return ReviewGateConfig(mode="blocking", receipt_issuers={ISSUER: 2}, policy_path=policy)


@pytest.mark.asyncio
async def test_formal_app_receipt_admits_without_any_issue_comments(blocking):
    fake = FakeREST([review()])
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert readiness.state == "ready_normal_merge"
    assert readiness.review_gate == {
        "admitted": True, "reasons": [], "mode": "blocking", "head_sha": HEAD,
        "base_sha": BASE, "receipt_id": 10,
    }
    assert fake.compare_calls == [(f"{BASE}...{HEAD}", 1, 100)]
    assert not readiness.latest_copilot_comment


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"login": "review-app-copy[bot]"}, {"account_id": 20}, {"login": "user"},
    {"state": "APPROVED"}, {"body": receipt() + "\n" + receipt()},
    {"body": "<!-- khonliang-review-receipt v1\n{bad}\n-->"},
])
async def test_forged_duplicate_or_non_commented_receipts_do_not_admit(blocking, change):
    fake = FakeREST([review(**change)])
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert readiness.state == "blocked_review_gate"
    assert not readiness.review_gate["admitted"]
    assert "need_receipt" in readiness.review_gate["reasons"]
    assert readiness.review_gate["receipt_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,reason", [
    ("repo_id", 60, "stale_receipt"), ("pr_number", 43, "stale_receipt"),
    ("head_sha", OTHER, "stale_receipt"), ("base_sha", OTHER, "stale_receipt"),
    ("merge_base_sha", OTHER, "stale_receipt"), ("author_lineage_digest", "f" * 64, "stale_receipt"),
    ("policy_id", "old-policy", "policy_mismatch"),
    ("reviewer_models", (ReviewerModel("anthropic/claude", "other", "other", ("diff",)),), "not_independent"),
    ("reviewer_models", (ReviewerModel("unknown/model", "google", "gemma", ("diff",)),), "not_independent"),
])
async def test_gate_rechecks_all_receipt_bindings_and_model_lineage(blocking, field, value, reason):
    fake = FakeREST([review(body=receipt(**{field: value}))])
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert not readiness.review_gate["admitted"]
    assert reason in readiness.review_gate["reasons"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"commit_id": OTHER}, {"commit_id": None}, {"submitted_at": None}])
async def test_stale_unanchored_and_undated_outer_reviews_are_not_evidence(blocking, changes):
    fake = FakeREST([review(**changes)])
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert not readiness.review_gate["admitted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["feat: legacy", "feat: legacy\n\nKhonliang-Author-v2: invalid",
                                    "feat: claim\n\nKhonliang-Author-v1: kind=human; client=omp/1"])
async def test_missing_invalid_and_unattested_lineage_cannot_admit(blocking, message):
    fake = FakeREST([review()])
    fake.messages[OTHER] = message
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert not readiness.review_gate["admitted"]
    assert "need_lineage" in readiness.review_gate["reasons"]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", [
    review(11, state="CHANGES_REQUESTED", body="Please fix"),
    review(11, body=receipt(disposition="changes_requested")),
])
async def test_later_formal_blocker_by_issuer_wins_tied_timestamp(blocking, blocker):
    fake = FakeREST([blocker, review()])  # Deliberately not in ascending order.
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert readiness.state == "needs_fixes"
    assert "changes_requested" in readiness.review_gate["reasons"]
    assert readiness.review_gate["receipt_id"] is None


@pytest.mark.asyncio
async def test_native_approval_only_supersedes_that_reviewers_own_blocker(blocking):
    blocker = review(100, login="maintainer", account_id=3, state="CHANGES_REQUESTED", body="Fix it")
    approval = review(11, login="someone-else", account_id=4, state="APPROVED", body="LGTM",
                      submitted_at="2026-04-13T00:30:00-01:00")
    fake = FakeREST([review(), blocker, approval])
    client = fake.client()
    result = await client.pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert "changes_requested" in result.review_gate["reasons"]
    fake.reviews[2] = replace_review_user(approval, "maintainer", 3)
    result = await client.pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert result.review_gate["admitted"]


def replace_review_user(original, login, account_id):
    return Row(**{**vars(original), "user": Row(login=login, id=account_id, type="User")})


@pytest.mark.asyncio
async def test_dismissed_review_is_a_tombstone_not_fallback_to_an_older_receipt(blocking):
    fake = FakeREST([review(10), review(11, state="DISMISSED", body="")])
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert readiness.review_gate["reasons"] == ["need_receipt"]
    assert readiness.review_gate["receipt_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("login,account_id,association", [
    ("copilot-swe-agent", 4, "MEMBER"), ("copilot-swe-agent[bot]", 4, "MEMBER"),
    ("dev", 5, "MEMBER"), ("renamed-author", 1, "MEMBER"),
    ("another-authoring-bot[bot]", 6, "MEMBER"), ("unknown-bot[bot]", 7, "MEMBER"),
    ("outside-contributor", 8, "CONTRIBUTOR"),
    ("copilot-pull-request-reviewer", 9, "NONE"),
])
async def test_ineligible_reviewers_do_not_vote(blocking, login, account_id, association):
    blocking.authoring_bots |= frozenset({"another-authoring-bot"})
    fake = FakeREST([review(), review(11, login=login, account_id=account_id,
                                     state="CHANGES_REQUESTED", body="please fix", association=association)])
    result = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert result.review_gate["admitted"]


@pytest.mark.asyncio
async def test_issue_comment_phrase_or_receipt_does_not_clear_formal_blocker(blocking):
    fake = FakeREST([review(11, login="copilot-pull-request-reviewer[bot]", account_id=7,
                              state="CHANGES_REQUESTED", body="blocker")])
    fake.issue_comments.append(Row(
        id=42, user=Row(login="copilot-swe-agent"),
        body=f"{HEAD} has no further code changes needed\n{receipt()}",
        created_at="2026-04-13T02:00:00Z",
    ))
    readiness = await fake.client().pr_readiness(REPO, NUMBER, gate_config=blocking)
    assert readiness.latest_copilot_comment
    assert readiness.review_gate["reasons"] == ["changes_requested", "need_receipt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,ready", [("advisory", True), ("blocking", False)])
async def test_mode_override_applies_to_both_readiness_and_merge(blocking, mode, ready):
    config = replace(blocking, mode="advisory", repo_overrides={REPO: mode})
    fake = FakeREST([])
    client = fake.client()
    readiness = await client.pr_readiness(REPO, NUMBER, gate_config=config)
    result = await merge_pr_and_sync(URL, github_client=client, gate_config=config, delete_branch=False)
    assert (readiness.state == "ready_normal_merge") is ready
    assert result["merged"] is ready
    assert readiness.review_gate == result["review_gate"]
    assert result["review_gate"]["mode"] == mode
    assert result["review_gate"]["reasons"] == ["need_receipt"]
    assert fake.merge_calls == (
        [{"owner": "org", "repo": "repo", "pull_number": NUMBER, "merge_method": "squash", "sha": HEAD,
          "commit_title": f"feature (#{NUMBER})", "commit_message": AUTHOR.format()}]
        if ready else []
    )


@pytest.mark.asyncio
async def test_squash_preserves_the_deduplicated_admitted_union_not_pr_body_claims(blocking):
    second = AuthorTrailer("model", "omp/2", "anthropic/other")
    forged = AuthorTrailer("human", "web/1")
    fake = FakeREST([review(body=receipt(
        author_lineage_digest=lineage_digest({HEAD: (AUTHOR, second), OTHER: (AUTHOR,)}),
    ))])
    fake.messages = {
        HEAD: f"feat: first\n\n{AUTHOR.format()}\n{second.format()}",
        OTHER: f"feat: second\n\n{AUTHOR.format()}",
    }
    fake.body = f"PR details.\n\n{forged.format()}"
    result = await merge_pr_and_sync(URL, github_client=fake.client(), gate_config=blocking, delete_branch=False)
    assert result["merged"] and result["review_gate"]["admitted"]
    sent, = fake.merge_calls
    assert sent["commit_title"] == f"feature (#{NUMBER})"
    assert sent["commit_message"].startswith(f"{fake.body}\n\n")
    actual = extract_author_trailers(f"{sent['commit_title']}\n\n{sent['commit_message']}")
    assert len(actual) == 2 and set(actual) == {AUTHOR, second}


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [None, AuthorTrailer("unknown", "omp/1")])
async def test_advisory_squash_preserves_unknown_lineage(unknown):
    fake = FakeREST()
    fake.messages[OTHER] = f"feat: legacy\n\n{unknown.format()}" if unknown else "feat: legacy"
    result = await merge_pr_and_sync(URL, github_client=fake.client(), delete_branch=False)
    assert result["merged"] and not result["review_gate"]["admitted"]
    sent, = fake.merge_calls
    trailers = extract_author_trailers(f"{sent['commit_title']}\n\n{sent['commit_message']}")
    assert set(trailers) == {AUTHOR, unknown or AuthorTrailer("unknown", "reviewer/1")}
    assert len(trailers) == 2


@pytest.mark.asyncio
async def test_advisory_squash_marks_unavailable_comparison_unknown():
    fake = FakeREST()
    fake.messages = {OTHER: "not the assessed head"}
    result = await merge_pr_and_sync(URL, github_client=fake.client(), delete_branch=False)
    assert result["merged"]
    assert "need_lineage" in result["review_gate"]["reasons"]
    sent, = fake.merge_calls
    assert sent["commit_message"] == AuthorTrailer("unknown", "reviewer/1").format()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["merge", "rebase"])
async def test_non_squash_merge_does_not_override_commit_messages(blocking, method):
    fake = FakeREST([review()])
    result = await merge_pr_and_sync(
        URL, github_client=fake.client(), gate_config=blocking, delete_branch=False, merge_method=method,
    )
    assert result["merged"]
    assert fake.merge_calls == [
        {"owner": "org", "repo": "repo", "pull_number": NUMBER, "merge_method": method, "sha": HEAD},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["head", "base", "during_put"])
async def test_merge_refuses_revision_race_even_with_an_admitting_receipt(blocking, side):
    fake = FakeREST([review()])
    fake.move = side
    fake.reject_on_put = side == "during_put"
    synced = []

    async def on_merged(*args):
        synced.append(args)

    result = await merge_pr_and_sync(URL, github_client=fake.client(), gate_config=blocking, on_merged=on_merged)
    assert not result["merged"] and not result["branch_deleted"]
    assert result["note"] == "stale_head"
    assert result["review_gate"]["reasons"] == ["stale_head"]
    assert result["review_gate"]["head_sha"] == HEAD
    assert fake.pr_reads == 2
    assert not synced
    if side == "during_put":
        assert [call["sha"] for call in fake.merge_calls] == [HEAD]
    else:
        assert not fake.merge_calls


@pytest.mark.asyncio
async def test_pinned_commit_comparison_paginates():
    fake = FakeREST()
    for index in range(101):
        fake.messages[f"{index:040x}"] = f"feat: another\n\n{AUTHOR.format()}"
    client = fake.client()
    merge_base, messages = await client.compare_commit_messages(REPO, BASE, HEAD)
    assert merge_base == MERGE_BASE
    assert messages == fake.messages
    assert fake.compare_calls == [(f"{BASE}...{HEAD}", 1, 100), (f"{BASE}...{HEAD}", 2, 100)]


@pytest.mark.asyncio
async def test_pinned_commit_comparison_rejects_missing_head():
    fake = FakeREST()
    fake.messages = {OTHER: "unrelated commit"}
    with pytest.raises(GithubClientError, match="incomplete pinned commit comparison"):
        await fake.client().compare_commit_messages(REPO, BASE, HEAD)


def test_config_resolves_operator_policy_and_case_insensitive_repo_override(temp_config_file, tmp_path):
    path = temp_config_file({
        "review_integrity": {"policy_path": "policy.yaml"},
        "review_gate": {"repo_overrides": {"Org/Repo": "blocking"},
                        "receipt_issuers": {"Review-App[bot]": 42}},
    })
    config = Config.load(path).review_gate
    assert config.mode_for(REPO) == "blocking"
    assert config.mode_for("org/other") == "advisory"
    assert config.receipt_issuers == {ISSUER: 42}
    assert config.policy_path == tmp_path / "policy.yaml"


def test_config_rejects_malformed_modes_and_issuer_ids(temp_config_file):
    for review_gate in ({"mode": "block"}, {"receipt_issuers": {ISSUER: True}}):
        with pytest.raises(ConfigError):
            Config.load(temp_config_file({"review_gate": review_gate}))


@pytest.mark.asyncio
async def test_bus_commit_to_formal_receipt_to_readiness_and_bound_merge(
    monkeypatch, tmp_path, temp_config_file, blocking,
):
    from git import Repo
    from khonliang_bus.testing import AgentTestHarness
    from developer import github_client
    from developer.agent import DeveloperAgent

    work = tmp_path / "work"
    repo = Repo.init(work, initial_branch="feature")
    with repo.config_writer() as config:
        config.set_value("user", "name", "Developer")
        config.set_value("user", "email", "developer@example.test")
    repo.git.commit("--allow-empty", "-m", "initial")
    base_sha = repo.head.commit.hexsha
    (work / "feature.txt").write_text("landed change\n")
    repo.index.add(["feature.txt"])
    cfg = temp_config_file({
        "review_integrity": {"policy_path": str(blocking.policy_path)},
        "review_gate": {"mode": "blocking", "receipt_issuers": {ISSUER: 2}},
    })
    harness = AgentTestHarness(DeveloperAgent, config_path=str(cfg))
    result = await harness.call("git_commit", {
        "cwd": str(work), "message": "feat: change", "authors": [AUTHOR.format()],
    })
    head = result["sha"]
    fake = FakeREST()
    fake.head, fake.base, fake.merge_base = head, base_sha, base_sha
    fake.messages = {head: repo.commit(head).message}
    fake.reviews = [review(commit_id=head, body=receipt(
        head_sha=head, base_sha=base_sha, merge_base_sha=base_sha,
        author_lineage_digest=lineage_digest({head: (AUTHOR,)}),
    ))]
    client = fake.client()
    monkeypatch.setattr(github_client, "GithubClient", lambda: client)

    readiness = await harness.call("pr_ready", {"repo": REPO, "pr_number": NUMBER})
    assert readiness["review_gate"]["admitted"]
    fake.move = "head"
    fake.pr_reads = 0
    stale = await harness.call("merge_pr", {"pr_url": URL, "delete_branch": False})
    assert stale["note"] == "stale_head"
    assert not fake.merge_calls
    fake.move = None
    merged = await harness.call("merge_pr", {"pr_url": URL, "delete_branch": False})
    assert merged["merged"]
    assert merged["review_gate"] == readiness["review_gate"]
    assert [call["sha"] for call in fake.merge_calls] == [head]

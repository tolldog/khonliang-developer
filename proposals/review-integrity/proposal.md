# Review integrity: provenance, receipts, and merge admission

**Status:** proposed · **Tier:** 1 · **Intake provenance:** user-driven, review audit
(2026-11-27) · **Scope:** improvements 1.1–1.3 (REV-01, DEV-01, DEV-02).

**Invariant:** No managed PR is ready or mergeable through Developer without a
complete, independent model review of its current revision. Human GitHub approvals
and branch rules still apply independently. An unknown author is not a human author;
a requested review, a successful tool invocation, and a clean verdict are three
different things. Advisory work can still run without satisfying the gate.

## Existing seams

- Developer: `developer/agent.py` dispatches handoff, commit, `maybe_update_pr`,
  `pr_ready` and `merge_pr`; `developer/pr_review_loop.py` can commit and request
  Copilot, then separately merge/delete/sync without admission. `developer/github_client.py`
  drops the formal review's `commit_id`, uses issue-comment phrases for clearance,
  conflates Copilot authors with reviewers, and doesn't send `sha` to REST merge.
- Reviewer: `reviewer/agent.py` routes `review_pr` through `review_text` and
  per-file artifact passes; its probe guard compares reviewer to probe, not author
  to reviewer. `reviewer/github_client.py` already reads head/base and posts at a
  `commit_id`, but reads the diff by mutable PR number. The agent deliberately
  rejects `APPROVE` to preserve human approval authority.
- `khonliang-reviewer-lib/khonliang_reviewer/contracts.py` owns the shared shapes;
  `ReviewRequest` currently has generic metadata and `ReviewResult` describes one
  provider call. Add typed provenance and a separate receipt; don't reinterpret
  provider `disposition="posted"` or sign-off trailers as merge evidence.

## 1. Capture authorship when code is produced

**Use versioned Git commit trailers as the durable record**, one structured
`Khonliang-Author-v1` per material contributor, written before commit hashing.
Each record has `kind = model | human | unknown`, `source` (capture/integration),
and, for a model, canonical `model_id`, `family`, `vendor`. Use a small canonical
encoding parsed with Git's trailer rules; unknown schema, missing fields, or
conflicting evidence means unknown, not an empty set. Count models that produced
or materially rewrote landed content, not models that only reviewed or ran tests.
Human edits do not erase surviving LLM contributions. A commit can name both.

- Capture in the coding client at generation time, including model switches and
  contributing subagents; pass the contributing set for the exact staged change
  into the commit path. Claude Code and Codex take the effective session/run model
  from client metadata or an explicitly resolved pin, not the executable name.
  omp takes the effective main/worker models for the edits that survive. Local
  clients take the served model and known upstream lineage from runtime metadata
  or configured immutable weight identity. If a tool exposes only an ambiguous
  default or cannot attribute the edits, record unknown. No transcript upload.
- Extend the existing inputs to `git_commit`, `git_pr_commit_push`, and the
  commit branch of `maybe_update_pr`; normalize and write at their common
  `GitClient.commit` seam. For direct Git clients use the same trailer format
  via client integration or explicit maintainer attestation; no ambient model
  env var shared across worktrees. Capture covers what is actually committed,
  not just requested paths (the separate staged-index fix is item 1.7).
- `prepare_development_handoff` can carry intended author/client and work IDs for
  correlation, never actual proof. PR descriptions can render a summary but are
  mutable and not authority. Preserve the union when squashing, rebasing, or
  cherry-picking, including automated squash messages; changes to provenance
  require a new commit object and review. Never guess identity from Git author,
  `Co-authored-by`, PR login, transport, or tool name.
- Resolve every commit reachable from pinned head and not pinned base (including
  changes introduced by merge commits). Bind the sorted, deduplicated per-commit
  provenance to a deterministic digest. Any unknown contribution blocks clearance;
  legacy in-flight work needs evidence-backed attribution or replacement with
  traceable work, not blanket grandfathering. Explicit human-only provenance
  requires a trusted maintainer attestation (e.g. a repo-verified signature from
  a configured maintainer); omission and a bot's human claim do not qualify.
  These attestations are an honesty mechanism for owned authoring clients, not
  proof that an untrusted contributor never used an LLM off-platform.

## 2. Issue a receipt for exactly what was reviewed

`review_pr` captures the PR revision first, resolves the commit lineage and
passes a typed subject and author set into both code and artifact review paths.
Use pinned Git objects (fetch and verify head git object, base and merge base),
a local `merge-base..head` diff, and blob reads at the pinned revision. Never use
a mutable PR-number diff for an authoritative receipt. Unsupported graph, missing
objects or unverified fetch/coverage limits yield no approval. Re-read the PR
before formal submission; if either side moved, return `stale` and don't certify
that review. Submit with `commit_id = head_sha` even after that check.

Proposed `ReviewReceiptV1`, a validated wire type in reviewer-lib:

| Field | Meaning |
| --- | --- |
| `version`, `request_id` | Schema version and review-run identifier |
| `repo_id`, `pr_number`, `head_sha`, `base_sha`, `merge_base_sha` | Target repo and exact reviewed snapshot, full object IDs; base SHA is target tip, not merge base |
| `author_lineage_digest`, `policy_id` | Canonical per-commit manifest hash and version/digest of operator policy used |
| `reviewer_models[]` | Canonical `model_id`, `family`, `vendor` of every model whose work determines the verdict; identify which review parts they covered; transport is diagnostic only |
| `disposition` | `approved`, `changes_requested`, `incomplete`, or `errored`; separate from provider delivery status |
| `coverage` | `complete` boolean, `truncated` boolean, expected/completed units (diff and relevant spec/blob passes), bounded reason codes for omissions/errors |
| `reviewed_at` | UTC completion timestamp; GitHub submission time is used to order verdicts |

Evaluate blockers before display filtering; caller event, severity floor, custom
instructions that narrow the review, or an evaluator/probe cannot manufacture
approval. Receipt eligibility requires successful review of all required units,
including each spec in mixed PRs, and known actual reviewer models. Feed
provider-observed identity (or a verifiably pinned, non-switching runtime), not
`ReviewResult.model` if it merely echoes a requested alias. Truncated inputs,
partial provider output, fetch/parse errors, or an omitted file cannot produce
approval. REV-04/10/11 can land separately, but receipt issuance must fail closed
where those fixes or equivalent guarantees are absent. `review_text`, previews,
`review_artifact`, and caller-supplied result/sign-off formatting cannot mint PR
receipts. Off-path or dry-run findings are advisory.

**Persistence:** Embed one versioned machine-readable block in the **submitted
GitHub PR review body** under a dedicated Reviewer bot/App principal. Reuse
GitHub's review ID, account ID, state, `commit_id` and `submitted_at` as the outer
record; no additional receipt DB or new skill. Only the Reviewer runtime holds
that credential and constructs the block outside LLM/caller-provided text.
Developer reads it back from GitHub, checks issuer and envelope, and ignores
copied bodies, duplicate blocks, arbitrary caller JSON, missing or dismissed
reviews, or an unverified post. Optional full reports can live in existing
artifacts but are not gate authority. Return the review ID and a brief result.

Preserve Reviewer’s existing no-`APPROVE` rule: a structured, trusted receipt
posted as a submitted GitHub `COMMENTED` **review** can be the formal *model*
verdict, not a GitHub approval. Plain `COMMENTED` reviews and issue comments have
no verdict. Only the runtime-derived `approved`/`changes_requested` dispositions
in a valid receipt are decisive. Human approvals remain native GitHub reviews;
Copilot without verifiable model identity/coverage can block via a formal change
request, but cannot supply the required model receipt. Incomplete/error results
are never positive verdicts and may be reported diagnostically.

## 3. Independence is operator policy, never a caller override

Version one deployment-owned policy shared by Reviewer and Developer: model
aliases (including local weight/quantization names), upstream vendors and root
families, issuer/role allowlists, and independence mode. `vendor` means the
organization behind the model lineage, not the API, host or tool. Family is the
upstream root family (a fine-tune or distill with inherited lineage cannot relabel
itself independent; ambiguous ancestry is unknown). `different_vendor` is the
charter default: require both a different upstream vendor and a distinct family
and model. `different_family` allows distinct root families from the same vendor
only as an explicit relaxation, not a cross-vendor deployment. Compare every
verdict-producing reviewer model against **every** contributing author model.
A positively attested human-only PR still needs a known, complete model receipt;
with no author model the comparison is vacuous.

Apply eligibility to the existing selector before dispatch (including overrides
and any reroute) and verify actual identities after the result. Prefer qualified
local models that fit the host and context; if none are eligible, return a
blocked/advisory result, not an automatic cloud escalation or a second required
LLM pass. Gate re-evaluates under current policy and rejects a policy mismatch.

## 4. Make one gate serve readiness and merge

1. Keep terminal short circuits. For active PRs project base SHA, head SHA,
   reviewer account ID and review `commit_id` in `github_client.py`; paginate
   formal reviews. In a single Developer admission routine used by both handlers,
   reduce current-head reviews per eligible reviewer, ordered by GitHub
   `submitted_at` then review ID. Admit native `APPROVED`/`CHANGES_REQUESTED`
   and valid decisive receipt-backed formal reviews to the reduction. A later
   approval by the same reviewer supersedes their blocker; one reviewer can't
   clear another's. A dismissed decisive review is a tombstone, not fallback to
   an older approval. Pending, undated, unanchored or stale rows never grant
   credit. Authoring bots (e.g. `copilot-swe-agent`) and the PR author do not
   vote; configure reviewer identities separately (e.g. Copilot PR-review bot,
   dedicated Reviewer principal, authorized humans). Unknown bots don't vote.
2. Require no current formal blocker and at least one surviving trusted,
   `approved`, complete/nontruncated receipt matching repo/PR/head/base,
   provenance digest and active independence policy. A native approval alone
   can clear its own native blocker but cannot substitute for the receipt.
   Keep inline findings, issue comments and watcher notices advisory; never
   clear a blocker on a phrase. On read/parse ambiguity fail closed for clearance.
   Return compact reason codes (`need_lineage`, `need_receipt`, `stale_receipt`,
   `changes_requested`, etc.), reviewed revision/receipt ID, and branch status.
   Drafts, conflicts, and branch rules can stop an otherwise admitted change;
   don't recommend an admin merge as a remedy for missing review evidence.
3. `merge_pr_and_sync` evaluates admission afresh and re-reads state/head/base
   just before mutation; call `GithubClient.merge_pr(..., expected_head_sha=...)`
   only on admission and send it as REST `sha` (required, never inferred by the
   adapter). A stale head/conflict means refresh and re-review if needed, no
   retry without SHA. Branch deletion and FR sync still follow only confirmed
   `merged=true`. Server policy is additional, not a bypass for this check.

REST makes **head** comparison atomic with merge, not base or verdict freshness;
a last-moment base move, new verdict or dismissal can still race the preflight.
Require protected target branches and a controlled merge principal for a
repository-wide claim (no direct pushes, admin bypass, or unchecked UI/CLI
merges under supported policy). Strict up-to-date rules help with moving bases
but do not pin base SHA. If atomic candidate/base assurance is required, use a
server-side flow that validates the actual merge candidate (e.g. a required
trusted merge-queue check) before claiming that stronger invariant. Do not
advertise the Developer gate alone as enforcing other merge paths.

## Migration and test plan

1. Pin reviewer-lib in both apps; stage v1 types, alias/role policy and the
   dedicated credential. Teach generation clients and all commit paths to stamp
   lineage; test direct Git and handoff use. Deploy pinned review and receipt
   posting; shadow-read with readiness discrepancies visible, never treat shadow
   results as enforcement. Validate eligible local review and branch rules on a
   pilot repo; resolve open-PR unknowns by attestation or replacement and rerun.
2. Cut over `pr_ready` and `merge_pr` together, with protected branches. Migrate
   session checkpoint output, watcher identity/notifications, direct MCP and
   bus clients, documentation and scripts (audit the workspace for callers).
   Keep Copilot requests only as advisory orchestration; delete phrase clearance,
   coupled login predicate from admission, old Copilot readiness fields and
   admin-merge recommendation once consumers move. Do not translate old comments,
   provider results or trailers into receipts. On outage keep the gate closed.
3. Deterministic tests, no live services: reviewer-lib round trips and invalid
   schema; scratch Git commits for all producers, multi-model/squash/unknown and
   alias/role cases; reviewer fake provider/GitHub tests for wrong actual model,
   mixed and failed spec passes, truncation, pinned inputs and head/base races,
   dry run, and failed post. Developer fake GitHub tests for malformed/forged or
   replayed receipts, wrong repo/PR/base/head/digest/policy, pagination, formal
   approval without issue comments, later blockers and same-reviewer reversal,
   dismissals, authoring-bot/phrase irrelevance, and no side effects on rejection.
   Assert the actual REST `sha` and race a push before the merge call. One fake
   end-to-end run through the existing bus skills covers commit → receipt → gate
   → merge and rejects a rebase between review and merge.

## Charter FR triage

| Question | Assessment |
| --- | --- |
| 1. Existing agent charter? | **Yes.** Reviewer attests review, Developer coordinates/mutates, reviewer-lib defines types; no new agent or platform runtime. |
| 2. Platform-generic? | **Yes.** Tier-1 PR invariant, config for model lineage/roles, no consumer-domain policy. |
| 3. Composable from two existing skills? | **No; proceed.** `pr_ready` then `merge_pr` cannot prove lineage, bind approval to bytes, or make the server compare the reviewed head. Reuse the skill surfaces. |
| 4. Pays for token economy? | **Yes.** No extra model pass; reuse local selection, issue one compact receipt, avoid stale re-review loops and comment polling for admission. Cost is revision/evidence I/O, not additional prompt context by default. |
| 5. Provenance recorded? | **Yes.** User-driven audit, REV-01/DEV-01/DEV-02; record it with the FR on promotion. |

## Open questions for the user

1. Keep strict cross-vendor plus distinct family everywhere, or allow explicit
   same-vendor/different-family policy in any repo when only local options fit?
2. Which repos and principals can pilot a dedicated Reviewer identity and
   controlled merges, and which need queue-level base/candidate enforcement?
3. Which authoring clients can expose actual model identity today, and which
   maintainer signing identities should be trusted for human/legacy attestations?

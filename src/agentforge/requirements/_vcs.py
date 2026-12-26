"""Platform-specific PR operations and immutable delivery evidence."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from agentforge.kernel import remote_git
from agentforge.kernel.gates import REPORT_WHITELIST_FILENAMES

_FIELDS = "number,url,state,isDraft,headRefName,headRefOid,baseRefName,mergeCommit,body,isCrossRepository"
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def verified_report_head(path: Path, run_slug: str, verified: str, head: str) -> bool:
    """Check an immutable commit chain rather than relying on a mutable worktree HEAD.

    Each post-verification commit must be a linear report archive and may touch
    only the run's report whitelist. A code change followed by its reversal is
    not a legitimate archive (checking only the cumulative diff is insufficient).
    """
    if not _SHA.fullmatch(verified) or not _SHA.fullmatch(head):
        return False
    try:
        if remote_git.git(path, "rev-parse", "--verify", verified + "^{commit}") != verified:
            return False
        if head == verified:
            return True
        chain = remote_git.git(path, "rev-list", "--reverse", "--parents", f"{verified}..{head}")
        parent = verified
        allowed = {f".agentforge/runs/{run_slug}/verify/{name}" for name in REPORT_WHITELIST_FILENAMES}
        for line in chain.splitlines():
            fields = line.split()
            if len(fields) != 2 or fields[1] != parent:
                return False
            commit = fields[0]
            trailers = remote_git.git(path, "show", "-s", "--format=%(trailers:key=AgentForge-Commit-Kind,valueonly)", commit)
            if trailers != "report-archive":
                return False
            changed = remote_git.git(path, "diff", "--no-renames", "--name-only", "-z", parent, commit, "--")
            if any(name not in allowed for name in changed.split("\0") if name):
                return False
            parent = commit
        return parent == head
    except (OSError, ValueError):
        return False


@dataclass(frozen=True)
class PRReceipt:
    number: int
    url: str
    state: str
    draft: bool
    head: str
    base: str
    source: str
    merge_commit: str | None


class VcsProvider(Protocol):
    def get_pr(self, path: Path, url: str) -> PRReceipt: ...
    def find_pr(self, path: Path, *, source: str, target: str, head: str,
                draft: bool, marker: str) -> PRReceipt | None: ...
    def create_or_find_pr(self, path: Path, *, source: str, target: str, head: str,
                          title: str, body: str, draft: bool, marker: str) -> PRReceipt: ...


class GitHubProvider:
    def __init__(self, remote: str):
        url = urlsplit(remote_git.canonical_remote(remote, require_allowed=False))
        repo = url.path.removeprefix("/").removesuffix(".git")
        if url.hostname != "github.com" or url.port or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError("NOT_SUPPORTED: this remote supports Git transport but not managed PR operations")
        self.repo = repo
        self.slug = f"github.com/{repo}"

    def _gh(self, path: Path, *args: str) -> str:
        return remote_git.execute(["gh", *args, "--repo", self.slug], path, timeout=60, github_auth=True)

    def _receipt(self, row: dict) -> PRReceipt:
        if not isinstance(row, dict):
            raise ValueError("REMOTE_ERROR: invalid PR response")
        number = row.get("number")
        url = row.get("url", "")
        if (type(number) is not int or number <= 0 or not isinstance(url, str)
                or url.lower() != f"https://github.com/{self.repo}/pull/{number}".lower()
                or row.get("isCrossRepository") is not False):
            raise ValueError("REMOTE_MISMATCH: PR belongs to a different repository")
        state, draft, head = row.get("state"), row.get("isDraft"), row.get("headRefOid")
        base, source = row.get("baseRefName"), row.get("headRefName")
        merge = row.get("mergeCommit")
        if (state not in {"OPEN", "MERGED", "CLOSED"} or type(draft) is not bool
                or not isinstance(head, str) or not _SHA.fullmatch(head)
                or not isinstance(source, str) or not isinstance(base, str)
                or (merge is not None and (not isinstance(merge, dict) or not isinstance(merge.get("oid"), str)
                                          or not _SHA.fullmatch(merge["oid"])))):
            raise ValueError("REMOTE_ERROR: invalid PR receipt")
        return PRReceipt(number, url, state, draft, head, base, source, merge["oid"] if merge else None)

    def get_pr(self, path: Path, url: str) -> PRReceipt:
        match = re.fullmatch(rf"https://github\.com/{re.escape(self.repo)}/pull/([0-9]+)", url, re.I)
        if not match:
            raise ValueError("REMOTE_MISMATCH: PR URL does not match frozen remote")
        receipt = self._receipt(json.loads(self._gh(path, "pr", "view", match[1], "--json", _FIELDS)))
        if receipt.number != int(match[1]):
            raise ValueError("REMOTE_MISMATCH: PR number changed")
        return receipt

    def find_pr(self, path: Path, *, source: str, target: str, head: str,
                draft: bool, marker: str) -> PRReceipt | None:
        rows = json.loads(self._gh(path, "pr", "list", "--head", source, "--base", target,
                                   "--state", "all", "--limit", "100", "--json", _FIELDS))
        if not isinstance(rows, list) or len(rows) >= 100:
            raise ValueError("RECONCILE_REQUIRED: cannot establish a unique PR")
        matches = []
        for row in rows:
            receipt = self._receipt(row)
            if receipt.state == "CLOSED":
                continue
            if ((receipt.head, receipt.base, receipt.source, receipt.draft) != (head, target, source, draft)
                    or marker not in str(row.get("body", ""))):
                raise ValueError("STALE_HEAD: existing PR does not match the delivery intent")
            matches.append(receipt)
        if len(matches) > 1:
            raise ValueError("RECONCILE_REQUIRED: multiple PRs match delivery intent")
        return matches[0] if matches else None

    def create_or_find_pr(self, path: Path, *, source: str, target: str, head: str,
                          title: str, body: str, draft: bool, marker: str) -> PRReceipt:
        identity = dict(source=source, target=target, head=head, draft=draft, marker=marker)
        existing = self.find_pr(path, **identity)
        if existing:
            return existing
        # '=' form prevents title/body text from being interpreted as flags.
        command = ["pr", "create", "--head", source, "--base", target,
                   f"--title={title}", f"--body={body}"]
        if draft:
            command.append("--draft")
        try:
            self._gh(path, *command)
        except (OSError, ValueError):
            # A successful remote operation may have lost its response. Reconcile first.
            receipt = self.find_pr(path, **identity)
            if receipt is None:
                raise ValueError("RECONCILE_REQUIRED: remote PR result is uncertain; retry to reconcile") from None
            return receipt
        receipt = self.find_pr(path, **identity)
        if receipt is None:
            raise ValueError("RECONCILE_REQUIRED: PR was not confirmed by the remote")
        return receipt


def provider_for(remote: str) -> VcsProvider:
    return GitHubProvider(remote)


def capability_for(remote: str) -> dict[str, bool]:
    try:
        provider_for(remote)
        available = True
    except ValueError:
        available = False
    return {name: available for name in ("create_pr", "get_pr", "find_pr")}

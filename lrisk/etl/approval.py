"""Approval of mappings by pull request.

The rule is simple: a mapping is approved when the file is identical to the copy on the main
branch of the shared repository (origin/main). Getting it there takes a reviewed, merged pull
request, so GitHub's own controls (required reviewers, CODEOWNERS, branch protection) decide who
can approve. A mapping edited locally, or still waiting in a pull request, does not load.

The agent's draft goes to a new branch built in a temporary git worktree, so the person's current
checkout and uncommitted work are never touched.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class ApprovalError(Exception):
    """Git or GitHub could not do what was needed. The message says what to do."""


class GitApproval:
    def __init__(self, path_in_repo: Path, remote: str = "origin", base: str | None = None):
        self.remote = remote
        try:
            self.root = Path(self._git("rev-parse", "--show-toplevel", cwd=path_in_repo).strip())
        except ApprovalError:
            raise ApprovalError(f"{path_in_repo} is not inside a git repository. Mappings are approved by pull "
                                "request, so imports must run from a clone of the shared repository.")
        self.base = base or os.environ.get("LRISK_APPROVAL_BRANCH") or self._default_branch()
        self._fetched = False

    # ------------------------------------------------------------ plumbing
    def _git(self, *args, cwd: Path | None = None, input: str | None = None) -> str:
        r = subprocess.run(["git", *args], cwd=cwd or self.root, input=input, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise ApprovalError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
        return r.stdout

    def gh(self, *args, input: str | None = None) -> str:
        if not shutil.which("gh"):
            raise ApprovalError("The GitHub CLI (gh) is not installed. Install it and run `gh auth login`.")
        r = subprocess.run(["gh", *args], cwd=self.root, input=input, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise ApprovalError(f"gh {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
        return r.stdout

    def _default_branch(self) -> str:
        try:
            ref = self._git("symbolic-ref", "--short", f"refs/remotes/{self.remote}/HEAD").strip()
            return ref.split("/", 1)[1]
        except ApprovalError:
            return "main"

    def fetch(self) -> None:
        """Refresh our view of the main branch once per process. Offline: use the last fetched state."""
        if self._fetched:
            return
        try:
            self._git("fetch", "--quiet", self.remote, self.base)
        except ApprovalError:
            pass
        self._fetched = True

    def rel(self, path: Path) -> str:
        return Path(os.path.relpath(Path(path).resolve(), self.root.resolve())).as_posix()

    # ------------------------------------------------------------ approval
    def is_approved(self, path: Path) -> tuple[bool, str]:
        """(approved, reason). Approved means byte-identical to the file on the main branch."""
        self.fetch()
        ref = f"{self.remote}/{self.base}"
        try:
            on_main = self._git("show", f"{ref}:{self.rel(path)}")
        except ApprovalError:
            return False, f"it is not on {ref} yet, so it has not been approved (merged)"
        if on_main != Path(path).read_text():
            return False, f"the local file differs from the approved copy on {ref}"
        return True, f"matches {ref}"

    def approval_record(self, path: Path) -> str:
        """Who approved it, for the imports table: the commit on main, and the merged PR if GitHub says."""
        ref = f"{self.remote}/{self.base}"
        commit = self._git("log", "-1", "--format=%h", ref, "--", self.rel(path)).strip()
        record = f"{ref}@{commit}"
        try:
            prs = json.loads(self.gh("pr", "list", "--state", "merged", "--search", commit,
                                     "--json", "number,mergedBy,url", "--limit", "1"))
            if prs:
                who = (prs[0].get("mergedBy") or {}).get("login", "unknown")
                record += f" (PR #{prs[0]['number']}, merged by {who})"
        except (ApprovalError, ValueError):
            pass
        return record

    def open_draft(self, name: str) -> str | None:
        """URL of an open draft-mapping pull request for `name`, if any. Asking GitHub (not a local
        note) means a fresh machine, such as a GitHub Actions runner, still sees a draft in review."""
        prs = json.loads(self.gh("pr", "list", "--state", "open", "--limit", "100", "--json", "url,headRefName"))
        prefix = f"mapping/{name}-"
        return next((p["url"] for p in prs if p["headRefName"].startswith(prefix)), None)

    def pr_state(self, url: str) -> str:
        """OPEN | MERGED | CLOSED"""
        return json.loads(self.gh("pr", "view", url, "--json", "state"))["state"]

    # ------------------------------------------------------------ proposing
    def open_pr(self, path: Path, content: str, branch: str, title: str, body: str, commit_msg: str) -> str:
        """Commit `content` at `path` on a new branch off main and open a pull request. Returns its URL."""
        self.fetch()
        rel = self.rel(path)
        tmp = Path(tempfile.mkdtemp(prefix="lrisk-mapping-"))
        wt = tmp / "wt"
        try:
            self._git("worktree", "add", "--quiet", "-b", branch, str(wt), f"{self.remote}/{self.base}")
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            self._git("add", rel, cwd=wt)
            self._git("commit", "--quiet", "-F", "-", cwd=wt, input=commit_msg)
            self._git("push", "--quiet", "-u", self.remote, branch, cwd=wt)
            url = self.gh("pr", "create", "--base", self.base, "--head", branch, "--title", title,
                          "--body-file", "-", input=body).strip().splitlines()[-1]
        finally:
            for cleanup in (("worktree", "remove", "--force", str(wt)), ("branch", "-D", branch)):
                try:   # the branch lives on GitHub now; no need to leave a copy in the person's clone
                    self._git(*cleanup)
                except ApprovalError:
                    pass
            shutil.rmtree(tmp, ignore_errors=True)
        return url

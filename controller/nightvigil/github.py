"""The few GitHub REST calls Nightvigil makes: open an issue, and propose a file change as a pull request.

It never merges, never pushes to an existing branch, and never deletes anything.
"""
from __future__ import annotations

import base64
import re

import httpx

REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, token: str, api: str = "https://api.github.com", *, client: httpx.Client | None = None):
        self.http = client or httpx.Client(base_url=api, timeout=20)
        self.http.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                  "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nightvigil"})

    def _req(self, method: str, path: str, ok=(200, 201), **kw) -> dict:
        try:
            r = self.http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise GitHubError(f"{method} {path}: {type(e).__name__}") from e
        if r.status_code not in ok:
            msg = ""
            try:
                msg = r.json().get("message", "")
            except ValueError:
                pass
            raise GitHubError(f"{method} {path}: {r.status_code} {msg}"[:300])
        return r.json() if r.content else {}

    @staticmethod
    def _repo(repo: str) -> str:
        if not REPO.match(repo):
            raise GitHubError(f"not a repository name: {repo!r}")
        return repo

    def create_issue(self, repo: str, title: str, body: str) -> str:
        return self._req("POST", f"/repos/{self._repo(repo)}/issues", json={"title": title, "body": body})["html_url"]

    def default_branch(self, repo: str) -> str:
        return self._req("GET", f"/repos/{self._repo(repo)}")["default_branch"]

    def get_file(self, repo: str, path: str, ref: str) -> tuple[str, str]:
        """(text, blob sha)"""
        d = self._req("GET", f"/repos/{self._repo(repo)}/contents/{path}", params={"ref": ref})
        if not isinstance(d, dict) or d.get("type") != "file":
            raise GitHubError(f"{path} is not a file")
        return base64.b64decode(d["content"]).decode("utf-8"), d["sha"]

    def branch_head(self, repo: str, branch: str) -> str:
        return self._req("GET", f"/repos/{self._repo(repo)}/git/ref/heads/{branch}")["object"]["sha"]

    def create_branch(self, repo: str, name: str, sha: str) -> None:
        self._req("POST", f"/repos/{self._repo(repo)}/git/refs", json={"ref": f"refs/heads/{name}", "sha": sha})

    def put_file(self, repo: str, path: str, text: str, blob_sha: str, branch: str, message: str) -> None:
        self._req("PUT", f"/repos/{self._repo(repo)}/contents/{path}",
                  json={"message": message, "content": base64.b64encode(text.encode()).decode(), "sha": blob_sha,
                        "branch": branch})

    def open_pr(self, repo: str, head: str, base: str, title: str, body: str) -> str:
        return self._req("POST", f"/repos/{self._repo(repo)}/pulls",
                         json={"title": title, "head": head, "base": base, "body": body,
                               "maintainer_can_modify": True})["html_url"]

import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from engineering_factory.agents.base import AgentUnavailable, RunFunction, run_contained
from engineering_factory.report import one_line

GH_TIMEOUT = timedelta(seconds=60)
PAGE_SIZE = 100
GONE_MARKS = ("HTTP 404", "HTTP 410")

type Json = dict[str, Any]


class GhError(Exception):
    pass


class GhNotFound(GhError):
    pass


class Gh:
    def __init__(self, host: str, run: RunFunction = run_contained) -> None:
        self._host = host
        self._run = run

    def search(self, query: str) -> list[Json]:
        pages = self._pages("search/issues", {"q": query})
        if any(page["incomplete_results"] for page in pages):
            raise GhError(f"search results incomplete for: {one_line(query)}")
        return [hit for page in pages for hit in cast(list[Json], page["items"])]

    def comments(self, owner: str, repo: str, number: int, *, pull_request: bool) -> list[Json]:
        issue_comments = self._flat(f"repos/{owner}/{repo}/issues/{number}/comments")
        if not pull_request:
            return issue_comments
        review_comments = self._flat(f"repos/{owner}/{repo}/pulls/{number}/comments")
        return [*issue_comments, *review_comments, *self.reviews(owner, repo, number)]

    def reviews(self, owner: str, repo: str, number: int) -> list[Json]:
        return self._flat(f"repos/{owner}/{repo}/pulls/{number}/reviews")

    def timeline(self, owner: str, repo: str, number: int) -> list[Json]:
        return self._flat(f"repos/{owner}/{repo}/issues/{number}/timeline")

    def issue(self, owner: str, repo: str, number: int) -> Json | None:
        try:
            return cast(Json, self._json([f"repos/{owner}/{repo}/issues/{number}"]))
        except GhNotFound:
            return None

    def requested_reviewers(self, owner: str, repo: str, number: int) -> tuple[set[str], set[str]]:
        pages = self._pages(f"repos/{owner}/{repo}/pulls/{number}/requested_reviewers")
        users = {user["login"] for page in pages for user in cast(list[Json], page["users"])}
        teams = {team["slug"] for page in pages for team in cast(list[Json], page["teams"])}
        return users, teams

    def _flat(self, path: str) -> list[Json]:
        return [entry for page in self._pages(path) for entry in cast(list[Json], page)]

    def _pages(self, path: str, fields: dict[str, str] | None = None) -> list[Any]:
        return cast(list[Any], self._json(["--paginate", "--slurp", path], fields))

    def _json(self, tail: Sequence[str], fields: dict[str, str] | None = None) -> Any:
        parameters = {"per_page": str(PAGE_SIZE), **(fields or {})}
        argv = ["gh", "api", "--hostname", self._host, "-X", "GET"]
        for name, value in parameters.items():
            argv += ["-f", f"{name}={value}"]
        argv += tail
        try:
            result = self._run(argv, Path.cwd(), GH_TIMEOUT)
        except AgentUnavailable as error:
            raise GhError(str(error)) from error
        if result.timed_out:
            raise GhError(f"gh did not answer within {GH_TIMEOUT.seconds} seconds")
        if result.returncode != 0:
            detail = one_line(result.stderr)
            raise (GhNotFound if any(mark in result.stderr for mark in GONE_MARKS) else GhError)(f"gh failed: {detail}")
        try:
            return json.loads(result.stdout)
        except ValueError as error:
            raise GhError("gh returned text that is not JSON") from error

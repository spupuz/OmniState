"""Concurrency + correctness coverage for GithubClient.scan.

Per-account GraphQL scans are independent network calls; scan() must run them
concurrently so wall-clock time is bounded by the slowest account, not the sum.
No network is used: scan_graphql is stubbed with sleeps.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from github_client import GithubClient


def _base_repo(login: str, *, fork: bool = False, open_prs: int = 1) -> dict:
    return {
        "owner": login,
        "name": "repo",
        "fullName": f"{login}/repo",
        "url": f"https://github.com/{login}/repo",
        "stars": 1,
        "language": "Python",
        "fork": fork,
        "archived": False,
        "private": False,
        "updatedRaw": None,
        "openPRs": open_prs,
        "draftPRs": 0,
        "noReviewer": 0,
        "stalePRs": 0,
        "oldestPRDate": None,
        "oldestPRDays": 0,
        "openIssues": 0,
    }


def _stub_graphql(delays: dict[str, float], results: dict[str, dict]):
    calls: list[str] = []
    started: dict[str, float] = {}
    finished: dict[str, float] = {}

    def scan_graphql(self, login, *, extended, include_collab):
        calls.append(login)
        started[login] = time.monotonic()
        time.sleep(delays[login])
        finished[login] = time.monotonic()
        return results[login]

    return scan_graphql, calls, started, finished


def test_concurrent_account_scans_overlap() -> None:
    delays = {"alice": 0.2, "bob": 0.2, "carol": 0.2}
    results = {
        login: {"repos": [_base_repo(login, open_prs=3)], "authors": {"a": 1}, "labels": {"bug": 1}}
        for login in delays
    }
    scan_graphql, calls, started, finished = _stub_graphql(delays, results)
    GithubClient.scan_graphql = scan_graphql  # type: ignore[method-assignment]
    client = GithubClient(token="token")

    t0 = time.monotonic()
    out = client.scan(["alice", "bob", "carol"], extended=True)
    elapsed = time.monotonic() - t0

    # Concurrent: three 0.2 s scans must finish in ~0.2 s, not ~0.6 s.
    assert elapsed < 0.45, f"scans ran sequentially: {elapsed:.2f}s"
    assert calls == ["alice", "bob", "carol"], calls
    # Every account scan must overlap the others.
    first_finish = min(finished.values())
    assert all(s < first_finish for s in started.values()), (started, finished)

    # Results merged in account order, counters summed.
    assert [r["fullName"] for r in out["repos"]] == ["alice/repo", "bob/repo", "carol/repo"]
    assert out["totalRepos"] == 3
    assert out["totalPRs"] == 9
    assert out["authors"] == {"a": 3}
    assert out["labels"] == {"bug": 3}
    assert out["method"] == "graphql"


def test_rest_mode_unchanged() -> None:
    listed: list[str] = []

    def list_repos_rest(self, login):
        listed.append(login)
        return [_base_repo(login)]

    def count_rest(self, repos):
        for r in repos:
            r["openPRs"] = 2

    GithubClient.list_repos_rest = list_repos_rest  # type: ignore[method-assignment]
    GithubClient.count_rest = count_rest  # type: ignore[method-assignment]
    client = GithubClient(token="")

    out = client.scan(["alice", "bob"], extended=True)
    assert listed == ["alice", "bob"], listed
    assert [r["fullName"] for r in out["repos"]] == ["alice/repo", "bob/repo"]
    assert out["totalRepos"] == 2
    assert out["totalPRs"] == 4
    assert out["method"] == "rest"


def test_filters_and_errors() -> None:
    delays = {"alice": 0.05, "bob": 0.05}
    results = {
        login: {"repos": [_base_repo(login, fork=(login == "bob"))], "authors": {}, "labels": {}}
        for login in delays
    }
    scan_graphql, *_ = _stub_graphql(delays, results)
    GithubClient.scan_graphql = scan_graphql  # type: ignore[method-assignment]
    client = GithubClient(token="token")

    out = client.scan(["alice", "bob"], extended=True, include_forks=False)
    assert [r["fullName"] for r in out["repos"]] == ["alice/repo"]
    assert out["totalPRs"] == 1

    def boom(self, login, *, extended, include_collab):
        raise RuntimeError("GitHub rate limit reached (GraphQL).")

    GithubClient.scan_graphql = boom  # type: ignore[method-assignment]
    try:
        client.scan(["alice", "bob"], extended=True)
        raise AssertionError("expected RuntimeError to propagate")
    except RuntimeError:
        pass


if __name__ == "__main__":
    test_concurrent_account_scans_overlap()
    print("✓ concurrent account scans overlap (wall-clock < sum of per-account delays)")
    test_rest_mode_unchanged()
    print("✓ REST mode unchanged and sequential per account")
    test_filters_and_errors()
    print("✓ fork filtering and error propagation unchanged")
    print("ALL OK")

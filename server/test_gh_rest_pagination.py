"""REST pagination coverage for GithubClient.list_repos_rest.

Each paginated GitHub response must be decoded once, not twice, while keeping
pagination and empty/error-page behavior unchanged. No network is used.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import github_client
from github_client import GithubClient


class _FakeResponse:
    def __init__(self, status_code: int, payload: list[dict]):
        self.status_code = status_code
        self._payload = payload
        self.json_calls = 0

    def json(self):
        self.json_calls += 1
        return self._payload


def test_list_repos_rest_parses_each_page_once() -> None:
    full_page = [{"full_name": f"alice/repo-{i}"} for i in range(100)]
    last_page = [{"full_name": "alice/last"}]
    pages = {
        1: _FakeResponse(200, full_page),
        2: _FakeResponse(200, last_page),
    }

    def fake_get(*, url: str, headers: dict, timeout: float, follow_redirects: bool = False, retries: int = 3):
        page = int(url.rsplit("page=", 1)[1].split("&", 1)[0])
        return pages[page]

    with patch.object(github_client, "_get", side_effect=fake_get):
        repos = GithubClient(token="").list_repos_rest("alice")

    assert len(repos) == 101
    assert repos[-1]["fullName"] == "alice/last"
    assert all(p.json_calls == 1 for p in pages.values()), {k: p.json_calls for k, p in pages.items()}


def test_list_repos_rest_stops_on_empty_page() -> None:
    pages = {
        1: _FakeResponse(200, [{"full_name": f"alice/repo-{i}"} for i in range(100)]),
        2: _FakeResponse(200, []),
    }

    def fake_get(*, url: str, headers: dict, timeout: float, follow_redirects: bool = False, retries: int = 3):
        page = int(url.rsplit("page=", 1)[1].split("&", 1)[0])
        return pages[page]

    with patch.object(github_client, "_get", side_effect=fake_get):
        repos = GithubClient(token="").list_repos_rest("alice")

    assert len(repos) == 100
    assert all(p.json_calls == 1 for p in pages.values())


if __name__ == "__main__":
    test_list_repos_rest_parses_each_page_once()
    test_list_repos_rest_stops_on_empty_page()
    print("ALL OK")

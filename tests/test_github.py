from __future__ import annotations

from email.message import Message
from io import BytesIO
from typing import Any
from urllib import request as urllib_request
from urllib.request import Request
from urllib.response import addinfourl

import pytest

from scheduler.github import GitHubClient, GitHubError


def test_same_origin_pagination_keeps_the_configured_api_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    next_page = "https://enterprise.example:443/api/v3/repos?page=2"

    def open_page(request: Request) -> tuple[int, dict[str, str], bytes]:
        seen.append(request.full_url)
        assert request.get_header("Authorization") == "Bearer synthetic-token"
        if len(seen) == 1:
            return 200, {"Link": f'<{next_page}>; rel="next"'}, b'[{"id": 1}]'
        return 200, {}, b'[{"id": 2}]'

    client = GitHubClient(
        "synthetic-token", api_url="https://enterprise.example/api/v3"
    )
    monkeypatch.setattr(client, "_open", open_page)
    assert client.list_org_repos("example") == [{"id": 1}, {"id": 2}]
    assert seen == [
        "https://enterprise.example/api/v3/orgs/example/repos?type=all&per_page=100",
        next_page,
    ]


def test_pagination_stops_at_a_different_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def open_page(request: Request) -> tuple[int, dict[str, str], bytes]:
        seen.append(request.full_url)
        return (
            200,
            {"Link": '<https://another.example/repos>; rel="next"'}
            if len(seen) == 1
            else {},
            b"[]",
        )

    client = GitHubClient("synthetic-token", api_url="https://enterprise.example")
    monkeypatch.setattr(client, "_open", open_page)
    with pytest.raises(GitHubError, match="outside the configured API origin"):
        client.list_org_repos("example")
    assert len(seen) == 1


def test_dispatch_preserves_the_existing_request_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, str, dict[str, Any]]] = []

    def request(method: str, path: str, body: dict[str, Any]) -> tuple[int, dict, None]:
        sent.append((method, path, body))
        return 204, {}, None

    client = GitHubClient("synthetic-token")
    monkeypatch.setattr(client, "_request", request)
    client.dispatch_workflow("example", "project", "probe.yml", "main")
    client.dispatch_workflow(
        "example", "project", "probe.yml", "main", inputs={"dispatch_id": "synthetic"}
    )
    endpoint = "/repos/example/project/actions/workflows/probe.yml/dispatches"
    assert sent == [
        ("POST", endpoint, {"ref": "main"}),
        ("POST", endpoint, {"ref": "main", "inputs": {"dispatch_id": "synthetic"}}),
    ]


def test_transport_only_follows_redirects_within_the_api_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_build_opener = urllib_request.build_opener
    target = "https://enterprise.example:443/api/v3/renamed"
    destinations: list[str] = []

    class SyntheticHTTPS(urllib_request.HTTPSHandler):
        def https_open(self, request: Request) -> addinfourl:
            destinations.append(request.full_url)
            headers = Message()
            if request.full_url.endswith("/renamed"):
                status, payload = 200, b'{"id": 1}'
            else:
                status, payload = 302, b""
                headers["Location"] = target
            response = addinfourl(BytesIO(payload), headers, request.full_url, status)
            response.msg = "Synthetic response"
            return response

    def build_opener(
        *handlers: urllib_request.BaseHandler,
    ) -> urllib_request.OpenerDirector:
        return original_build_opener(
            *handlers, SyntheticHTTPS(), urllib_request.ProxyHandler({})
        )

    monkeypatch.setattr(urllib_request, "build_opener", build_opener)
    client = GitHubClient(
        "synthetic-token", api_url="https://enterprise.example/api/v3"
    )
    original_url = "https://enterprise.example/api/v3/repos/example/project"

    assert client.get_repo("example", "project") == {"id": 1}
    assert destinations == [original_url, target]

    destinations.clear()
    target = "https://enterprise.example:8443/api/v3/renamed"
    with pytest.raises(GitHubError, match="outside the configured API origin"):
        client.get_repo("example", "project")
    assert destinations == [original_url]


def test_query_only_pagination_keeps_the_current_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls: list[str] = []

    def open_page(request: Request) -> tuple[int, dict[str, str], bytes]:
        urls.append(request.full_url)
        return (
            200,
            {"Link": '<?page=2>; rel="next"'} if len(urls) == 1 else {},
            b"[]",
        )

    client = GitHubClient(
        "synthetic-token", api_url="https://enterprise.example/api/v3"
    )
    monkeypatch.setattr(client, "_open", open_page)
    client.list_org_repos("example")
    endpoint = "https://enterprise.example/api/v3/orgs/example/repos"
    assert urls == [endpoint + "?type=all&per_page=100", endpoint + "?page=2"]

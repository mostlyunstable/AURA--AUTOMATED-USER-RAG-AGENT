import hashlib
import hmac
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.domain.llm.interfaces import LLMRequest
from core.domain.pull_requests.entities import PullRequest
from core.domain.pull_requests.enums import PullRequestProvider, PullRequestStatus
from core.infrastructure.github.client import (
    GitHubHttpClient,
    parse_github_webhook_event,
    verify_github_webhook_signature,
)
from core.infrastructure.github.interfaces import GitHubPullRequest
from core.infrastructure.github.provider import GitHubProviderImpl
from core.infrastructure.llm.nvidia_provider import NvidiaLLMProvider


def _make_gh_pr(
    *, state: str, draft: bool = False, merged_at=None
) -> GitHubPullRequest:
    now = datetime.now(timezone.utc)
    return GitHubPullRequest(
        number=42,
        title="Test PR",
        body="desc",
        state=state,
        source_branch="feature/x",
        target_branch="main",
        source_commit_sha="abc123",
        merge_commit_sha="def456" if merged_at else None,
        author_login="dev",
        created_at=now,
        updated_at=now,
        merged_at=merged_at,
        merged_by="maintainer" if merged_at else None,
        url="https://github.com/org/repo/pull/42",
        diff_url="https://github.com/org/repo/pull/42.diff",
        commits_url="https://github.com/org/repo/pull/42/commits",
        reviews_url="https://github.com/org/repo/pull/42/reviews",
        draft=draft,
    )


@pytest.mark.asyncio
async def test_update_verification_check_run_preserves_owner_and_repo(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-token")
    provider = GitHubProviderImpl()
    provider.client.update_check_run = AsyncMock(return_value=MagicMock())

    await provider.update_verification_check_run(
        owner="myorg",
        repo="myrepo",
        check_run_id=99,
        in_progress=False,
        success=True,
        summary="all good",
    )

    args, _ = provider.client.update_check_run.await_args
    assert args[0] == "myorg"
    assert args[1] == "myrepo"
    assert args[2] == 99
    assert args[4] == "success"


@pytest.mark.asyncio
async def test_sync_pull_request_status_detects_merged_and_draft(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-token")
    provider = GitHubProviderImpl()
    from uuid import uuid4

    pr = PullRequest(
        mission_id=uuid4(),
        task_execution_id=uuid4(),
        provider=PullRequestProvider.GITHUB,
        provider_pr_id=42,
        source_branch="feature/x",
        title="Test",
        status=PullRequestStatus.OPEN,
    )

    provider.client.get_pull_request = AsyncMock(
        return_value=_make_gh_pr(state="open", draft=True)
    )
    synced = await provider.sync_pull_request_status(pr, "org", "repo")
    assert synced is not None and synced.status == PullRequestStatus.DRAFT

    provider.client.get_pull_request = AsyncMock(
        return_value=_make_gh_pr(state="closed", merged_at=datetime.now(timezone.utc))
    )
    synced = await provider.sync_pull_request_status(pr, "org", "repo")
    assert synced is not None and synced.status == PullRequestStatus.MERGED


@pytest.mark.asyncio
async def test_merge_pull_request_omits_none_fields():
    client = GitHubHttpClient(token="dummy")
    client.request = AsyncMock(return_value={"merged": True})

    ok = await client.merge_pull_request("org", "repo", 7, merge_method="squash")
    assert ok is True
    sent_json = client.request.await_args.kwargs["json"]
    assert sent_json == {"merge_method": "squash"}


def test_webhook_helpers_work_without_github_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_APP_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "topsecret")

    payload = json.dumps({"action": "opened"}).encode()
    sig = "sha256=" + hmac.new(b"topsecret", payload, hashlib.sha256).hexdigest()

    assert verify_github_webhook_signature(payload, sig) is True
    assert verify_github_webhook_signature(payload, "sha256=bad") is False

    event = parse_github_webhook_event(payload, sig, "pull_request", delivery_id="d-1")
    assert event is not None
    assert event.delivery_id == "d-1"
    assert event.timestamp.tzinfo is not None


@pytest.mark.asyncio
async def test_nvidia_provider_omits_null_response_format():
    provider = NvidiaLLMProvider(api_key="test-key")
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "id": "req-1",
                "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, json=None, headers=None):
            captured["payload"] = json
            return FakeResp()

    with patch("core.infrastructure.llm.nvidia_provider.httpx.AsyncClient", FakeClient):
        req = LLMRequest(
            provider="nvidia",
            model="test-model",
            system_prompt="sys",
            user_prompt="user",
            response_format=None,
        )
        resp = await provider.generate(req)

    assert resp.content == "hello"
    assert "response_format" not in captured["payload"]

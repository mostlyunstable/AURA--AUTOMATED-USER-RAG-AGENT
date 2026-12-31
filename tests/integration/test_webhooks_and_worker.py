import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from apps.api.main import app, get_mission_service
from apps.worker.main import create_worker_services
from core.application.mission_service import MissionService
from core.application.tool_gateway import ToolGatewayImpl
from core.application.verification_engine import VerificationEngine
from core.application.worker_coordinator import WorkerCoordinator
from core.domain.llm.interfaces import LLMProvider, LLMRequest, LLMResponse
from core.domain.missions.enums import MissionStatus
from core.domain.pull_requests.entities import PullRequest
from core.domain.pull_requests.enums import PullRequestProvider, PullRequestStatus
from core.domain.tasks.entities import Task, TaskExecution
from core.domain.tasks.enums import TaskExecutionStatus, TaskStatus, TaskType
from core.infrastructure.database.repositories import SQLAlchemyUnitOfWork


class FinishTaskLLMProvider(LLMProvider):
    async def generate(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(
            content=json.dumps(
                {
                    "action_type": "FINISH_TASK",
                    "target": "task",
                    "arguments": {"summary": "done", "success": True},
                    "rationale": "all complete",
                    "expected_result": "task succeeds",
                    "confidence": 1.0,
                }
            ),
            provider="fake",
            model="fake",
            input_tokens=5,
            output_tokens=5,
            latency_ms=1.0,
            request_id="req-1",
            finish_reason="stop",
        )


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.mark.asyncio
async def test_github_webhook_updates_pr_without_token(migrated_engine, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_APP_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "whsec_test")

    session_factory = async_sessionmaker(migrated_engine, expire_on_commit=False)

    async def override_get_mission_service():
        return MissionService(SQLAlchemyUnitOfWork(session_factory))

    app.dependency_overrides[get_mission_service] = override_get_mission_service
    try:
        uow = SQLAlchemyUnitOfWork(session_factory)
        service = MissionService(uow)
        mission = await service.create_mission(
            title="Webhook Mission",
            description="desc",
            repository_id="myorg/myrepo",
            source="github",
        )
        task = Task(
            mission_id=mission.id,
            title="T",
            description="D",
            task_type=TaskType.IMPLEMENTATION,
        )
        execution = TaskExecution(
            task_id=task.id,
            attempt_number=1,
            status=TaskExecutionStatus.SUCCEEDED,
        )
        pr = PullRequest(
            mission_id=mission.id,
            task_execution_id=execution.id,
            provider=PullRequestProvider.GITHUB,
            provider_pr_id=123,
            source_branch="feature/webhook",
            title="PR 123",
            status=PullRequestStatus.OPEN,
        )
        async with uow:
            await uow.tasks.create(task)
            await uow.task_executions.add(execution)
            await uow.pull_requests.create(pr)
            await uow.commit()

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Invalid signature -> 401
            bad_resp = await client.post(
                "/webhooks/github",
                content=b"{}",
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-Hub-Signature-256": "sha256=invalid",
                },
            )
            assert bad_resp.status_code == 401

            # Push event updates source_commit_sha
            push_body = json.dumps(
                {
                    "ref": "refs/heads/feature/webhook",
                    "after": "newsha999",
                    "repository": {
                        "owner": {"login": "myorg"},
                        "name": "myrepo",
                    },
                }
            ).encode()
            push_resp = await client.post(
                "/webhooks/github",
                content=push_body,
                headers={
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": "deliv-1",
                    "X-Hub-Signature-256": _sign(push_body, "whsec_test"),
                },
            )
            assert push_resp.status_code == 200

            # PR closed + merged updates status to MERGED
            pr_body = json.dumps(
                {
                    "action": "closed",
                    "pull_request": {
                        "number": 123,
                        "merged": True,
                        "merge_commit_sha": "mergesha1",
                        "merged_at": datetime.now(timezone.utc).isoformat(),
                        "merged_by": {"login": "reviewer"},
                        "head": {"sha": "headsha2"},
                        "html_url": "https://github.com/myorg/myrepo/pull/123",
                    },
                    "repository": {
                        "owner": {"login": "myorg"},
                        "name": "myrepo",
                    },
                }
            ).encode()
            pr_resp = await client.post(
                "/webhooks/github",
                content=pr_body,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "deliv-2",
                    "X-Hub-Signature-256": _sign(pr_body, "whsec_test"),
                },
            )
            assert pr_resp.status_code == 200

        async with SQLAlchemyUnitOfWork(session_factory) as verify_uow:
            updated_pr = await verify_uow.pull_requests.get(pr.id)
            assert updated_pr is not None
            assert updated_pr.status == PullRequestStatus.MERGED
            assert updated_pr.source_commit_sha == "headsha2"
            assert updated_pr.merge_commit_sha == "mergesha1"
            assert updated_pr.merged_by == "reviewer"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_worker_services_and_poll_end_to_end(
    migrated_engine, tmp_path, monkeypatch
):
    monkeypatch.setenv("AURA_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)

    session_factory = async_sessionmaker(migrated_engine, expire_on_commit=False)

    def uow_factory():
        return SQLAlchemyUnitOfWork(session_factory)

    # First call persists the default agent; second call reuses it.
    services1 = await create_worker_services(uow_factory)
    services2 = await create_worker_services(uow_factory)
    assert services1["agent"].id == services2["agent"].id

    # Verify concrete factory wiring (no Protocol instantiation / missing args)
    gw = services1["tool_gateway_factory"](uow_factory())
    assert isinstance(gw, ToolGatewayImpl)
    ve = services1["verification_factory"](uow_factory())
    assert isinstance(ve, VerificationEngine)
    runtime = services1["agent_runtime_factory"](uow_factory())
    assert runtime.update_task_status is False

    # Override LLM with a deterministic FINISH_TASK responder and run one task end-to-end.
    services1["llm_provider"] = FinishTaskLLMProvider()

    def finish_runtime_factory(uow):
        from core.application.agent_runtime import CodingAgentRuntime

        return CodingAgentRuntime(
            uow=uow,
            llm_provider=services1["llm_provider"],
            tool_gateway=services1["tool_gateway_factory"](uow),
            agent_policy=services1["agent_policy"],
            agent=services1["agent"],
            update_task_status=False,
        )

    mission_service = MissionService(uow_factory())
    mission = await mission_service.create_mission(
        title="Worker E2E",
        description="desc",
        repository_id=str(tmp_path / "nonexistent-repo"),
        source="api",
    )
    for target in (
        MissionStatus.PLANNING,
        MissionStatus.PLANNED,
        MissionStatus.APPROVED_FOR_EXECUTION,
        MissionStatus.EXECUTING,
    ):
        await mission_service.update_mission_status(mission.id, target)

    task = Task(
        mission_id=mission.id,
        title="Implement feature",
        description="Complete task",
        task_type=TaskType.IMPLEMENTATION,
        status=TaskStatus.QUEUED,
    )
    async with uow_factory() as uow:
        await uow.tasks.create(task)
        await uow.commit()

    coordinator = WorkerCoordinator(
        uow_factory=uow_factory,
        mission_id=mission.id,
        agent=services1["agent"],
        execution_service_factory=services1["execution_service_factory"],
        agent_runtime_factory=finish_runtime_factory,
        verification_factory=services1["verification_factory"],
        worker_name="test-worker-e2e",
        capabilities=["CODING", "TESTING"],
        poll_interval_seconds=0.1,
    )
    await coordinator.register()
    coordinator.running = True
    try:
        execution = await coordinator.poll_once()
        assert execution is not None
    finally:
        await coordinator.shutdown(graceful=False)

    async with uow_factory() as uow:
        final_task = await uow.tasks.get(task.id)
        final_exec = await uow.task_executions.get(execution.id)
        assert final_task is not None
        assert final_exec is not None
        assert final_exec.task_id == task.id
        # Agent run completed and was recorded against the persisted agent FK
        runs = await uow.agent_runs.get_by_task_execution(execution.id)
        assert len(runs) == 1
        assert runs[0].status.value == "COMPLETED"

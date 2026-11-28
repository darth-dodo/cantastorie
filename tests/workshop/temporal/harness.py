"""Runs StoryRunWorkflow on the local time-skipping test server (task group 2).

The worker is set up as group 3's will be: the app's client (codec on), the
shared sandbox runner, and the activities on a one-thread executor with one
activity at a time. No Temporal Cloud call is made, ever.
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import boto3
import pytest
from moto import mock_aws
from pydantic import SecretStr
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from src.workshop.records import RunRecord, RunStore, StoryRequest, new_run
from src.workshop.temporal.activities import RunRef, StoryActivities
from src.workshop.temporal.client import connect
from src.workshop.temporal.sandbox import WORKFLOW_RUNNER
from src.workshop.temporal.workflow import StoryRunWorkflow, start_story_run
from tests.workshop.temporal.fakes import PENDING_BUCKET, PUBLIC_BUCKET, Fakes, settings

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from mypy_boto3_s3 import S3Client

    from src.config import Settings

# A fixed test-only key, so a recorded history can be replayed in CI.
TEST_PAYLOAD_KEY = b"cantastorie-test-payload-key-32b"
FAMILY_TOKEN = "f" * 32


@pytest.fixture(scope="module")
def loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="module")
def env(loop: asyncio.AbstractEventLoop) -> Iterator[WorkflowEnvironment]:
    environment = loop.run_until_complete(
        WorkflowEnvironment.start_time_skipping(
            download_dest_dir=os.environ.get("TEMPORAL_TEST_SERVER_DIR")
        )
    )
    yield environment
    loop.run_until_complete(environment.shutdown())


@pytest.fixture
def s3() -> Iterator[S3Client]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=PUBLIC_BUCKET)
        client.create_bucket(Bucket=PENDING_BUCKET)
        yield client


def engine_settings(root: Path, env: WorkflowEnvironment) -> Settings:
    return settings(root).model_copy(
        update={
            "temporal_address": env.client.service_client.config.target_host,
            "temporal_namespace": env.client.namespace,
            "temporal_api_key": SecretStr("local-test-server-ignores-this"),
            "temporal_payload_key": SecretStr(base64.b64encode(TEST_PAYLOAD_KEY).decode()),
        }
    )


@dataclass
class Outcome:
    record: RunRecord
    handle: WorkflowHandle[StoryRunWorkflow, str]
    result: str | None
    failure: WorkflowFailureError | None
    scheduled: list[str] = field(default_factory=list)
    started_attempts: dict[str, list[int]] = field(default_factory=dict)


@dataclass
class Harness:
    """One run's settings, store and bucket, and a way to run it on a worker."""

    env: WorkflowEnvironment
    settings: Settings
    s3: S3Client
    task_queue: str = field(default_factory=lambda: f"story-runs-{uuid.uuid4().hex}")

    @property
    def store(self) -> RunStore:
        return RunStore(self.settings, client=self.s3)

    def submit(self, request: StoryRequest, run_id: str | None = None) -> RunRef:
        record = new_run(FAMILY_TOKEN, request, engine="temporal")
        if run_id is not None:
            record = record.model_copy(update={"id": run_id})
        self.store.save(record)
        return RunRef(run_id=record.id, family_token=FAMILY_TOKEN)

    async def client(self) -> Client:
        """The app's client (codec on), with the test server's time-skipping hook,
        so retry backoffs and heartbeat timeouts pass instantly while a test
        awaits a result."""
        config = (await connect(self.settings, tls=False)).config()
        config["interceptors"] = self.env.client.config()["interceptors"]
        return Client(**config)

    def worker(
        self,
        client: Client,
        fakes: Fakes,
        executor: ThreadPoolExecutor,
        *,
        graceful_shutdown: timedelta = timedelta(0),
        activities: StoryActivities | None = None,
    ) -> Worker:
        if activities is None:
            activities = self.activities(fakes)
        return Worker(
            client,
            task_queue=self.task_queue,
            workflows=[StoryRunWorkflow],
            activities=activities.registered(),
            activity_executor=executor,
            max_concurrent_activities=1,
            workflow_runner=WORKFLOW_RUNNER,
            graceful_shutdown_timeout=graceful_shutdown,
        )

    def activities(self, fakes: Fakes) -> StoryActivities:
        return StoryActivities(self.settings, self.store, s3=self.s3, providers=fakes.providers())

    async def run(self, run: RunRef, fakes: Fakes) -> Outcome:
        client = await self.client()
        with ThreadPoolExecutor(max_workers=1) as executor:
            async with self.worker(client, fakes, executor):
                handle = await start_story_run(client, run, task_queue=self.task_queue)
                return await self.outcome(run, handle)

    async def outcome(self, run: RunRef, handle: WorkflowHandle[StoryRunWorkflow, str]) -> Outcome:
        result: str | None = None
        failure: WorkflowFailureError | None = None
        try:
            result = await handle.result()
        except WorkflowFailureError as error:
            failure = error
        record = self.store.load(run.family_token, run.run_id)
        assert record is not None
        outcome = Outcome(record=record, handle=handle, result=result, failure=failure)
        history = await handle.fetch_history()
        names: dict[int, str] = {}
        for event in history.events:
            if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
                name = event.activity_task_scheduled_event_attributes.activity_type.name
                names[event.event_id] = name
                outcome.scheduled.append(name)
            elif event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED:
                started = event.activity_task_started_event_attributes
                name = names[started.scheduled_event_id]
                outcome.started_attempts.setdefault(name, []).append(started.attempt)
        return outcome


def harness(env: WorkflowEnvironment, root: Path, s3: S3Client) -> Harness:
    return Harness(env=env, settings=engine_settings(root, env), s3=s3)

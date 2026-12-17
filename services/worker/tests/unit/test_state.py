import threading
from datetime import timedelta
from typing import Any

import pytest
from selfheal_contracts import JobError, JobResult, JobStatus, new_ulid
from worker.aws import AwsClients
from worker.errors import InvalidTransitionError, LeaseLostError, TransientError
from worker.repo.state import AcquireKind, JobStateRepository, assert_transition

from tests.conftest import JOBS
from tests.helpers import FakeClock, get_job_item, make_job, put_job

RESULT = JobResult(data={"title": "x"}, selectors_used={"title": "h1"}, healed_fields=[])


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def repo(clients: AwsClients, clock: FakeClock) -> JobStateRepository:
    return JobStateRepository(clients.dynamodb, JOBS, clock=clock)


@pytest.fixture
def job_id(clients: AwsClients) -> str:
    record = make_job()
    put_job(clients.dynamodb(), JOBS, record)
    return record.job_id


@pytest.mark.parametrize(
    ("source", "target", "ok"),
    [
        (JobStatus.QUEUED, JobStatus.RUNNING, True),
        (JobStatus.RUNNING, JobStatus.RUNNING, True),
        (JobStatus.RUNNING, JobStatus.SUCCEEDED, True),
        (JobStatus.RUNNING, JobStatus.HEALED, True),
        (JobStatus.RUNNING, JobStatus.FAILED, True),
        (JobStatus.QUEUED, JobStatus.SUCCEEDED, False),
        (JobStatus.QUEUED, JobStatus.FAILED, False),
        (JobStatus.SUCCEEDED, JobStatus.RUNNING, False),
        (JobStatus.FAILED, JobStatus.QUEUED, False),
        (JobStatus.HEALED, JobStatus.FAILED, False),
    ],
)
def test_transition_table(source: JobStatus, target: JobStatus, ok: bool) -> None:
    if ok:
        assert_transition(source, target)
    else:
        with pytest.raises(InvalidTransitionError):
            assert_transition(source, target)


def test_acquire_queued_job(repo: JobStateRepository, job_id: str, clock: FakeClock) -> None:
    result = repo.acquire(job_id, 60)
    assert result.kind is AcquireKind.ACQUIRED and result.job is not None
    job = result.job
    assert (job.status, job.attempts, job.version) == (JobStatus.RUNNING, 1, 2)
    assert job.lease_expires_at == clock.now + timedelta(seconds=60)


def test_acquire_job_created_by_old_lambda_without_new_attributes(
    repo: JobStateRepository, clients: AwsClients
) -> None:
    record = make_job()
    put_job(clients.dynamodb(), JOBS, record, lambda_style=True)
    result = repo.acquire(record.job_id, 30)
    assert result.kind is AcquireKind.ACQUIRED and result.job is not None and result.job.attempts == 1


def test_second_acquire_is_held_until_lease_expires_then_reacquired(
    repo: JobStateRepository, job_id: str, clock: FakeClock
) -> None:
    repo.acquire(job_id, 60)
    held = repo.acquire(job_id, 60)
    assert held.kind is AcquireKind.HELD and 59 < held.lease_remaining_s <= 60

    clock.advance(61)
    again = repo.acquire(job_id, 60)
    assert again.kind is AcquireKind.REACQUIRED and again.job is not None
    assert (again.job.attempts, again.job.version) == (2, 3)


def test_not_found_and_terminal(repo: JobStateRepository, job_id: str) -> None:
    assert repo.acquire(new_ulid(), 60).kind is AcquireKind.NOT_FOUND
    job = repo.acquire(job_id, 60).job
    assert job is not None
    repo.complete(job, JobStatus.SUCCEEDED, result=RESULT)
    terminal = repo.acquire(job_id, 60)
    assert terminal.kind is AcquireKind.TERMINAL and terminal.job is not None
    assert terminal.job.status is JobStatus.SUCCEEDED


def test_complete_success_persists_result_bumps_version_and_clears_lease(
    repo: JobStateRepository, job_id: str, clients: AwsClients
) -> None:
    job = repo.acquire(job_id, 60).job
    assert job is not None
    repo.complete(job, JobStatus.SUCCEEDED, result=RESULT)
    stored = repo.get_job(job_id)
    assert stored is not None
    assert (stored.status, stored.version, stored.lease_expires_at) == (JobStatus.SUCCEEDED, job.version + 1, None)
    assert stored.result == RESULT and stored.error is None
    assert "lease_expires_at" not in get_job_item(clients.dynamodb(), JOBS, job_id)


def test_complete_failed_persists_error(repo: JobStateRepository, job_id: str) -> None:
    job = repo.acquire(job_id, 60).job
    assert job is not None
    repo.complete(job, JobStatus.FAILED, error=JobError(code="HTTP_404", message="nope", retryable=False))
    stored = repo.get_job(job_id)
    assert stored is not None and stored.status is JobStatus.FAILED
    assert stored.error is not None and stored.error.code == "HTTP_404" and stored.result is None


def test_complete_argument_validation(repo: JobStateRepository, job_id: str) -> None:
    job = repo.acquire(job_id, 60).job
    assert job is not None
    with pytest.raises(ValueError, match="FAILED exige error"):
        repo.complete(job, JobStatus.FAILED)
    with pytest.raises(ValueError, match="exige result"):
        repo.complete(job, JobStatus.SUCCEEDED)
    with pytest.raises(InvalidTransitionError):
        repo.complete(job, JobStatus.QUEUED, result=RESULT)


def test_stale_owner_cannot_complete_extend_or_release(repo: JobStateRepository, job_id: str, clock: FakeClock) -> None:
    first = repo.acquire(job_id, 10).job
    assert first is not None
    clock.advance(11)
    second = repo.acquire(job_id, 10).job  # another worker takes over (attempt 2)
    assert second is not None and second.attempts == 2

    with pytest.raises(LeaseLostError):
        repo.complete(first, JobStatus.SUCCEEDED, result=RESULT)
    with pytest.raises(LeaseLostError):
        repo.extend_lease(job_id, first.attempts, 10)
    with pytest.raises(LeaseLostError):
        repo.release(job_id, first.attempts)
    repo.complete(second, JobStatus.SUCCEEDED, result=RESULT)  # the current owner completes normally


def test_extend_lease_keeps_job_held(repo: JobStateRepository, job_id: str, clock: FakeClock) -> None:
    job = repo.acquire(job_id, 10).job
    assert job is not None
    clock.advance(8)
    repo.extend_lease(job_id, job.attempts, 10)  # new lease: until t+18
    clock.advance(5)  # t+13: the original lease (t+10) would have expired
    assert repo.acquire(job_id, 10).kind is AcquireKind.HELD


def test_release_makes_job_immediately_reacquirable(repo: JobStateRepository, job_id: str) -> None:
    job = repo.acquire(job_id, 60).job
    assert job is not None
    repo.release(job_id, job.attempts)
    again = repo.acquire(job_id, 60)
    assert again.kind is AcquireKind.REACQUIRED and again.job is not None and again.job.attempts == 2


def test_concurrent_acquire_has_exactly_one_winner(clients: AwsClients, job_id: str, clock: FakeClock) -> None:
    # Real DynamoDB runs conditional UpdateItem atomically; moto is not atomic across threads.
    lock = threading.Lock()
    results: list[AcquireKind] = []
    barrier = threading.Barrier(6)
    shared = clients.dynamodb()  # a single resource/client for all threads (and a single patch)
    client = shared.meta.client
    original = client.update_item

    def serialized(**kwargs: Any) -> Any:
        with lock:
            return original(**kwargs)

    client.update_item = serialized  # single patch, before the threads (a race in the patch was the cause of the flake)

    def worker() -> None:
        repo = JobStateRepository(lambda: shared, JOBS, clock=clock)
        barrier.wait()
        results.append(repo.acquire(job_id, 60).kind)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.value for r in results).count("ACQUIRED") == 1
    assert set(results) <= {AcquireKind.ACQUIRED, AcquireKind.HELD}


def test_acquire_gives_up_with_transient_error_under_permanent_contention(
    repo: JobStateRepository, job_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = repo.get_job(job_id)
    assert stale is not None
    repo.acquire(job_id, 60)  # the database advances (version 2), but the read always "sees" the old version
    monkeypatch.setattr(repo, "get_job", lambda _id: stale)
    with pytest.raises(TransientError, match="contenção"):
        repo.acquire(job_id, 60)


def test_dynamodb_failures_are_transient(clients: AwsClients, clock: FakeClock) -> None:
    broken = JobStateRepository(clients.dynamodb, "tabela-inexistente", clock=clock)
    with pytest.raises(TransientError):
        broken.get_job(new_ulid())
    with pytest.raises(TransientError):
        broken.extend_lease(new_ulid(), 1, 10)

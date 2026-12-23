# Copyright 2026 GÉANT.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Tests for `process fail-branches`, the command that marks a process as failed so that a retry continues it."""

from typing import TypeVar
from uuid import UUID, uuid4

import pytest
from orchestrator.core.db import ProcessStepTable, ProcessTable, WorkflowTable, db
from orchestrator.core.workflow import ProcessStatus
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from orchestrator.shell.process import DEFAULT_FAIL_BRANCHES_REASON, _ago, process_fail_branches
from orchestrator.shell.state import state
from tests.conftest import (
    FORK_NAME,
    MAKE_FORK_TABLE,
    MAKE_RELATIONS_TABLE,
    WORKFLOW_ID,
    AwaitedProcess,
    add_fork_row,
    branch_lock_name,
)

T = TypeVar("T")


def stored(model: type[T], row_id: UUID) -> T:
    """Return the row with `row_id` as the database has it after the command."""
    db.session.expire_all()
    row = db.session.get(model, row_id)
    assert row is not None
    return row


def test_process_fail_branches_marks_process_and_fork_row(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches

    message = process_fail_branches("worker stopped")

    assert not message.startswith("ERROR:")
    assert message.startswith("Retry the process only when no worker runs a branch of it.")
    assert "No branch ran in a worker at" in message
    assert "UTC, when the command checked." in message
    changed_process = stored(ProcessTable, process.process_id)
    assert changed_process.last_status == ProcessStatus.FAILED
    assert changed_process.failed_reason == "worker stopped"
    assert changed_process.last_step == FORK_NAME
    changed_fork = stored(ProcessStepTable, fork.step_id)
    assert changed_fork.status == "failed"
    assert changed_fork.state == {"port_id": 1, "error": "worker stopped"}


def test_process_fail_branches_keeps_the_rows_of_the_branches(process_awaiting_branches: AwaitedProcess) -> None:
    _, _, branch = process_awaiting_branches

    process_fail_branches("worker stopped")

    assert stored(ProcessStepTable, branch.step_id).status == "complete"


def test_process_fail_branches_marks_the_fork_row_of_the_main_log(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    nested = add_fork_row(process, status="waiting", minutes_earlier=-5)
    db.session.execute(
        text("INSERT INTO process_step_relations (parent_step_id, child_step_id) VALUES (:parent, :child)"),
        {"parent": fork.step_id, "child": nested.step_id},
    )
    db.session.commit()

    process_fail_branches("worker stopped")

    assert stored(ProcessStepTable, fork.step_id).status == "failed"
    assert stored(ProcessStepTable, nested.step_id).status == "waiting"


def test_process_fail_branches_refuses_a_fork_row_that_does_not_wait(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    resolved = add_fork_row(process, status="success", minutes_earlier=-5, name=FORK_NAME)

    message = process_fail_branches("worker stopped")

    assert message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == "awaiting_branches"
    assert stored(ProcessStepTable, fork.step_id).status == "waiting"
    assert stored(ProcessStepTable, resolved.step_id).status == "success"


def test_process_fail_branches_ignores_a_fork_row_of_another_parallel_step(
    process_awaiting_branches: AwaitedProcess,
) -> None:
    process, fork, _ = process_awaiting_branches
    # The other fork row completed later, for example because the clock of its worker is ahead.
    later = add_fork_row(process, status="waiting", minutes_earlier=-5)

    message = process_fail_branches("worker stopped")

    assert not message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == ProcessStatus.FAILED
    assert stored(ProcessStepTable, fork.step_id).status == "failed"
    assert stored(ProcessStepTable, later.step_id).status == "waiting"


def test_process_fail_branches_without_a_fork_row() -> None:
    db.session.add(
        WorkflowTable(workflow_id=WORKFLOW_ID, name="modify_service_port_move", target="modify", description="test")
    )
    process = ProcessTable(
        process_id=uuid4(), workflow_id=WORKFLOW_ID, last_status="awaiting_branches", last_step=FORK_NAME
    )
    db.session.add(
        ProcessStepTable(
            step_id=uuid4(),
            process_id=process.process_id,
            name="Decouple related subscriptions from SP",
            status="success",
            state={},
        )
    )
    db.session.add(process)
    db.session.commit()
    state.processes = [process]
    state.process_index = 0

    message = process_fail_branches("worker stopped")

    assert message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == "awaiting_branches"


def test_process_fail_branches_reads_the_status_again_under_a_lock(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    # The shell read the process before another session changed it. The change is in the database, but the object of
    # the shell still has the status that it read before.
    assert process.last_status == "awaiting_branches"
    db.session.execute(text("UPDATE processes SET last_status = 'aborted' WHERE pid = :id"), {"id": process.process_id})

    message = process_fail_branches("worker stopped")

    assert message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == "aborted"
    assert stored(ProcessStepTable, fork.step_id).status == "waiting"


def test_process_fail_branches_with_another_status(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    process.last_status = ProcessStatus.RUNNING
    db.session.commit()

    message = process_fail_branches("worker stopped")

    assert message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == ProcessStatus.RUNNING
    assert stored(ProcessStepTable, fork.step_id).status == "waiting"


def test_process_fail_branches_with_the_default_reason(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches

    process_fail_branches()

    assert stored(ProcessTable, process.process_id).failed_reason == DEFAULT_FAIL_BRANCHES_REASON
    assert stored(ProcessStepTable, fork.step_id).state == {"port_id": 1, "error": DEFAULT_FAIL_BRANCHES_REASON}


def test_process_fail_branches_limits_the_length_of_the_reason(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    limit = ProcessTable.failed_reason.type.length

    process_fail_branches("x" * (limit * 2))

    assert len(stored(ProcessTable, process.process_id).failed_reason) == limit
    assert stored(ProcessStepTable, fork.step_id).state == {"port_id": 1, "error": "x" * limit}


def test_process_fail_branches_refuses_while_a_branch_runs(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    # A worker that runs a branch holds the advisory lock of that branch on a connection of its own.
    worker = db.engine.connect()
    worker.execute(text("SELECT pg_advisory_lock(hashtextextended(:key, 0))"), {"key": branch_lock_name(fork, 2)})
    worker.commit()
    session = worker.exec_driver_sql("SELECT pg_backend_pid()").scalar()

    try:
        message = process_fail_branches("worker stopped")
    finally:
        worker.execute(text("SELECT pg_advisory_unlock_all()"))
        worker.close()

    assert message.startswith("ERROR:")
    assert "branch 2" in message
    assert f"database session {session}" in message
    assert "started less than a minute ago" in message
    assert "--terminate-sessions" in message
    assert message.rstrip().endswith(f"process id {session}.")
    assert stored(ProcessTable, process.process_id).last_status == "awaiting_branches"
    assert stored(ProcessStepTable, fork.step_id).status == "waiting"


def test_process_fail_branches_on_a_database_without_parallel_steps(process_awaiting_branches: AwaitedProcess) -> None:
    process, fork, _ = process_awaiting_branches
    db.session.execute(text("ALTER TABLE process_steps DROP COLUMN branch_kind, DROP COLUMN branch_count"))
    db.session.commit()

    try:
        message = process_fail_branches("worker stopped")
    finally:
        db.session.execute(text(MAKE_FORK_TABLE))
        db.session.commit()

    assert message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == "awaiting_branches"
    assert stored(ProcessStepTable, fork.step_id).status == "waiting"


def test_process_fail_branches_on_a_database_without_the_relations_table(
    process_awaiting_branches: AwaitedProcess,
) -> None:
    process, fork, _ = process_awaiting_branches
    db.session.execute(text("DROP TABLE process_step_relations"))
    db.session.commit()

    try:
        message = process_fail_branches("worker stopped")
    finally:
        db.session.execute(text(MAKE_RELATIONS_TABLE))
        db.session.commit()

    assert not message.startswith("ERROR:")
    assert stored(ProcessTable, process.process_id).last_status == ProcessStatus.FAILED
    assert stored(ProcessStepTable, fork.step_id).status == "failed"


def test_process_fail_branches_terminates_the_sessions_of_the_branches(
    process_awaiting_branches: AwaitedProcess,
) -> None:
    process, fork, _ = process_awaiting_branches
    worker = db.engine.connect()
    worker.execute(text("SELECT pg_advisory_lock(hashtextextended(:key, 0))"), {"key": branch_lock_name(fork, 0)})
    worker.commit()

    message = process_fail_branches("worker stopped", terminate_sessions=True)

    assert "The command ended database session" in message
    assert stored(ProcessTable, process.process_id).last_status == ProcessStatus.FAILED
    assert stored(ProcessStepTable, fork.step_id).status == "failed"
    with pytest.raises(DBAPIError):
        worker.execute(text("SELECT 1"))
    worker.close()


def test_process_fail_branches_names_the_age_of_a_session(process_awaiting_branches: AwaitedProcess) -> None:
    _, fork, _ = process_awaiting_branches
    worker = db.engine.connect()
    worker.execute(text("SELECT pg_advisory_lock(hashtextextended(:key, 0))"), {"key": branch_lock_name(fork, 1)})
    worker.commit()
    worker.exec_driver_sql("SELECT pg_sleep(0.2)")
    worker.commit()

    try:
        message = process_fail_branches("worker stopped")
    finally:
        worker.execute(text("SELECT pg_advisory_unlock_all()"))
        worker.close()

    assert "started less than a minute ago (" in message
    assert "UTC)" in message


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        pytest.param(0, "less than a minute ago", id="new"),
        pytest.param(59, "less than a minute ago", id="seconds_only"),
        pytest.param(60, "1 minute ago", id="one_minute"),
        pytest.param(1293, "21 minutes ago", id="minutes"),
        pytest.param(3661, "1 hour 1 minute ago", id="hours_and_minutes"),
        pytest.param(86400, "1 day ago", id="one_day"),
        pytest.param(90061, "1 day 1 hour ago", id="days_and_hours"),
    ],
)
def test_ago(seconds: int, expected: str) -> None:
    assert _ago(seconds) == expected

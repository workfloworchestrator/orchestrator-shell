# Copyright 2026 GÉANT.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import re
from datetime import UTC, datetime
from time import sleep
from typing import Any
from uuid import UUID

from orchestrator.core.db import ProcessStepTable, ProcessTable, db, transactional
from orchestrator.core.workflow import ProcessStatus, StepStatus
from sqlalchemy import inspect, literal_column, select, text, true
from structlog import get_logger
from tabulate import tabulate

from orchestrator.shell.state import sorted_processes, state

logger = get_logger(__name__)


def indexed_process_list(processes: list[ProcessTable]) -> str:
    """Return tabulated, indexed list of processes."""
    return tabulate(
        [
            (
                process.workflow_name,
                process.created_by,
                process.last_status,
                process.last_step,
                process.started_at,
                process.last_modified_at,
            )
            for process in processes
        ],
        tablefmt="plain",
        disable_numparse=True,
        showindex=True,
    )


def query_db() -> list[ProcessTable]:
    """Return sorted list of processes from the database."""
    return sorted_processes(ProcessTable.query.all())


def filtered_processes(regular_expression: str, processes: list[ProcessTable]) -> list[ProcessTable]:
    """Return filtered list of processes."""
    pattern = re.compile(regular_expression, flags=re.IGNORECASE)
    return list(filter(lambda process: pattern.search(process.workflow_name + process.created_by), processes))


def details(process: ProcessTable) -> list[tuple[str, str]]:
    """Return list of tuples with process details."""
    return [
        ("workflow_name", str(process.workflow_name)),
        ("assignee", process.assignee),
        ("created_by", process.created_by),
        ("last_status", process.last_status),
        ("last_step", process.last_step),
        ("process_id", process.process_id),
        ("started_at", process.started_at),
    ]


def process_list() -> str:
    """Add list of the ten most recent processes to the state and return this list tabulated and indexed."""
    state.processes = query_db()[-10:]
    state.filtered_processes = None
    return indexed_process_list(state.processes)


def process_search(regular_expression: str) -> str:
    """Add list of filtered processes to the state and return this list tabulated and indexed."""
    state.processes = query_db()
    state.filtered_processes = filtered_processes(regular_expression, state.processes)
    return indexed_process_list(state.filtered_processes)


def process_select(index: int) -> str:
    """Implementation of the 'process select' subcommand."""
    if not state.filtered_processes:
        state.process_index = index
    else:
        state.process_index = state.processes.index(state.filtered_processes[index])
    return state.summary


def process_details() -> str:
    """Implementation of the 'process details' subcommand."""
    return tabulate(details(state.selected_process), tablefmt="plain")


def process_leapfrog() -> str:
    """Implementation of the 'process leapfrog' subcommand."""
    with transactional(db, logger):
        related_steps_db = db.session.scalars(
            select(ProcessStepTable).where(ProcessStepTable.process_id == state.selected_process.process_id)
        )
        related_steps: list[ProcessStepTable] = sorted(related_steps_db, key=lambda step: step.completed_at)
        last_successful_step = next(
            (step for step in reversed(related_steps) if step.status == StepStatus.SUCCESS), None
        )
        if not last_successful_step:
            return "ERROR: Cannot leapfrog a process that has not had a single successful step"
        last_step = related_steps[-1]

        # Copy state from last successful step
        last_step.state = last_successful_step.state

        # Mark the current step as success
        last_step.status = StepStatus.SUCCESS

        # Mark the process as failed
        state.selected_process.last_status = ProcessStatus.FAILED

        return f"Process {state.selected_process.process_id} has been leapfrogged, please retry the process."


DEFAULT_FAIL_BRANCHES_REASON = "The process waited for branches that did not finish"
AWAITING_BRANCHES = "awaiting_branches"
# The column `failed_reason` of a process has this length in the schema of the core.
FAILED_REASON_LENGTH = ProcessTable.failed_reason.type.length

# A worker that runs a branch holds the advisory lock of that branch on a connection of its own.
BRANCH_LOCK_HOLDER = text(
    "SELECT a.pid, a.client_addr, a.backend_start, EXTRACT(EPOCH FROM now() - a.backend_start) AS age_seconds"
    " FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
    " WHERE l.locktype = 'advisory' AND l.granted"
    " AND l.classid::bigint = (hashtextextended(:key, 0) >> 32) & 4294967295"
    " AND l.objid::bigint = hashtextextended(:key, 0) & 4294967295"
    " LIMIT 1"
)
# The time in seconds that the command waits for an ended session to release its lock.
SECONDS_TO_RELEASE = 5

# The process id of the session, the address of its client, the time that it started, and its age in seconds.
Holder = tuple[int, str, datetime, int]
RunningBranch = tuple[int, Holder]


def branch_lock_holder(fork_step_id: UUID, branch_index: int) -> Holder | None:
    """Return the database session that holds the lock of the branch, or `None` when no session holds it.

    The text that the lock is derived from is defined by orchestrator-core, in
    `orchestrator.core.beta.parallel.lock.branch_lock_key`.
    """
    key = f"orchestrator.parallel.branch:{fork_step_id}:{branch_index}"
    row = db.session.execute(BRANCH_LOCK_HOLDER, {"key": key}).first()
    if row is None:
        return None
    return row.pid, str(row.client_addr or "this machine"), row.backend_start, int(row.age_seconds)


def _holders(fork_step_id: UUID, branch_count: int) -> list[RunningBranch]:
    """Return each branch of the fork row that has a session that holds its lock, with that session."""
    return [
        (index, holder)
        for index in range(branch_count)
        if (holder := branch_lock_holder(fork_step_id, index)) is not None
    ]


def _ago(seconds: int) -> str:
    """Return the age of a session in words: the two largest units that are not zero."""
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    used = [(n, unit) for n, unit in ((days, "day"), (hours, "hour"), (minutes, "minute")) if n][:2]
    if not used:
        return "less than a minute ago"
    return " ".join(f"{n} {unit}{'s' if n != 1 else ''}" for n, unit in used) + " ago"


def _session_text(pid: int, address: str, started: datetime, age_seconds: int) -> str:
    """Return a description of the session that holds the lock of a branch."""
    started_utc = started.astimezone(UTC)
    return f"database session {pid} from {address}, started {_ago(age_seconds)} ({started_utc:%Y-%m-%d %H:%M:%S} UTC)"


def _holders_message(running: list[RunningBranch]) -> str:
    """Return the refusal for the branches in `running`, each with the session that holds its lock."""
    lines = [
        f"branch {index} of this parallel step runs in a worker now: {_session_text(*holder)}"
        for index, holder in running
    ]
    sessions = ", ".join(str(holder[0]) for _, holder in running)
    return (
        "ERROR: " + "\n".join(lines) + ". Stop that worker first. When that worker is gone and its session "
        f"stays, use --terminate-sessions, or end the session in the database for process id {sessions}."
    )


def _end_holders(fork_step_id: UUID, running: list[RunningBranch]) -> str | None:
    """End the sessions in `running` and wait until they release their locks.

    Return the text that names the ended sessions, or `None` when a session did not release its lock in time.
    """
    for _, holder in running:
        db.session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": holder[0]})
    # An ended session releases its lock when it exits, a moment later.
    for _ in range(SECONDS_TO_RELEASE * 10):
        if not _holders(fork_step_id, max(index for index, _ in running) + 1):
            return "\n".join(f"The command ended {_session_text(*holder)}." for _, holder in running)
        sleep(0.1)
    return None


def _handle_holders(fork_step_id: UUID, branch_count: int, terminate_sessions: bool) -> tuple[str, str | None]:
    """Return the text about the sessions that hold the lock of a branch, and the refusal when there is one.

    Without `terminate_sessions`, the command refuses while a session holds such a lock. With it, the command ends
    those sessions first. It refuses when a session does not release its lock in time.
    """
    running = _holders(fork_step_id, branch_count)
    if not running:
        return "", None
    if not terminate_sessions:
        return "", _holders_message(running)
    ended = _end_holders(fork_step_id, running)
    if ended is None:
        sessions = ", ".join(str(holder[0]) for _, holder in running)
        return "", (
            f"ERROR: the command asked to end database session {sessions}, but a session still holds the lock of a "
            "branch of this parallel step. Stop that worker first, or try again."
        )
    return ended + "\n", None


def _latest_fork_row_of_last_step(process: ProcessTable, main_log_only: Any) -> Any:  # noqa: ANN401
    """Return the latest row in the main log of the step where the process stopped, with two extra columns.

    The extra columns are `is_fork` and `branch_count`. They are not in the model of the stable orchestrator-core.
    """
    return db.session.execute(
        select(
            ProcessStepTable.step_id,
            ProcessStepTable.name,
            ProcessStepTable.status,
            literal_column("(branch_kind IS NOT NULL)").label("is_fork"),
            literal_column("branch_count").label("branch_count"),
        )
        .where(
            ProcessStepTable.process_id == process.process_id,
            ProcessStepTable.name == process.last_step,
            main_log_only,
        )
        .order_by(ProcessStepTable.completed_at.desc())
        .limit(1)
    ).one_or_none()


def _refusal_of(latest: Any) -> str | None:  # noqa: ANN401
    """Return why the command must not mark `latest`, or `None` when it may.

    The command marks the row only when the process stopped at a parallel step that waits for its branches.
    """
    if not latest.is_fork:
        return f"ERROR: the latest step of the process is {latest.name}, which is not a parallel step"
    if latest.status != StepStatus.WAITING:
        return f"ERROR: the latest parallel step of the process has the status {latest.status}, not waiting"
    return None


def process_fail_branches(reason: str = DEFAULT_FAIL_BRANCHES_REASON, *, terminate_sessions: bool = False) -> str:
    """Implementation of the 'process fail-branches' subcommand.

    Mark a process that waits for the branches of a parallel step as failed, so that a retry runs the branches that
    did not finish. A branch is complete when its last row is its Done row. The complete branches do not run again.
    The operator retries the process afterwards.

    The stable orchestrator-core has no column for a fork row in its model, but the database of an application with
    parallel steps has that column. Thus the fork row is found through the schema of the database.

    Return the text for the operator. The text starts with "ERROR:" when nothing changed.
    """
    process = state.selected_process
    schema = inspect(db.engine)
    columns = {column["name"] for column in schema.get_columns(ProcessStepTable.__tablename__)}
    if "branch_kind" not in columns:
        return "ERROR: this database has no parallel steps"

    # A step of a branch can be a fork row too, when parallel steps are nested. The main log of the process has the
    # rows that have no parent row.
    main_log_only = (
        text("NOT EXISTS (SELECT 1 FROM process_step_relations r WHERE r.child_step_id = process_steps.stepid)")
        if schema.has_table("process_step_relations")
        else true()
    )
    reason = reason[:FAILED_REASON_LENGTH]

    with transactional(db, logger):
        latest = _latest_fork_row_of_last_step(process, main_log_only)
        if latest is None:
            return f"ERROR: the process has no parallel step with the name {process.last_step}"
        if refusal := _refusal_of(latest):
            return refusal

        # Lock the fork row first and the process row after it, as the core does, so that a branch that finishes at
        # the same time does not deadlock with this transaction.
        fork_row = db.session.scalars(
            select(ProcessStepTable).where(ProcessStepTable.step_id == latest.step_id).with_for_update(key_share=True)
        ).one()
        ended, refusal = _handle_holders(fork_row.step_id, latest.branch_count or 0, terminate_sessions)
        if refusal:
            return refusal

        # Read the process again under a lock: it can have changed since the operator listed the processes.
        db.session.refresh(process, with_for_update={"key_share": True})
        if process.last_status != AWAITING_BRANCHES:
            return f"ERROR: the process does not wait for branches, its status is {process.last_status}"
        if fork_row.name != process.last_step:
            return f"ERROR: the process stopped at {process.last_step}, not at {fork_row.name}"

        # A retry takes over the branches of a failed fork row that are complete, and runs the other branches again.
        fork_row.status = StepStatus.FAILED
        fork_row.state = fork_row.state | {"error": reason}

        process.last_status = ProcessStatus.FAILED
        process.failed_reason = reason

    checked = f"{datetime.now(UTC):%H:%M:%S} UTC"
    return (
        ended + "Retry the process only when no worker runs a branch of it. "
        "A branch does not stop when its process becomes failed. "
        f"No branch ran in a worker at {checked}, when the command checked.\n"
        + f"Process {process.process_id} is marked as failed. Retry the process to continue it. "
        + "A branch is complete when its last row is its Done row. The complete branches do not run again. "
        + "The other branches start again at their first step."
    )

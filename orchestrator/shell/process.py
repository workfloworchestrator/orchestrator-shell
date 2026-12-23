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

from orchestrator.core.db import ProcessStepTable, ProcessTable, db, transactional
from orchestrator.core.workflow import ProcessStatus, StepStatus
from sqlalchemy import inspect, select, text, true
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


DEFAULT_FAIL_REASON = "The process waited for branches that did not finish"
AWAITING_BRANCHES = "awaiting_branches"


def process_fail(reason: str = DEFAULT_FAIL_REASON) -> str:
    """Implementation of the 'process fail' subcommand.

    Mark a process that waits for the branches of a parallel step as failed, so that a retry runs the branches that
    did not finish. The branches that are complete do not run again. The operator retries the process afterwards.

    The stable orchestrator-core has no column for a fork row in its model, but the database of an application with
    parallel steps has that column. Thus the fork row is found through the schema of the database.

    Return the text for the operator. The text starts with "ERROR:" when nothing changed.
    """
    process = state.selected_process
    schema = inspect(db.engine)
    columns = {column["name"] for column in schema.get_columns(ProcessStepTable.__tablename__)}
    if "branch_kind" not in columns:
        return "ERROR: this database has no parallel steps"

    # A step of a branch can be a fork row too, when parallel steps are nested. The process waits for a fork row of
    # the main log only, which has no parent row.
    main_log_only = (
        text("NOT EXISTS (SELECT 1 FROM process_step_relations r WHERE r.child_step_id = process_steps.stepid)")
        if schema.has_table("process_step_relations")
        else true()
    )

    with transactional(db, logger):
        # Read and lock the process again: it can have changed since the operator listed the processes.
        db.session.refresh(process, with_for_update=True)
        if process.last_status != AWAITING_BRANCHES:
            return f"ERROR: the process does not wait for branches, its status is {process.last_status}"

        fork_row = db.session.scalars(
            select(ProcessStepTable)
            .where(ProcessStepTable.process_id == process.process_id, text("branch_kind IS NOT NULL"), main_log_only)
            .order_by(ProcessStepTable.completed_at.desc())
            .limit(1)
        ).first()
        if fork_row is None:
            return "ERROR: the process has no parallel step"
        if fork_row.status != StepStatus.WAITING:
            return f"ERROR: the latest parallel step of the process has the status {fork_row.status}, not waiting"

        # A retry takes over the branches of a failed fork row that are complete, and runs the other branches.
        fork_row.status = StepStatus.FAILED
        fork_row.state = fork_row.state | {"error": reason}

        process.last_status = ProcessStatus.FAILED
        process.failed_reason = reason

    return (
        f"Process {process.process_id} is marked as failed. Retry the process to continue it. "
        "The branches that are complete do not run again. The other branches start again at their first step.\n"
        "WARNING: Make sure that no worker runs a branch of this process. "
        "A branch does not stop when its process becomes failed."
    )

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
"""A Postgres database with the schema of orchestrator-core for the tests.

The address of the database comes from ``TEST_DATABASE_URI``. The stable orchestrator-core has no column for a fork
row in its model. The database of an application with parallel steps has that column, the table of the relations
between a fork row and the rows of its branches, and the lock of a branch. The tests add the first two.
"""

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from orchestrator.core.db import ProcessStepTable, ProcessTable, WorkflowTable, db, init_database
from orchestrator.core.settings import SecretPostgresDsn, app_settings
from sqlalchemy import text

from orchestrator.shell.state import state

DEFAULT_DATABASE_URI = "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
FORK_NAME = "Update related subscriptions"
OTHER_STEP_NAME = "Update IMS circuits and NSO service models"
WORKFLOW_ID = uuid4()
AwaitedProcess = tuple[ProcessTable, ProcessStepTable, ProcessStepTable]

MAKE_FORK_TABLE = (
    "ALTER TABLE process_steps ADD COLUMN IF NOT EXISTS branch_kind VARCHAR(50), "
    "ADD COLUMN IF NOT EXISTS branch_count INTEGER"
)
MAKE_RELATIONS_TABLE = "CREATE TABLE IF NOT EXISTS process_step_relations (parent_step_id UUID, child_step_id UUID)"


@pytest.fixture(scope="session", autouse=True)
def database() -> Iterator[None]:
    """Migrate the database once and give the shell its database object."""
    # The core does the same in its test module: the address is validated when Alembic connects to it.
    app_settings.DATABASE_URI = SecretPostgresDsn(os.environ.get("TEST_DATABASE_URI", DEFAULT_DATABASE_URI))  # type: ignore[arg-type, assignment]  # ty: ignore[invalid-argument-type]
    import orchestrator.core

    migrations = Path(orchestrator.core.__file__).parent / "migrations"
    config = Config(file_=str(migrations / "alembic.ini"))
    config.set_main_option("script_location", str(migrations))
    config.set_main_option("version_locations", str(migrations / "versions" / "schema"))
    command.upgrade(config, "heads")
    init_database(app_settings)
    db.session.execute(text(MAKE_FORK_TABLE))
    db.session.execute(text(MAKE_RELATIONS_TABLE))
    db.session.commit()
    yield


@pytest.fixture(autouse=True)
def empty_tables() -> Iterator[None]:
    """Remove the rows of the core tables before and after each test."""
    db.session.execute(text("TRUNCATE processes, process_steps, workflows CASCADE"))
    db.session.execute(text("TRUNCATE process_step_relations"))
    db.session.commit()
    yield
    db.session.rollback()
    db.session.execute(text("TRUNCATE processes, process_steps, workflows CASCADE"))
    db.session.execute(text("TRUNCATE process_step_relations"))
    db.session.commit()


@pytest.fixture
def process_awaiting_branches() -> Iterator[AwaitedProcess]:
    """Make a process that waits for one fork row with three branches, of which one is finished.

    Yields the process, the fork row and the row of the finished branch.
    """
    db.session.add(
        WorkflowTable(workflow_id=WORKFLOW_ID, name="modify_service_port_move", target="modify", description="test")
    )
    process = ProcessTable(
        process_id=uuid4(), workflow_id=WORKFLOW_ID, last_status="awaiting_branches", last_step=FORK_NAME
    )
    fork = ProcessStepTable(
        step_id=uuid4(), process_id=process.process_id, name=FORK_NAME, status="waiting", state={"port_id": 1}
    )
    branch = ProcessStepTable(
        step_id=uuid4(), process_id=process.process_id, name="[Branch 1] Done", status="complete", state={}
    )
    db.session.add_all([process, fork, branch])
    db.session.flush()
    make_fork_row(fork, branch_count=3)
    db.session.execute(
        text("INSERT INTO process_step_relations (parent_step_id, child_step_id) VALUES (:parent, :child)"),
        {"parent": fork.step_id, "child": branch.step_id},
    )
    db.session.commit()
    state.processes = [process]
    state.process_index = 0
    yield process, fork, branch
    state.processes = []
    state.process_index = None


def make_fork_row(fork: ProcessStepTable, *, branch_count: int) -> None:
    """Make `fork` a fork row with `branch_count` branches, as a database with parallel steps has it."""
    db.session.execute(
        text("UPDATE process_steps SET branch_kind = 'map_parallel', branch_count = :count WHERE stepid = :id"),
        {"count": branch_count, "id": fork.step_id},
    )


def add_fork_row(
    process: ProcessTable, *, status: str, minutes_earlier: int, name: str = OTHER_STEP_NAME
) -> ProcessStepTable:
    """Add a fork row to `process`, completed minutes before the fork row of the fixture."""
    fork = ProcessStepTable(step_id=uuid4(), process_id=process.process_id, name=name, status=status, state={})
    db.session.add(fork)
    db.session.flush()
    make_fork_row(fork, branch_count=2)
    db.session.execute(
        text("UPDATE process_steps SET completed_at = :at WHERE stepid = :id"),
        {"at": datetime.now(UTC) - timedelta(minutes=minutes_earlier), "id": fork.step_id},
    )
    db.session.commit()
    return fork


def branch_lock_name(fork: ProcessStepTable, branch_index: int) -> str:
    """Return the text that the advisory lock of a branch is derived from, as orchestrator-core 5.8 defines it."""
    return f"orchestrator.parallel.branch:{fork.step_id}:{branch_index}"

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
row in its model. The database of an application with parallel steps has that column, so the tests add it.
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
AwaitedProcess = tuple[ProcessTable, ProcessStepTable, ProcessStepTable]
WORKFLOW_ID = uuid4()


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
    db.session.execute(text("ALTER TABLE process_steps ADD COLUMN IF NOT EXISTS branch_kind VARCHAR(50)"))
    db.session.execute(
        text("CREATE TABLE IF NOT EXISTS process_step_relations (parent_step_id UUID, child_step_id UUID)")
    )
    db.session.commit()
    yield


@pytest.fixture(autouse=True)
def empty_tables() -> Iterator[None]:
    """Remove the rows of the core tables before and after each test."""
    db.session.execute(text("TRUNCATE processes, process_steps, workflows CASCADE"))
    db.session.commit()
    yield
    db.session.rollback()
    db.session.execute(text("TRUNCATE processes, process_steps, workflows CASCADE"))
    db.session.commit()


@pytest.fixture
def process_awaiting_branches() -> Iterator[tuple[ProcessTable, ProcessStepTable, ProcessStepTable]]:
    """Make a process that waits for one fork row, with one finished branch.

    Yields the process, the fork row and the row of the branch.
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
    db.session.execute(
        text("UPDATE process_steps SET branch_kind = 'map_parallel' WHERE stepid = :id"), {"id": fork.step_id}
    )
    db.session.commit()
    state.processes = [process]
    state.process_index = 0
    yield process, fork, branch
    state.processes = []
    state.process_index = None


def add_fork_row(process: ProcessTable, *, status: str, minutes_earlier: int) -> ProcessStepTable:
    """Add a fork row to ``process`` that completed some minutes before the fork row of the fixture."""
    fork = ProcessStepTable(
        step_id=uuid4(),
        process_id=process.process_id,
        name="Update IMS circuits and NSO service models",
        status=status,
        state={},
    )
    db.session.add(fork)
    db.session.flush()
    db.session.execute(
        text("UPDATE process_steps SET branch_kind = 'parallel', completed_at = :at WHERE stepid = :id"),
        {"at": datetime.now(UTC) - timedelta(minutes=minutes_earlier), "id": fork.step_id},
    )
    db.session.commit()
    return fork

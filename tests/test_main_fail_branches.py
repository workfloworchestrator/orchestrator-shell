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
"""Tests for the subcommand `process fail-branches` of the shell, without a running shell."""

from argparse import Namespace

import pytest
from orchestrator.core.db import db
from sqlalchemy import text

from orchestrator.shell.main import OrchestratorShell
from orchestrator.shell.state import state


class Printed:
    """Collect what a subcommand of the shell prints."""

    def __init__(self) -> None:
        """Start with nothing printed."""
        self.output: list[str] = []
        self.warnings: list[str] = []

    def poutput(self, text: str) -> None:
        """Collect a line of the output."""
        self.output.append(text)

    def pwarning(self, text: str) -> None:
        """Collect a warning."""
        self.warnings.append(text)


def run_subcommand(shell: Printed, reason: str | None, *, terminate_sessions: bool = False) -> None:
    """Run the subcommand on `shell`, which stands in for a running shell."""
    OrchestratorShell.process_fail_branches(shell, Namespace(reason=reason, terminate_sessions=terminate_sessions))  # ty: ignore[invalid-argument-type]


def test_fail_branches_without_a_selected_process() -> None:
    shell = Printed()
    state.processes = []
    state.process_index = None

    run_subcommand(shell, None)

    assert shell.warnings == ["first select a process"]
    assert shell.output == []


@pytest.mark.usefixtures("process_awaiting_branches")
def test_fail_branches_prints_an_error_as_a_warning() -> None:
    shell = Printed()
    state.selected_process.last_status = "running"

    run_subcommand(shell, None)

    assert len(shell.warnings) == 1
    assert shell.warnings[0].startswith("ERROR:")
    assert shell.output == []


@pytest.mark.usefixtures("process_awaiting_branches")
def test_fail_branches_prints_the_result() -> None:
    shell = Printed()

    run_subcommand(shell, "worker stopped")

    assert shell.warnings == []
    assert len(shell.output) == 1
    assert "Retry the process" in shell.output[0]
    db.session.expire_all()
    assert state.selected_process.failed_reason == "worker stopped"


@pytest.mark.usefixtures("process_awaiting_branches")
def test_fail_branches_terminates_the_sessions_when_the_flag_is_set() -> None:
    shell = Printed()
    fork_step_id = db.session.scalar(text("SELECT stepid FROM process_steps WHERE branch_kind IS NOT NULL"))
    worker = db.engine.connect()
    worker.execute(
        text("SELECT pg_advisory_lock(hashtextextended(:key, 0))"),
        {"key": f"orchestrator.parallel.branch:{fork_step_id}:1"},
    )
    worker.commit()

    run_subcommand(shell, None, terminate_sessions=True)

    assert shell.warnings == []
    assert "The command ended database session" in shell.output[0]
    worker.close()

# Copyright 2024-2026 SURF, GÉANT.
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

from argparse import Namespace
from datetime import datetime

from cmd2 import Cmd, Cmd2ArgumentParser, Statement, with_argparser
from orchestrator.core.db import init_database
from orchestrator.core.services.processes import RESUMABLE_STATUSES
from orchestrator.core.settings import app_settings

import orchestrator.shell.process
import orchestrator.shell.product_block
import orchestrator.shell.resource_type
import orchestrator.shell.subscripition
from orchestrator.shell.process import DEFAULT_FAIL_BRANCHES_REASON
from orchestrator.shell.settings import settings
from orchestrator.shell.state import state


class OrchestratorShell(Cmd):
    """WorkFlow Orchestrator shell."""

    intro = "Welcome to the WFO shell.\nType help or ? to list commands."

    def __init__(self) -> None:
        """WFO shell initialization."""
        super().__init__(
            persistent_history_file=str(settings.ORCHESTRATOR_SHELL_HISTFILE),
            persistent_history_length=settings.ORCHESTRATOR_SHELL_HISTFILE_SIZE,
        )
        self.prompt = "(wfo) "
        self.hidden_commands.extend(["alias", "edit", "macro", "run_pyscript", "run_script", "shell", "shortcuts"])
        init_database(app_settings)  # type: ignore[arg-type]

    def do_exit(self, _: Statement) -> bool:
        """Exit the application."""
        return True

    # subcommand functions for the subscription command
    def subscription_list(self, _: Namespace) -> None:
        """List subcommand of subscription command."""
        self.pfeedback("INFO: Listing only the ten most recent subscriptions. Use search to find more.")
        self.poutput(orchestrator.shell.subscripition.subscription_list())

    def subscription_search(self, args: Namespace) -> None:
        """Search subcommand of subscription command."""
        self.poutput(orchestrator.shell.subscripition.subscription_search(args.regular_expression))

    def subscription_select(self, args: Namespace) -> None:
        """Select subcommand of subscription command."""
        number_of_subscriptions = (
            len(state.filtered_subscriptions) if state.filtered_subscriptions is not None else len(state.subscriptions)
        )
        if not number_of_subscriptions:
            self.pwarning("list or search for subscriptions first")
        elif not 0 <= args.index < number_of_subscriptions:
            self.pwarning(f"selected subscription index not between 0 and {number_of_subscriptions - 1}")
        else:
            self.poutput(orchestrator.shell.subscripition.subscription_select(args.index))

    def subscription_details(self, args: Namespace) -> None:
        """Details subcommand of subscription command."""
        if state.subscription_index is None:
            self.pwarning("first select a subscription")
        else:
            self.poutput(
                orchestrator.shell.subscripition.subscription_details(
                    subscription_only=args.subscription_only, product_blocks_only=args.product_blocks_only
                )
            )

    def subscription_update(self, args: Namespace) -> None:  # noqa: C901
        """Update subcommand of subscription command."""
        if state.subscription_index is None:
            self.pwarning("first select a subscription")
            return
        if args.field in ["insync"]:
            if args.new_value.lower() in ["y", "yes", "true"]:
                args.new_value = True
            elif args.new_value.lower() in ["n", "no", "false"]:
                args.new_value = False
            else:
                self.pwarning("expected y, yes, true, n, no or false")
                return
        if args.field in ["start_date", "end_date"]:
            if args.new_value == "":
                args.new_value = None
            else:
                try:
                    args.new_value = datetime.fromisoformat(str(args.new_value))
                except ValueError as value_error:
                    self.pwarning(str(value_error))
                    return
                if args.new_value.tzinfo is None:
                    args.new_value = args.new_value.astimezone()
        orchestrator.shell.subscripition.subscription_update(args.field, args.new_value)

    # subscription (sub)commands argument parsers
    s_parser = Cmd2ArgumentParser()
    s_subparser = s_parser.add_subparsers(title="subscription subcommands")
    s_list_parser = s_subparser.add_parser("list", help="list all subscriptions from database")
    s_list_parser.set_defaults(func=subscription_list)
    s_search_parser = s_subparser.add_parser("search", help="case insensitive search subscription descriptions")
    s_search_parser.add_argument("regular_expression", type=str, help="match description on regular expression")
    s_search_parser.set_defaults(func=subscription_search)
    s_select_parser = s_subparser.add_parser("select", help="select subscription to work on")
    s_select_parser.add_argument("index", type=int, help="select by index number")
    s_select_parser.set_defaults(func=subscription_select)
    s_details_parser = s_subparser.add_parser("details", help="show subscription details")
    s_details_parser.add_argument("--subscription-only", action="store_true", help="show subscription details only")
    s_details_parser.add_argument("--product-blocks-only", action="store_true", help="show product block details only")
    s_details_parser.set_defaults(func=subscription_details)
    s_update_parser = s_subparser.add_parser("update", help="update subscription field")
    s_update_parser.add_argument(
        "field",
        choices=[
            "description",
            "status",
            "customer_id",
            "insync",
            "start_date",
            "end_date",
            "note",
        ],
        help="subscription field",
    )
    s_update_parser.add_argument("new_value", type=str, help="new value for selected subscription field")
    s_update_parser.set_defaults(func=subscription_update)

    # subscription command
    @with_argparser(s_parser)
    def do_subscription(self, args: Namespace) -> None:
        """List, search or select subscriptions, update fields, and show details."""
        if func := getattr(args, "func", None):
            func(self, args)
        else:
            self.do_help("subscription")

    # subcommand functions for the product_block command
    def product_block_list(self, _: Namespace) -> None:
        """List subcommand of product_block command."""
        if state.subscription_index is None:
            self.pwarning("first select a subscription")
        else:
            self.poutput(orchestrator.shell.product_block.product_block_list())

    def product_block_select(self, args: Namespace) -> None:
        """Select subcommand of product_block command."""
        if not (number_of_product_blocks := len(state.selected_product_blocks)):
            self.pwarning("list or search for product_blocks first")
        elif not 0 <= args.index < number_of_product_blocks:
            self.pwarning(f"selected product_block index not between 0 and {number_of_product_blocks - 1}")
        else:
            self.poutput(orchestrator.shell.product_block.product_block_select(args.index))

    def product_block_details(self, args: Namespace) -> None:
        """Details subcommand of product_block command."""
        if state.product_block_index is None:
            self.pwarning("first select a product_block")
        else:
            self.poutput(
                orchestrator.shell.product_block.product_block_details(
                    product_block_only=args.product_block_only,
                    resource_types_only=args.resource_types_only,
                    depends_on_only=args.depends_on_only,
                    in_use_by_only=args.in_use_by_only,
                )
            )

    def product_block_depends_on(self, args: Namespace) -> None:
        """Depends_on subcommand of product_block command."""
        if state.product_block_index is None:
            self.pwarning("first select a product block")
        elif not (number_of_depends_on := len(state.selected_product_block.depends_on)):
            self.pwarning("no depend on product blocks")
        elif not 0 <= args.index < number_of_depends_on:
            self.pwarning(f"selected product_block index not between 0 and {number_of_depends_on - 1}")
        else:
            self.poutput(orchestrator.shell.product_block.product_block_depends_on(args.index))

    def product_block_in_use_by(self, args: Namespace) -> None:
        """In_use_by subcommand of product_block command."""
        if state.product_block_index is None:
            self.pwarning("first select a product block")
        elif not (number_of_in_use_by := len(state.selected_product_block.in_use_by)):
            self.pwarning("no in use by product blocks")
        elif not 0 <= args.index < number_of_in_use_by:
            self.pwarning(f"selected product_block index not between 0 and {number_of_in_use_by - 1}")
        else:
            self.poutput(orchestrator.shell.product_block.product_block_in_use_by(args.index))

    # product_block (sub)commands argument parsers
    pb_parser = Cmd2ArgumentParser()
    pb_subparser = pb_parser.add_subparsers(title="product_block subcommands")
    pb_list_parser = pb_subparser.add_parser("list", help="list product blocks of current selected subscription")
    pb_list_parser.set_defaults(func=product_block_list)
    pb_select_parser = pb_subparser.add_parser("select", help="select product block to work on")
    pb_select_parser.add_argument("index", type=int, help="select by index number")
    pb_select_parser.set_defaults(func=product_block_select)
    pb_details_parser = pb_subparser.add_parser("details", help="show product block details")
    pb_details_parser.add_argument("--product-block-only", action="store_true", help="show product block details only")
    pb_details_parser.add_argument("--resource-types-only", action="store_true", help="show resource type details only")
    pb_details_parser.add_argument("--depends-on-only", action="store_true", help="show depends on details only")
    pb_details_parser.add_argument("--in-use-by-only", action="store_true", help="show in use by details only")
    pb_details_parser.set_defaults(func=product_block_details)
    pb_depends_on_parser = pb_subparser.add_parser("depends_on", help="show depends on product blocks")
    pb_depends_on_parser.add_argument("index", type=int, help="select by index number")
    pb_depends_on_parser.set_defaults(func=product_block_depends_on)
    pb_is_use_by_parser = pb_subparser.add_parser("in_use_by", help="show in use by product blocks")
    pb_is_use_by_parser.add_argument("index", type=int, help="select by index number")
    pb_is_use_by_parser.set_defaults(func=product_block_in_use_by)

    # product_block command
    @with_argparser(pb_parser)
    def do_product_block(self, args: Namespace) -> None:
        """List and select product blocks, show details, or follow depends on and in use by product blocks."""
        if func := getattr(args, "func", None):
            func(self, args)
        else:
            self.do_help("product_block")

    # subcommand functions for the resource_type command
    def resource_type_list(self, _: Namespace) -> None:
        """List subcommand of resource_type command."""
        if state.product_block_index is None:
            self.pwarning("first select a product block")
        else:
            self.poutput(orchestrator.shell.resource_type.resource_type_list())

    def resource_type_select(self, args: Namespace) -> None:
        """Select subcommand of resource_type command."""
        if not (number_of_resource_types := len(state.selected_resource_types)):
            self.pwarning("list or search for resource_types first")
        elif not 0 <= args.index < number_of_resource_types:
            self.pwarning(f"selected resource_type index not between 0 and {number_of_resource_types - 1}")
        else:
            self.poutput(orchestrator.shell.resource_type.resource_type_select(args.index))

    def resource_type_details(self, _: Namespace) -> None:
        """Details subcommand of resource_type command."""
        if state.resource_type_index is None:
            self.pwarning("first select a resource_type")
        else:
            self.poutput(orchestrator.shell.resource_type.resource_type_details())

    def resource_type_update(self, args: Namespace) -> None:
        """Update subcommand of resource_type command."""
        if state.resource_type_index is None:
            self.pwarning("first select a resource_type")
        else:
            orchestrator.shell.resource_type.resource_type_update(args.new_value)

    # resource_type (sub)commands argument parsers
    rt_parser = Cmd2ArgumentParser()
    rt_subparser = rt_parser.add_subparsers(title="resource_type subcommands")
    rt_list_parser = rt_subparser.add_parser("list", help="list resource types of current selected product block")
    rt_list_parser.set_defaults(func=resource_type_list)
    rt_select_parser = rt_subparser.add_parser("select", help="select resource type to work on")
    rt_select_parser.add_argument("index", type=int, help="select by index number")
    rt_select_parser.set_defaults(func=resource_type_select)
    rt_details_parser = rt_subparser.add_parser("details", help="show resource type details")
    rt_details_parser.set_defaults(func=resource_type_details)
    rt_update_parser = rt_subparser.add_parser("update", help="update selected resource type")
    rt_update_parser.add_argument("new_value", type=str, help="new value for selected resource type")
    rt_update_parser.set_defaults(func=resource_type_update)

    # resource_type command
    @with_argparser(rt_parser)
    def do_resource_type(self, args: Namespace) -> None:
        """List, select and update resource types, and show details."""
        if func := getattr(args, "func", None):
            func(self, args)
        else:
            self.do_help("resource_type")

    # subcommand functions for the state command
    def state_summary(self, _: Namespace) -> None:
        """Summary subcommand of state command."""
        if summary := state.summary:
            self.poutput(summary)

    def state_details(self, _: Namespace) -> None:
        """Details subcommand of state command."""
        self.poutput(state.details)

    # state (sub)commands argument parsers
    state_parser = Cmd2ArgumentParser()
    state_subparser = state_parser.add_subparsers(title="state subcommands")
    state_summary_parser = state_subparser.add_parser("summary", help="show state summary")
    state_summary_parser.set_defaults(func=state_summary)
    state_details_parser = state_subparser.add_parser("details", help="show state details")
    state_details_parser.set_defaults(func=state_details)

    # state command
    @with_argparser(state_parser)
    def do_state(self, args: Namespace) -> None:
        """Show state summary or details."""
        if func := getattr(args, "func", None):
            func(self, args)
        else:
            self.do_help("state")

    # subcommand functions for the process command
    def process_list(self, _: Namespace) -> None:
        """List subcommand of process command."""
        self.pfeedback("INFO: Listing only the ten most recent processes. Use search to find more.")
        self.poutput(orchestrator.shell.process.process_list())

    def process_search(self, args: Namespace) -> None:
        """Search subcommand of process command."""
        self.poutput(orchestrator.shell.process.process_search(args.regular_expression))

    def process_select(self, args: Namespace) -> None:
        """Select subcommand of process command."""
        number_of_processes = (
            len(state.filtered_processes) if state.filtered_processes is not None else len(state.processes)
        )
        if not number_of_processes:
            self.pwarning("list or search for processes first")
        elif not 0 <= args.index < number_of_processes:
            self.pwarning(f"selected process index not between 0 and {number_of_processes - 1}")
        else:
            self.poutput(orchestrator.shell.process.process_select(args.index))

    def process_detail(self, _: Namespace) -> None:
        """Details subcommand of process command."""
        if state.process_index is None:
            self.pwarning("first select a process")
        else:
            self.poutput(orchestrator.shell.process.process_details())

    def process_leapfrog(self, _: Namespace) -> None:
        """Leapfrog subcommand of process command."""
        if state.process_index is None:
            self.pwarning("first select a process")
            return
        if state.selected_process.last_status not in RESUMABLE_STATUSES:
            self.pwarning("selected process is not resumable")
            return
        self.poutput(orchestrator.shell.process.process_leapfrog())

    def process_fail_branches(self, args: Namespace) -> None:
        """Fail-branches subcommand of process command."""
        if state.process_index is None:
            self.pwarning("first select a process")
            return
        result = orchestrator.shell.process.process_fail_branches(
            args.reason or DEFAULT_FAIL_BRANCHES_REASON, terminate_sessions=args.terminate_sessions
        )
        if result.startswith("ERROR:"):
            self.pwarning(result)
        else:
            self.poutput(result)

    # process (sub)commands argument parsers
    process_parser = Cmd2ArgumentParser()
    process_subparser = process_parser.add_subparsers(title="process subcommands")
    process_list_parser = process_subparser.add_parser("list", help="list all processes from database")
    process_list_parser.set_defaults(func=process_list)
    process_search_parser = process_subparser.add_parser(
        "search", help="case insensitive search process by workflow name or created by"
    )
    process_search_parser.add_argument(
        "regular_expression", type=str, help="match process workflow name on regular expression"
    )
    process_search_parser.set_defaults(func=process_search)
    process_select_parser = process_subparser.add_parser("select", help="select process to work on")
    process_select_parser.add_argument("index", type=int, help="select by index number")
    process_select_parser.set_defaults(func=process_select)
    process_leapfrog_parser = process_subparser.add_parser(
        "leapfrog", help="leapfrog a failed process forward by one step"
    )
    process_leapfrog_parser.set_defaults(func=process_leapfrog)
    process_fail_branches_parser = process_subparser.add_parser(
        "fail-branches", help="mark a process that waits for its branches as failed, so that a retry continues it"
    )
    process_fail_branches_parser.add_argument(
        "--reason",
        type=str,
        help="the reason of the failure; the default is: the process waited for branches that did not finish",
    )
    process_fail_branches_parser.add_argument(
        "--terminate-sessions",
        action="store_true",
        help="end the database sessions that hold the lock of a branch, when their workers are gone",
    )
    process_fail_branches_parser.set_defaults(func=process_fail_branches)

    # process command
    @with_argparser(process_parser)
    def do_process(self, args: Namespace) -> None:
        """List and select processes, and update their progress."""
        if func := getattr(args, "func", None):
            func(self, args)
        else:
            self.do_help("process")

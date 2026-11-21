"""Shared identities for process runs represented as resources."""

from uuid import UUID

PROCESS_RUN_RESOURCE_TYPE = "process_run"
PROCESS_RUN_RESOURCE_TEMPLATE_ID = UUID("00000000-0000-0000-0000-000000000002")
PROCESS_RUN_RESOURCE_TEMPLATE_NAME = "__process_run__"
INPUT_RUNS_SLOT = "input_runs"
THIS_RUN_SLOT = "this_run"
BUILTIN_SLOT_NAMES = frozenset({INPUT_RUNS_SLOT, THIS_RUN_SLOT})

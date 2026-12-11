"""Run an explicitly scoped, private recording recovery manifest in-process.

Run on the controller as the localplaud service user, from the deployment
working directory, so the normal configuration and database are used.
"""

import argparse
from pathlib import Path

from localplaud.processing_repair import run_repair_queue

parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
parser.add_argument("manifest", type=Path)
parser.add_argument(
    "--dry-run",
    action="store_true",
    help="print what each recording would do; claim, run and save nothing",
)
parser.add_argument(
    "--max-attempts",
    type=int,
    choices=(1, 2, 3),
    default=3,
    help="recoveries per recording before it is marked needs_attention (default 3)",
)
args = parser.parse_args()
run_repair_queue(args.manifest, dry_run=args.dry_run, max_attempts=args.max_attempts)

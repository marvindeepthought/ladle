"""Root pytest config. The no-network plugin (H7) runs for every test in this repo.

`LADLE_SCHEDULER=off` (A4, tech-design 6.10): an app booted by a test takes the lease and starts
the bot as usual, but its scheduler runs no job at the real time on the test's database. The
scheduler's own tests build `Scheduler` directly and freeze the clock.
"""

import os

os.environ["LADLE_SCHEDULER"] = "off"

pytest_plugins = ("harness.no_network",)

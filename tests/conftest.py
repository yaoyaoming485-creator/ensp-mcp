"""The pytest configuration for this directory.

The suites in here are standalone programs, not pytest modules: none of them
has a ``__main__`` guard, so importing one would run it - and pytest imports
every ``test_*.py`` it finds.  They are kept out of the collection and run as
subprocesses instead; see ``test_suites.py``.
"""
from __future__ import annotations

#: the suites are run by tests/test_suites.py, not collected from here
collect_ignore = [
    "mcp_client.py",
    "smoke.py",
    "test_board.py",
    "test_console_text.py",
    "test_link_ports.py",
    "test_liveness.py",
]

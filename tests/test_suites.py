"""The repository's script-style suites, run under pytest.

Every suite in this directory is a standalone program: it prints ``[PASS]``,
``[FAIL]`` and ``[SKIP]`` lines and exits non-zero when something failed.
pytest collects functions, so the suites are executed here as subprocesses and
their output is translated into pytest results.

Three kinds of outcome are distinguished:

* a suite whose environment is not there is **skipped** - a live eNSP guest,
  VirtualBox, the eNSP client or WSL.  The suites already skip most of their
  own sections for this; what is left over is decided here.
* a check that is **known to fail** is an xfail.  It is strict in the sense
  that the suite goes red the moment the failure is gone, so the marker
  cannot outlive the defect it stands for.
* anything else is a **failure**, with the suite's own output attached.

The suites are kept out of pytest's own collection by ``conftest.py``: none
of them has a ``__main__`` guard, so importing one would run it.
"""
from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"

_FAIL_LINE = re.compile(r"^\[FAIL\]\s*(.*)$")
_DETAIL = re.compile(r"\s\s+--\s+")


def _failures(stdout: str) -> list[str]:
    """The labels of the checks that failed, in the order they failed."""
    out: list[str] = []
    for line in stdout.splitlines():
        match = _FAIL_LINE.match(line)
        if not match:
            continue
        label = _DETAIL.split(match.group(1).strip(), maxsplit=1)[0].strip()
        if label:
            out.append(label)
    return out


@functools.lru_cache(maxsize=None)
def _probe_virtualbox() -> str | None:
    """``None`` when VirtualBox is there, the reason to skip otherwise."""
    try:
        from ensp_mcp import vbox
    except Exception as exc:  # noqa: BLE001
        return f"the ensp_mcp package cannot be imported ({type(exc).__name__})"
    try:
        vbox.vboxmanage_path()
    except Exception as exc:  # noqa: BLE001
        return f"VirtualBox is not installed ({exc})"
    return None


@functools.lru_cache(maxsize=None)
def _probe_ensp_client() -> str | None:
    """``None`` when the eNSP client is installed, the reason otherwise."""
    try:
        from ensp_mcp import vbox
    except Exception as exc:  # noqa: BLE001
        return f"the ensp_mcp package cannot be imported ({type(exc).__name__})"
    if vbox.find_ensp_client() is None:
        return "the eNSP client is not installed"
    return None


@functools.lru_cache(maxsize=None)
def _probe_wsl() -> str | None:
    """``None`` when a WSL distribution can run the patch script."""
    if shutil.which("wsl") is None:
        return "wsl is not on the PATH"
    try:
        proc = subprocess.run(["wsl", "-u", "root", "-e", "true"],
                              capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"wsl cannot be run ({exc})"
    if proc.returncode != 0:
        return ("wsl has no distribution that 'wsl -u root -e' can run in "
                f"(exit {proc.returncode})")
    return None


_PROBES = {
    "virtualbox": _probe_virtualbox,
    "ensp_client": _probe_ensp_client,
    "wsl": _probe_wsl,
}


@dataclass(frozen=True)
class Suite:
    """One script-style suite and what it needs to run."""

    script: str
    #: the environment probes that have to pass before the suite is run
    needs: tuple[str, ...] = ()
    #: checks that fail because the environment is not there
    env_failures: frozenset[str] = frozenset()
    #: checks that fail because of a defect that is being tracked
    known_failures: frozenset[str] = frozenset()
    #: why those checks fail
    known_reason: str = ""


SUITES = (
    Suite("test_link_ports.py"),
    Suite("test_liveness.py"),
    Suite("test_console_text.py"),
    Suite(
        "test_board.py",
        needs=("wsl",),
        known_failures=frozenset({
            "the port name of a group is repeated",
            "the line layout is the one the client writes",
            "the guest's parser can read the port line",
        }),
        known_reason=(
            "the patch script writes port_name:GE, while the guest expects the "
            "expanded family name (GigabitEthernet).  board.interface_lines() "
            "has the renderer that does it right, but it is not the one that "
            "runs - the shell heredoc in rescfg.py is."
        ),
    ),
    Suite(
        "smoke.py",
        needs=("virtualbox",),
        env_failures=frozenset({"guest discovery"}),
    ),
    Suite(
        "mcp_client.py",
        needs=("virtualbox", "ensp_client"),
        env_failures=frozenset({
            # the check wants a machine that is really called KVM-Host; where
            # there is none, the tool reports device_not_found instead
            "ensp_stop_devices refuses a protected machine",
        }),
    ),
)


def _run(suite: Suite) -> subprocess.CompletedProcess:
    """Run the suite the way the README says to run it."""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(TESTS / suite.script)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        env=env,
    )


@pytest.mark.parametrize("suite", SUITES, ids=lambda s: s.script)
def test_script_suite(suite: Suite) -> None:
    """One pytest test per script-style suite."""
    for probe in suite.needs:
        reason = _PROBES[probe]()
        if reason:
            pytest.skip(f"{suite.script}: {reason}")

    proc = _run(suite)
    report = proc.stdout + proc.stderr
    failures = _failures(proc.stdout)

    unexpected = [f for f in failures
                  if f not in suite.known_failures and f not in suite.env_failures]
    if unexpected:
        pytest.fail(
            f"{suite.script}: {len(unexpected)} check(s) failed:\n"
            + "\n".join(f"  - {f}" for f in unexpected)
            + "\n\n" + report)

    known = [f for f in failures if f in suite.known_failures]
    if known:
        pytest.xfail(f"{suite.script}: known failure - {suite.known_reason}\n"
                     + "\n".join(f"  - {f}" for f in known))

    environmental = [f for f in failures if f in suite.env_failures]
    if environmental:
        pytest.skip(f"{suite.script}: the environment is not there:\n"
                    + "\n".join(f"  - {f}" for f in environmental))

    if suite.known_failures:
        # the xfail above is strict: the day the defect is gone, the suite
        # goes red until the entry is taken out of the table
        pytest.fail(f"{suite.script}: the known failures are gone - take the "
                    "entry out of SUITES\n\n" + report)

    assert proc.returncode == 0, f"{suite.script} exited {proc.returncode}\n\n{report}"

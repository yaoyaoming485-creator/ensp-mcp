"""The encoding check itself, and the repository's own files.

The checker is deliberately small, so these tests are small too: they pin the
two things it has to get right - a BOM is reported, and bytes that are not
UTF-8 are reported - and then they run it over the repository, which is the
gate the CI uses.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BOM = b"\xef\xbb\xbf"


@pytest.fixture(scope="module")
def checker():
    """The checker script, loaded from its file."""
    path = ROOT / "scripts" / "check_encoding.py"
    spec = importlib.util.spec_from_file_location("check_encoding", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_plain_utf8_file_passes(checker, tmp_path):
    path = tmp_path / "ok.py"
    path.write_bytes("# a comment with a non-ascii character: äöü\n".encode("utf-8"))
    assert checker.check_file(path) is None


def test_a_bom_is_reported(checker, tmp_path):
    path = tmp_path / "bom.py"
    path.write_bytes(BOM + b"print('hello')\n")
    problem = checker.check_file(path)
    assert problem is not None
    assert "BOM" in problem


def test_bytes_that_are_not_utf8_are_reported(checker, tmp_path):
    # 0xff is never valid in UTF-8
    path = tmp_path / "latin.py"
    path.write_bytes(b"x = '\xff\xfe'\n")
    problem = checker.check_file(path)
    assert problem is not None
    assert "not valid UTF-8" in problem


def test_only_the_listed_extensions_are_checked(checker, tmp_path):
    (tmp_path / "note.txt").write_bytes(BOM + b"not checked\n")
    (tmp_path / "data.json").write_bytes(BOM + b"{}\n")
    found = {p.name for p in checker.iter_text_files(tmp_path)}
    assert "data.json" in found
    assert "note.txt" not in found


def test_the_excluded_directories_are_not_walked(checker, tmp_path):
    for name in (".git", ".venv", "__pycache__"):
        inside = tmp_path / name
        inside.mkdir()
        (inside / "hidden.py").write_bytes(BOM + b"x = 1\n")
    (tmp_path / "tests" / "out").mkdir(parents=True)
    (tmp_path / "tests" / "out" / "artifact.topo").write_bytes(BOM + b"<topo/>\n")
    (tmp_path / "seen.py").write_bytes(b"x = 1\n")

    found = {p.name for p in checker.iter_text_files(tmp_path)}
    assert found == {"seen.py"}


def test_the_lock_file_is_covered(checker):
    # uv.lock is TOML with a .lock extension: a BOM in it breaks every install
    # that reads it, so it belongs to the check even though the extension does
    # not say "toml"
    assert ".lock" in checker.TEXT_EXTENSIONS
    found = {p.name for p in checker.iter_text_files(ROOT)}
    assert "uv.lock" in found


def test_a_replacement_character_is_reported(checker, tmp_path):
    # U+FFFD is valid UTF-8, so it slips through a decoder that guessed
    # wrong - and the file still reads fine, so nobody notices that a
    # character was lost
    path = tmp_path / "mangled.py"
    path.write_bytes("x = '\ufffd'\n".encode("utf-8"))
    problem = checker.check_file(path)
    assert problem is not None
    assert "replacement character" in problem
    assert "line 1" in problem


def test_a_replacement_character_is_exempt_in_a_topology(checker, tmp_path):
    # a .topo may carry one on purpose
    path = tmp_path / "mangled.topo"
    path.write_bytes("<topo>\ufffd</topo>\n".encode("utf-8"))
    assert checker.check_file(path) is None


def test_a_replacement_character_is_exempt_in_the_evidence(checker, tmp_path):
    # the evidence directory holds raw captures and reverse-engineering notes
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    path = evidence / "capture.md"
    path.write_bytes("the guest said: \ufffd\n".encode("utf-8"))
    assert checker.check_file(path, tmp_path) is None


def test_the_exemptions_are_the_ones_the_project_declares(checker):
    assert ".topo" in checker.REPLACEMENT_CHAR_EXEMPT_EXTENSIONS
    assert "evidence" in checker.REPLACEMENT_CHAR_EXEMPT_DIRS


def test_the_repository_is_utf8_without_a_bom(checker):
    checked, problems = checker.check_tree(ROOT)
    assert checked > 0, "no file was checked at all"
    assert problems == [], "\n".join(f"{p}: {why}" for p, why in problems)

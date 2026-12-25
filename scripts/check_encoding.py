"""Check that the repository's text files are UTF-8 and carry no BOM.

A byte order mark is invisible in most editors and survives every copy and
paste, and it is not always harmless: eNSP reads a ``.topo`` whose XML
declares ``encoding="UNICODE"`` but whose bytes carry a UTF-8 BOM as a file
with **zero devices** and no error at all.  A file that is not valid UTF-8 is
worse - the reader fails somewhere far away from the file that caused it.

The check is deliberately dumb: it looks at the bytes, it does not parse the
file, and it does not care what the file is for.  A BOM is reported, a byte
sequence that is not valid UTF-8 is reported, and a replacement character is
reported - the last one because U+FFFD is valid UTF-8 and therefore slips
through a decoder that guessed wrong, and a file carrying one still reads
fine, so nobody notices that a character was lost.  The exemptions for it
are in the constants below.

Run with:  uv run python scripts/check_encoding.py [root]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

#: the extensions the check covers.  ``.lock`` is in there for ``uv.lock``:
#: the file is TOML, and a byte order mark in it breaks every install that
#: reads it - which is a much worse morning than a BOM in a .topo.
TEXT_EXTENSIONS = (".py", ".md", ".toml", ".yml", ".yaml", ".json", ".topo",
                   ".lock")

#: directories that are never walked, matched by their name anywhere in the
#: tree.  The first three are the ones that hold the version control data, the
#: virtual environment and the byte code; the rest are the build and cache
#: output that is ignored anyway (see .gitignore), so a developer's local
#: leftovers cannot fail the check.
EXCLUDED_DIRS = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
})

#: directories that are never walked, matched by their path relative to the
#: root.  These are the repository's own output directories.
EXCLUDED_PATHS = frozenset({
    "tests/out",
    "demo",
    "mux",
    "labs",
})

#: the UTF-8 byte order mark
UTF8_BOM = b"\xef\xbb\xbf"

#: the replacement character.  It is written as an escape and not as the
#: character itself: this file is checked by this file.
REPLACEMENT_CHAR = "\ufffd"

#: Where a replacement character is a *defect*.  It is what a mangled
#: character turns into when the bytes are decoded with the wrong codec, so
#: in source, documentation and configuration it is nearly always damage -
#: and it is damage nobody sees, because the file still decodes.  A topology
#: file or a captured frame may carry one on purpose, so those are exempt.
#:
#: The directories are matched by *name*, anywhere in the tree; the files by
#: their path relative to the repository root.
REPLACEMENT_CHAR_EXEMPT_EXTENSIONS = (".topo",)
REPLACEMENT_CHAR_EXEMPT_DIRS = ("evidence",)
#: Files that may carry one on purpose, e.g. ``"tests/fixtures/odd.topo"``.
#: One line and a short reason each - a bare path here is easy to misread.
REPLACEMENT_CHAR_EXEMPT_FILES: tuple[str, ...] = ()


def iter_text_files(root: Path,
                    extensions: tuple[str, ...] = TEXT_EXTENSIONS,
                    excluded: frozenset[str] = EXCLUDED_DIRS,
                    excluded_paths: frozenset[str] = EXCLUDED_PATHS):
    """Every file under ``root`` whose extension is one of ``extensions``."""
    wanted = {e.lower() for e in extensions}
    root = Path(root).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        keep = []
        for name in sorted(dirnames):
            if name in excluded:
                continue
            try:
                rel = (here / name).relative_to(root).as_posix()
            except ValueError:
                rel = name
            if rel in excluded_paths:
                continue
            keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            path = here / name
            if path.suffix.lower() in wanted:
                yield path


def _replacement_char_is_a_defect(path: Path, root: Path | None) -> bool:
    """Is a replacement character in this file a defect?

    Where a person wrote the text it nearly always is - it is what a mangled
    character turns into when the bytes are decoded with the wrong codec.
    A topology file or a captured frame may carry one on purpose, so those
    are exempt.
    """
    if path.suffix.lower() in REPLACEMENT_CHAR_EXEMPT_EXTENSIONS:
        return False
    if root is None:
        return True
    try:
        relative = path.resolve().relative_to(Path(root).resolve())
    except ValueError:
        relative = path
    if relative.as_posix() in REPLACEMENT_CHAR_EXEMPT_FILES:
        return False
    return not any(part in REPLACEMENT_CHAR_EXEMPT_DIRS
                   for part in relative.parts[:-1])


def check_file(path: Path, root: Path | None = None) -> str | None:
    """The problem with ``path``, or ``None`` when the file is fine.

    The problem is a short sentence: what is wrong, and where.  ``root`` is
    the tree the file belongs to; it is what the exemptions are judged
    against.
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        return f"cannot be read: {exc.strerror or exc}"
    if data.startswith(UTF8_BOM):
        return "carries a UTF-8 BOM"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        byte = data[exc.start] if exc.start < len(data) else 0
        return (f"is not valid UTF-8: {exc.reason} at byte {exc.start} "
                f"(0x{byte:02x})")
    if _replacement_char_is_a_defect(path, root):
        for number, line in enumerate(text.splitlines(), 1):
            if REPLACEMENT_CHAR in line:
                return (f"carries the replacement character U+FFFD on line "
                        f"{number} - the text was decoded with the wrong codec")
    return None


def check_tree(root: Path,
               extensions: tuple[str, ...] = TEXT_EXTENSIONS,
               excluded: frozenset[str] = EXCLUDED_DIRS,
               excluded_paths: frozenset[str] = EXCLUDED_PATHS
               ) -> tuple[int, list[tuple[Path, str]]]:
    """Check every text file under ``root``.

    Returns the number of files that were checked and the problems that were
    found, as ``(path, problem)`` pairs.
    """
    checked = 0
    problems: list[tuple[Path, str]] = []
    for path in iter_text_files(root, extensions, excluded, excluded_paths):
        checked += 1
        problem = check_file(path, root)
        if problem:
            problems.append((path, problem))
    return checked, problems


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = Path(argv[0]).resolve() if argv else Path(__file__).resolve().parent.parent
    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 2

    checked, problems = check_tree(root)
    for path, problem in problems:
        try:
            shown = path.relative_to(root)
        except ValueError:
            shown = path
        print(f"  {shown}: {problem}")

    print()
    if problems:
        print(f"RESULT: {len(problems)} problem(s) in {checked} file(s) "
              f"under {root}")
        return 1
    print(f"RESULT: ALL PASS ({checked} file(s) are UTF-8 without a BOM)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

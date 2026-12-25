"""Ask a running MCP server which code it is actually running.

The MCP server is a long-lived process: it is started once and it does not
reload the package when the files on disk change.  This script starts a
server, asks it for its tool list, and prints the descriptions and the
``_meta`` of every tool - which is the only honest answer to "is my change
live?".

A tool catalogue that was cached earlier in a session keeps the text it saw
the first time, so it can show the description of a version that has been
replaced.  The server itself cannot.

Run with:  uv run python scripts/probe_mcp_tools.py [name]
"""
from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


def _reader(stream, sink):
    for line in stream:
        sink.put(line)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    wanted = argv[0] if argv else ""

    proc = subprocess.Popen([PYTHON, "-m", "ensp_mcp"], cwd=str(ROOT),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True,
                            encoding="utf-8", bufsize=1)
    out_q: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, out_q), daemon=True).start()

    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def request(rid: int, method: str, params: dict, budget: float = 20.0):
        send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        end = time.time() + budget
        while time.time() < end:
            try:
                line = out_q.get(timeout=3.0)
            except queue.Empty:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") == rid:
                return message
        return None

    try:
        request(1, "initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "probe", "version": "1"},
        })
        send({"jsonrpc": "2.0", "method": "notifications/initialized",
              "params": {}})
        listed = request(2, "tools/list", {})
        if listed is None:
            print("the server did not answer tools/list", file=sys.stderr)
            return 1

        tools = listed["result"]["tools"]
        print(f"{len(tools)} tools")
        for tool in tools:
            name = tool["name"]
            if wanted and wanted not in name:
                continue
            meta = tool.get("_meta", {})
            print()
            print("=" * 72)
            print(name)
            print("=" * 72)
            print(tool.get("description", ""))
            if meta:
                print("-- meta --")
                print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())

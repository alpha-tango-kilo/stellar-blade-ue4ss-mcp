#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp>=2.4,<3", "loguru"]
# ///
"""MCP server for the running Stellar Blade: talks to the in-game UE4SS_MCP mod through files,
and reads UE4SS logs and crash reports from disk.

Bridge protocol (ue4ss/Mods/UE4SS_MCP/io/): this server writes request.txt atomically, first line
"<id> <deadline unix seconds>", then Lua source; the mod runs it on the game thread and writes
response_<id>.json. See ue4ss/Mods/UE4SS_MCP/Scripts/main.lua.

Environment overrides (for tests): SB_GAME_DIR (the StellarBlade folder), SB_BRIDGE_IO (the io folder),
SB_SKIP_PROCESS_CHECK=1 (don't require SB-Win64-Shipping.exe to be running).
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

logger.remove()
logger.add(sys.stderr, level="INFO")  # stdout belongs to the MCP protocol

GAME_DIR = Path(os.environ.get("SB_GAME_DIR", r"C:\Program Files (x86)\Steam\steamapps\common\StellarBlade"))
WIN64 = GAME_DIR / "SB" / "Binaries" / "Win64"
UE4SS = WIN64 / "ue4ss"
BRIDGE_IO = Path(os.environ.get("SB_BRIDGE_IO", str(UE4SS / "Mods" / "UE4SS_MCP" / "io")))
# Results bigger than INLINE_MAX bytes are written here and returned as a path, size and preview, so a
# multi-MiB result doesn't flood the caller's context; read the file in chunks instead.
RESULTS_DIR = Path(os.environ.get("SB_RESULTS_DIR", str(GAME_DIR / ".ue4ss-mcp-cache" / "bridge-results")))
INLINE_MAX = int(os.environ.get("SB_INLINE_MAX", str(96 * 1024)))
KEEP_RESULTS = 100
PREVIEW_CHARS = 2000
LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", ""))
EXE = "SB-Win64-Shipping.exe"
HEARTBEAT_MAX_AGE = 15.0

mcp = MCPServer(
    "stellarblade-game",
    instructions=(
        "Live access to the running Stellar Blade (UE4SS fork 3.1.0-5) through the UE4SS_MCP mod, plus its logs "
        "and crash reports. Never launch the game yourself; ask the user. lua_eval changes the live game: get the "
        "user's explicit approval for the exact code first.\n\n"
        "Output format: every game tool returns one JSON object {id, ok, ms, result, output, error}. `result` is "
        "what the Lua returned (several values -> a JSON array; Lua tables -> arrays or objects; game objects -> "
        "{obj, addr, valid}); `output` is the lines print()ed. Results over 96 KiB are not inlined: the reply is "
        "{ok, id, ms, error, result_file, bytes, result_shape, preview} and the same full JSON object (indented, "
        "one value per line) is in result_file. Don't read such a file whole; query it with jq (if installed), "
        "e.g. jq '.result | length' <file>, jq '.result[:20]' <file>, "
        'jq -r \'.result[] | select(test("HP"))\' <file>; or with python -c "import json,sys; '
        "d=json.load(open(sys.argv[1],encoding='utf-8')); print(len(d['result']))\" <file>; or read line ranges "
        "with offset/limit.\n\n"
        "UE4SS-fork pitfalls (see docs/REFERENCE.md in the server's repo for the full writeup, with crash "
        "details): never cache a game object across calls (each call gets a fresh environment; a freed object "
        "crashes the game when touched); never register RegisterLoadMapPreHook/PostHook (only the first mod's "
        "runs here, silently disabling another mod's); never call RegisterHook/LoopAsync/ExecuteInGameThread/"
        "RegisterKeyBind yourself in lua_eval; never read a property's value directly unless its type is a "
        "plain scalar, Object/Class reference, or a Struct/Array of those - weak/soft/lazy pointers, "
        "interfaces, delegates, maps, sets and FText are not safe to dereference here and have crashed the "
        "game in testing (a native access violation, not a Lua error, so pcall does not catch it); never index a "
        "game object with a name built at run time (o[prefix .. i]), only with names written in the code; use the "
        "find/obj/props/funcs/enum/find_class helpers, which already avoid all of this, rather than raw UE4SS "
        "calls where a helper exists."
    ),
)
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
LIVE_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
_bridge_lock = threading.Lock()


def _lua_string(s: str) -> str:
    """A Lua string literal (long bracket form, safe for any text)."""
    level = 0
    while f"]{'=' * level}]" in s:
        level += 1
    eq = "=" * level
    return f"[{eq}[{s}]{eq}]"


def _lua_value(v: str | int | bool | None) -> str:
    match v:
        case None:
            return "nil"
        case bool():
            return "true" if v else "false"
        case int():
            return str(v)
        case str():
            return _lua_string(v)


def _game_running() -> bool:
    if os.environ.get("SB_SKIP_PROCESS_CHECK") == "1":
        return True
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"], capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return EXE.lower() in out.lower()


def _heartbeat() -> tuple[float | None, str]:
    """Heartbeat age in seconds (None if unreadable) and the bridge state ("armed", "waiting" or "?")."""
    try:
        fields = (BRIDGE_IO / "heartbeat.txt").read_text().split()
        stamp = int(fields[0])
    except (OSError, ValueError, IndexError):
        return None, "?"
    return time.time() - stamp, fields[2] if len(fields) > 2 else "?"


def _heartbeat_age() -> float | None:
    return _heartbeat()[0]


def _bridge_call(code: str, timeout_s: float) -> dict[str, Any]:
    """Run Lua in the game through UE4SS_MCP and return its decoded response."""
    if not _game_running():
        return {"ok": False, "error": f"{EXE} is not running"}
    age = _heartbeat_age()
    if age is None or age > HEARTBEAT_MAX_AGE:
        return {
            "ok": False,
            "error": "UE4SS_MCP isn't answering (no recent heartbeat). "
            "Is the mod enabled and the game past its start-up?",
            "heartbeat_age_s": age,
        }
    if _heartbeat()[1] == "waiting":
        return {
            "ok": False,
            "error": "UE4SS_MCP is waiting to arm: it runs nothing until a save or level has loaded "
            "(its ClientRestart hook makes the first game-thread call safely). Ask the user to load in.",
        }
    with _bridge_lock:
        req_id = uuid.uuid4().hex[:12]
        deadline = int(time.time() + timeout_s)
        tmp = BRIDGE_IO / "request.tmp"
        tmp.write_text(f"{req_id} {deadline}\n{code}", encoding="utf-8")
        tmp.replace(BRIDGE_IO / "request.txt")
        resp_path = BRIDGE_IO / f"response_{req_id}.json"
        end = time.monotonic() + timeout_s + 2.0
        while time.monotonic() < end:
            if resp_path.exists():
                try:
                    data = json.loads(resp_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.05)  # still being renamed into place
                    continue
                resp_path.unlink(missing_ok=True)
                return data
            time.sleep(0.05)
        # Not picked up in time: withdraw it so it can't run later by surprise (the deadline also guards).
        (BRIDGE_IO / "request.txt").unlink(missing_ok=True)
        return {"ok": False, "error": f"no answer within {timeout_s:.0f} s (loading screen or a paused game thread?)"}


def _shape(v: Any) -> str:
    """A short description of a JSON value's top level, e.g. "list[2000]" or "object{a, b, c}"."""
    match v:
        case list():
            return f"list[{len(v)}]"
        case dict():
            keys = list(v)
            more = f", ... {len(keys) - 20} more" if len(keys) > 20 else ""
            return "object{" + ", ".join(map(str, keys[:20])) + more + "}"
        case str():
            return f"string[{len(v)} chars]"
        case _:
            return type(v).__name__


def _reply(data: dict[str, Any]) -> str:
    """The tool's answer: inline JSON, or for a big result a file under RESULTS_DIR plus a summary."""
    text = json.dumps(data, indent=1)
    size = len(text.encode("utf-8"))
    if size <= INLINE_MAX:
        return text
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}_{data.get('id') or uuid.uuid4().hex[:12]}.json"
    path = RESULTS_DIR / name
    path.write_text(text, encoding="utf-8")
    old = sorted(RESULTS_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime)[:-KEEP_RESULTS]
    for f in old:
        f.unlink(missing_ok=True)
    logger.info("result of {} bytes written to {}", size, path)
    summary = {
        "ok": data.get("ok"),
        "id": data.get("id"),
        "ms": data.get("ms"),
        "error": data.get("error"),
        "result_file": str(path),
        "bytes": size,
        "result_shape": _shape(data.get("result")),
        "note": (
            f"result over {INLINE_MAX} bytes: result_file holds the full reply as one JSON object "
            "{id, ok, ms, result, output, error}, indented one value per line. Query it, e.g. "
            "jq '.result | length' <file>, or read line ranges; don't read it whole."
        ),
        "preview": text[:PREVIEW_CHARS],
    }
    return json.dumps({k: v for k, v in summary.items() if v is not None}, indent=1)


def _call_helper(expr: str, timeout_s: float = 15.0) -> str:
    return _reply(_bridge_call(f"return {expr}", timeout_s))


# ------------------------------------------------------------- tools that talk to the running game


@mcp.tool(annotations=LIVE_WRITE)
def lua_eval(code: str, timeout_s: float = 10.0) -> str:
    """CHANGES THE LIVE GAME - only call after the user has explicitly approved this exact code in chat.

    Runs Lua on Stellar Blade's game thread through the UE4SS_MCP mod (UE4SS fork 3.1.0-5, Lua 5.4)
    and returns {"ok","result","error","output","ms"}. `return` values become "result"; print() goes to "output".
    The reply is JSON. Size: up to 8 MiB per response (the bridge refuses bigger ones with a preview). Anything
    over 96 KiB comes back as {"result_file", "bytes", "result_shape", "preview"}: result_file is the full reply
    as one indented JSON object; query it with jq (e.g. jq '.result[:20]' <file>) or python's json module
    rather than reading it whole. To make big results easy to query, return a list or table, not one long string.
    Besides the UE4SS globals (FindAllOf, StaticFindObject, ...), the environment has read-only helpers:
    find(class, limit, filter), obj(path), props(objOrPath, filter), funcs(classOrObj, filter, supers),
    enum(path, filter), plain(value).
    Rules: the game thread is blocked while the code runs; never store game objects between calls (each
    call has a fresh environment; objects freed by the game crash it when touched); never register
    RegisterLoadMapPreHook/PostHook (only the first mod's runs on this UE4SS, so a new one silently disables
    another mod's); never call RegisterHook/LoopAsync/ExecuteInGameThread/RegisterKeyBind yourself; never
    read a property's value directly unless it's a scalar, Object/Class reference, or Struct/Array of those
    - weak/soft/lazy pointers, interfaces, delegates, maps, sets and FText have crashed the game when read
    directly (see the server's instructions or docs/REFERENCE.md); never index a game object with a name built
    at run time (o[prefix .. i]), only with names written in the code - use props()/find()/funcs()/enum() instead.
    """
    return _reply(_bridge_call(code, timeout_s))


@mcp.tool(annotations=READ_ONLY)
def find_objects(class_name: str, name_filter: str | None = None, limit: int = 50) -> str:
    """Read-only. Live objects of a class (short name, e.g. "SBNetworkPlayerController",
    "SkeletalMeshComponent"; subclasses included), optionally filtered by a substring of the full name.
    Note: each call walks the whole object list (about 0.1 s game-thread hitch)."""
    return _call_helper(f"find({_lua_value(class_name)}, {_lua_value(limit)}, {_lua_value(name_filter)})")


@mcp.tool(annotations=READ_ONLY)
def inspect_object(object_path: str, property_filter: str | None = None) -> str:
    """Read-only. Every property (class and parents) of one object with type and current value. Values of
    types UE4SS misreads (weak/soft/lazy pointers, interfaces, delegates, maps, sets, FText, arrays of those) are
    shown as "<not read: Type>": reading one crashed the game. Struct values are expanded into fields.
    object_path: a path like "/Script/SB.Default__SBPlayerController" or a full name as returned by
    find_objects ("Class /Game/...:PersistentLevel.Thing"). StaticFindObject is slow on this UE4SS (~18 ms)."""
    return _call_helper(f"props({_lua_value(object_path)}, {_lua_value(property_filter)})")


@mcp.tool(annotations=READ_ONLY)
def list_functions(class_or_object: str, name_filter: str | None = None, include_parents: bool = False) -> str:
    """Read-only. UFunctions declared by a class ("/Script/SB.SBNetworkPlayerController", or a short name such
    as "SBUI" as for find_class) or by an object's class (pass a full name from find_objects), with parameter
    names and types, ReturnValue included (e.g. "inLogicType:
    EnumProperty<ESBUILogicType>"). Only the class's own functions unless include_parents; many SB classes
    declare none themselves (SBPlayerController: 0, the live SBNetworkPlayerController's class: 179).
    If a class walk failed, the result is [list, [errors]]."""
    return _call_helper(
        f"funcs({_lua_value(class_or_object)}, {_lua_value(name_filter)}, {_lua_value(include_parents)})"
    )


_FIND_CLASS_LUA = """
local c = find_class(%s)
if not c then return nil, "no such class (tried /Script/<module>.<name>, then a live instance)" end
local chain, s, guard = {}, c:GetSuperStruct(), 0
while s and s:IsValid() and guard < 40 do
    guard = guard + 1
    chain[#chain + 1] = s:GetFullName()
    s = s:GetSuperStruct()
end
return { class = c:GetFullName(), parents = chain }
"""


@mcp.tool(annotations=READ_ONLY)
def find_class(name: str) -> str:
    """Read-only. A class by short name ("SBUI", "PlayerController", "WBP_Something_C") or "Module.Name"
    ("SB.SBUI"), with its parent chain. Use this instead of find_objects("Class"), which lists nothing on
    this UE4SS. Tries StaticFindObject under the usual /Script modules (~18 ms each miss), then the class
    of a live instance (needed for blueprint classes)."""
    return _reply(_bridge_call(_FIND_CLASS_LUA % _lua_string(name), 15.0))


@mcp.tool(annotations=READ_ONLY)
def enum_values(enum_path: str, name_filter: str | None = None) -> str:
    """Read-only. Names and values of a UEnum, e.g. "/Script/SB.ESBUILogicType"."""
    return _call_helper(f"enum({_lua_value(enum_path)}, {_lua_value(name_filter)})")


# ------------------------------------------------------------- tools that only read files


def _enabled_mods() -> list[str]:
    mods_dir = UE4SS / "Mods"
    on: list[str] = []
    mods_txt = mods_dir / "mods.txt"
    if mods_txt.exists():
        for line in mods_txt.read_text(encoding="utf-8", errors="replace").splitlines():
            if m := re.match(r"^\s*([^;:\s]+)\s*:\s*1\b", line):
                on.append(m.group(1))
    if mods_dir.exists():
        on += [d.name for d in sorted(mods_dir.iterdir()) if (d / "enabled.txt").exists() and d.name not in on]
    return on


@mcp.tool(annotations=READ_ONLY)
def game_status() -> str:
    """Read-only, works without the game. Whether the game is running, the UE4SS_MCP heartbeat age,
    the UE4SS log's session start and size, and the enabled UE4SS mods."""
    log = UE4SS / "UE4SS.log"
    first = ""
    if log.exists():
        with log.open(encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    status = {
        "game_running": _game_running(),
        "bridge_heartbeat_age_s": _heartbeat_age(),
        "bridge_state": _heartbeat()[1],
        "bridge_io": str(BRIDGE_IO),
        "ue4ss_log_first_line": first,
        "ue4ss_log_bytes": log.stat().st_size if log.exists() else None,
        "enabled_mods": _enabled_mods(),
    }
    return json.dumps(status, indent=1)


@mcp.tool(annotations=READ_ONLY)
def read_log(contains: str | None = None, tail: int = 200, since: str | None = None) -> str:
    """Read-only, works without the game. Lines of ue4ss/UE4SS.log (this game session), newest last.
    contains: case-insensitive substring (e.g. "[MyMod]", "error"); since: "HH:MM:SS" on the session's day."""
    log = UE4SS / "UE4SS.log"
    if not log.exists():
        return "no UE4SS.log"
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    if since:
        lines = [
            ln for ln in lines if (m := re.match(r"^\[\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d)", ln)) and m.group(1) >= since
        ]
    if contains:
        needle = contains.lower()
        lines = [ln for ln in lines if needle in ln.lower()]
    return "\n".join(lines[-max(1, tail) :])


def _xml_tag(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
    return m.group(1).strip() if m else ""


@mcp.tool(annotations=READ_ONLY)
def crash_reports(count: int = 3) -> str:
    """Read-only, works without the game. The newest crash reports: the engine's (error message, seconds
    since start, top of the native call stack), the crash-report client's dumps, and Windows' own dumps."""
    out: dict[str, Any] = {}
    crashes = LOCALAPPDATA / "SB" / "Saved" / "Crashes"
    engine = []
    if crashes.exists():
        for d in sorted(crashes.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:count]:
            ctx = d / "CrashContext.runtime-xml"
            text = ctx.read_text(encoding="utf-8", errors="replace") if ctx.exists() else ""
            stack = [ln.strip() for ln in _xml_tag(text, "PCallStack").splitlines() if ln.strip()]
            engine.append(
                {
                    "folder": d.name,
                    "time": datetime.fromtimestamp(d.stat().st_mtime).isoformat(timespec="seconds"),
                    "error": _xml_tag(text, "ErrorMessage").split("+")[-1],
                    "seconds_since_start": _xml_tag(text, "SecondsSinceStart"),
                    "stack_top": stack[:8],
                    "first_game_frame": next((s for s in stack if s.startswith("SB-Win64")), None),
                }
            )
    out["engine_crashes"] = engine

    def newest(folder: Path, pattern: str) -> list[str]:
        if not folder.exists():
            return []
        files = sorted(folder.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)[:count]
        return [f"{datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec='seconds')}  {p}" for p in files]

    out["crs_dumps"] = newest(GAME_DIR / ".crashdata" / "reports", "*.dmp")
    out["windows_dumps"] = newest(LOCALAPPDATA / "CrashDumps", "SB-Win64-Shipping*.dmp")
    out["ue4ss_dumps"] = newest(UE4SS, "crash_*.dmp")
    return json.dumps(out, indent=1)


if __name__ == "__main__":
    BRIDGE_IO.mkdir(parents=True, exist_ok=True)
    logger.info("stellarblade-game MCP: game dir {}, bridge io {}", GAME_DIR, BRIDGE_IO)
    mcp.run()

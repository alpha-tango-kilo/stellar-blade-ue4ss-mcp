#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["lupa"]
# ///
"""Run the real UE4SS_MCP main.lua in Lua 5.4 against stand-in UE4SS globals (bridge_fake.lua),
with a temporary io folder, and check the protocol. Usage: test_bridge.py [UE4SS_MCP mod folder] (default: this repo's mod/UE4SS_MCP)."""

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

from lupa.lua54 import LuaRuntime

mod = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent.parent / "mod" / "UE4SS_MCP"
here = Path(__file__).parent
tmp = Path(tempfile.mkdtemp(prefix="bridge_test_", dir=here))
(tmp / "Scripts").mkdir()
(tmp / "io").mkdir()
shutil.copy(mod / "Scripts" / "main.lua", tmp / "Scripts" / "main.lua")

lua = LuaRuntime()
driver = lua.execute((here / "bridge_fake.lua").read_text(encoding="utf-8"))
src = (tmp / "Scripts" / "main.lua").read_text(encoding="utf-8")
chunk = lua.eval("function(s, n) return assert(load(s, n)) end")(src, "@" + str(tmp / "Scripts" / "main.lua"))
chunk()
io_dir = tmp / "io"
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))


def request(code: str, deadline: float | None = None, steps: int = 3) -> dict:
    rid = f"t{len(results)}x{int(time.time() * 1000) % 100000}"
    (io_dir / "request.tmp").write_text(f"{rid} {int(deadline or time.time() + 30)}\n{code}", encoding="utf-8")
    (io_dir / "request.tmp").replace(io_dir / "request.txt")
    for _ in range(steps):
        driver.step()
    resp = io_dir / f"response_{rid}.json"
    if not resp.exists():
        return {"missing": True}
    data = json.loads(resp.read_text(encoding="utf-8"))
    resp.unlink()
    return data


driver.step()
check("ready line logged", any("ready" in str(v) for v in driver.log.values()))
check("heartbeat written", (io_dir / "heartbeat.txt").exists())
check("one polling loop while idle", driver.live_loops() == 1)

# Before ClientRestart: requests wait, nothing goes to the game thread.
(io_dir / "request.txt").write_text(f"early {int(time.time() + 30)}\nreturn 1", encoding="utf-8")
for _ in range(25):
    driver.step()
check("no game-thread call before arming", driver.eitgCalls == 0, str(driver.eitgCalls))
check("heartbeat says waiting", (io_dir / "heartbeat.txt").read_text().split()[2] == "waiting")
check("ClientRestart hook registered", driver.hooks["/Script/Engine.PlayerController:ClientRestart"] is not None)
driver.fire_hook("/Script/Engine.PlayerController:ClientRestart")
check("first ExecuteInGameThread made on the game thread", driver.firstEitgOnGameThread is True)
driver.fire_hook("/Script/Engine.PlayerController:ClientRestart")
check("re-firing ClientRestart queues nothing more", driver.eitgCalls == 1, str(driver.eitgCalls))
for _ in range(25):
    driver.step()
check("heartbeat says armed", (io_dir / "heartbeat.txt").read_text().split()[2] == "armed")
check("the waiting request then runs", (io_dir / "response_early.json").exists())
(io_dir / "response_early.json").unlink(missing_ok=True)

r = request("print('hi', 3)\nreturn 1 + 2, 'x', {a = true}")
check(
    "eval returns values and output",
    r.get("ok") is True and r["result"] == [3, "x", {"a": True}] and r["output"] == ["hi\t3"],
    str(r),
)
check("loop kept running through the request", driver.live_loops() == 1)

# The game thread stalls (loading screen): polling must not queue a second hop for the same request.
rid = "stall1"
(io_dir / "request.tmp").write_text(f"{rid} {int(time.time() + 30)}\nreturn 'late'", encoding="utf-8")
(io_dir / "request.tmp").replace(io_dir / "request.txt")
for _ in range(10):
    driver.step_async_only()
check("only one hop queued while the game thread is stalled", len(driver.queue) == 1, str(len(driver.queue)))
driver.run_game_thread()
resp = io_dir / f"response_{rid}.json"
check(
    "stalled request answered once the game thread runs",
    resp.exists() and json.loads(resp.read_text())["result"] == "late",
)
resp.unlink(missing_ok=True)

r = request("return find('SBNetworkPlayerController')")
check(
    "find gives object refs",
    r["ok"]
    and r["result"][0]["obj"].startswith("SBNetworkPlayerController")
    and r["result"][0]["addr"] == "0x10C0001000",
    str(r),
)

r = request("return props(find('SBNetworkPlayerController')[1], 'autosave')")
names = {p["name"]: p for p in r.get("result", [])}
check(
    "props reads values incl. FString",
    names.get("AutoSaveIntervalSec", {}).get("value") == 60.0
    and names.get("AutoSaveSlotName", {}).get("value") == "EVEAutoSave"
    and names["AutoSaveIntervalSec"]["class"] == "SBPlayerController",
    str(r),
)

r = request("return funcs('/Script/SB.SBPlayerController', nil, true)")
check(
    "funcs walks parents with params",
    r["ok"]
    and [f["name"] for f in r["result"]] == ["OpenUI", "ClientRestart"]
    and r["result"][0]["params"] == ["inLogicType: EnumProperty", "ReturnValue: BoolProperty"],
    str(r),
)

r = request("return enum('/Script/SB.ESBUILogicType', 'teleport')")
check(
    "enum filter",
    r["ok"]
    and r["result"]
    == [{"name": "ESBUILogicType_TeleportCamp", "value": 42}, {"name": "ESBUILogicType_TeleportRegion", "value": 43}],
    str(r),
)

r = request("return props('BadPawn /Game/Map/E04.E04:PersistentLevel.Pawn_1')")
bad = {p["name"]: p for p in r["result"]} if isinstance(r.get("result"), list) else {}
check("garbage pointers are never dereferenced (2026-12-30 crash)", len(bad) == 6 and driver.badReads == 0, str(r))
check(
    "a garbage pointer is reported, and the rest still read",
    bad.get("pBoolProperty", {}).get("value") is True
    and bad.get("pBoolProperty", {}).get("type") == "BoolProperty"
    and bad.get("pObjectProperty", {}).get("value") == "<not read: bad object address>",
    str(r),
)

r = request("return props('/Script/Nope.Missing')")
check("missing object -> nil + message", r["ok"] and r["result"] == [None, "no such object"], str(r))

r = request("error('boom')")
check(
    "runtime error comes back with traceback",
    r.get("ok") is False and "boom" in r["error"] and "traceback" in r["error"],
    str(r),
)

r = request("return (")
check("syntax error comes back", r.get("ok") is False and r["error"].startswith("syntax"), str(r))

r = request("return 1", deadline=time.time() - 5)
check("expired request isn't run", r.get("ok") is False and "expired" in r["error"], str(r))

r = request("local t = {} for i = 1, 300 do t[i] = string.rep('x', 1000) end return t")
check(
    "300 KB result allowed (was refused at the old 256 KiB limit)",
    r.get("ok") is True and len(r["result"]) == 300,
    str(r)[:200],
)

r = request("local t = {} for i = 1, 2000 do t[i] = i end return t")
check(
    "request-built tables are not truncated (was 500 items)",
    r.get("ok") and len(r["result"]) == 2000 and r["result"][-1] == 2000,
    str(r)[:200],
)

r = request("local t = {} local c = t for i = 1, 20 do c.next = {} c = c.next end c.leaf = 'end' return t")
d, depth = r.get("result"), 0
while isinstance(d, dict) and "next" in d:
    d, depth = d["next"], depth + 1
check("20-deep nesting kept (was cut at 6)", r.get("ok") and depth == 20 and d.get("leaf") == "end", str(r)[:200])

r = request("local t = {} t.self = t return t")
check(
    "self-referencing table stops at the depth limit",
    r.get("ok") is True and "<too deep>" in json.dumps(r["result"]),
    str(r)[:200],
)

r = request("local t = {} for i = 1, 9000 do t[i] = string.rep('x', 1000) end return t", steps=3)
check(
    "oversized result refused with preview",
    r.get("ok") is False and "too large" in r["error"] and len(r["preview"]) == 4000,
    str(r)[:200],
)

r = request("return 0/0, math.huge, 'q\"\\\\\\n'")
check("odd numbers and escapes are valid JSON", r["ok"] and r["result"][2] == 'q"\\\n', str(r))

r = request("""
local name = function(s) return function() return { ToString = function() return s end } end end
local meta = { IsValid = function() return true end, GetFName = name("Bad"),
    GetClass = function() return { GetFName = name("Class") } end,
    ForEachFunction = function() error("boom") end, GetSuperStruct = function() return nil end }
return funcs(setmetatable({}, { __index = meta }))
""")
check(
    "a failed walk is reported, not hidden",
    r.get("ok") and len(r["result"]) == 2 and "Bad:" in r["result"][1][0] and "boom" in r["result"][1][0],
    str(r)[:300],
)

r = request("return obj('SBNetworkPlayerController /Game/Map/E04.E04:PersistentLevel.PC_1')")
check(
    "full name found via FindAllOf when StaticFindObject misses",
    r.get("ok") and r["result"]["obj"].endswith("PC_1"),
    str(r)[:300],
)

r = request("return props('SBNetworkPlayerController /Game/Map/E04.E04:PersistentLevel.PC_1', 'phase')")
want = {"Phase": 2, "Elapsed": 1.5, "Where": {"X": 1.0, "Y": -2.0}, "Id": 7}
check(
    "struct property expanded into fields (nested, parent struct too)",
    r.get("ok") and r["result"][0]["type"] == "StructProperty<SBAutoGameSavePhase>" and r["result"][0]["value"] == want,
    str(r)[:400],
)

r = request("return funcs('/Script/SB.SBPlayerController', 'OpenUI')")
check(
    "params listed for a function without its own ForEachProperty",
    r.get("ok") and r["result"][0]["params"] == ["inLogicType: EnumProperty", "ReturnValue: BoolProperty"],
    str(r)[:300],
)

r = request("return funcs('SBPlayerController', 'OpenUI')")
check("bare class name resolves (SB module)", r.get("ok") and r["result"][0]["name"] == "OpenUI", str(r)[:300])
r = request("return find_class('PlayerController'):GetFullName(), find_class('Engine.PlayerController'):GetFullName()")
check(
    "bare and Module.Name lookups in other modules",
    r.get("ok") and r["result"] == ["Class /Script/Engine.PlayerController"] * 2,
    str(r)[:300],
)
r = request("return find_class('NoSuchThing')")
check("unknown class -> nil", r.get("ok") and r.get("result") is None, str(r)[:300])

r = request("return props('SBNetworkPlayerController /Game/Map/E04.E04:PersistentLevel.PC_1')")
vals = {x["name"]: x.get("value") for x in r.get("result", [])} if r.get("ok") else {}
check(
    "unfiltered props never reads unsafe property types",
    r.get("ok") and driver.trapReads == 0,
    f"trapReads={driver.trapReads} {str(r)[:200]}",
)
check(
    "unsafe types listed as not read",
    vals.get("WeakOwner") == "<not read: WeakObjectProperty>"
    and vals.get("ItemMap") == "<not read: MapProperty>"
    and vals.get("OnChanged") == "<not read: MulticastDelegateProperty>"
    and vals.get("WeakList") == "<not read: ArrayProperty of WeakObjectProperty>",
    str(vals)[:400],
)
check(
    "FText not read (reading one crashed the game)",
    vals.get("Label") == "<not read: TextProperty>"
    and vals.get("Labels") == "<not read: ArrayProperty of TextProperty>",
    str(vals)[:400],
)
check(
    "safe values still read (scalars, struct)",
    vals.get("AutoSaveIntervalSec") == 60.0 and vals.get("AutoSavePhase", {}).get("Phase") == 2,
    str(vals)[:300],
)


def name_pointers(code: str) -> tuple[list[str], dict]:
    """Where the bytes of each name used to index the fake anim instance were, in order."""
    driver.namePointers = lua.table()
    resp = request(code)
    return list(driver.namePointers.values()), resp


# UE4SS caches a pointer to each name an object is indexed with, so the name must stay at that address for good.
for what, code, count in (
    ("props()", "return props('Anim_C /Game/Map/E04.E04:PersistentLevel.Anim_1')", 40),
    ("a request's code", "return FindAllOf('Anim_C')[1].OnlyInThisRequest", 1),
):
    first, r = name_pointers(code)
    driver.recycle_strings()
    second, _ = name_pointers(code)
    check(
        f"names from {what} are kept alive (2026-12-31 crash)",
        len(first) == count and first == second,
        f"{first} {second} {r}",
    )

# A name over 40 characters is held only by the request's own code, so that code has to be kept.
note = "LIVE_CHUNKS[debug.getinfo(1, 'f').func] = true return FindAllOf('Anim_C')[1]."
request(note + "ShortName")
driver.recycle_strings()
check("a request's code is normally freed", driver.live_chunks() == 0, str(driver.live_chunks()))
for _ in range(2):
    request(note + "bAPropertyNameWrittenInARequestThatIsOverFortyCharacters")
driver.recycle_strings()
check("code with a name over 40 characters is kept, once", driver.live_chunks() == 1, str(driver.live_chunks()))

check("still exactly one live loop", driver.live_loops() == 1)
check("LoopAsync registered exactly once", driver.registrations == 1, str(driver.registrations))
check("LoopAsync never called from the game thread", driver.gameThreadRegistrations == 0)
check("never more than one hop queued", driver.maxQueued <= 2, str(driver.maxQueued))  # arming no-op + one request
check(
    "no stray files",
    sorted(p.name for p in io_dir.iterdir()) == ["README.txt", "heartbeat.txt"],
    str(sorted(p.name for p in io_dir.iterdir())),
)

shutil.rmtree(tmp)
for name, ok, detail in results:
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"\n     {detail[:300]}"))
print(f"{sum(ok for _, ok, _ in results)}/{len(results)} passed")

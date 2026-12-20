#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["lupa", "mcp>=2.4,<3"]
# ///
"""End to end: start sb_game_mcp.py over stdio with the official MCP client, while the real UE4SS_MCP
main.lua runs in Lua 5.4 (stand-in UE4SS globals) in a background thread on a temporary io folder.
Usage: test_mcp_e2e.py [UE4SS_MCP mod folder] [sb_game_mcp.py] (default: this repo's).
The game folder, UE4SS log and crash reports are fakes built in a temporary folder."""

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from lupa.lua54 import LuaRuntime
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

repo = Path(__file__).parent.parent
mod = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / "mod" / "UE4SS_MCP"
server = Path(sys.argv[2]) if len(sys.argv) > 2 else repo / "server" / "sb_game_mcp.py"
here = Path(__file__).parent
tmp = Path(tempfile.mkdtemp(prefix="mcp_e2e_", dir=here))
(tmp / "Scripts").mkdir()
(tmp / "io").mkdir()
shutil.copy(mod / "Scripts" / "main.lua", tmp / "Scripts" / "main.lua")
stop = threading.Event()
waiting = threading.Event()
arm = threading.Event()


def bridge_thread() -> None:
    lua = LuaRuntime()
    driver = lua.execute((here / "bridge_fake.lua").read_text(encoding="utf-8"))
    src = (tmp / "Scripts" / "main.lua").read_text(encoding="utf-8")
    lua.eval("function(s, n) return assert(load(s, n)) end")(src, "@" + str(tmp / "Scripts" / "main.lua"))()
    for _ in range(25):  # one heartbeat while still waiting to arm
        driver.step()
    waiting.set()
    arm.wait()
    driver.fire_hook("/Script/Engine.PlayerController:ClientRestart")
    while not stop.is_set():
        driver.step()
        time.sleep(0.05)


async def main() -> None:
    threading.Thread(target=bridge_thread, daemon=True).start()
    await asyncio.sleep(0.5)
    # A fake game folder and LOCALAPPDATA: UE4SS.log, mods, and two engine crash reports.
    game, lad = tmp / "game", tmp / "localappdata"
    ue4ss = game / "SB" / "Binaries" / "Win64" / "ue4ss"
    (ue4ss / "Mods" / "OtherMod").mkdir(parents=True)
    (ue4ss / "Mods" / "OtherMod" / "enabled.txt").write_text("1")
    (ue4ss / "Mods" / "mods.txt").write_text("BPModLoaderMod : 1\nDisabledMod : 0\n")
    (ue4ss / "UE4SS.log").write_text(
        "[2026-12-20 10:00:00.0] Console created\n"
        + "".join(f"[2026-12-20 10:00:0{i}.0] [Lua] [MyMod] line {i}\n" for i in range(5))
        + "[2026-12-20 10:00:09.0] [Lua] [Other] noise\n"
    )
    for n, (when, err) in enumerate(
        [(1, "Unhandled Exception: 0xe06d7363"), (2, "EXCEPTION_ACCESS_VIOLATION reading address 0x24")]
    ):
        d = lad / "SB" / "Saved" / "Crashes" / f"UE4CC-Windows-FAKE{n}_0000"
        d.mkdir(parents=True)
        (d / "CrashContext.runtime-xml").write_text(
            f"<ErrorMessage>x+{err}</ErrorMessage><SecondsSinceStart>{70 + n}</SecondsSinceStart>"
            "<PCallStack>\nUE4SS              0x00007ff9f7860000 + 78193c\nSB-Win64-Shipping  0x0000000140000000 + 3f612aa\n</PCallStack>"
        )
        os.utime(d, (1_800_000_000 + when, 1_800_000_000 + when))  # crash folders sort by folder time
    env = dict(
        os.environ,
        SB_GAME_DIR=str(game),
        LOCALAPPDATA=str(lad),
        SB_BRIDGE_IO=str(tmp / "io"),
        SB_SKIP_PROCESS_CHECK="1",
        SB_RESULTS_DIR=str(tmp / "results"),
    )
    params = StdioServerParameters(command="uv", args=["run", "--script", str(server)], env=env)
    results: list[tuple[str, bool, str]] = []
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        listed = (await session.list_tools()).tools
        tools = {t.name for t in listed}
        hints = {
            t.name: (t.annotations.read_only_hint, t.annotations.destructive_hint) for t in listed if t.annotations
        }
        await asyncio.get_running_loop().run_in_executor(None, waiting.wait)
        r = await session.call_tool("find_objects", {"class_name": "SBPlayerController"})
        results.append(
            (
                "unarmed bridge: quick 'waiting to arm' error",
                "waiting to arm" in r.content[0].text,
                r.content[0].text[:200],
            )
        )
        r = await session.call_tool("game_status", {})
        results.append(
            (
                "game_status shows bridge_state waiting",
                '"bridge_state": "waiting"' in r.content[0].text,
                r.content[0].text[:300],
            )
        )
        arm.set()
        await asyncio.sleep(6)  # next heartbeat says armed
        results.append(
            (
                "lua_eval marked destructive, others read-only",
                hints.get("lua_eval") == (False, True)
                and all(v == (True, False) for k, v in hints.items() if k != "lua_eval")
                and len(hints) == 9,
                str(hints),
            )
        )
        want = {
            "lua_eval",
            "find_objects",
            "inspect_object",
            "list_functions",
            "enum_values",
            "game_status",
            "read_log",
            "crash_reports",
            "find_class",
        }
        results.append(("all tools listed", tools == want, str(tools)))

        async def call(name: str, **args: object) -> str:
            r = await session.call_tool(name, args)
            return r.content[0].text if r.content else ""

        st = json.loads(await call("game_status"))
        results.append(
            (
                "game_status sees the heartbeat",
                st["bridge_heartbeat_age_s"] is not None and st["bridge_heartbeat_age_s"] < 15,
                str(st)[:300],
            )
        )
        results.append(
            (
                "game_status lists enabled mods (mods.txt and enabled.txt)",
                st["enabled_mods"] == ["BPModLoaderMod", "OtherMod"],
                str(st["enabled_mods"]),
            )
        )

        r = json.loads(await call("lua_eval", code="print('x') return 6 * 7"))
        results.append(("lua_eval", r.get("ok") and r["result"] == 42 and r["output"] == ["x"], str(r)))

        r = json.loads(await call("find_objects", class_name="SBNetworkPlayerController", name_filter="E04"))
        results.append(("find_objects", r.get("ok") and r["result"][0]["obj"].endswith("PC_1"), str(r)[:300]))

        r = json.loads(
            await call(
                "inspect_object",
                object_path="SBNetworkPlayerController /Game/Map/E04.E04:PersistentLevel.PC_1",
                property_filter="slot",
            )
        )
        results.append(
            (
                "inspect_object (full name, filter)",
                r.get("ok")
                and r["result"]
                == [
                    {
                        "name": "AutoSaveSlotName",
                        "type": "StrProperty",
                        "class": "SBPlayerController",
                        "value": "EVEAutoSave",
                    }
                ],
                str(r)[:300],
            )
        )

        r = json.loads(
            await call("list_functions", class_or_object="/Script/SB.SBPlayerController", include_parents=True)
        )
        results.append(("list_functions", r.get("ok") and len(r["result"]) == 2, str(r)[:300]))
        results.append(
            (
                "list_functions lists params",
                r.get("ok") and r["result"][0]["params"] == ["inLogicType: EnumProperty", "ReturnValue: BoolProperty"],
                str(r)[:300],
            )
        )
        r = json.loads((await session.call_tool("find_class", {"name": "PlayerController"})).content[0].text)
        results.append(
            (
                "find_class by short name, with parents",
                r.get("ok") and r["result"] == {"class": "Class /Script/Engine.PlayerController", "parents": []},
                str(r)[:300],
            )
        )
        r = json.loads(
            (
                await session.call_tool(
                    "lua_eval", {"code": "local t = {} for i = 1, 200 do t[i] = string.rep('y', 1000) end return t"}
                )
            )
            .content[0]
            .text
        )
        rf = Path(r.get("result_file", "-"))
        big = r
        full = json.loads(rf.read_text(encoding="utf-8")) if rf.exists() else {}
        results.append(
            (
                "big result written to a file with size and preview",
                r.get("ok") is True
                and r.get("bytes", 0) > 96 * 1024
                and len(r.get("preview", "")) == 2000
                and len(full.get("result", [])) == 200
                and rf.parent == tmp / "results",
                str(r)[:300],
            )
        )
        r = json.loads((await session.call_tool("lua_eval", {"code": "return 1 + 1"})).content[0].text)
        results.append(
            (
                "spill summary has shape and JSON note",
                big.get("result_shape") == "list[200]" and "JSON object" in big.get("note", ""),
                str(big)[:300],
            )
        )
        instr = init.instructions or ""
        results.append(
            ("instructions document the JSON format", "Output format" in instr and "result_file" in instr, instr[:200])
        )
        py_at = instr.index("python -c")
        cmd = instr[py_at : instr.index("<file>", py_at)].strip()
        code = cmd[len("python -c ") :].strip().strip('"').replace('\\"', '"')
        proc = subprocess.run([sys.executable, "-c", code, str(rf)], capture_output=True, text=True)
        jq_ok = []
        for ex in re.findall(r"(jq (?:-r )?'[^']*') <file>", instr):
            args = shlex.split(ex)
            pj = subprocess.run([*args, str(rf)], capture_output=True, text=True)
            jq_ok.append((ex, pj.returncode, pj.stdout.strip()[:20]))
        results.append(
            (
                "the documented jq queries run on a result file",
                len(jq_ok) == 3 and all(rc == 0 for _, rc, _ in jq_ok) and jq_ok[0][2] == "200",
                str(jq_ok),
            )
        )
        results.append(
            (
                "the documented python query works on a result file",
                proc.stdout.strip() == "200",
                proc.stdout + proc.stderr,
            )
        )
        results.append(("small result stays inline", r.get("result") == 2 and "result_file" not in r, str(r)[:200]))
        r = json.loads((await session.call_tool("find_class", {"name": "NoSuch"})).content[0].text)
        results.append(("find_class miss explains", r.get("ok") and "no such class" in str(r["result"]), str(r)[:300]))

        r = json.loads(await call("enum_values", enum_path="/Script/SB.ESBUILogicType", name_filter="Region"))
        results.append(
            (
                "enum_values",
                r.get("ok") and r["result"] == [{"name": "ESBUILogicType_TeleportRegion", "value": 43}],
                str(r),
            )
        )

        r = json.loads(await call("lua_eval", code="return ]] .. 'quote test' --"))
        results.append(("bad Lua comes back as an error", r.get("ok") is False and "syntax" in r["error"], str(r)))

        r = json.loads(await call("inspect_object", object_path="]]==] tricky [=[ path"))
        results.append(
            (
                "long-bracket quoting survives ]] in input",
                r.get("ok") is True and r["result"] == [None, "no such object"],
                str(r),
            )
        )

        log = await call("read_log", contains="[MyMod]", tail=3)
        results.append(
            ("read_log filters and tails", "line 4" in log and "line 1" not in log and "noise" not in log, log[:200])
        )

        cr = json.loads(await call("crash_reports", count=2))
        results.append(
            (
                "crash_reports reads engine crash folders",
                len(cr["engine_crashes"]) == 2
                and "0x24" in cr["engine_crashes"][0]["error"]
                and cr["engine_crashes"][0]["first_game_frame"].startswith("SB-Win64-Shipping"),
                str(cr)[:300],
            )
        )

        stop.set()
        await asyncio.sleep(2.0)
        (tmp / "io" / "heartbeat.txt").write_text(f"{int(time.time()) - 60} 1\n")
        r = json.loads(await call("lua_eval", code="return 1"))
        results.append(
            ("stale heartbeat -> quick clear error", r.get("ok") is False and "heartbeat" in r["error"], str(r))
        )

    shutil.rmtree(tmp, ignore_errors=True)
    for name, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"\n     {detail}"))
    print(f"{sum(ok for _, ok, _ in results)}/{len(results)} passed")


asyncio.run(main())

# Stellar Blade UE4SS MCP

An [MCP](https://modelcontextprotocol.io/) server that gives an AI assistant live, read-mostly access to a running **Stellar Blade** (PC), for debugging and writing UE4SS mods:
- find live objects and classes
- read their properties, functions and enums
- read the UE4SS log and crash reports
- with your approval, run Lua inside the game

This lets AI assistants help debug broken mods or build new ones without needing you to close & re-open the game frequently to have a new test probe load, which was the pattern I (the human writing this sentence) got bored of.
Some things are easier for LLMs to reason with if they can debug live instead of trying to decompile assembly.

It has two parts:

| Part | Where it runs | What it does |
|---|---|---|
| `mod/UE4SS_MCP` | inside the game, as a UE4SS Lua mod | Polls a folder for request files and runs each request once on the game thread. It writes the answer back as JSON. |
| `server/sb_game_mcp.py` | on your PC, started by your MCP client | Exposes the tools below and talks to the mod through that folder. It reads logs and crash reports straight from disk. |

There are no network sockets: UE4SS Lua has none, so the two parts communicate through files in `Mods\UE4SS_MCP\io\`.

## Tools

| Tool | Needs the game | Changes the game | What it does |
|---|---|---|---|
| `game_status` | no | no | Whether the game is running, whether the bridge is alive and armed, and the enabled UE4SS mods |
| `read_log` | no | no | `UE4SS.log` lines, filtered by text and time |
| `crash_reports` | no | no | Newest engine crash reports (error, top of the native stack) and dump files |
| `find_objects` | yes | no | Live objects of a class, filtered by name |
| `find_class` | yes | no | A class by its short name, with its parent chain |
| `inspect_object` | yes | no | Every property of an object, with its type and current value. Structs are expanded into their fields. |
| `list_functions` | yes | no | A class's UFunctions, with parameter names and types |
| `enum_values` | yes | no | The names and values of a UEnum |
| `lua_eval` | yes | **yes** | Runs any Lua on the game thread. **Configure your client to ask before every call**; see [Permissions](#permissions). |

Every game tool returns one JSON object. Large results are written to a file instead of being inlined. The server tells the assistant this through its MCP instructions, and it's spelled out in full in [`docs/REFERENCE.md`](docs/REFERENCE.md#output-format) for an assistant reading the repo directly.

## Tested with

This is a hobby tool. It has been used and tested only with the setup below; anything else is untested.

- **Game:** Stellar Blade (PC, Steam build 26123051, Unreal Engine 4.26), on Windows 10 22H2 (build 19045)
- **UE4SS:** [Chrisr0's RE-UE4SS fork, 3.1.0-5](https://github.com/Chrisr0/RE-UE4SS/releases/tag/3.1.0-5) (commit `d3d1004`), with Lua 5.4. Official UE4SS 4.x isn't supported: its Lua APIs and threading differ, and in our tests it crashed this game before the main menu.
- **MCP server:** Python 3.12+ via [uv](https://docs.astral.sh/uv/), and the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 2.4.
- **Client:** Claude Code, in the desktop app. Other MCP clients should work but haven't been tried.
- **Not tested:** other games, Linux or Steam Deck (Proton), other UE4SS builds, and other mods' hooks beyond the ones listed in [docs/REFERENCE.md](docs/REFERENCE.md#known-pitfalls-on-this-ue4ss-fork).

Back up your saves before experimenting. `lua_eval` can do anything a UE4SS mod can, including corrupting a save.

### Human review disclosure

The code in this repository has not been subject to human review, however I have used the tooling extensively to develop my own mods and fix others, so I have relatively high confidence in it at least doing what it advertises.

## Setup

This installs the in-game bridge mod and connects the MCP server to your coding assistant. It takes
about 10 minutes if UE4SS is already installed. Read [Tested with](#tested-with) first.

### 1. Prerequisites

1. **Stellar Blade on PC.**
2. **UE4SS: [Chrisr0's RE-UE4SS fork, release 3.1.0-5](https://github.com/Chrisr0/RE-UE4SS/releases/tag/3.1.0-5)**, installed as that release describes.
   - Check it works before going further: the game starts, and a `UE4SS.log` file appears next to the game's `.exe`.
   - Other UE4SS builds are untested. The bridge relies on this fork's Lua API and works around its bugs.
3. **[uv](https://docs.astral.sh/uv/getting-started/installation/)**, which runs the MCP server and installs its few dependencies the first time it starts.
4. **An MCP-capable coding assistant,** such as [Claude Code](https://docs.claude.com/en/docs/claude-code/overview) (CLI or desktop app). The example below is for Claude Code; any client that supports MCP servers over stdio should work the same way, though only Claude Code has been tried.
5. **Optional: [jq](https://jqlang.org/)**, for querying large results the server writes to files. Your assistant can use plain Python instead if you skip this.

### 2. Download the code

On the repo's GitHub page, choose **Code → Download ZIP**, then extract it somewhere you'll keep it —
for example `C:\Tools\Stellar Blade UE4SS MCP`. (If you're comfortable with git, cloning the repo works
just as well.)

The extracted folder has two parts you'll point at separately: `mod\UE4SS_MCP\`, which goes inside the
game, and `server\sb_game_mcp.py`, which can stay right where you extracted it — your assistant runs it
from there.

### 3. Install the bridge mod

Close the game. In the extracted folder, open `mod\UE4SS_MCP\` and copy the whole `UE4SS_MCP` folder.
Paste it into the game's UE4SS mods folder, normally:

```text
<game>\SB\Binaries\Win64\ue4ss\Mods\
```

so you end up with `...\Mods\UE4SS_MCP\Scripts\main.lua` and `...\Mods\UE4SS_MCP\enabled.txt`. UE4SS
starts any mod folder that has an `enabled.txt` in it, so you don't need to add it to `mods.txt`. The mod
creates its own `io\` folder the first time it runs.

If you later download an updated copy of the mod, paste it over the installed folder the same way and
restart the game — UE4SS only loads Lua mods at start-up.

### 4. Connect it to your assistant

Your assistant needs to be told to run `server\sb_game_mcp.py` (with `uv`) as an MCP server named
`stellarblade-game` — the permission rules in the next step refer to it by that name.

**Example for Claude Code:** open a terminal and run

```powershell
claude mcp add --scope user stellarblade-game -- uv run --script "C:\Tools\Stellar Blade UE4SS MCP\server\sb_game_mcp.py"
```

using wherever you extracted the folder in step 2. `--scope user` makes it available in every project;
use `--scope local` to only add it here. If the game isn't installed in Steam's default location, add
`-e SB_GAME_DIR=<your game folder>` before `stellarblade-game`.

**For another MCP client:** add a server entry pointing at the same command. [`examples/mcp.json`](examples/mcp.json)
shows the shape most clients expect — fix the one path in it and adapt it to your client's own config file
or settings UI.

If you're working with a coding assistant that has this repo open (not just the running MCP server),
point it at [`docs/REFERENCE.md`](docs/REFERENCE.md) too. It covers the UE4SS pitfalls, the exact output
format and safe patterns for writing `lua_eval` code — detail an assistant benefits from that a human
pilot mostly doesn't need. The server's own MCP instructions give any assistant the short version
regardless.

### 5. Set the permissions

Add the `lua_eval` ask rule described in [Permissions](#permissions), and optionally the read-only allow
list from [`examples/claude-settings.json`](examples/claude-settings.json). When the prompt appears, read
the Lua before approving it; the assistant is told to explain the code first.

### 6. Check it works

1. **Start the game and load a save.** The bridge runs nothing until a level has loaded and its `ClientRestart` hook has armed it; it usually arms at the main menu.
2. **Look for the startup lines in `UE4SS.log`:**
   ```text
   [Lua] [UE4SS_MCP] ready: io folder ...
   [Lua] [UE4SS_MCP] armed (first game-thread hop registered from ClientRestart)
   ```
3. **Start a new session with your assistant** and ask it to run `game_status`. You should see `"game_running": true`, a `bridge_heartbeat_age_s` under 15, and `"bridge_state": "armed"`.
4. **Try a read-only tool,** for example `find_objects` with class `SBNetworkPlayerController`.

If anything doesn't work, see [Troubleshooting in `docs/REFERENCE.md`](docs/REFERENCE.md#troubleshooting).

### Uninstall

1. Delete `<game>\SB\Binaries\Win64\ue4ss\Mods\UE4SS_MCP\`. To only turn it off, delete its `enabled.txt` instead.
2. Remove the MCP server from your assistant (for Claude Code: `claude mcp remove stellarblade-game --scope user`), or delete wherever you pointed it at the server script.
3. Remove the `mcp__stellarblade-game__*` permission rules.
4. Optionally, delete `<game>\.ue4ss-mcp-cache\bridge-results\`.

## Permissions

`lua_eval` runs arbitrary code inside the game process. We strongly recommend making your client ask before every call, and leaving the read-only tools unprompted. In Claude Code, add this to `.claude/settings.json` (per project) or `~/.claude/settings.json` (all projects):

```json
{
  "permissions": {
    "ask": ["mcp__stellarblade-game__lua_eval"]
  }
}
```

An `ask` rule prompts even when other tools are auto-approved. [`examples/claude-settings.json`](examples/claude-settings.json) also allow-lists the eight read-only tools so they don't prompt.

Also:
- **Read the code before approving.** The tool's description tells the assistant to get your explicit approval for the exact code. Treat each prompt as a code review.
- **Read-only isn't free.** The read-only tools also run fixed Lua on the game thread. Each call can hitch the game for about 0.1 s, or longer for `find_class` misses.
- **The `io` folder is trusted.** The bridge runs whatever Lua appears in `Mods\UE4SS_MCP\io\request.txt`, so any program running as your user can use it. Don't put the game folder anywhere other people or sync tools can write. To turn the bridge off, delete `Mods\UE4SS_MCP\enabled.txt`.

## Configuration

These environment variables are read by the server; set them with `--env` in `claude mcp add`, or `env` in `.mcp.json`.

| Variable | Default | Meaning |
|---|---|---|
| `SB_GAME_DIR` | `C:\Program Files (x86)\Steam\steamapps\common\StellarBlade` | Game install folder |
| `SB_BRIDGE_IO` | `<game>\SB\Binaries\Win64\ue4ss\Mods\UE4SS_MCP\io` | Bridge request/response folder |
| `SB_RESULTS_DIR` | `<game>\.ue4ss-mcp-cache\bridge-results` | Where results over the inline limit are written (newest 100 kept) |
| `SB_INLINE_MAX` | `98304` (96 KiB) | Results bigger than this many bytes go to a file |

The bridge itself allows up to 8 MiB per response, reads up to 100,000 elements per game array, and allows up to 32 levels of nesting.

## License

[WTFPL](LICENSE) (Do What The Fuck You Want To Public License, version 2). No warranty: see [Tested with](#tested-with).

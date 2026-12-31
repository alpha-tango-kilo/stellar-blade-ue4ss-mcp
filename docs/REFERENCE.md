# Reference for AI assistants

This file is written for an AI assistant working in or with this repo — writing `lua_eval` code,
extending the mod or the server, debugging a crash, or digging into why something in setup didn't work.
A human pilot should read [`README.md`](../README.md) first; it links here for the parts that matter
more to an assistant than to a person skimming, including Troubleshooting and Development below.

Everything here was learned by running this MCP against the one setup in the README's
[Tested with](../README.md#tested-with) section. Nothing here is guaranteed to hold on a different
game, UE4SS build or OS.

## Repo layout

| Path | What it is |
|---|---|
| `mod/UE4SS_MCP/` | The in-game half: a UE4SS Lua mod. Edit `Scripts/main.lua`, then copy the folder into the game's `Mods\` and restart the game — UE4SS loads Lua mods once, at start-up. |
| `server/sb_game_mcp.py` | The MCP server. A new client session is needed to pick up edits. |
| `tests/` | Offline tests: the real mod code runs in Lua 5.4 via [lupa](https://github.com/scoder/lupa) against `tests/bridge_fake.lua`'s stand-in UE4SS globals; the real server runs over stdio against the official MCP client. No game needed. Run both after any change to either half. |

## Output format

Every game tool's reply is one JSON object: `{id, ok, ms, result, output, error}`.

- `result` is whatever the Lua `return`ed. Several return values become a JSON array.
- `output` is the lines `print()`ed, one string per call.
- On failure, `ok` is `false` and `error` holds the message (with a Lua traceback for runtime errors).

Lua values become JSON like this (see `plain()` in `main.lua`):

| Lua value | JSON |
|---|---|
| number, string, boolean | the same, except a whole-number float keeps its `.0`, and NaN/infinity become strings |
| `nil` | omitted (a table field set to `nil` just disappears) |
| table with no metatable | object or array, by its keys |
| a UObject (has `GetFullName`) | `{"obj": "<Class> <full name>", "addr": "0x...", "valid": true/false}` |
| FString / FName (has `ToString`, no `GetFullName`) | plain string |
| a game array / TArray (has `GetArrayNum`) | `{"<array>": <count>, "1": ..., "2": ..., ...}`, truncated past 100,000 elements with `"<truncated>": 100000` |
| anything else | `"<tostring text>"` |

Nesting past 32 levels, including a table that refers to itself, becomes `"<too deep>"`.

**Results over 96 KiB are not inlined.** The reply is instead `{ok, id, ms, error, result_file, bytes,
result_shape, preview}`. `result_file` holds the full reply as one indented JSON object (one value per
line); `result_shape` is a one-line hint such as `list[2000]` or `object{a, b, ...}`; `preview` is the
first 2,000 characters. Query the file — don't read it whole:

```sh
jq '.result | length' <result_file>
jq '.result[:20]' <result_file>
jq -r '.result[] | select(test("HP"))' <result_file>
```

or, if `jq` isn't installed:

```sh
python -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print(len(d['result']))" <result_file>
```

or read a range of lines with your file-reading tool's offset/limit.

The bridge refuses to answer at all past 8 MiB, returning `{"ok": false, "error": "result too large ...", "preview": <first 4000 chars>}`.

## Writing `lua_eval` code

- **Never cache a game object across calls.** Each call gets a fresh Lua environment; nothing persists.
  An object the game has freed since your last call will crash the game if you read from it.
- **Never register `RegisterLoadMapPreHook`/`PostHook`.** On this fork, only the first mod's callback
  ever runs (the loop in `LuaMod::on_program_start` returns early), so a second one silently disables the
  first — which may belong to a different mod entirely.
- **Never call `RegisterHook`, `LoopAsync`, `RegisterKeyBind` or `ExecuteInGameThread` yourself** inside
  `lua_eval`. The mod already does all the game-thread scheduling this process needs; see
  [Known pitfalls](#known-pitfalls-on-this-ue4ss-fork) for what goes wrong if a mod's first
  `ExecuteInGameThread` call comes from the wrong thread.
- **Don't read a property's value directly** (`obj.SomeProp`) unless you know its type is safe (see the
  table below). Use the provided `props(objOrPath, filter)` helper instead — it already skips unsafe
  types for you. The same applies to any code that walks `ForEachProperty` by hand.
- **Index a game object only with names written out in the code** (`o.Name`, `o["Name"]`), or use `props()`. A name
  built at run time (`o[prefix .. i]`, `o[p:GetFName():ToString()]`) can crash the game later, in any mod; see
  [Known pitfalls](#known-pitfalls-on-this-ue4ss-fork).
- **Prefer the helpers** over raw UE4SS calls: `find(class, limit, filter)`, `obj(path)`,
  `props(objOrPath, filter)`, `funcs(classOrObj, filter, supers)`, `enum(path, filter)`, `plain(value)`,
  `find_class(name)`. They're read-only and already work around the pitfalls below.
- **Return a list or table, not one long string,** if the result might be large — see
  [Output format](#output-format) above.

### Property types safe to read directly

`props()`'s allowlist (`SAFE_TYPES` in `main.lua`): `Bool`, `Byte`, `Int8`, `Int16`, `Int`, `Int64`,
`UInt16`, `UInt32`, `UInt64`, `Float`, `Double`, `Enum`, `Name`, `Str`, `Object`, `Class`, plus
`StructProperty` (expanded recursively under the same rule, up to 3 levels) and `ArrayProperty` whose
element type is itself on this list.

**Not safe, and never read directly:** weak/soft/lazy object pointers, interfaces, delegates (including
sparse delegates), maps, sets, field paths, and **`TextProperty` (`FText`)**. Reading one of these
caused a real crash during development (see below); the type being wrong doesn't raise a Lua error,
it's a native access violation that `pcall` cannot catch.

**Asking a property for its inner type can crash too.** Only call `GetEnum` on an `EnumProperty`,
`GetPropertyClass` on an `ObjectProperty` or `ClassProperty`, and `GetStruct` on a `StructProperty`. A crash on
2026-12-30 was `IsValid` on `0x1010001`, which matches a one-bit `BoolProperty`'s size, offset and masks read as a
pointer. `IsValid` reads the object's memory, so it is not a safe check for a garbage pointer. `GetAddress` only
returns the stored pointer: the mod rejects addresses that can't be an object (misaligned or out of range) before
calling anything else. That does not detect an object that has been freed.

## How it stays safe on this UE4SS fork

Each request runs once, on the game thread, in a fresh Lua environment. The mod keeps one `LoopAsync`
poller registered for its whole session — never stopped, never re-registered — and queues at most one
game-thread hop at a time. It registers no keybinds and no `LoadMap` hooks. Its one hook,
`PlayerController:ClientRestart`, exists only to arm it (see below); until it's fired, the mod answers no
requests (`bridge_state: "waiting"`, not `"armed"`).

### Known pitfalls on this UE4SS fork

Each of these came from an actual crash during development, not a hypothetical. They apply to any Lua
mod on this fork, not just this one.

- **A mod's first `ExecuteInGameThread` call** registers a `ProcessEvent` pre-callback on whatever thread
  made the call, with no lock against the game thread reading the same list (`LuaMod.cpp:3275` in the
  fork; the "already hooked" flag is per mod, not global). If that first call comes from an async thread
  — `LoopAsync`, a keybind callback, `ExecuteWithDelay` — the game can crash with an unhandled
  `std::bad_function_call` thrown from inside `UE4SS.dll`, with only game-engine frames below it in the
  stack. **Fix:** make a mod's first `ExecuteInGameThread` call from a game-thread hook. This mod uses
  `PlayerController:ClientRestart`, which fires once a save or level has loaded, and runs no requests
  before that call has happened.
- **`RegisterLoadMapPreHook`/`PostHook`:** only the first mod to register one ever has its callback run.
  A second mod registering one doesn't get an error — it silently disables the first mod's hook.
- **Reading an unsafe property type's value** — weak/soft/lazy object pointers, interfaces, delegates
  (including sparse delegates, which are packed to one byte and will misread as a pointer), maps, sets,
  field paths, or `FText` — can make UE4SS dereference a bogus address. This showed up twice during
  development: an unfiltered read of a `PlayerState` crashed reading `0x101000d` (a sparse delegate
  misread as a pointer), and reading a UMG `TextBlock`'s `Text` crashed reading `0x24` (an empty `FText`
  with a null text-data pointer). Both are native access violations, not Lua errors — `pcall` does not
  catch them.
- **Indexing a UObject with a name that Lua later frees.** `UObject.__index` and `__newindex` (`prepare_to_handle` in
  `LuaUObject.hpp`) convert the property name with `ensure_str_const`, which keeps a process-wide cache. Its keys are
  views of the Lua string's own bytes, not copies, and are never removed. When Lua frees the string, the key points at
  freed memory, and a later lookup of the same length in the same hash bucket compares against it. Usually that
  memory is still mapped and nothing happens; if it isn't, the game crashes. This is about the property's *name*: its
  type doesn't matter. On 2026-12-31 an unfiltered `inspect_object` of Eve's anim instance, which has hundreds of
  properties, crashed this way in `memcmp` (called at `UE4SS+0x4aee9a`) while looking up a 28-character name starting
  with `AnimGrap`. Struct values are not affected: their `__index` doesn't use the cache. **Fix:** the mod keeps every
  name it indexes with for the whole session, and also the names written in each request's code. **Not covered:** names
  built at run time in `lua_eval`; other mods that index objects with built names (the cache is shared by all of them);
  and reloading mods while the game runs (Ctrl+R), which frees every mod's strings at once. Restart the game instead.
- **A missing key on a UE4SS object** (for example `obj.NoSuchField`) returns an *invalid* UObject, which
  is truthy in Lua, not `nil`. Code that checks `if obj.SomeMethod then ... end` to see whether a method
  exists will take the wrong branch; check `type(obj.SomeMethod) == "function"` instead.
- **Lua `UFunction` objects have no `ForEachProperty` of their own** (the type is built on `UObject`, not
  `UStruct`, in this fork's Lua bindings), so a function's parameters can't be listed directly. This mod
  works around it by calling the *class's* `UStruct.ForEachProperty` on the function object instead —
  safe here because LuaMadeSimple's `get_userdata` doesn't check the object's runtime type, both Lua
  types keep the game object pointer in the same base-class slot, and in Unreal a `UFunction` really is a
  `UStruct` at offset 0.
- **`FindAllOf("Class")` and `FindAllOf("Function")` return nothing** on this fork. Look up a class by
  name with `find_class(name)` (tries `StaticFindObject` under the common `/Script/<Module>.<Name>`
  paths, then falls back to the class of a live instance via `FindFirstOf`) instead of enumerating all
  classes.
- **`StaticFindObject` returns an *invalid* object for `...:PersistentLevel.Actor`-style paths** — level
  actors — even when the path is exactly right, and costs about 18 ms per call regardless. `obj()` falls
  back to `FindAllOf(<Class>)` plus a full-name match when `StaticFindObject` misses.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| "UE4SS_MCP isn't answering (no recent heartbeat)" | The mod isn't running. Check that `Mods\UE4SS_MCP\enabled.txt` exists and look for `[UE4SS_MCP]` lines in `UE4SS.log`. |
| "UE4SS_MCP is waiting to arm" | No level has loaded yet. Load a save. |
| "no answer within 15 s" | The game thread is busy or paused, for example by a loading screen. Try again. If the game also stopped, run `crash_reports` and open an issue with the exact tool call. |
| uv fails with "os error 32 ... being used by another process" | Antivirus real-time scanning locked a file while uv unpacked a package. Run the command again; it usually succeeds on a retry. |
| The tools don't appear in the client | MCP servers load when a session starts. Start a new session, and check the client's MCP server list. |
| Changes to the server don't take effect | Same as above: the server process lives as long as the session. |
| Changes to the mod don't take effect | Copy `mod\UE4SS_MCP\` over the installed copy again and restart the game. UE4SS loads Lua mods once, at start-up. |

## Development

- **Tests:** they run offline, with no game needed. Lua 5.4 runs through [lupa](https://github.com/scoder/lupa), with stand-in UE4SS functions in `tests/bridge_fake.lua`:
  ```powershell
  uv run --script tests/test_bridge.py    # the real bridge main.lua against fake UE4SS globals
  uv run --script tests/test_mcp_e2e.py   # the real server over stdio, with the official MCP client
  ```
- **Lint and type checks:** `ruff check .`, `ruff format .`, and [`ty`](https://github.com/astral-sh/ty) on `server/`.
- **Installing mod changes:** after changing the mod, copy `mod\UE4SS_MCP\` over the installed copy and restart the game.

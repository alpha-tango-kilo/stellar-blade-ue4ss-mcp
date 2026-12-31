-- UE4SS_MCP: lets the MCP server (server\sb_game_mcp.py, in this repo) run Lua inside the running game.
--
-- Protocol (files in Mods\UE4SS_MCP\io\):
--   request.txt          first line "<id> <deadline unix seconds>", the rest is Lua source (written atomically)
--   response_<id>.json   {"id","ok","result","error","output","ms"} (written to .tmp, then renamed)
--   heartbeat.txt        "<unix seconds> <polls>", rewritten about every 5 s while the bridge is idle
--
-- Safety rules (learned the hard way on the Stellar Blade UE4SS fork 3.1.0-5):
--   * no RegisterLoadMapPreHook / PostHook (only the first mod's runs, so registering one
--     here would silently disable another mod's), no keybinds;
--     one RegisterHook (PlayerController:ClientRestart) whose only job is the first ExecuteInGameThread
--     call, so it happens on the game thread (see `armed` below);
--   * idle, only the async loop runs, and it only checks for request.txt (no game objects);
--   * ONE LoopAsync for the whole session, never stopped and never re-registered: a request queues one
--     ExecuteInGameThread hop, and no second hop is queued while one is waiting.
--     v1 stopped the loop per request and called LoopAsync again from the game thread; the game crashed
--     (std::bad_function_call in UE4SS) on the second request every time;
--   * each request gets a fresh environment: no game object is kept from one request to the next.

local TAG = "[UE4SS_MCP] "
local POLL_MS = 250
local HEARTBEAT_EVERY = 20 -- polls (about 5 s)
-- Size and shape limits. Raised on 2026-12-20 at the user's request (a 297 KB menu-text dump was refused).
-- The MCP server writes results over ~96 KiB to a file instead of returning them inline.
local MAX_JSON = 8 * 1024 * 1024 -- whole response; bigger ones are refused with a preview
local MAX_ARRAY_ITEMS = 100000 -- elements read from one game TArray; tables the request builds are not capped
local MAX_DEPTH = 32 -- nesting; also stops self-referencing tables

local scriptDir = (debug.getinfo(1, "S").source:match("^@?(.*[\\/])") or ".\\")
local ioDir = scriptDir .. "..\\io\\"
local REQ = ioDir .. "request.txt"

local function say(fmt, ...)
    print(TAG .. string.format(fmt, ...) .. "\n")
end

-- ------------------------------------------------------------- JSON

local function json_string(s)
    s = s:gsub('[%c"\\]', function(c)
        local map = { ['"'] = '\\"', ["\\"] = "\\\\", ["\n"] = "\\n", ["\r"] = "\\r", ["\t"] = "\\t" }
        return map[c] or string.format("\\u%04x", c:byte())
    end)
    return '"' .. s .. '"'
end

local function try(f, ...)
    local ok, v = pcall(f, ...)
    if ok then
        return v
    end
    return nil
end

-- False if a wrapper's address can't be a real object. GetAddress only returns the stored pointer, while IsValid,
-- GetFullName and the rest read the memory behind it, and pcall can't catch the access violation if it is garbage.
-- Objects are 8-byte aligned, above the first 64 KiB and in the lower half of the address space. This catches
-- misread data such as 0x1010001, not a freed object. Null and wrappers without an address pass: they are safe to ask.
local function plausible(o)
    local addr = try(function()
        return o:GetAddress()
    end)
    if math.type(addr) ~= "integer" or addr == 0 then
        return true
    end
    return addr >= 0x10000 and addr < 0x800000000000 and addr % 8 == 0
end

-- A UE4SS value as plain Lua data (tables, strings, numbers), for JSON.
local plain
plain = function(v, depth)
    local t = type(v)
    if t ~= "userdata" and t ~= "table" then
        return v
    end
    if depth > MAX_DEPTH then
        return "<too deep>"
    end
    if t == "table" and getmetatable(v) == nil then -- plain data (game objects are userdata or have a metatable)
        local out = {}
        for k, x in pairs(v) do
            out[k] = plain(x, depth + 1)
        end
        return out
    end
    if not plausible(v) then
        return "<not read: bad object address>"
    end
    -- userdata: a UObject, an FString / FName / FText, a TArray, or something else
    local full = try(function()
        return v:GetFullName()
    end)
    if type(full) == "string" then
        local valid = try(function()
            return v:IsValid()
        end)
        local addr = try(function()
            return v:GetAddress()
        end)
        return { obj = full, addr = addr and string.format("0x%X", addr) or nil, valid = valid }
    end
    local s = try(function()
        return v:ToString()
    end)
    if type(s) == "string" then
        return s
    end
    local num = try(function()
        return v:GetArrayNum()
    end)
    if type(num) == "number" then
        local out = { ["<array>"] = num }
        pcall(function()
            v:ForEach(function(i, elem)
                if i > MAX_ARRAY_ITEMS then
                    out["<truncated>"] = MAX_ARRAY_ITEMS
                    return true
                end
                out[i] = plain(try(function()
                    return elem:get()
                end), depth + 1)
            end)
        end)
        return out
    end
    return "<" .. tostring(v) .. ">"
end

local encode
encode = function(v, parts)
    local t = type(v)
    if t == "nil" then
        parts[#parts + 1] = "null"
    elseif t == "boolean" then
        parts[#parts + 1] = tostring(v)
    elseif t == "number" then
        if v ~= v or v == math.huge or v == -math.huge then
            parts[#parts + 1] = json_string(tostring(v))
        elseif math.type(v) == "integer" then
            parts[#parts + 1] = tostring(v)
        else
            local s = string.format("%.17g", v)
            parts[#parts + 1] = s:find("[%.eEn]") and s or (s .. ".0") -- keep floats floats
        end
    elseif t == "string" then
        parts[#parts + 1] = json_string(v)
    elseif t == "table" and type(v["\0n"]) == "number" then -- a list that may hold nils (several return values)
        parts[#parts + 1] = "["
        for i = 1, v["\0n"] do
            if i > 1 then
                parts[#parts + 1] = ","
            end
            encode(v[i], parts)
        end
        parts[#parts + 1] = "]"
    elseif t == "table" then
        local n = #v
        local isArray = n > 0 or next(v) == nil
        if isArray then
            for k in pairs(v) do
                if math.type(k) ~= "integer" or k < 1 or k > n then
                    isArray = false
                    break
                end
            end
        end
        if isArray then
            parts[#parts + 1] = "["
            for i = 1, n do
                if i > 1 then
                    parts[#parts + 1] = ","
                end
                encode(v[i], parts)
            end
            parts[#parts + 1] = "]"
        else
            parts[#parts + 1] = "{"
            local first = true
            for k, x in pairs(v) do
                if not first then
                    parts[#parts + 1] = ","
                end
                first = false
                parts[#parts + 1] = json_string(tostring(k))
                parts[#parts + 1] = ":"
                encode(x, parts)
            end
            parts[#parts + 1] = "}"
        end
    else
        parts[#parts + 1] = json_string("<" .. t .. ">")
    end
end

local function to_json(v)
    local parts = {}
    encode(v, parts)
    return table.concat(parts)
end

-- ------------------------------------------------------------- helpers for requests (read-only)

local function fname(o)
    return try(function()
        return o:GetFName():ToString()
    end) or "?"
end

local function valid(o)
    return o ~= nil and plausible(o) and try(function()
        return o:IsValid()
    end) == true
end

-- An object from a path ("/Script/SB.Default__SBGameInstance") or a full name ("Class /Path.Name").
local function obj(path)
    if type(path) ~= "string" then
        return path
    end
    local cls, p = path:match("^(%S+)%s+(/.+)$")
    local o = try(StaticFindObject, p or path)
    if valid(o) then
        return o
    end
    -- On fork 3.1.0-5 StaticFindObject gives an invalid object for level actors ("...:PersistentLevel.X"),
    -- even with the right path: for a full name ("Class /Path"), match it among the live objects instead.
    if cls then
        for _, x in ipairs(try(FindAllOf, cls) or {}) do
            if try(function()
                return x:GetFullName()
            end) == path then
                return x
            end
        end
    end
    return nil
end

-- The getter for each property type's inner enum, class or struct. Never call one on another type: on 2026-12-30 an
-- unfiltered inspect_object of a pawn crashed the game in IsValid on 0x1010001, which is a one-bit BoolProperty's
-- size, offset and masks (01 00 01 01) read as a pointer.
local INNER_GETTERS = {
    EnumProperty = "GetEnum",
    ObjectProperty = "GetPropertyClass",
    ClassProperty = "GetPropertyClass",
    StructProperty = "GetStruct",
}

local function prop_type(p)
    local t = try(function()
        return p:GetClass():GetFName():ToString()
    end) or "?"
    local getter = INNER_GETTERS[t]
    local inner = getter and try(function()
        local x = p[getter](p)
        return valid(x) and x:GetFName():ToString() or nil
    end)
    return inner and (t .. "<" .. inner .. ">") or t
end

-- find("SkeletalMeshComponent", 20, "Eve"): live objects of a class (subclasses too), full name filtered.
local function find(class, limit, filter)
    limit = limit or 50
    local out = {}
    for _, o in ipairs(try(FindAllOf, class) or {}) do
        if #out >= limit then
            break
        end
        local full = try(function()
            return o:GetFullName()
        end) or ""
        if (not filter or full:lower():find(filter:lower(), 1, true)) and not full:find("Default__", 1, true) then
            out[#out + 1] = o
        end
    end
    return out
end

-- A class from its short name ("SBUI", "PlayerController") or "Module.Name" ("SB.SBUI"). FindAllOf("Class")
-- lists nothing on fork 3.1.0-5, so: StaticFindObject under the usual /Script modules (~18 ms per miss),
-- then the class of a live instance (FindFirstOf, which covers blueprint classes like "WBP_X_C").
local MODULES = { "SB", "Engine", "CoreUObject", "UMG", "SlateCore", "Slate", "AIModule", "GameplayTasks",
    "GameplayAbilities", "InputCore", "MovieScene", "LevelSequence", "Niagara", "AnimGraphRuntime" }
local function find_class(name)
    if type(name) ~= "string" or name:find("/", 1, true) or name:find("%s") then
        return nil
    end
    local mod, short = name:match("^([%w_]+)%.([%w_]+)$")
    local paths = {}
    if mod then
        paths[1] = "/Script/" .. name
    else
        for _, m in ipairs(MODULES) do
            paths[#paths + 1] = "/Script/" .. m .. "." .. name
        end
    end
    for _, p in ipairs(paths) do
        local c = try(StaticFindObject, p)
        if valid(c) then
            return c
        end
    end
    local inst = try(FindFirstOf, short or name)
    if valid(inst) then
        return try(function()
            return inst:GetClass()
        end)
    end
    return nil
end

local function class_of(x)
    local o = obj(x)
    if not o then
        return find_class(x)
    end
    local isClass = try(function()
        return o:GetClass():GetFName():ToString()
    end) or ""
    if isClass:find("Class$") then
        return o
    end
    return try(function()
        return o:GetClass()
    end)
end

-- A class-chain walk that failed is reported, not hidden: helpers return (list, {errors}) in that case.
local function walk(errs, owner, fn)
    local ok, err = pcall(fn)
    if not ok then
        errs[#errs + 1] = owner .. ": " .. tostring(err)
    end
end

local function with_errors(out, errs)
    if #errs > 0 then
        return out, errs
    end
    return out
end

-- The UScriptStruct behind a StructProperty, or nil for any other property type.
local function struct_of(p)
    return try(function()
        if p:GetClass():GetFName():ToString() ~= "StructProperty" then
            return nil
        end
        local s = p:GetStruct()
        return valid(s) and s or nil
    end)
end

-- Property types whose values UE4SS reads correctly here. Anything else (weak/soft/lazy object pointers,
-- interfaces, delegates, maps, sets, field paths, FText, unknown types) is listed but not read: on 2026-12-20 an
-- unfiltered inspect_object of SBNetworkPlayerState crashed the game with an access violation at
-- UE4SS+0x71b7df (GetInternalIndex) on 0x101000d, a value read as an object pointer. pcall can't catch that.
local SAFE_TYPES = {
    BoolProperty = true, ByteProperty = true, Int8Property = true, Int16Property = true, IntProperty = true,
    Int64Property = true, UInt16Property = true, UInt32Property = true, UInt64Property = true,
    FloatProperty = true, DoubleProperty = true, EnumProperty = true, NameProperty = true, StrProperty = true,
    ObjectProperty = true, ClassProperty = true,
}
-- Not TextProperty: reading a UMG TextBlock's Text (probably an empty FText with null text data) crashed
-- the game at 16:47 on 2026-12-20 (access violation reading 0x24 inside UE4SS).

local function base_type(p)
    if p == nil then
        return "?"
    end
    return try(function()
        return p:GetClass():GetFName():ToString()
    end) or "?"
end

local function first_line(e)
    return (tostring(e):match("^[^\n]*") or "?")
end

-- Every name used to index a game object, kept for the whole session. The fork's UObject __index looks the name up
-- in a process-wide cache (ensure_str_const) whose keys point at the Lua string's own bytes and are never removed.
-- Once Lua frees such a string, a later lookup of any name can compare against freed memory: on 2026-12-31 that
-- crashed the game (memcmp, UE4SS+0x4aee9a) in an unfiltered inspect_object of an anim instance. pcall can't catch it.
local KEPT_NAMES, KEPT_CHUNKS = {}, {}
local function keep(name)
    local kept = KEPT_NAMES[name]
    if not kept then
        KEPT_NAMES[name] = name
        kept = name
    end
    return kept -- the first copy: Lua makes a new object for each copy of a string over 40 characters
end

-- The same for names written in a request (o.Name, o["Name"]), which Lua would free along with the request's code.
-- Up to 40 characters, equal strings are one object, so keeping the word before loading keeps the code's constant.
-- A longer word is a separate object, so then the loaded code itself is kept (once per distinct request text).
local function keep_code_names(code)
    local long = false
    for word in code:gmatch("[%w_]+") do
        keep(word)
        long = long or #word > 40
    end
    return long
end

local read_value -- defined below (struct_fields and read_value call each other)

-- A struct value's fields by name (parent structs too), nested structs up to 3 deep. A struct value's
-- own GetFullName only names its type ("ScriptStruct /Script/SB.X"), so read each field instead.
local function struct_fields(v, st, depth)
    local out, cls, guard = {}, st, 0
    while valid(cls) and guard < 10 do
        guard = guard + 1
        local ok, err = pcall(function()
            cls:ForEachProperty(function(fp)
                out[fname(fp)] = read_value(v, fp, depth + 1)
            end)
        end)
        if not ok then
            out["<error>"] = fname(cls) .. ": " .. first_line(err)
        end
        cls = try(function()
            return cls:GetSuperStruct()
        end)
    end
    return out
end

-- The value of property p on holder (an object or a struct value), or "<not read: Type>" for unsafe types.
read_value = function(holder, p, depth)
    local t = base_type(p)
    local readable = SAFE_TYPES[t]
    if t == "StructProperty" then
        readable = true
    elseif t == "ArrayProperty" then
        local it = base_type(try(function()
            return p:GetInner()
        end))
        readable = SAFE_TYPES[it] or it == "StructProperty"
        if not readable then
            return "<not read: ArrayProperty of " .. it .. ">"
        end
    end
    if not readable then
        return "<not read: " .. t .. ">"
    end
    local n = keep(fname(p))
    local ok, v = pcall(function()
        return holder[n]
    end)
    if not ok then
        return "<unreadable: " .. first_line(v) .. ">"
    end
    if t == "StructProperty" then
        local st = struct_of(p)
        if not st then
            return "<not read: struct type unknown>"
        end
        if depth > 3 then
            return "<struct: more than 3 levels deep>"
        end
        return struct_fields(v, st, depth)
    end
    return plain(v, depth <= 1 and 3 or 2)
end

-- props(o, "save"): every property of an object (class and parents), with type and current value.
local function props(x, filter)
    local o = obj(x)
    if not valid(o) then
        return nil, "no such object"
    end
    local out, errs, cls, guard = {}, {}, try(function()
        return o:GetClass()
    end), 0
    while valid(cls) and guard < 40 do
        guard = guard + 1
        local owner = fname(cls)
        walk(errs, owner, function()
            cls:ForEachProperty(function(p)
                local n = fname(p)
                if not filter or n:lower():find(filter:lower(), 1, true) then
                    out[#out + 1] = { name = n, type = prop_type(p), class = owner, value = read_value(o, p, 1) }
                end
            end)
        end)
        cls = try(function()
            return cls:GetSuperStruct()
        end)
    end
    return with_errors(out, errs)
end

-- funcs("/Script/SB.SBPlayerController", "save", true): functions and their parameters.
local function funcs(x, filter, supers)
    local cls = class_of(x)
    if not valid(cls) then
        return nil, "no such class or object"
    end
    local out, errs, guard = {}, {}, 0
    local structForEach = try(function()
        return cls.ForEachProperty
    end)
    if type(structForEach) ~= "function" then
        structForEach = nil
    end
    while valid(cls) and guard < 40 do
        guard = guard + 1
        local owner = fname(cls)
        walk(errs, owner, function()
            cls:ForEachFunction(function(fn)
                local n = fname(fn)
                if not filter or n:lower():find(filter:lower(), 1, true) then
                    local params = {}
                    -- The fork's Lua UFunction is built on UObject, not UStruct, so it has no ForEachProperty.
                    -- UStruct's ForEachProperty (taken from the class) only reinterprets its first argument as
                    -- a UStruct (LuaMadeSimple get_userdata does no type check); a UFunction is a UStruct at
                    -- offset 0 and both Lua types keep the object pointer in the same base, so this lists the
                    -- function's parameters (ReturnValue included).
                    -- A missing key on a UE4SS object gives an invalid UObject (truthy), not nil, so accept
                    -- only a real function here.
                    local own = try(function()
                        return fn.ForEachProperty
                    end)
                    local each = type(own) == "function" and own or structForEach
                    if each then
                        local okP, errP = pcall(each, fn, function(p)
                            params[#params + 1] = fname(p) .. ": " .. prop_type(p)
                        end)
                        if not okP then
                            params = { "<params unreadable: " .. (tostring(errP):match("^[^\n]*") or "?") .. ">" }
                        end
                    end
                    out[#out + 1] = { class = owner, name = n, params = params }
                end
            end)
        end)
        if not supers then
            break
        end
        cls = try(function()
            return cls:GetSuperStruct()
        end)
    end
    return with_errors(out, errs)
end

-- enum("/Script/SB.ESBUILogicType", "Teleport"): names and values.
local function enum(path, filter)
    local e = obj(path)
    if not valid(e) then
        return nil, "no such enum"
    end
    local out = {}
    pcall(function()
        e:ForEachName(function(n, v)
            local s = n:ToString()
            if not filter or s:lower():find(filter:lower(), 1, true) then
                out[#out + 1] = { name = s, value = v }
            end
        end)
    end)
    return out
end

-- ------------------------------------------------------------- requests

local function read_all(path)
    local f = io.open(path, "rb")
    if not f then
        return nil
    end
    local s = f:read("a")
    f:close()
    return s
end

local function write_atomic(path, text)
    local tmp = path .. ".tmp"
    local f = io.open(tmp, "wb")
    if not f then
        return false
    end
    f:write(text)
    f:close()
    os.remove(path)
    return os.rename(tmp, path)
end

local function run_request(text)
    local id, deadline, code = text:match("^(%S+)%s+(%d+)[^\n]*\n(.*)$")
    if not id then
        return nil, { ok = false, error = "malformed request (want '<id> <deadline>' then Lua on the next lines)" }
    end
    if os.time() > tonumber(deadline) then
        return id, { ok = false, error = "expired: the game thread picked this request up after its deadline" }
    end
    local output = {}
    local env = setmetatable({
        print = function(...)
            local parts = table.pack(...)
            for i = 1, parts.n do
                parts[i] = tostring(parts[i])
            end
            output[#output + 1] = table.concat(parts, "\t")
        end,
        find = find, obj = obj, props = props, funcs = funcs, enum = enum, plain = plain, find_class = find_class,
    }, { __index = _G })
    local long = keep_code_names(code)
    local chunk, err = load(code, "=request", "t", env)
    if not chunk then
        return id, { ok = false, error = "syntax: " .. tostring(err), output = output }
    end
    if long then
        KEPT_CHUNKS[code] = KEPT_CHUNKS[code] or chunk
    end
    local t0 = os.clock()
    local res = table.pack(xpcall(chunk, debug.traceback))
    local ms = (os.clock() - t0) * 1000.0
    if not res[1] then
        return id, { ok = false, error = tostring(res[2]), output = output, ms = ms }
    end
    local result
    if res.n == 2 then
        result = plain(res[2], 0)
    elseif res.n > 2 then
        result = { ["\0n"] = res.n - 1 }
        for i = 2, res.n do
            result[i - 1] = plain(res[i], 0)
        end
    end
    return id, { ok = true, result = result, output = output, ms = ms }
end

local polls = 0
local queuedAt = nil -- os.time() when the hop now waiting for the game thread was queued
-- The fork's ExecuteInGameThread registers a ProcessEvent callback on a mod's FIRST call, on the calling
-- thread, with no lock against the game thread walking that callback list (UE4SS LuaMod.cpp:3275). Made
-- from the async loop, that crashed the game (std::bad_function_call). So the first call is made from a
-- game-thread hook (ClientRestart, fires when a save or level loads), and requests wait until then.
local armed = false

local function handle()
    queuedAt = nil
    local okAll, errAll = pcall(function()
        local text = read_all(REQ)
        os.remove(REQ)
        if not text then
            return
        end
        local id, resp = run_request(text)
        id = id or "unknown"
        resp.id = id
        local okJ, json = pcall(to_json, resp)
        if not okJ then
            json = to_json({ id = id, ok = false, error = "could not encode the result: " .. tostring(json), output = resp.output })
        elseif #json > MAX_JSON then
            json = to_json({ id = id, ok = false, error = string.format("result too large (%d bytes, limit %d): return less", #json, MAX_JSON),
                output = resp.output, preview = json:sub(1, 4000) })
        end
        write_atomic(ioDir .. "response_" .. id .. ".json", json)
    end)
    if not okAll then
        say("request error: %s", tostring(errAll))
    end
end

local function poll()
    polls = polls + 1
    if polls % HEARTBEAT_EVERY == 1 then
        local f = io.open(ioDir .. "heartbeat.txt", "wb")
        if f then
            f:write(string.format("%d %d %s\n", os.time(), polls, armed and "armed" or "waiting"))
            f:close()
        end
    end
    if not armed then
        return false -- no game-thread hop until ClientRestart has registered UE4SS's hook safely
    end
    if queuedAt and os.time() - queuedAt < 30 then
        return false -- the last hop has not run yet (loading screen): don't pile up
    end
    local f = io.open(REQ, "rb")
    if not f then
        return false
    end
    f:close()
    queuedAt = os.time()
    ExecuteInGameThread(handle)
    return false -- keep this one loop running for the whole session
end

if not read_all(ioDir .. "README.txt") then
    local f = io.open(ioDir .. "README.txt", "wb")
    if f then
        f:write("UE4SS_MCP request/response folder. Safe to empty while the game is closed.\n")
        f:close()
    end
end
os.remove(REQ) -- never run a request left over from an earlier session
local okHook, hookErr = pcall(RegisterHook, "/Script/Engine.PlayerController:ClientRestart", function()
    if armed then
        return
    end
    ExecuteInGameThread(function() end) -- game thread: registers UE4SS's ProcessEvent callback safely
    armed = true
    say("armed (first game-thread hop registered from ClientRestart)")
end)
if not okHook then
    say("could not hook ClientRestart (%s): requests will not run", tostring(hookErr))
end
LoopAsync(POLL_MS, poll)
say("ready: io folder %s, polling every %d ms", ioDir, POLL_MS)

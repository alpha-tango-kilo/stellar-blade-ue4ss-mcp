-- Stand-in UE4SS globals for testing UE4SS_MCP offline. Returns a driver table.
local D = { loops = {}, queue = {}, log = {}, uobjectsTouchedAfterFree = 0 }

local FNameMT = {}
local function fname(s)
    return setmetatable({ ToString = function() return s end }, FNameMT)
end

local Obj = {}
Obj.__index = function(self, k)
    if Obj[k] then
        return Obj[k]
    end
    if D and D.traps and D.traps[k] then
        D.trapReads = D.trapReads + 1 -- reading this value would crash the real game
    end
    return rawget(self, "values") and self.values[k]
end
function Obj:IsValid() return not self.freed end
function Obj:GetFullName() return self.full end
function Obj:GetAddress() return self.addr end
function Obj:GetFName() return fname(self.short) end
function Obj:GetClass() return self.class end

local function prop(n, ty) return { GetFName = function() return fname(n) end, GetClass = function() return { GetFName = function() return fname(ty) end } end } end

-- Struct types and values: like the fork, a struct value's GetFullName names its type, fields read by name.
local function stype(short, fields, super)
    local t = setmetatable({ full = "ScriptStruct /Script/SB." .. short, short = short, addr = 0x10900 }, Obj)
    t.ForEachProperty = function(_, f) for _, fp in ipairs(fields) do f(fp) end end
    t.GetSuperStruct = function() return super end
    return t
end
local function sprop(n, st)
    local fp = prop(n, "StructProperty")
    fp.GetStruct = function() return st end
    return fp
end
local function svalue(st, fields)
    return setmetatable(fields, { __index = { GetFullName = function() return st.full end, IsValid = function() return true end } })
end
-- A wrapper around a pointer that is really other data: UE4SS reads the memory behind it for everything but
-- GetAddress, which crashes the real game. The fake counts those reads instead.
D.badReads = 0
local function badobj(addr)
    local function read() D.badReads = D.badReads + 1 error("access violation") end
    return setmetatable({}, { __index = { GetAddress = function() return addr end, IsValid = read, GetFullName = read, GetFName = read, GetClass = read } })
end
-- A property whose every inner-type getter hands back a bad pointer, as a one-bit BoolProperty's bytes would.
local function badprop(n, ty)
    local bp = prop(n, ty)
    local function bad() return badobj(0x1010001) end
    bp.GetEnum, bp.GetPropertyClass, bp.GetStruct = bad, bad, bad
    return bp
end
D.pawnClass = setmetatable({ full = "Class /Script/SB.BadPawn", short = "BadPawn", addr = 0x10400 }, Obj)
D.pawnClass.ForEachProperty = function(_, f)
    for _, ty in ipairs({ "BoolProperty", "EnumProperty", "ObjectProperty", "ClassProperty", "StructProperty", "WeakObjectProperty" }) do
        f(badprop("p" .. ty, ty))
    end
end
D.pawnClass.GetSuperStruct = function() return nil end
D.pawn = setmetatable({ full = "BadPawn /Game/Map/E04.E04:PersistentLevel.Pawn_1", short = "Pawn_1", addr = 0x10C0002000, class = D.pawnClass,
    values = { pBoolProperty = true, pEnumProperty = 1, pObjectProperty = badobj(0x1010001), pClassProperty = badobj(0x7ff800000000 * 4) } }, Obj)
local VecT = stype("Vec2", { prop("X", "FloatProperty"), prop("Y", "FloatProperty") })
local PhaseBaseT = stype("PhaseBase", { prop("Id", "IntProperty") })
local PhaseT = stype("SBAutoGameSavePhase", { prop("Phase", "IntProperty"), prop("Elapsed", "FloatProperty"), sprop("Where", VecT) }, PhaseBaseT)
D.PhaseT = PhaseT

local function aprop(n, inner)
    local ap = prop(n, "ArrayProperty")
    ap.GetInner = function() return prop("Inner", inner) end
    return ap
end
D.traps, D.trapReads = { WeakOwner = true, ItemMap = true, OnChanged = true, WeakList = true, Label = true, Labels = true }, 0

local Super = setmetatable({ full = "Class /Script/Engine.PlayerController", short = "PlayerController", addr = 0x10100 }, Obj)
Super.ForEachProperty = function(self, f) f(prop("Pawn", "ObjectProperty")) end
Super.ForEachFunction = function(self, f)
    f({ GetFName = function() return fname("ClientRestart") end, ForEachProperty = function(_, g) g(prop("NewPawn", "ObjectProperty")) end })
end
Super.GetSuperStruct = function() return nil end
Super.class = setmetatable({ short = "Class" }, Obj)

local Cls = setmetatable({ full = "Class /Script/SB.SBPlayerController", short = "SBPlayerController", addr = 0x10200 }, Obj)
-- Like UE4SS's UStruct ForEachProperty: walks whatever struct it is handed (its `fields`), so it also lists a
-- function's parameters when called on a function object that has no ForEachProperty of its own.
Cls.fields = { prop("AutoSaveIntervalSec", "FloatProperty"), prop("bUseAutoSave", "BoolProperty"),
    prop("AutoSaveSlotName", "StrProperty"), sprop("AutoSavePhase", PhaseT),
    prop("WeakOwner", "WeakObjectProperty"), prop("ItemMap", "MapProperty"), prop("OnChanged", "MulticastDelegateProperty"),
    aprop("WeakList", "WeakObjectProperty"), aprop("Scores", "IntProperty"),
    prop("Label", "TextProperty"), aprop("Labels", "TextProperty") }
Cls.ForEachProperty = function(self, f)
    for _, fp in ipairs(rawget(self, "fields") or {}) do f(fp) end
end
Cls.ForEachFunction = function(self, f)
    -- the fork's Lua UFunction: no ForEachProperty of its own (indexing it gives nil)
    -- a missing key gives an invalid UObject (truthy; calling it errors), as UE4SS's __index does
    local invalid = setmetatable({}, { __call = function() error("Tried calling a member function but the UObject instance is nullptr") end })
    f(setmetatable({ GetFName = function() return fname("OpenUI") end, fields = { prop("inLogicType", "EnumProperty"), prop("ReturnValue", "BoolProperty") } },
        { __index = function() return invalid end }))
end
Cls.GetSuperStruct = function() return Super end
Cls.class = Super.class

D.pc = setmetatable({ full = "SBNetworkPlayerController /Game/Map/E04.E04:PersistentLevel.PC_1", short = "PC_1", addr = 0x10C0001000, class = Cls,
    values = { AutoSaveIntervalSec = 60.0, bUseAutoSave = false, AutoSaveSlotName = fname("EVEAutoSave"),
        Scores = { 3, 4 }, AutoSavePhase = svalue(PhaseT, { Phase = 2, Elapsed = 1.5, Id = 7, Where = svalue(VecT, { X = 1.0, Y = -2.0 }) }) } }, Obj)

local Enum = setmetatable({ full = "Enum /Script/SB.ESBUILogicType", short = "ESBUILogicType", addr = 0x10300 }, Obj)
Enum.ForEachName = function(self, f)
    f(fname("ESBUILogicType_Shop"), 10); f(fname("ESBUILogicType_TeleportCamp"), 42); f(fname("ESBUILogicType_TeleportRegion"), 43)
end

-- An object whose property names are fresh strings on every walk, as UE4SS makes them (a name written as a constant
-- here would stay alive by itself). Like the fork's name cache, indexing it notes where the name's bytes are ("%p"),
-- without keeping the name alive.
D.namePointers = {}
local AnimCls = setmetatable({ full = "AnimBlueprintGeneratedClass /Game/Anim.Anim_C", short = "Anim_C", addr = 0x10500 }, Obj)
AnimCls.ForEachProperty = function(_, f)
    for _, len in ipairs({ 28, 60 }) do -- up to 40 characters Lua shares equal strings; longer ones are separate objects
        for i = 10, 29 do
            local ap = prop("", "IntProperty")
            ap.GetFName = function()
                return { ToString = function() return ("AnimGraphNode_"):rep(5):sub(1, len - 2) .. i end }
            end
            f(ap)
        end
    end
end
AnimCls.GetSuperStruct = function() return nil end
D.anim = setmetatable({}, { __index = function(_, k)
    if k == "GetClass" then return function() return AnimCls end end
    if Obj[k] then
        return ({ IsValid = function() return true end, GetAddress = function() return 0x10C0003000 end,
            GetFullName = function() return "Anim_C /Game/Map/E04.E04:PersistentLevel.Anim_1" end })[k]
    end
    D.namePointers[#D.namePointers + 1] = string.format("%p", k)
    return 1
end })
-- Requests note their own function here, to see whether it outlives them.
LIVE_CHUNKS = setmetatable({}, { __mode = "k" })
function D.live_chunks()
    local n = 0
    for _ in pairs(LIVE_CHUNKS) do n = n + 1 end
    return n
end
-- Collects garbage and fills the freed memory, so a name made again gets a new address unless it was kept alive.
function D.recycle_strings()
    collectgarbage()
    collectgarbage()
    D.filler = {}
    for i = 1, 20000 do D.filler[i] = ("filler%06d"):format(i):rep(i % 5 + 1) end
end

FindAllOf = function(c)
    if c == "Anim_C" then return { D.anim } end
    if c == "BadPawn" then return { D.pawn } end
    if c == "SBNetworkPlayerController" or c == "PlayerController" then return { D.pc } end
    return nil
end
StaticFindObject = function(p)
    if p == "/Script/SB.SBPlayerController" then return Cls end
    if p == "/Script/Engine.PlayerController" then return Super end
    if p == "/Script/SB.ESBUILogicType" then return Enum end
    -- like fork 3.1.0-5: PersistentLevel paths give an invalid object; obj() must fall back to FindAllOf
    return setmetatable({ freed = true, full = "", addr = 0 }, Obj) -- UE4SS hands back an invalid object, not nil
end
D.registrations, D.gameThreadRegistrations, D.inGameThread, D.maxQueued = 0, 0, false, 0
LoopAsync = function(ms, f)
    D.registrations = D.registrations + 1
    if D.inGameThread then D.gameThreadRegistrations = D.gameThreadRegistrations + 1 end
    D.loops[#D.loops + 1] = { ms = ms, f = f, alive = true }
end
D.hooks, D.eitgCalls, D.firstEitgOnGameThread = {}, 0, nil
RegisterHook = function(path, f) D.hooks[path] = f end
function D.fire_hook(path)
    D.inGameThread = true
    D.hooks[path]()
    D.inGameThread = false
end
ExecuteInGameThread = function(f)
    D.eitgCalls = D.eitgCalls + 1
    if D.firstEitgOnGameThread == nil then D.firstEitgOnGameThread = D.inGameThread end
    D.queue[#D.queue + 1] = f
    D.maxQueued = math.max(D.maxQueued, #D.queue)
end
print = function(s) D.log[#D.log + 1] = s end

-- One step: run every live async loop once, then the game thread's queue.
function D.step()
    for _, l in ipairs(D.loops) do
        if l.alive and l.f() == true then
            l.alive = false
        end
    end
    local q = D.queue
    D.queue = {}
    D.inGameThread = true
    for _, f in ipairs(q) do f() end
    D.inGameThread = false
end

-- Async loops only (the game thread is stalled, e.g. a loading screen).
function D.step_async_only()
    for _, l in ipairs(D.loops) do
        if l.alive and l.f() == true then l.alive = false end
    end
end

function D.run_game_thread()
    local q = D.queue
    D.queue = {}
    D.inGameThread = true
    for _, f in ipairs(q) do f() end
    D.inGameThread = false
end

function D.live_loops()
    local n = 0
    for _, l in ipairs(D.loops) do if l.alive then n = n + 1 end end
    return n
end

return D

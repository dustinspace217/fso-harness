"""Follow handle types through agent Lua, as far as the text alone settles them (issue #86).

WHY: a real API name on the wrong kind of handle (`Linked` on a weaponbank; it belongs to
weaponbanktype) passes lua_check's name checks and ends the engine past pcall. The build's API
reference says what every property and index gives, so a chain that starts at a library can be
followed link by link: `mn.Ships["x"].PrimaryBanks[1].Linked` is a ship, a weaponbanktype, a
weaponbank, and a weaponbank has no `Linked`.

What is followed: a chain of `.Name` and `[index]` from a library (short or full name) or from a
name whose EVERY assignment in the text is such a chain of one type. Everything else ends the
following, silently: a call's result, a parameter, a loop variable, a name assigned anything
else, a list assignment, a table. WHY so little: a refusal stops the agent's code, so only what
cannot be otherwise is refused. Measured 2026-12-21 against a build of that week: no refusal in
the 827 different scripts of the mods installed here (5,234 member reads followed to a class;
2,870 without the local names), and 40 in the 3,647 snippets agents had sent.

Never refused, because the text cannot settle it:
  - a member that a class derived from the handle's class has: `.Target` is an "object" to the
    API, and a ship and a weapon are both objects, so `.Name` on a missile reached that way still
    ends the engine (check getBreedName() first);
  - any name on a class whose index takes a string (a ship's subsystems, a vector's x, y, z): the
    engine hands an unknown name to that index (scripting/ade.cpp).
"""
import re
from collections.abc import Iterator

_NAME = re.compile(r"\s*([A-Za-z_]\w*)")
_ROOT = re.compile(r"(?:(?<=\.\.)|(?<![\w.:]))([A-Za-z_]\w*)")
_LINK = re.compile(r"\s*(\.(?!\.)|:|\[(?![\[=]))")
_GOES_ON = re.compile(r"\s*(?:(?:and|or)\b|[^\sA-Za-z_;])")      # more of an expression follows
_ASSIGN = re.compile(r"(?<![\w.:])([A-Za-z_]\w*)\s*=(?!=)")
_NAMES = r"[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)"
# Where a name gets a value this module does not follow: a parameter, a loop variable, a function's
# own name, a `local` with no value or with several names, and any list assignment.
_OTHER_BINDINGS = (
    re.compile(r"\bfunction\b[^()]*\(([^()]*)\)"), re.compile(r"\bfunction\s+([A-Za-z_]\w*)"),
    re.compile(rf"\bfor\s+({_NAMES}*)\s*(?:=|in\b)"), re.compile(rf"\blocal\s+({_NAMES}+)"),
    re.compile(r"\blocal\s+(?!function\b)([A-Za-z_]\w*)\s*(?![\s=,\w])"),
    re.compile(r"\blocal\s+(?!function\b)([A-Za-z_]\w*)\s+(?=[A-Za-z_])"),
    re.compile(r"((?<![\w.:])[A-Za-z_]\w*\s*,[^=;(){}\n]{0,500})=(?!=)"))
_ROUNDS = 6                   # names defined through other names: links followed at most
_INDEX_MAX = 500              # characters of an [index] read; a longer one ends the following
MISSING = object()            # the class has no such member, nor has any class derived from it


class Api:
    """The types in one scripting.json: what each class and library member gives, by name."""

    def __init__(self, api: dict) -> None:
        self.members: dict[str, dict[str, str | None]] = {}   # type -> member -> its type or None
        self.index: dict[str, str | None] = {}                # type -> what [..] gives
        self.open: set[str] = set()                           # types whose index takes a string
        self.parent: dict[str, str] = {}
        self.roots: dict[str, str] = {}                       # library name -> its type
        for el in api["elements"]:
            key = el["name"] if el["type"] == "class" else "lib " + el["name"]
            self._add(key, el)
            if el["type"] == "class" and el.get("superClass"):
                self.parent[key] = el["superClass"]
            elif el["type"] == "library":
                self.roots |= {n: key for n in (el["name"], el.get("shortName")) if n}
        hook = self.members.setdefault("lib HookVariables", {})
        hook |= {v["name"]: v["type"] for v in api.get("globalVars", [])
                 if isinstance(v.get("type"), str)}

    def _add(self, key: str, el: dict) -> None:
        """Record the members of `el` (a class or a library) under the type name `key`."""
        mine = self.members.setdefault(key, {})
        for c in el.get("children", []):
            given = c.get("getterType", c.get("returnType"))
            given = given if isinstance(given, str) else None
            if c.get("type") == "library":                      # mn.Ships: a list inside a library
                mine[c["name"]] = f"{key}.{c['name']}"
                self._add(f"{key}.{c['name']}", c)
            elif c.get("type") != "operator":
                mine[c["name"]] = given if c.get("type") == "property" else None
            elif c["name"] == "__indexer":
                self.index[key] = given
                if "string" in str(c.get("parameters")):
                    self.open.add(key)

    def _line(self, cls: str) -> list[str]:
        """Return the class and those it derives from (bounded: a class is listed once)."""
        out: list[str] = []
        while cls and cls not in out:
            out.append(cls)
            cls = self.parent.get(cls, "")
        return out

    def get(self, cls: str, name: str):
        """Return the type member `name` gives on a handle of `cls`: a type name, None when it is
        not known, MISSING when neither the class, a parent, nor a derived class has it."""
        line = self._line(cls)
        for c in line:
            if name in self.members.get(c, {}):
                return self.members[c][name]
        family = [c for c in self.parent if cls in self._line(c)]
        given = {self.members[c][name] for c in family if name in self.members[c]}
        if given:
            return given.pop() if len(given) == 1 else None
        known = cls in self.members and not cls.startswith("lib ")
        return None if not known or self.open & {*line, *family} else MISSING


def _close(bare: str, at: int) -> int:
    """Return the offset after the "]" that closes the "[" at `at`, or -1 (_INDEX_MAX)."""
    depth = 0
    for i in range(at, min(at + _INDEX_MAX, len(bare))):
        depth += (bare[i] == "[") - (bare[i] == "]")
        if depth == 0:
            return i + 1
    return -1


def _follow(api: Api, bare: str, at: int, cls: str | None) -> tuple[str | None, int, str | None]:
    """Follow the chain that goes on at offset `at` from a handle of type `cls`. Return (the type
    at its end or None, the offset after it, a problem or None)."""
    while cls is not None:
        rest = _LINK.match(bare, at)
        if rest is None:
            return cls, at, None
        end = rest.end()
        if rest[1] == "[":
            at, cls = _close(bare, end - 1), api.index.get(cls)
            if at < 0:
                break
            continue
        m = _NAME.match(bare, end)
        if m is None:
            break
        given = api.get(cls, m[1])
        if given is MISSING:
            owners = sorted(c for c, names in api.members.items()
                            if m[1] in names and not c.startswith("lib "))
            return None, m.end(), (f"{rest[1]}{m[1]}: the handle here is a {cls}, which has no "
                                   f"'{m[1]}' (it belongs to: {', '.join(owners[:4]) or 'none'})")
        at, cls = m.end(), given if rest[1] == "." else None
    return None, at, None


def _chains(bare: str, env: dict[str, str]) -> Iterator[tuple[str, int]]:
    """Yield (type, offset after the name) for each use of a name in `env`."""
    for m in _ROOT.finditer(bare):
        if m[1] in env:
            yield env[m[1]], m.end()


def _value(api: Api, bare: str, at: int, env: dict[str, str]) -> str | None:
    """Return the type of the expression at `at` when it is one chain and nothing more."""
    m = _NAME.match(bare, at)
    if m is None or m[1] not in env:
        return None
    cls, end, _ = _follow(api, bare, m.end(), env[m[1]])
    return None if _GOES_ON.match(bare, end) else cls


def bindings(api: Api, bare: str) -> dict[str, str]:
    """Return {name: type} for the libraries whose name the code gives no other value, and for
    each name whose every assignment is a chain of one type."""
    other = {n for rx in _OTHER_BINDINGS for m in rx.finditer(bare)
             for n in re.findall(r"[A-Za-z_]\w*", m[1])}
    sites: dict[str, list[int]] = {}
    for m in _ASSIGN.finditer(bare):
        sites.setdefault(m[1], []).append(m.end())
    env = {n: t for n, t in api.roots.items() if n not in sites and n not in other}
    for _ in range(_ROUNDS):
        found = {}
        for name, at in sites.items():
            types = {_value(api, bare, a, env) for a in at} if name not in other else {None}
            if len(types) == 1 and None not in types:
                found[name] = types.pop()
        if found.items() <= env.items():
            break
        env |= found
    return env


def problems(api: Api, bare: str) -> list[str]:
    """Return one message per member read, written or called on a handle whose class lacks it.
    `bare` is the code with comments and strings blanked. A name the code uses as a key of its own
    tables is no excuse here, as it is in lua_check's check 3: `{ Name = w.Name }` is common, and
    what is judged is a handle of the engine's."""
    return sorted({why for cls, at in _chains(bare, bindings(api, bare))
                   if (why := _follow(api, bare, at, cls)[2])})

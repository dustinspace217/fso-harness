"""Follow handle types through agent Lua, as far as the text alone settles them (issue #86).

WHY: a real API name on the wrong kind of handle (`Linked` on a weaponbank; it belongs to
weaponbanktype) passes lua_check's name checks and ends the engine past pcall. The build's API
reference says what every property and index gives, so a chain that starts at a library can be
followed link by link: `mn.Ships["x"].PrimaryBanks[1].Linked` is a ship, a weaponbanktype, a
weaponbank, and a weaponbank has no `Linked`.

What is followed: a chain of `.Name` and `[index]` from a library's short name (_ROOTS), or from
a `local` inside its own block, when every assignment to that name in the text is such a chain
of one type. Everything else ends the following, silently: a global (it outlives the text: an
earlier call or a loaded file may have set it), a parameter, a loop variable, a call's result.
A library's name is a global too; one that this call's texts give another value is left alone,
one that an earlier call did is not known here. Code in a branch that never runs is read as if
it did, as in lua_check's other checks.
WHY so little: a refusal stops the agent's code, so working code must never be refused. Measured
2026-12-22 against a 26.3 build: no refusal in the 826 different script files found loose under the
FreeSpace folder (4,779 member reads followed to a class; 2,650 without the locals), and 38 in the
3,647 snippets agents had sent, each for a member that build's class does not have.

Never refused, because the text cannot settle it:
  - a member that a class derived from the handle's class has: `.Target` is an "object" to the
    API, and a ship and a weapon are both objects, so `.Name` on a missile reached that way still
    ends the engine (check getBreedName() first);
  - any name on a class whose index takes more than a number (a ship's subsystems, a vector's x):
    the engine hands a name the class lacks to that index (scripting/ade.cpp, step 4);
  - what a string in brackets gives, or a variable that may hold one: `ship["Name"]` is the
    member, not the index (steps 2 and 3).
"""
import re
from bisect import bisect_right
from collections.abc import Iterator

_NAME = re.compile(r"\s*([A-Za-z_]\w*)")
_ROOT = re.compile(r"(?<!\w)([A-Za-z_]\w*)")
_LINK = re.compile(r"\s*(\.(?!\.)|:|\[(?![\[=]))")
_GOES_ON = re.compile(r"\s*(?:(?:and|or)\b|[^\sA-Za-z_;])")      # more of an expression follows
_ASSIGN = re.compile(r"(?<![\w.:])(local\s+)?([A-Za-z_]\w*)\s*=(?!=)")
_NAMES = r"[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)"
# One target of a list assignment, [..] emptied: a name or (..), then members, indexes and calls.
# Two words side by side are never one target, so a list ends where its statement does, but for
# one that ends in a string: strings are blank here, and `local m, s = mn, "x"` runs into the next
# line's `y =` (mn then counts as set, and its check is off).
_PAREN = r"\((?:[^()]|\([^()]{0,100}\)){0,100}\)"
_TARGET = (rf"(?:[A-Za-z_]\w*|{_PAREN})"
           rf"(?:\s*[.:]\s*[A-Za-z_]\w*|\s*\[\s*\]|\s*{_PAREN}){{0,50}}")
_FOR = re.compile(rf"\bfor\s+({_NAMES}*)\s*(?:=|in\b)")
_LOCALS = re.compile(rf"\blocal\s+({_NAMES}+)")
# Where a name gets a value this module does not follow: a parameter, a loop variable, a `local`
# with several names; a function's own name; any list assignment; and a `local` with no value.
_OTHER_BINDINGS = (re.compile(r"\bfunction\b[^()]{0,200}\(([^()]*)\)"), _FOR, _LOCALS)
_NO_VALUE = re.compile(r"\blocal\s+(?!function\b)([A-Za-z_]\w*)\b(?!\s*[=,])")
_FUNCTION = re.compile(r"(\blocal\s+)?\bfunction\s+([A-Za-z_]\w*)\s*\(")    # not `function mn.f()`
_LIST = re.compile(rf"((?<![\w.:])[A-Za-z_]\w*\s*(?:,\s*{_TARGET}\s*){{1,20}})=(?!=)")
_AFTER_LOCAL = re.compile(r"\blocal\s+$")
_BY_G = re.compile(r"(?<![\w.:])_G\s*\.\s*([A-Za-z_]\w*)\s*=(?!=)")
_BLOCK = re.compile(r"\b(?:function|then|do|repeat|else|elseif|end|until)\b")
# The libraries followed, by short name. The full names (Mission) and the others' short names (ui,
# opt) are words code uses for its own globals (lua_check._CHECKED_LIBS has the same reason).
_ROOTS = ("ad", "ba", "ca", "cf", "gr", "hu", "hv", "mn", "tb")
_INDEX_MAX = 500              # characters of an [index] read; a longer one ends the following
_OWNERS = 6                   # classes named in a refusal as having the member
MISSING = object()            # the class has no such member, nor has any class derived from it
# Documented as one handle, but a plain Lua table in the engine, which takes any key
# (scripting/api/objs/parse_object.cpp).
_TABLES = {("parse_object", "Subsystems"), *(("parse_subsystem", n) for n in (
    "PrimaryBanks", "PrimaryAmmo", "SecondaryBanks", "SecondaryAmmo"))}


class Api:
    """The types in one scripting.json: what each class and library member gives, by name."""

    def __init__(self, api: dict) -> None:
        self.members: dict[str, dict[str, str | None]] = {}   # type -> member -> its type or None
        self.index: dict[str, str | None] = {}                # type -> what [..] gives
        self.open: set[str] = set()                           # classes whose index takes a name
        self.parent: dict[str, str] = {}
        self.roots: dict[str, str] = {}                       # library name -> its type
        for el in api.get("elements", []):
            if "name" not in el or el.get("type") not in ("class", "library"):
                continue
            key = el["name"] if el["type"] == "class" else "lib " + el["name"]
            self._add(key, el)
            if el["type"] == "library":
                if el.get("shortName") in _ROOTS:
                    self.roots[el["shortName"]] = key
            elif el.get("superClass"):
                self.parent[key] = el["superClass"]
        hook = self.members.setdefault("lib HookVariables", {})
        hook |= {v["name"]: v["type"] for v in api.get("globalVars", [])
                 if "name" in v and isinstance(v.get("type"), str)}

    def _add(self, key: str, el: dict) -> None:
        """Record the members of `el` (a class or a library) under the type name `key`. An entry
        without a name is passed over, as lua_check does."""
        mine = self.members.setdefault(key, {})
        for c in el.get("children", []):
            name, kind = c.get("name"), c.get("type")
            given = c.get("getterType", c.get("returnType"))
            # "?" is no class, so nothing after it is judged: a map, or a table (_TABLES)
            given = given if isinstance(given, str) and (key, name) not in _TABLES else "?"
            if name == "__indexer":
                self.index[key] = given
                # some indexes that take a name are documented with the class's own name there
                # (model.cpp, ADE_INDEXER(l_ModelSubmodels, "submodel", ...)): only "number" alone
                # says that a name is no key
                keys = [p.get("type") for ps in c.get("parameters") or [[]] for p in ps]
                if not keys or any(k != "number" for k in keys):
                    self.open.add(key)
            elif kind == "library" and name:                  # mn.Ships: a list inside a library
                mine[name] = f"{key}.{name}"
                self._add(f"{key}.{name}", c)
            elif name and kind != "operator":
                mine[name] = given if kind == "property" else None

    def at(self, cls: str, key: str) -> str | None:
        """Return the type `[key]` gives on a handle of `cls`, None when not known. `key` is the
        text in the brackets with strings blanked, so a string is all blanks. On a class anything
        but a plain number may be a member's name; it is read as an index all the same where that
        could not matter: no name is taken by the index, and every member is a number or a
        boolean, which nothing can follow (`me.PrimaryBanks[i]`)."""
        key = key.strip()
        if not cls.startswith("lib ") and not key.isdigit():
            given = {t for c in self._line(cls) for t in self.members.get(c, {}).values()}
            if not key or cls in self.open or given - {None, "number", "boolean"}:
                return None
        return self.index.get(cls)

    def _line(self, cls: str) -> list[str]:
        """Return the class and those it derives from (bounded: a class is listed once)."""
        out: list[str] = []
        while cls and cls not in out:
            out.append(cls)
            cls = self.parent.get(cls, "")
        return out

    def get(self, cls: str, name: str):
        """Return the type member `name` gives on a handle of `cls`: a type name, None when it is
        not known, MISSING when neither the class, a parent, nor a derived class has it. On a list
        that takes a name, any other name is the key: `mn.Wings.Beta` is `mn.Wings["Beta"]`."""
        line = self._line(cls)
        for c in line:
            if name in self.members.get(c, {}):
                return self.members[c][name]
        family = [c for c in self.parent if cls in self._line(c)]
        given = {self.members[c][name] for c in family if name in self.members[c]}
        if given:
            return given.pop() if len(given) == 1 else None
        if cls.startswith("lib ") and cls in self.open:
            return self.index.get(cls)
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
        if rest[1] == "[":
            at = _close(bare, rest.end() - 1)
            cls = api.at(cls, bare[rest.end():at - 1]) if at > 0 else None
            continue
        m = _NAME.match(bare, rest.end())
        if m is None:
            break
        given = api.get(cls, m[1])
        if given is MISSING:
            return None, m.end(), f"{rest[1]}{m[1]}: {_why(api, cls, m[1])}"
        at, cls = m.end(), given if rest[1] == "." else None
    return None, at, None


def _why(api: Api, cls: str, name: str) -> str:
    """Return the refusal's text: what the handle is, and which classes do have the member."""
    owners = sorted(c for c, names in api.members.items() if name in names and "lib " not in c)
    more = f" and {len(owners) - _OWNERS} more" if len(owners) > _OWNERS else ""
    return (f"the handle here is a {cls}, which has no '{name}' (classes that have it: "
            f"{', '.join(owners[:_OWNERS]) or 'none'}{more})")


def _block_ends(bare: str, sites: list[int]) -> dict[int, int]:
    """Return {site: offset where the innermost block around it ends} for offsets in the text."""
    ends, stack, marks = {}, [[]], sorted(sites)
    done = 0
    for m in _BLOCK.finditer(bare):
        upto = bisect_right(marks, m.start())
        stack[-1] += marks[done:upto]
        done, word = upto, m[0]
        if word in ("else", "elseif", "end", "until") and len(stack) > 1:
            ends |= dict.fromkeys(stack.pop(), m.start())
        if word in ("function", "then", "do", "repeat", "else"):
            stack.append([])
    return ends | {p: len(bare) for p in marks if p not in ends}


def bound(bare: str) -> set[str]:
    """Return every name the text gives a value to, in any way this module knows."""
    return {m[2] for m in _ASSIGN.finditer(bare)} | _other(bare) | set(_BY_G.findall(bare))


def set_globally(bare: str) -> set[str]:
    """Return the names the text may give a value that another text of the call sees: assigned
    without `local`, alone or in a list, defined as a function, or set in _G. (Not told apart: a
    name that is a local of this text, and a key in a table's braces.)"""
    flat = _without_indexes(bare)
    lists = [n for m in _LIST.finditer(flat) if not _AFTER_LOCAL.search(
        flat, max(0, m.start() - 50), m.start())
             for n in _plain(m[1])]
    own = {m.end(1) for rx in (_LOCALS, _FOR) for m in rx.finditer(bare)}      # `local a, b =`
    return ({m[2] for m in _ASSIGN.finditer(bare) if not m[1] and m.end(2) not in own} | set(lists)
            | {m[2] for m in _FUNCTION.finditer(bare) if not m[1]} | set(_BY_G.findall(bare)))


def set_in_g(bare: str) -> set[str]:
    """Return the names given a value as `_G.name = value`."""
    return set(_BY_G.findall(bare))


def _plain(targets: str) -> list[str]:
    """Return the targets of a list assignment that are names of their own, not `mn.foo`."""
    return [t.strip() for t in targets.split(",") if re.fullmatch(r"\s*[A-Za-z_]\w*\s*", t)]


def _other(bare: str) -> set[str]:
    """Return the names given a value this module does not follow or none, and the two a function
    binds without saying so: `self` (`function a:b()`) and Lua 5.1's `arg` (`...`)."""
    return {"self", "arg", *not_followed(bare), *_NO_VALUE.findall(_without_indexes(bare))}


def not_followed(bare: str) -> set[str]:
    """Return the names given a value in any way but `name = value` and `_G.name = value`."""
    flat = _without_indexes(bare)
    named = [n for rx in _OTHER_BINDINGS for m in rx.finditer(flat)
             for n in re.findall(r"[A-Za-z_]\w*", m[1])]
    return {*named, *(m[2] for m in _FUNCTION.finditer(flat)),
            *(n for m in _LIST.finditer(flat) for n in _plain(m[1]))}


def _without_indexes(bare: str) -> str:
    """Return the text with what is inside [..] left out, whatever it nests, so that a target such
    as `seen[ids[n].id]` is short and plain; the text as it is when the brackets do not pair."""
    out, depth = [], 0
    for part in re.split(r"([\[\]])", bare):
        depth -= part == "]"
        if depth < 0:
            return bare
        if depth == 0:
            out.append(part)
        depth += part == "["
    return "".join(out) if depth == 0 else bare


class _Names:
    """What each name is, by where it is used: a library anywhere, a `local` in its block."""

    def __init__(self, api: Api, bare: str, taken: set[str]) -> None:
        self.api, self.bare = api, bare
        mine = bound(bare)
        self.roots = {n: t for n, t in api.roots.items() if n not in mine and n not in taken}
        self.types: dict[str, str] = {}
        self.spans: dict[str, list[tuple[int, int]]] = {}     # local -> where it is in scope
        self._locals(_other(bare))

    def _locals(self, other: set[str]) -> None:
        """Find the locals whose every assignment in the text is a chain of one type, in the
        order of their first one, so a local made from an earlier local is found too."""
        sites: dict[str, list[tuple[int, bool]]] = {}
        for m in _ASSIGN.finditer(self.bare):
            sites.setdefault(m[2], []).append((m.end(), bool(m[1])))
        ends = _block_ends(self.bare, [at for ats in sites.values() for at, own in ats if own])
        for name, ats in sites.items():
            if name in other or not any(own for _, own in ats):
                continue
            values = [self._value(at) for at, _ in ats]
            if len({cls for cls, _ in values}) == 1 and values[0][0]:
                self.types[name] = values[0][0]
                spans: list[tuple[int, int]] = []             # one after the other, none within
                for (at, own), (_, end) in zip(ats, values, strict=True):
                    if own and (not spans or end >= spans[-1][1]):
                        spans.append((end, ends[at]))
                self.spans[name] = spans

    def at(self, m: re.Match) -> str | None:
        """Return the type of the name matched by _ROOT, None when it is not followed there."""
        k = m.start() - 1
        while k >= 0 and self.bare[k].isspace():
            k -= 1
        if k >= 0 and self.bare[k] in ".:" and self.bare[k - 1:k + 1] != "..":
            return None                                       # a field: `cfg . w`
        if m[1] in self.roots:
            return self.roots[m[1]]
        spans = self.spans.get(m[1], [])
        i = bisect_right(spans, (m.start(), len(self.bare))) - 1      # the last that starts before
        return self.types[m[1]] if i >= 0 and m.start() < spans[i][1] else None

    def _value(self, at: int) -> tuple[str | None, int]:
        """Return (the type of the expression at `at` when it is one chain and nothing more, the
        offset after it)."""
        name = _NAME.match(self.bare, at)
        m = _ROOT.match(self.bare, name.start(1)) if name else None
        if m is None:
            return None, at
        cls, end, _ = _follow(self.api, self.bare, m.end(), self.at(m))
        return (None if _GOES_ON.match(self.bare, end) else cls), end

    def uses(self) -> Iterator[tuple[str, int]]:
        """Yield (type, offset after the name) for each use of a name that is followed there."""
        for m in _ROOT.finditer(self.bare):
            if (m[1] in self.roots or m[1] in self.types) and (cls := self.at(m)):
                yield cls, m.end()


def problems(api: Api, bare: str, taken: set[str] = frozenset()) -> list[str]:
    """Return one message per member read, written or called on a handle whose class lacks it.
    `bare` is the code with comments and strings blanked; `taken` the names other texts of the
    same call set as globals (set_globally): a library's name among them is not followed. A name
    the code uses as a key of its own tables is no excuse here, as it is in lua_check's check 3:
    `{ Name = w.Name }` is common, and what is judged is a handle of the engine's."""
    return sorted({why for cls, at in _Names(api, bare, taken).uses()
                   if (why := _follow(api, bare, at, cls)[2])})

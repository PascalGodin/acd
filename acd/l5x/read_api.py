"""Read-only query layer over the persistent project DB (`acd/l5x/project_db.py`).

Everything here takes a plain `sqlite3.Connection` onto a materialized project DB and only ever SELECTs, so it is
safe on any project and never touches the source `.ACD`. `ProjectDB` exposes these as methods (`describe`,
`operand_comments`, `module_tags`, ...); the functions are importable on their own for scripts and tests.

Module-generated I/O tags (`<Module>:I`, `<Module>:<slot>:O`, ...) are stored in the project under an opaque name,
`&<8 hex digits>:...`, where the hex digits are the module's record id (the first four bytes, little-endian, of its
connection collection record -- the same bytes as the 8-byte hash in its Nameless record). The `proj_modules`
table maps that id to the module's real name; this layer translates in both directions so callers can always use
the names a Studio 5000 user sees.
"""
import re
import sqlite3
import struct
from typing import Dict, List, NamedTuple, Optional, Tuple

from acd.l5x import rll

_HASH_PREFIX_RE = re.compile(r"^&([0-9a-fA-F]{8})(?=:|$)")
_PROGRAM_PREFIX_RE = re.compile(r"^\\([^.\\]+)\.")
_PATH_TOKEN_RE = re.compile(r"\[[^\]]*\]|\.[^.\[]+")
_ARRAY_INDEX_RE = re.compile(r"\[[^\]]*\]")
_MAX_ALIAS_DEPTH = 8


def collect_module_hashes(cur: sqlite3.Cursor) -> Dict[str, str]:
    """`{8-hex-digit id: module name}` read from the raw `comps` table of a freshly built project DB.

    A module's id is the first four bytes (little-endian u32) of its `RxMapConnectionCollection` child record.
    Modules with no such child, or an unnamed (`$..$`) name, are skipped.
    """
    try:
        row = cur.execute("SELECT object_id FROM comps WHERE comp_name='RxMapDeviceCollection' LIMIT 1").fetchone()
    except sqlite3.OperationalError:  # no raw tables in this DB (e.g. a synthetic project)
        return {}
    if row is None:
        return {}
    result: Dict[str, str] = {}
    modules = cur.execute("SELECT comp_name, object_id FROM comps WHERE parent_id=?", (row[0],)).fetchall()
    for name, object_id in modules:
        if name.startswith("$") and name.endswith("$"):
            continue
        child = cur.execute(
            "SELECT record FROM comps WHERE parent_id=? AND comp_name='RxMapConnectionCollection' LIMIT 1",
            (object_id,),
        ).fetchone()
        if child is None or len(child[0]) < 4:
            continue
        result["%08x" % struct.unpack("<I", bytes(child[0])[:4])[0]] = name
    return result


def _module_maps(conn: sqlite3.Connection) -> Tuple[Dict[str, str], Dict[str, str]]:
    """(hash -> name, lower-cased name -> hash). Empty if the DB predates `proj_modules`."""
    try:
        rows = conn.execute("SELECT hash, name FROM proj_modules").fetchall()
    except sqlite3.OperationalError:
        return {}, {}
    return {h.lower(): n for h, n in rows}, {n.lower(): h.lower() for h, n in rows}


def display_name(conn: sqlite3.Connection, internal: str) -> str:
    """Replace a leading `&<hash>` with the module's real name; anything else is returned unchanged."""
    by_hash, _ = _module_maps(conn)
    return _display(by_hash, internal)


def _display(by_hash: Dict[str, str], internal: str) -> str:
    m = _HASH_PREFIX_RE.match(internal)
    if m and m.group(1).lower() in by_hash:
        return by_hash[m.group(1).lower()] + internal[m.end():]
    return internal


class _Resolved(NamedTuple):
    tag_id: int
    program_id: int
    internal_name: str   # tag name as stored
    rest: str            # path after the tag name, e.g. ".Data.3" or "[2].1"
    data_type: str
    tag_type: str
    target: Optional[str]


def _split(path: str) -> Tuple[Optional[str], str, str]:
    """(program name or None, base token, remainder). Handles the `\\Program.Tag` scope prefix."""
    path = path.strip()
    program = None
    m = _PROGRAM_PREFIX_RE.match(path)
    if m:
        program, path = m.group(1), path[m.end():]
    cut = len(path)
    for ch in ".[":
        i = path.find(ch)
        if i != -1:
            cut = min(cut, i)
    return program, path[:cut], path[cut:]


def _find_tag(conn: sqlite3.Connection, program_id: int, name: str):
    return conn.execute(
        "SELECT id, program_id, name, data_type_name, tag_type, target FROM proj_tags "
        "WHERE program_id=? AND name=? COLLATE NOCASE", (program_id, name),
    ).fetchone()


def resolve_tag(conn: sqlite3.Connection, path: str, program_name: Optional[str] = None) -> Optional[_Resolved]:
    """Find the stored tag a Studio-style path refers to, or None.

    Accepts program-scoped names (`program_name=` or a `\\Program.Tag` prefix), module I/O tags by their real
    module name (`MyModule:0:I.Data.3`), array elements, members and bits. A real tag whose name literally contains
    `:` (an alias) wins over the module-name translation.
    """
    prog_from_path, base, rest = _split(path)
    program_name = prog_from_path or program_name
    scopes = []
    if program_name is not None:
        row = conn.execute("SELECT id FROM proj_programs WHERE id != 0 AND name=? COLLATE NOCASE",
                           (program_name,)).fetchone()
        if row is None:
            return None
        scopes.append(row[0])
    scopes.append(0)
    _, by_name = _module_maps(conn)
    candidates = [base]
    if ":" in base:
        module, _, tail = base.partition(":")
        if module.lower() in by_name:
            candidates.append("&%s:%s" % (by_name[module.lower()], tail))
    for scope in scopes:
        for name in candidates:
            row = _find_tag(conn, scope, name)
            if row is not None:
                return _Resolved(row[0], row[1], row[2], rest, row[3], row[4], row[5])
    if program_name is None:
        # Not a controller tag: accept a program tag when exactly one program has that name (ambiguity -> None).
        matches = [r for name in candidates for r in conn.execute(
            "SELECT id, program_id, name, data_type_name, tag_type, target FROM proj_tags "
            "WHERE program_id != 0 AND name=? COLLATE NOCASE", (name,))]
        if len(matches) == 1:
            row = matches[0]
            return _Resolved(row[0], row[1], row[2], rest, row[3], row[4], row[5])
    return None


def _stored_comment(conn: sqlite3.Connection, tag: _Resolved) -> Optional[str]:
    key = tag.internal_name + tag.rest
    row = conn.execute(
        "SELECT text FROM proj_tag_comments WHERE tag_id=? AND path=? COLLATE NOCASE", (tag.tag_id, key),
    ).fetchone()
    if row is None and not tag.rest:
        # A tag's own description is stored under the empty path when decoded from a real ACD.
        row = conn.execute(
            "SELECT text FROM proj_tag_comments WHERE tag_id=? AND path=''", (tag.tag_id,),
        ).fetchone()
    return row[0] if row else None


def _member_description(conn: sqlite3.Connection, data_type: str, rest: str) -> Optional[str]:
    """Description of the UDT member a `.A.B` / `[i].A` path ends at (array indices ignored)."""
    names = [t[1:] for t in _PATH_TOKEN_RE.findall(rest) if t.startswith(".")]
    if not names:
        return None
    current = data_type.split("[")[0]
    description = None
    for name in names:
        row = conn.execute(
            "SELECT m.data_type_name, m.description FROM proj_members m "
            "JOIN proj_data_types d ON d.id = m.data_type_id "
            "WHERE d.name=? COLLATE NOCASE AND m.name=? COLLATE NOCASE", (current, name),
        ).fetchone()
        if row is None:
            return None
        current, description = row[0].split("[")[0], row[1]
    return description or None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def describe(conn: sqlite3.Connection, path: str, program_name: Optional[str] = None,
             single_line: bool = False, _depth: int = 0) -> Optional[str]:
    """The description Studio 5000 shows for `path`, or None when nothing is stored.

    Order of lookup: the comment stored at exactly that address (whole tag, array element, member or bit; module
    I/O addresses use the module's real name), then the description of the data type member the path ends at,
    then -- for an alias tag -- the description of what it aliases. The raw stored text is returned (multi-line
    comments keep their line breaks unless `single_line=True`, which collapses all whitespace runs to one space).
    """
    tag = resolve_tag(conn, path, program_name)
    if tag is None:
        return None
    text = _stored_comment(conn, tag) or _member_description(conn, tag.data_type, tag.rest)
    if text:
        return _one_line(text) if single_line else text
    if tag.tag_type == "Alias" and tag.target and _depth < _MAX_ALIAS_DEPTH:
        scope_name = None
        if tag.program_id != 0:
            row = conn.execute("SELECT name FROM proj_programs WHERE id=?", (tag.program_id,)).fetchone()
            scope_name = row[0] if row else None
        by_hash, _ = _module_maps(conn)
        return describe(conn, _display(by_hash, tag.target) + tag.rest, scope_name, single_line, _depth + 1)
    return None


def operand_comments(conn: sqlite3.Connection, prefix: Optional[str] = None,
                     program_name: Optional[str] = None, single_line: bool = False) -> Dict[str, str]:
    """Every stored comment as `{operand: text}`, using real module names and Studio's `\\Program.Tag` form for
    program-scoped tags. `prefix` (case-insensitive) keeps only operands starting with it; `program_name` limits
    the result to that program's tags (omit for controller scope plus every program).

    A tag's own description is included under the bare tag name.
    """
    by_hash, _ = _module_maps(conn)
    sql = ("SELECT t.program_id, p.name, c.path, c.text FROM proj_tag_comments c "
           "JOIN proj_tags t ON t.id = c.tag_id JOIN proj_programs p ON p.id = t.program_id "
           "ORDER BY t.program_id, c.id")
    wanted = None
    if program_name is not None:
        row = conn.execute("SELECT id FROM proj_programs WHERE id != 0 AND name=? COLLATE NOCASE",
                           (program_name,)).fetchone()
        if row is None:
            raise KeyError("No program named %r" % program_name)
        wanted = row[0]
    result: Dict[str, str] = {}
    needle = prefix.lower() if prefix else None
    for program_id, program, path, text in conn.execute(sql):
        if wanted is not None and program_id != wanted:
            continue
        operand = _display(by_hash, path)
        if program_id != 0:
            operand = "\\%s.%s" % (program, operand)
        if needle is None or operand.lower().startswith(needle):
            result[operand] = _one_line(text) if single_line else text
    return result


class ModuleTag(NamedTuple):
    name: str            # as a Studio user writes it, e.g. "MyModule:0:I"
    internal_name: str   # as stored, e.g. "&6ff3b345:0:I"
    data_type: str
    tag_type: str        # "Base" for module-generated tags, "Alias" for user aliases named after the module
    target: Optional[str]


def module_names(conn: sqlite3.Connection) -> List[str]:
    return [r[0] for r in conn.execute("SELECT name FROM proj_modules ORDER BY name COLLATE NOCASE")]


def module_tags(conn: sqlite3.Connection, module: str) -> List[ModuleTag]:
    """The tags Studio generates for `module` (`Name:I`, `Name:O`, `Name:C`, `Name:<slot>:I`, ...) plus any alias
    tag named after it, in name order. Raises KeyError for an unknown module."""
    by_hash, by_name = _module_maps(conn)
    key = module.lower()
    if key not in by_name:
        raise KeyError("No module named %r" % module)
    h = by_name[key]
    real = by_hash[h]
    rows = conn.execute(
        "SELECT name, data_type_name, tag_type, target FROM proj_tags WHERE program_id=0 AND "
        "(name LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\') ORDER BY name COLLATE NOCASE",
        ("&%s:%%" % h, real.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ":%"),
    ).fetchall()
    found = [ModuleTag(_display(by_hash, n), n, dt, tt, _display(by_hash, tg) if tg else tg)
             for n, dt, tt, tg in rows]
    return sorted(found, key=lambda t: t.name.lower())


# ---- rungs -----------------------------------------------------------------------------------------------------


def _routine_row(conn: sqlite3.Connection, routine: str, program_name: Optional[str], aoi_name: Optional[str]):
    if aoi_name is None and program_name is not None and program_name.upper().startswith("AOI:"):
        aoi_name, program_name = program_name[4:], None
    if aoi_name is not None:
        rows = conn.execute(
            "SELECT r.id, r.name, r.type, 'AOI:' || a.name FROM proj_routines r JOIN proj_aois a ON a.id = r.aoi_id "
            "WHERE a.name=? COLLATE NOCASE AND r.name=? COLLATE NOCASE", (aoi_name, routine)).fetchall()
    elif program_name is not None:
        rows = conn.execute(
            "SELECT r.id, r.name, r.type, p.name FROM proj_routines r JOIN proj_programs p ON p.id = r.program_id "
            "WHERE p.name=? COLLATE NOCASE AND r.name=? COLLATE NOCASE", (program_name, routine)).fetchall()
    else:
        rows = conn.execute(
            "SELECT r.id, r.name, r.type, p.name FROM proj_routines r JOIN proj_programs p ON p.id = r.program_id "
            "WHERE r.name=? COLLATE NOCASE", (routine,)).fetchall()
    if not rows:
        raise KeyError("No routine named %r" % routine)
    if len(rows) > 1:
        raise ValueError("Routine name %r exists in several programs (%s); pass program_name="
                         % (routine, ", ".join(sorted(r[3] for r in rows))))
    return rows[0]


def rungs(conn: sqlite3.Connection, routine: str, program_name: Optional[str] = None,
          aoi_name: Optional[str] = None) -> List[rll.Rung]:
    """The rungs of one ladder routine as `Rung` objects (a `str` subclass: the rung text, plus `.rung_index`,
    `.comment`, `.instructions`). Raises KeyError for an unknown routine, ValueError when the name is ambiguous
    across programs, and ValueError for a non-ladder routine (use `st_lines()`)."""
    rid, name, kind, owner = _routine_row(conn, routine, program_name, aoi_name)
    if kind != "RLL":
        raise ValueError("Routine %r is type %s, not RLL" % (routine, kind))
    return [rll.Rung(text, idx, comment, name, owner) for idx, text, comment in conn.execute(
        "SELECT rung_index, text, comment FROM proj_rungs WHERE routine_id=? ORDER BY rung_index", (rid,))]


def st_lines(conn: sqlite3.Connection, routine: str, program_name: Optional[str] = None,
             aoi_name: Optional[str] = None) -> List[str]:
    rid, _, kind, _ = _routine_row(conn, routine, program_name, aoi_name)
    if kind != "ST":
        raise ValueError("Routine %r is type %s, not ST" % (routine, kind))
    return [r[0] for r in conn.execute("SELECT text FROM proj_st_lines WHERE routine_id=? ORDER BY line_index", (rid,))]


# ---- cross reference ------------------------------------------------------------------------------------------


class Reference(NamedTuple):
    program: str           # program name, or "AOI:<name>" for an AOI's own logic
    routine: str
    rung: int              # rung index (RLL) or line index (ST)
    instruction: str       # "XIC", "OTE", ... or "ST" for a structured-text line
    operand: str           # the operand as written on the rung
    operand_index: int     # position in the instruction (-1 for ST)
    access: str            # "read", "write" or "readwrite" (see rll.access_of)
    via_alias: Optional[str]  # alias tag name when the reference is through an alias of the queried operand


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _operand_matches(tag: str, wanted: str, include_members: bool) -> bool:
    t, w = tag.lower(), wanted.lower()
    if t == w:
        return True
    return include_members and t.startswith(w) and t[len(w)] in ".["


def xref(conn: sqlite3.Connection, operand: str, program_name: Optional[str] = None,
         include_members: bool = True, follow_aliases: bool = True) -> List[Reference]:
    """Every rung (and ST line) that uses `operand`, with the instruction type -- "who reads / writes this".

    `operand` is written as in the logic (`Motor.Run`, `MyModule:0:I.Data.3`, `Tags[2]`). With
    `include_members` (default) a query for `Motor` also finds `Motor.Run` and `Motor[1]`; a query for `Motor.Run`
    finds only that member and its sub-members. With `follow_aliases`, alias tags that point at the operand are
    searched too and flagged in `via_alias`. `program_name` limits the search to one program (`"AOI:Name"` for an
    AOI's logic). Results are in project order (program, routine, rung, operand position).
    """
    queries: List[Tuple[str, Optional[str]]] = [(operand, None)]
    if follow_aliases:
        by_hash, _ = _module_maps(conn)
        for name, target in conn.execute("SELECT name, target FROM proj_tags WHERE tag_type='Alias' AND target IS NOT NULL"):
            shown = _display(by_hash, target)
            for wanted in (operand,):
                if _operand_matches(shown, wanted, include_members) or _operand_matches(wanted, shown, False):
                    suffix = wanted[len(shown):] if wanted.lower().startswith(shown.lower()) else ""
                    queries.append((name + suffix, name))
    results: List[Reference] = []
    seen = set()
    for wanted, alias in queries:
        like = "%" + _like_escape(wanted) + "%"
        scope = ""
        args: List[object] = [like]
        if program_name is not None:
            scope = " AND owner = ? COLLATE NOCASE"
            args.append(program_name)
        rll_rows = conn.execute(
            "SELECT owner, routine, rung_index, text FROM (SELECT COALESCE(p.name, 'AOI:' || a.name) AS owner, "
            "r.name AS routine, g.rung_index, g.text, r.id AS rid FROM proj_rungs g JOIN proj_routines r ON "
            "r.id = g.routine_id LEFT JOIN proj_programs p ON p.id = r.program_id LEFT JOIN proj_aois a ON "
            "a.id = r.aoi_id) WHERE text LIKE ? ESCAPE '\\'" + scope + " ORDER BY rid, rung_index", args).fetchall()
        for owner, routine, index, text in rll_rows:
            for ins in rll.parse_instructions(text):
                for pos, op in enumerate(ins.operands):
                    for tag in rll.operand_tags(op):
                        if _operand_matches(tag, wanted, include_members):
                            ref = Reference(owner, routine, index, ins.name, op, pos,
                                            rll.access_of(ins.name, pos), alias)
                            if ref not in seen:
                                seen.add(ref)
                                results.append(ref)
        st_rows = conn.execute(
            "SELECT owner, routine, line_index, text FROM (SELECT COALESCE(p.name, 'AOI:' || a.name) AS owner, "
            "r.name AS routine, s.line_index, s.text, r.id AS rid FROM proj_st_lines s JOIN proj_routines r ON "
            "r.id = s.routine_id LEFT JOIN proj_programs p ON p.id = r.program_id LEFT JOIN proj_aois a ON "
            "a.id = r.aoi_id) WHERE text LIKE ? ESCAPE '\\'" + scope + " ORDER BY rid, line_index", args).fetchall()
        for owner, routine, index, text in st_rows:
            for tag in rll.operand_tags(text):
                if _operand_matches(tag, wanted, include_members):
                    ref = Reference(owner, routine, index, "ST", tag, -1, "read", alias)
                    if ref not in seen:
                        seen.add(ref)
                        results.append(ref)
    return results


# ---- tasks ---------------------------------------------------------------------------------------------------


class TaskInfo(NamedTuple):
    name: str
    type: str                 # CONTINUOUS, PERIODIC or EVENT
    rate: Optional[str]
    priority: str
    watchdog: str
    inhibited: bool
    programs: Tuple[str, ...]  # scheduled programs in execution order


def tasks(conn: sqlite3.Connection) -> List[TaskInfo]:
    """Controller tasks with their scheduled programs, in project order. Empty for a DB built before task
    support (it is rebuilt automatically the next time the project is opened)."""
    try:
        rows = conn.execute("SELECT id, name, type, rate, priority, watchdog, inhibit_task FROM proj_tasks "
                            "ORDER BY seq").fetchall()
    except sqlite3.OperationalError:
        return []
    result = []
    for tid, name, kind, rate, priority, watchdog, inhibit in rows:
        programs = tuple(r[0] for r in conn.execute(
            "SELECT program_name FROM proj_task_programs WHERE task_id=? ORDER BY seq", (tid,)))
        result.append(TaskInfo(name, kind, rate, priority, watchdog, str(inhibit).lower() == "true", programs))
    return result


# ---- summary -------------------------------------------------------------------------------------------------


def summary(conn: sqlite3.Connection) -> Dict[str, object]:
    """Counts and names for a first look at an unfamiliar project."""
    def count(sql: str) -> int:
        try:
            return conn.execute(sql).fetchone()[0]
        except sqlite3.OperationalError:
            return 0
    return {
        "programs": [r[0] for r in conn.execute("SELECT name FROM proj_programs WHERE id != 0 ORDER BY id")],
        "tasks": [t.name for t in tasks(conn)],
        "modules": count("SELECT COUNT(*) FROM proj_modules"),
        "controller_tags": count("SELECT COUNT(*) FROM proj_tags WHERE program_id = 0"),
        "program_tags": count("SELECT COUNT(*) FROM proj_tags WHERE program_id != 0"),
        "routines": count("SELECT COUNT(*) FROM proj_routines"),
        "rungs": count("SELECT COUNT(*) FROM proj_rungs"),
        "st_lines": count("SELECT COUNT(*) FROM proj_st_lines"),
        "data_types": count("SELECT COUNT(*) FROM proj_data_types"),
        "aois": count("SELECT COUNT(*) FROM proj_aois"),
        "comments": count("SELECT COUNT(*) FROM proj_tag_comments"),
    }

import difflib
import os
import re
import tempfile
import shutil
import xml.dom.minidom
from abc import abstractmethod
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import Dict, List, Tuple, Union

from acd.integrity import (
    FILEINFO_LENGTH,
    compute_fileinfo,
    detect_fileinfo_selector,
    expected_key_length_for_selector,
    find_fileinfo_offset,
    get_fileinfo_key,
)
from acd.l5x.export_l5x import ExportL5x
from acd.zip.unzip import Unzip
from acd.zip.write_acd import build_acd_bytes, write_acd
from acd.zip.write_dat import patch_sbregion_dat

from acd.database.acd_database import AcdDatabase
from acd.l5x.elements import (
    AOI,
    DataType,
    DumpCompsRecords,
    Member,
    Program,
    RSLogix5000Content,
    Routine,
    _AOI_ELEMENTARY_PARAM_TYPES,
    _count_array_elements,
    _escape_xml_attr,
    _multiline_xml_text,
    _validate_tag_types_resolve,
    _validate_data_type_resolves,
    _validate_aoi_parameters_resolve,
    _validate_rll_rung_syntax,
    new_member,
)


# Clean top-level API

def load_acd(path, temp_dir: str = None, verbose: bool = False) -> RSLogix5000Content:
    """Load an ACD file into a Python object model.

    Args:
        path: Path to the .ACD file.
        temp_dir: Directory for SQLite and extracted files. If omitted
            (the normal case), a directory is created under the OS temp
            location (`tempfile.mkdtemp()` -- e.g. under
            "%LOCALAPPDATA%/Temp/" on Windows, NOT next to `path`) and
            deleted again before this function returns. Pass an
            explicit `temp_dir` if you want the extracted `.Dat`/`.Idx`
            files and SQLite DB left on disk afterward for inspection --
            they are NOT cleaned up when you supply this yourself.

            This differs from the lower-level `ExportL5x` class (which
            `load_acd()` wraps): with no `temp_dir` given, `ExportL5x`
            defaults to a folder next to the source file itself
            (`<dir>/<stem>/`, e.g. `MyController.ACD` ->
            `MyController/`) and leaves it in place -- the two entry
            points intentionally behave differently (`load_acd()` favors a
            clean one-shot load; `ExportL5x` favors leaving artifacts
            around for a debugging/exploration session).
        verbose: Set True to include the ~15-20 lines of INFO/DEBUG progress
            output ("Getting records from ACD Comps file...", etc.) every
            load produces -- False (the default) drops them. WARNING and
            above (real data-quality signals -- stale/deleted records,
            unrecognized codes falling back to a guess, recovered data --
            see CLAUDE.md) are always kept either way. Note this
            reconfigures loguru's process-wide default sink, not just this
            one call -- see `ExportL5x.__post_init__` if you need finer
            control.

    Returns:
        RSLogix5000Content with a fully populated controller object tree.
        The project also carries _raw_files / _file_order / _footer_unknown
        for use by save_acd().

        There is no top-level `.routines`/`.tags` shortcut on the returned
        object -- routines and program-scope tags are nested under
        programs, controller-scope tags/UDTs/AOIs/modules are directly on
        `.controller`:

            project = load_acd("MyController.ACD")
            project.controller.name                       # controller name
            project.controller.tags                        # controller-scope tags
            for program in project.controller.programs:
                for routine in program.routines:            # NOT project.routines
                    routine.rungs                            # list[str], plain ladder text

        See RSLogix5000Content/Controller/Program/Routine/Tag's own
        docstrings (acd/l5x/elements.py) for the full shape, or README.md
        for more complete usage examples.

        Editing this object graph does NOT let you write changes back via
        save_acd() for anything except rung text (patch_rungs()) -- and
        even that requires a FileInfo.Dat signing key Studio 5000 enforces
        on open, which this library does not have. For tag/routine edits
        that need to actually open in real Studio 5000, use export_routine()
        instead (see its own docstring, and CLAUDE.md's "Native-import
        escape hatches" section) -- verified end-to-end in real Studio 5000
        for both editing an existing tag and creating a brand-new one.
    """
    cleanup = temp_dir is None
    if cleanup:
        temp_dir = tempfile.mkdtemp(prefix="acd_load_")
    exporter = None
    try:
        exporter = ExportL5x(str(path), temp_dir, verbose=verbose)
        return exporter.project
    finally:
        # The SQLite connection must be closed BEFORE rmtree, or the open
        # acd.db file keeps the temp directory locked on Windows -- rmtree
        # then silently fails (ignore_errors=True swallows the
        # PermissionError) and the "auto-deleted" directory is left behind
        # on disk forever, not just until some later cleanup. Found via a
        # real user report ("does the temp folder stay active until
        # reboot?") after directly confirming the directory survived a
        # completed load_acd() call. Safe to close here: .project/
        # .controller are lazily built and cached on first access (see
        # ExportL5x.project/.controller), so the object graph returned
        # above is already fully materialized in plain Python objects with
        # no further dependency on the connection.
        if exporter is not None:
            exporter.close()
        if cleanup:
            shutil.rmtree(temp_dir, ignore_errors=True)


def save_acd(project: RSLogix5000Content, output_path) -> None:
    """Write a project object model back to an ACD file.

    The project must have been loaded via load_acd() or ExportL5x so that
    it carries _raw_files, _file_order, and _footer_unknown.

    If the project has had `acd.integrity.set_fileinfo_key(project, key)`
    called on it, the container's `FileInfo.Dat` is recomputed here so
    that the Logix Designer SDK accepts the file. The algorithm is
    auto-selected by key length (32 bytes = modern Studio, 126 bytes =
    older Studio); the key length must match the source ACD's
    FileInfo.Dat selector or a ValueError is raised.

    Without a registered key, the container is written as-is (suitable
    for byte-equal round-trips, but the SDK will reject any output
    where covered streams were modified).

    Args:
        project: Project loaded by load_acd().
        output_path: Destination .ACD file path.

    Raises:
        ValueError: if a key is registered whose length doesn't match
            the source ACD's FileInfo.Dat selector.
    """
    container = build_acd_bytes(
        files=project._raw_files,
        file_order=project._file_order,
        footer_unknown=project._footer_unknown,
    )

    key = get_fileinfo_key(project)
    if key is not None:
        fi_offset = find_fileinfo_offset(container)
        source_selector = detect_fileinfo_selector(container, fi_offset)
        expected_key_len = expected_key_length_for_selector(source_selector)
        if len(key) != expected_key_len:
            raise ValueError(
                f"ACD's FileInfo.Dat uses selector {source_selector:#06x} "
                f"requiring a {expected_key_len}-byte key; the registered "
                f"key is {len(key)} bytes. Register the correct key for "
                f"this ACD's Studio version."
            )
        new_fi = compute_fileinfo(container, fi_offset, key=key)
        container = (
            container[:fi_offset]
            + new_fi
            + container[fi_offset + FILEINFO_LENGTH:]
        )

    Path(output_path).write_bytes(container)


def patch_rungs(project: RSLogix5000Content, changes: dict) -> None:
    """Patch rung text in a loaded project's SbRegion.Dat in-place.

    Call this before save_acd() to modify ladder rung logic.

    Args:
        project: Project loaded by load_acd().
        changes: Mapping of {rung_object_id: new_rung_text}.

            rung_object_id — the integer object_id for the rung.  Available
            as routine._rung_ids[i] for the i-th rung in a Routine.

            new_rung_text — the new rung text with plain tag names (not
            @HEX@ placeholders).  Tag names are resolved back to object_id
            placeholders automatically using project._id_to_name.

    Example:
        project = load_acd("project.ACD")
        routine = project.controller.programs[0].routines[0]
        changes = {routine._rung_ids[0]: "XIC(MyTag)OTE(OutputTag);"}
        patch_rungs(project, changes)
        save_acd(project, "modified.ACD")
    """
    project._raw_files["SbRegion.Dat"] = patch_sbregion_dat(
        project._raw_files["SbRegion.Dat"],
        changes,
        project._id_to_name,
    )


_IO_ADDRESS_RE = re.compile(
    r"\b[A-Za-z_][A-Za-z0-9_]*"                          # module/tag base name
    r"(?::\d+)?"                                          # optional :slot (rack/chassis addressing)
    r":[A-Za-z]\w*"                                       # :Type (I, O, C, ...)
    r"(?:\.[A-Za-z_]\w*|\.\d+|\[\d+(?:,\d+)*\])*"         # .Member / .bit / [index,...] chain
)


def find_io_addresses(text: str) -> List[str]:
    """Extract every I/O-style tag address referenced in one rung/ST-line of
    text, e.g. "IO024:I.Data[0].13", "Remote_Rack1:3:I.Pt13.Data",
    "Local:10:I.Data.11", "MyVFD:I.DriveStatus_Active" -- in
    left-to-right order, duplicates included.

    A real I/O address always contains a ":" (reserved by Rockwell's own
    tag-naming rules for module addressing), so this never matches a plain
    UDT member path like "MyMotor.VFD.Running" -- no false-positive
    collisions with ordinary tag/member references.

    Use this instead of writing a new regex for this address shape --
    hand-rolled versions are easy to get subtly wrong (unbalanced brackets,
    dropping the trailing bit/array suffix, multi-dimensional indices).
    """
    if not text:
        return []
    return _IO_ADDRESS_RE.findall(text)


def io_addresses_by_routine(project: RSLogix5000Content) -> Dict[Tuple[str, str], List[str]]:
    """Map every routine in the project to the full, ordered list of I/O
    addresses (see find_io_addresses()) referenced anywhere in its rungs
    (RLL) or lines (ST) -- duplicates included, in source order.

    Keyed by (program_name, routine_name); AOI logic routines are keyed by
    (f"AOI:{aoi.name}", routine_name) since they don't belong to a Program.

    This is a rung/line-count-independent "signature" of a routine's I/O
    wiring -- use it (or diff_io_addresses(), below) instead of zipping two
    routines' rungs by index to compare I/O references: that breaks with an
    IndexError as soon as the two routines have a different rung count,
    which is common even between two saves of what is otherwise "the same"
    routine.
    """
    def _addrs(routine: Routine) -> List[str]:
        addrs: List[str] = []
        for text in routine.rungs or []:
            addrs.extend(find_io_addresses(text))
        for text in routine._st_lines or []:
            addrs.extend(find_io_addresses(text))
        return addrs

    result: Dict[Tuple[str, str], List[str]] = {}
    for program in project.controller.programs:
        for routine in program.routines:
            result[(program.name, routine.name)] = _addrs(routine)
    for aoi in project.controller.aois:
        for routine in aoi.routines:
            result[(f"AOI:{aoi.name}", routine.name)] = _addrs(routine)
    return result


def diff_io_addresses(
    project_a: RSLogix5000Content, project_b: RSLogix5000Content
) -> Dict[Tuple[str, str], Dict[str, List[str]]]:
    """Compare ONLY I/O address usage between two projects -- for a general
    "what changed between these two projects" comparison (routines, tags,
    data types, modules, AOIs), use diff_project() instead. Do not reach for
    this function by default just because it has "diff" in the name; it
    reports nothing about non-I/O tag values, rung logic, descriptions, etc.

    Compares two projects (e.g. two saves/versions of the same controller)
    routine by routine, without assuming the two routines' rungs/lines line
    up by index -- the naive "zip rung i of A with rung i of B" approach
    breaks (IndexError) the moment a routine gained or lost a rung between
    the two saves, even when the actual I/O wiring is unchanged.

    Returns one entry per (program_name, routine_name) key (see
    io_addresses_by_routine()) that differs between the two projects --
    routines with identical I/O address usage are omitted entirely. Each
    entry is {"removed": [...], "added": [...], "common": [...]}: "removed"
    are addresses used in project_a but not project_b, "added" the reverse,
    both order-insensitive with duplicates collapsed. A routine present in
    only one project still gets an entry, with every one of its addresses
    reported as fully added or fully removed.
    """
    a = io_addresses_by_routine(project_a)
    b = io_addresses_by_routine(project_b)
    diff: Dict[Tuple[str, str], Dict[str, List[str]]] = {}
    for key in sorted(set(a) | set(b)):
        set_a, set_b = set(a.get(key, [])), set(b.get(key, []))
        if set_a == set_b:
            continue
        diff[key] = {
            "removed": sorted(set_a - set_b),
            "added": sorted(set_b - set_a),
            "common": sorted(set_a & set_b),
        }
    return diff


def _routine_lines(routine: Routine) -> List[str]:
    return routine.rungs if routine.type == "RLL" else routine._st_lines


def _all_routines(project: RSLogix5000Content) -> Dict[Tuple[str, str], Routine]:
    result: Dict[Tuple[str, str], Routine] = {}
    for program in project.controller.programs:
        for routine in program.routines:
            result[(program.name, routine.name)] = routine
    for aoi in project.controller.aois:
        for routine in aoi.routines:
            result[(f"AOI:{aoi.name}", routine.name)] = routine
    return result


def get_project_summary(project: RSLogix5000Content) -> dict:
    """A compact, names-and-counts-only summary of a whole project --
    intended as the FIRST thing a caller asks for (e.g. an MCP tool's
    "load this project" response), before drilling into any specific
    routine/tag/UDT with a separate, narrower call. Deliberately never
    includes routine content, tag values, or UDT member lists -- a project
    with thousands of tags/hundreds of routines would blow a caller's
    context budget if a "what's in this project" call returned everything
    up front instead of just enough to know what's there and ask for more.

    Returns: controller_name, program names, task names, data_type/aoi/
    module names, controller_tag_count, per-program tag counts (dict keyed
    by program name), and total routine_count (across all programs, not
    including AOI logic routines -- see _all_routines() if those matter for
    your use case).
    """
    ctrl = project.controller
    return {
        "controller_name": ctrl.name,
        "programs": [p.name for p in ctrl.programs],
        "tasks": [t.name for t in ctrl.tasks],
        "data_types": [dt.name for dt in ctrl.data_types],
        "aois": [a.name for a in ctrl.aois],
        "modules": [m.name for m in ctrl.modules],
        "controller_tag_count": len(ctrl.tags),
        "program_tag_counts": {p.name: len(p.tags) for p in ctrl.programs},
        "routine_count": sum(len(p.routines) for p in ctrl.programs),
    }


def list_routines(project: RSLogix5000Content, program_name: str = None) -> List[dict]:
    """Name/type/line-count for every routine, WITHOUT rung/line content --
    pass one of these names to get_routine() for that routine's actual
    logic. The lazy-loading counterpart to get_routine(): use this to see
    what routines exist before fetching any one of them in full.

    program_name: filter to one program (or "AOI:<name>" for an AOI's own
    logic routines, matching _all_routines()'s own keying) -- omit for
    every routine project-wide.

    "line_count" is len(.rungs) for RLL or len(._st_lines) for ST (see
    _routine_lines()) -- FBD/SFC routines currently always report 0 (their
    content isn't decoded by this library at all yet, see CLAUDE.md).
    """
    result = []
    for (prog, name), routine in _all_routines(project).items():
        if program_name is not None and prog != program_name:
            continue
        result.append({
            "program": prog,
            "routine": name,
            "type": routine.type,
            "line_count": len(_routine_lines(routine) or []),
        })
    return result


def list_tags(project: RSLogix5000Content, program_name: str = None) -> List[dict]:
    """Name/data_type/dimensions/description for tags in one scope, WITHOUT
    the decoded value -- a UDT array tag's value can be large enough on its
    own to blow a caller's context budget, so it's never included here; use
    get_tag_value() for one specific tag's value, only when actually
    needed. The lazy-loading counterpart to get_tag_value(), same relationship
    list_routines() has to get_routine().

    program_name=None (default) lists controller-scope tags; pass a program
    name for that program's tags instead -- same single-scope-at-a-time
    convention as tag_exists()/get_tag_value() use. I/O tags, alias-target
    hex placeholders, and other tags Tag._l5x_exclude already treats as not
    "real" (never emitted as a standalone <Tag> in a full project export
    either) are excluded -- use find_io_addresses()/io_addresses_by_routine()
    for I/O addressing instead.

    Raises KeyError if program_name doesn't match any program.
    """
    if program_name is None:
        tags = project.controller.tags
    else:
        program = next((p for p in project.controller.programs if p.name == program_name), None)
        if program is None:
            raise KeyError(f"No program named {program_name!r}")
        tags = program.tags
    return [
        {
            "name": t.name,
            "data_type": t.data_type,
            "dimensions": t.dimensions,
            "description": t.description,
        }
        for t in tags
        if not t._l5x_exclude
    ]


def get_routine(project: RSLogix5000Content, routine_name: str, program_name: str = None) -> Routine:
    """Look up a single Routine by name, instead of hand-writing the nested
    program -> routine double-lookup
    (`next(r for p in project.controller.programs for r in p.routines if r.name == ...)`)
    every time -- this shows up in almost every script that reads/edits one
    specific routine.

    A routine name is only unique WITHIN a program -- many real projects
    have a routine named "Main" (or similar) in several different programs.
    This isn't a hypothetical: an early verification pass in this library's
    own development compared two projects' "Main" routines without scoping
    by program and silently diffed the wrong pair. If `program_name` is
    omitted and more than one program has a routine with this name, raises
    ValueError listing every matching program rather than silently returning
    an arbitrary one.

    AOI logic routines are looked up the same way `io_addresses_by_routine()`
    keys them: pass `program_name=f"AOI:{aoi_name}"`.

    Raises KeyError if no routine with this name exists (in the given
    program, if one was specified).
    """
    routines = _all_routines(project)
    if program_name is not None:
        try:
            return routines[(program_name, routine_name)]
        except KeyError:
            raise KeyError(f"No routine {routine_name!r} in program {program_name!r}")
    matches = [(p, r) for (p, rn), r in routines.items() if rn == routine_name]
    if not matches:
        raise KeyError(f"No routine named {routine_name!r} in any program")
    if len(matches) > 1:
        programs = [p for p, _ in matches]
        raise ValueError(
            f"Routine name {routine_name!r} is ambiguous -- found in programs {programs}; "
            "pass program_name= to disambiguate"
        )
    return matches[0][1]


def tag_exists(project: RSLogix5000Content, name: str, program_name: str = None) -> bool:
    """Check whether a tag named `name` already exists in a given scope --
    a quick pre-creation collision check, instead of hand-writing
    `any(t.name == name for t in ctrl.tags)` (or the program-scope
    equivalent) every time before adding a new tag.

    `program_name=None` (default) checks controller scope. Pass a program
    name to check that program's own tags instead. Deliberately checks ONE
    scope at a time, not both: program-scope and controller-scope tags
    don't collide with each other in Logix (a program-scope tag shadows a
    same-named controller tag only within that one program), so "does this
    name already exist" only makes sense relative to the specific scope
    you're about to create the new tag in.

    Raises KeyError if `program_name` doesn't match any program.
    """
    if program_name is None:
        return any(t.name == name for t in project.controller.tags)
    for program in project.controller.programs:
        if program.name == program_name:
            return any(t.name == name for t in program.tags)
    raise KeyError(f"No program named {program_name!r}")


def find_tag_references(
    project: RSLogix5000Content, name: str, regex: bool = False, include_text: bool = True
) -> Union[List[Tuple[str, str, int, str]], List[Tuple[str, str, int]]]:
    """Find every place a tag/member name is referenced in rung (RLL) or
    line (ST) text, project-wide -- instead of hand-writing the nested
    programs -> routines -> rungs substring scan every time you need to
    check whether a name is already used somewhere before reusing or
    repurposing it.

    Returns a list of (program_name, routine_name, line_index, text) tuples,
    in project iteration order. `line_index` is 0-based, matching
    `Routine.rungs`' own indexing for RLL routines (and `Routine._rung_comments`'
    keys) or `Routine._st_lines`' indexing for ST routines. AOI logic
    routines are keyed like `io_addresses_by_routine()`: `program_name` is
    `f"AOI:{aoi_name}"`.

    By default `name` is matched as a whole token with word boundaries on
    both sides -- searching for "MyTag" will NOT match inside "MyTag2" or
    ".MyTag_Old". Pass `regex=True` to supply your own pattern instead (e.g.
    a family of names, or an address suffix like `r"\\.MemberName\\b"`) --
    `name` is then used as a raw `re` pattern, not escaped.

    Pass `include_text=False` for an exploratory "how many, where" pass
    (e.g. a broad substring/regex search across a whole project) where the
    caller only needs a count or a list of locations to decide where to look
    closer, not the full line text of every hit -- returns
    (program_name, routine_name, line_index) 3-tuples instead of the default
    4-tuples, so a broad hit doesn't come with full rung/ST text the caller
    was about to discard anyway. Added after a real report: a broad search
    (e.g. "horn") across a large project returned full text for every match
    when only a location list was actually needed for that first pass.
    """
    pattern = name if regex else r"\b" + re.escape(name) + r"\b"
    compiled = re.compile(pattern)
    results: List[tuple] = []
    for (program_name, routine_name), routine in _all_routines(project).items():
        for i, text in enumerate(_routine_lines(routine) or []):
            if text and compiled.search(text):
                if include_text:
                    results.append((program_name, routine_name, i, text))
                else:
                    results.append((program_name, routine_name, i))
    return results


def replace_rung_safe(routine: Routine, index: int, expected_old: str, new_text: str) -> None:
    """Replace `routine.rungs[index]`, but only if its current text still
    exactly matches `expected_old` -- guards against silently clobbering a
    rung that changed (e.g. was hand-edited in Studio 5000) since you last
    read it. This is good practice before any edit to existing rung text,
    but hand-writing `assert routine.rungs[index] == expected_old, "..."`
    every time gives a useless failure message (you have to go add the
    diff yourself to see what actually changed).

    Raises ValueError, with both the expected and actual text shown, if
    they don't match. Does not touch `routine.rungs` at all in that case.

    For an RLL routine, `new_text` is also checked with
    `_validate_rll_rung_syntax()` (unbalanced brackets, a one-member
    `"[...]"` branch group) before being applied -- raises `ValueError`
    instead of accepting obviously-malformed rung text that would only be
    caught later by a real Studio 5000 import. Runs AFTER the
    expected-text match check, so a mismatch is always reported as a
    mismatch, never masked by a syntax error in `new_text`.

    Raises `ValueError` if `routine.type != "RLL"` -- an ST routine's real
    source lives in `._st_lines` (see `replace_st_line_safe()`), not
    `.rungs`; use that instead.
    """
    if routine.type != "RLL":
        raise ValueError(
            f"replace_rung_safe() only applies to an RLL routine (routine "
            f"{routine.name!r} has type {routine.type!r}) -- an ST routine's source "
            f"lives in ._st_lines, not .rungs; use replace_st_line_safe() instead."
        )
    actual = routine.rungs[index]
    if actual != expected_old:
        raise ValueError(
            f"Rung {index} of routine {routine.name!r} doesn't match the expected text -- "
            "it may have changed since you last read it.\n"
            f"  expected: {expected_old!r}\n"
            f"  actual:   {actual!r}"
        )
    _validate_rll_rung_syntax(new_text)
    routine.rungs[index] = new_text


def replace_st_line_safe(routine: Routine, index: int, expected_old: str, new_text: str) -> None:
    """Replace `routine._st_lines[index]`, but only if its current text
    still exactly matches `expected_old` -- the ST counterpart to
    `replace_rung_safe()`, same optimistic-concurrency rationale.

    Raises ValueError, with both the expected and actual text shown, if
    they don't match. Does not touch `routine._st_lines` at all in that
    case.

    Raises `ValueError` if `routine.type != "ST"` -- an RLL routine's real
    source lives in `.rungs`, not `._st_lines`; use `replace_rung_safe()`
    instead.
    """
    if routine.type != "ST":
        raise ValueError(
            f"replace_st_line_safe() only applies to an ST routine (routine "
            f"{routine.name!r} has type {routine.type!r}) -- an RLL routine's source "
            f"lives in .rungs, not ._st_lines; use replace_rung_safe() instead."
        )
    actual = routine._st_lines[index]
    if actual != expected_old:
        raise ValueError(
            f"Line {index} of routine {routine.name!r} doesn't match the expected text -- "
            "it may have changed since you last read it.\n"
            f"  expected: {expected_old!r}\n"
            f"  actual:   {actual!r}"
        )
    routine._st_lines[index] = new_text


def diff_lines(old: List[str], new: List[str]) -> List[dict]:
    """Align two plain line lists with difflib.SequenceMatcher and return
    structured opcodes -- the same alignment primitive diff_routine() uses
    internally, exposed directly for when you already have two line lists
    in hand (e.g. verifying your own in-memory edit to `routine.rungs` or
    `routine._st_lines` before calling export_routine(), rather than
    comparing two separately-loaded Routine objects).

    Do NOT hand-roll `for i, (a, b) in enumerate(zip(old, new)): ...` (or
    equivalent) to check "did my edit do what I expected" -- a single
    inserted/deleted line anywhere before the end shifts every later
    line's index, making an otherwise-untouched tail look like a wall of
    unrelated changes. This is exactly diff_routine()'s own rationale,
    just for two plain lists instead of two Routine objects.

    Returns a list of {"op": "replace"/"delete"/"insert", "old": [...],
    "new": [...]} blocks, in order, empty if `old == new` -- e.g. to assert
    an edit was insert-only: `assert all(c["op"] == "insert" for c in
    diff_lines(old, new))`.
    """
    if old == new:
        return []
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    return [
        {"op": tag, "old": old[i1:i2], "new": new[j1:j2]}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
    ]


def diff_routine(routine_a: Routine, routine_b: Routine) -> dict:
    """Compare two Routine objects directly -- e.g. "the same" routine
    fetched from two different projects/saves, when you already have both
    Routine objects in hand and don't need diff_project()'s whole-project
    scan.

    Do NOT manually zip/print routine_a.rungs and routine_b.rungs side by
    side (or by ST-line index) and eyeball the difference: two rungs at the
    same index are NOT necessarily "the same rung" -- a single rung deleted
    or inserted anywhere in one routine shifts every later rung's index,
    making an otherwise-identical tail look completely different in a naive
    side-by-side printout even though nothing actually changed there. This
    function aligns the two routines' rungs (RLL) or lines (ST) with
    difflib.SequenceMatcher instead (the same approach diff_project()'s
    "routines" section uses internally), so an inserted/deleted/edited rung
    shows up as exactly that -- one small op -- with everything else
    correctly recognized as unchanged regardless of where it shifted to.

    Returns {"status": "unchanged"/"changed", "changes": [...]}: "changes"
    is a list of {"op": "replace"/"delete"/"insert", "old": [...], "new":
    [...]} blocks, empty (status "unchanged") if the two routines' rungs/
    lines are identical.
    """
    lines_a, lines_b = _routine_lines(routine_a) or [], _routine_lines(routine_b) or []
    changes = diff_lines(lines_a, lines_b)
    return {"status": "changed" if changes else "unchanged", "changes": changes}


def _diff_routines(project_a: RSLogix5000Content, project_b: RSLogix5000Content) -> dict:
    routines_a = _all_routines(project_a)
    routines_b = _all_routines(project_b)
    diff = {}
    for key in sorted(set(routines_a) | set(routines_b)):
        ra, rb = routines_a.get(key), routines_b.get(key)
        if ra is None:
            diff[key] = {"status": "added", "lines": _routine_lines(rb) or []}
            continue
        if rb is None:
            diff[key] = {"status": "removed", "lines": _routine_lines(ra) or []}
            continue
        result = diff_routine(ra, rb)
        if result["status"] == "unchanged":
            continue
        diff[key] = result
    return diff


_MAX_VALUE_REPR = 200  # chars before a tag value diff switches to a summary


def _summarize_value_diff(old, new) -> dict:
    """Compact old/new representation for a tag's "value" diff.

    Small/scalar values are reported in full ({"old": ..., "new": ...}).
    Large containers -- typically a UDT array tag's decoded initial value,
    a list of per-element dicts -- are summarized instead of embedded in
    full: dumping every element's full old/new value produces an unreadable,
    multi-megabyte wall of output on a real project (observed: 1601 changed
    tags in one real comparison, many holding full UDT-array values), which
    defeats the purpose of a diff meant to be read directly.
    """
    old_repr, new_repr = repr(old), repr(new)
    if len(old_repr) <= _MAX_VALUE_REPR and len(new_repr) <= _MAX_VALUE_REPR:
        return {"old": old, "new": new}
    if isinstance(old, list) and isinstance(new, list):
        n = min(len(old), len(new))
        differing = [i for i in range(n) if old[i] != new[i]]
        return {
            "summary": f"list[{len(old)}] vs list[{len(new)}]: "
            f"{len(differing)} of {n} common elements differ",
            "differing_indices": differing[:10],
        }
    if isinstance(old, dict) and isinstance(new, dict):
        keys = set(old) | set(new)
        differing = sorted(k for k in keys if old.get(k) != new.get(k))
        return {
            "summary": f"dict with {len(keys)} keys: {len(differing)} differ",
            "differing_keys": differing[:10],
        }
    return {"summary": f"value too large to display ({len(old_repr)} / {len(new_repr)} chars)"}


def _validate_message_tags(tags) -> None:
    """Raise if an exported MESSAGE tag would be rejected by Studio: one whose
    MSG configuration couldn't be decoded (so no <Data Format="Message"> is
    written) but that carries a Description. Studio keeps the project's own
    configuration for a bare MESSAGE <Tag>, but a differing Description makes
    it treat the element as an edit and demands a complete configuration
    ("MSG configuration incomplete because no tag is specified")."""
    for t in tags:
        if (t.data_type or "").upper() == "MESSAGE" and t.description and not t._message_params:
            raise ValueError(
                f"MESSAGE tag {t.name!r} has a description but its MSG configuration could not be "
                f"read from the project (an unsupported message type, comm type or element "
                f"reference), so the export has no <Data Format=\"Message\"> and Studio would "
                f"reject the import. Remove the description, or edit this tag in Studio."
            )


def _all_tags(project: RSLogix5000Content) -> dict:
    result = {}
    for tag in project.controller.tags:
        result[("", tag.name)] = tag
    for program in project.controller.programs:
        for tag in program.tags:
            result[(program.name, tag.name)] = tag
    return result


def get_tag_value(project: RSLogix5000Content, tag_name: str, program_name: str = None,
                   offset: int = 0, limit: Union[int, None] = 50) -> dict:
    """Fetch one tag's current decoded value, paginating it if it's a large
    array instead of returning it in full -- a single UDT array tag (e.g. a
    real project's 200-element struct array) can be large enough on its own
    to blow a caller's context budget even though it's "just one tag". The
    lazy-loading counterpart to list_tags(): list first (name/type/
    dimensions only), then fetch a specific tag's value only when actually
    needed, and only as much of it as needed.

    program_name=None (default) looks up a controller-scope tag; pass a
    program name for a program-scope tag instead -- same single-scope-at-a-
    time convention as tag_exists()/list_tags().

    A scalar value (int/float/a scalar struct's dict) is always returned in
    full -- pagination only applies to a top-level array value (a list),
    which is where real projects have shown multi-hundred-element blowups
    (see diff_project()'s _summarize_value_diff, same rationale applied here
    to one value instead of an old/new pair). Returns "total_elements"/
    "offset"/"returned" alongside "value" for an array so a caller knows
    whether there's more to fetch with a larger offset.

    THE DEFAULT limit=50 IS NOT A DECODER CAP: an array longer than 50 comes
    back as its first 50 elements only (a real report read this as "elements
    past index 49 are unreadable"). When the page is incomplete the result
    also has "truncated": True and "next_offset" (pass it as offset= for the
    next page); pass limit=None for every element at once.

    A MESSAGE tag has no readable runtime value: the file stores a descriptor,
    not the runtime struct (ERR, EXERR, REQ_LEN, DN_LEN, Flags/EN/DN/ER are not
    saved, even from a project saved online). "value" is None and
    "message_parameters" holds the offline MSG configuration instead.

    Raises KeyError if no tag by that name exists in the given scope; the message names the other scopes (programs)
    that do have a tag of that name, since a program-scope tag is invisible without `program_name`.
    """
    tag = _all_tags(project).get((program_name or "", tag_name))
    if tag is None:
        elsewhere = sorted({prog for (prog, name) in _all_tags(project) if name == tag_name and prog != (program_name or "")})
        hint = ""
        if elsewhere:
            where = ", ".join(repr(p) if p else "controller" for p in elsewhere)
            hint = f" (a tag with that name exists in: {where}; pass program_name= for a program scope)"
        raise KeyError(f"No tag {tag_name!r} in scope {program_name or 'controller'!r}{hint}")
    base = {"name": tag.name, "data_type": tag.data_type, "dimensions": tag.dimensions}
    if (tag.data_type or "").upper() == "MESSAGE":
        # A MESSAGE tag's stored value is a descriptor (it starts with the tag's own
        # name, then compiled path bytes), not the runtime MESSAGE struct, so ERR,
        # EXERR, REQ_LEN, DN_LEN, Flags/EN/DN/ER... are NOT in the file and decoding
        # the descriptor with the struct layout only produced zeros (a real report:
        # all zeros while the live Monitor Tags showed REQ_LEN 12, DN 1). Return the
        # offline configuration instead and say so, rather than numbers nobody
        # should trust.
        base["value"] = None
        base["message_parameters"] = dict(tag._message_params) if tag._message_params else None
        base["note"] = (
            "MESSAGE runtime members (ERR, EXERR, REQ_LEN, DN_LEN, Flags, EN, DN, ER, ST, TO) "
            "are not stored in the project file, so there is no value to read. "
            "message_parameters is the offline MSG configuration (None if unreadable)."
        )
        return base
    value = tag._initial_value
    if isinstance(value, list):
        total = len(value)
        base["total_elements"] = total
        base["offset"] = offset
        page = value[offset:] if limit is None else value[offset:offset + limit]
        base["returned"] = len(page)
        base["value"] = page
        if offset + len(page) < total:
            base["truncated"] = True
            base["next_offset"] = offset + len(page)
    else:
        base["value"] = value
    return base


def _diff_tags(project_a: RSLogix5000Content, project_b: RSLogix5000Content) -> dict:
    tags_a, tags_b = _all_tags(project_a), _all_tags(project_b)
    diff = {}
    for key in sorted(set(tags_a) | set(tags_b)):
        ta, tb = tags_a.get(key), tags_b.get(key)
        if ta is None or tb is None:
            diff[key] = {"status": "added" if ta is None else "removed"}
            continue
        changed = {}
        if ta.data_type != tb.data_type:
            changed["data_type"] = {"old": ta.data_type, "new": tb.data_type}
        if ta.description != tb.description:
            changed["description"] = {"old": ta.description, "new": tb.description}
        if ta._initial_value != tb._initial_value:
            changed["value"] = _summarize_value_diff(ta._initial_value, tb._initial_value)
        if changed:
            diff[key] = {"status": "changed", "changed": changed}
    return diff


def _diff_names(objs_a, objs_b) -> Union[dict, None]:
    names_a = {o.name for o in objs_a}
    names_b = {o.name for o in objs_b}
    if names_a == names_b:
        return None
    return {"added": sorted(names_b - names_a), "removed": sorted(names_a - names_b)}


def diff_project(project_a: RSLogix5000Content, project_b: RSLogix5000Content) -> dict:
    """General-purpose structural diff between two projects (e.g. two saves,
    or two related variants of the same controller) -- routines, tags, data
    types, modules, and AOIs. Use this for a broad/generic "what changed"
    comparison; use diff_io_addresses() only when specifically asked about
    I/O address wiring, or diff_routine() if you already have two specific
    Routine objects in hand and don't need a whole-project scan.

    Returns a dict with up to five keys, each populated only where something
    actually differs (an empty dict means no differences found at all):

      "routines": {(program_name, routine_name): {...}, ...}
          "status": "added"/"removed"/"changed".
          "added"/"removed" entries include the routine's full rungs/ST
          lines under "lines". "changed" entries include "changes": a list
          of {"op": "replace"/"delete"/"insert", "old": [...], "new": [...]}
          blocks from aligning the two routines' rung/line lists with
          difflib.SequenceMatcher -- NOT a naive index-by-index zip, so a
          routine with a different rung count between the two projects
          (routine) diffs correctly instead of raising IndexError. AOI
          logic routines are keyed as ("AOI:<name>", routine_name).

      "tags": {(program_name_or_"", tag_name): {...}, ...}
          "" as the first key element means controller-scope. "status":
          "added"/"removed"/"changed", where "changed" includes a
          "changed" dict naming which of data_type/description/value
          differ. data_type/description are always {"old": ..., "new": ...}
          in full; "value" is too for a small/scalar value, but a large
          container (typically a UDT array tag's decoded value -- a list of
          per-element dicts) is instead summarized as {"summary": "...",
          "differing_indices"/"differing_keys": [...] (first 10)} --
          dumping every element's full old/new value in full for every
          changed tag is not readable and can produce a multi-megabyte
          result on a real project (observed: 1601 changed tags in one real
          comparison). Check for a "summary" key vs "old"/"new" keys to tell
          which shape a given "value" entry is.

      "data_types" / "modules" / "aois": {"added": [...], "removed": [...]}
          Presence-only (by name) -- this does NOT diff UDT member
          layout, module connection/RPI details, or AOI parameters; for
          that, compare the relevant objects directly (e.g.
          project.controller.data_types) or render both to L5X and diff
          the XML.
    """
    diff = {}
    routines = _diff_routines(project_a, project_b)
    if routines:
        diff["routines"] = routines
    tags = _diff_tags(project_a, project_b)
    if tags:
        diff["tags"] = tags
    data_types = _diff_names(project_a.controller.data_types, project_b.controller.data_types)
    if data_types:
        diff["data_types"] = data_types
    modules = _diff_names(project_a.controller.modules, project_b.controller.modules)
    if modules:
        diff["modules"] = modules
    aois = _diff_names(project_a.controller.aois, project_b.controller.aois)
    if aois:
        diff["aois"] = aois
    return diff


def _inject_use_attr(xml_str: str, element_name: str, use_value: str) -> str:
    """Insert Use="value" as the first attribute of <element_name ...>.

    e.g. _inject_use_attr('<Tag Name="Foo">...', 'Tag', 'Context')
      -> '<Tag Use="Context" Name="Foo">...'
    """
    marker = f"<{element_name} "
    idx = xml_str.index(marker)
    insert_at = idx + len(marker)
    return xml_str[:insert_at] + f'Use="{use_value}" ' + xml_str[insert_at:]


def _inject_aoi_dependencies_xml(aoi_xml: str, data_types: List[DataType], aois: List[AOI]) -> str:
    """Insert a `<Dependencies>` block just before `</AddOnInstructionDefinition>`,
    listing `data_types`/`aois` as `<Dependency Type="DataType"/"AddOnInstructionDefinition"
    Name="..."/>` entries.

    Verified this element is real, not a guess: a real, Rockwell-authored AOI
    export (`AOI_SNTP_QUERY`) carries a `<Dependencies>` child on EVERY
    `<AddOnInstructionDefinition>` in the file, including ones present only
    as Context dependencies, not just the Target -- e.g. `AOI_TIME_ADD`
    (itself only a dependency of the real target) has its own `<Dependencies>`
    listing `DateTime`. This function only ever gets called for the TARGET
    AOI, though (see `export_aoi()`) -- a context AOI's own `<Dependencies>`
    isn't rendered, since `AOI.to_xml()` has no data for it without this same
    externally-computed closure, and Studio very likely doesn't need a
    Context-only AOI's own transitive dependencies spelled out (nothing here
    has been tested against a real import either way).

    Best-effort, not exact: `data_types`/`aois` here is the FULL resolved
    closure already computed for the wrapper's own `<DataTypes Use="Context">`/
    `<AddOnInstructionDefinitions Use="Context">` sections -- not precisely
    limited to this ONE AOI's own DIRECT dependencies the way Rockwell's own
    export is (`_resolve_type_closure()` doesn't track per-node direct edges
    at that granularity). Listing a few transitively-reachable names that
    Rockwell's own export wouldn't have is judged a safer failure mode than
    omitting a real one.
    """
    if not data_types and not aois:
        return aoi_xml
    deps_xml = "".join(
        f'<Dependency Type="DataType" Name="{_escape_xml_attr(dt.name)}"/>\n' for dt in data_types
    )
    deps_xml += "".join(
        f'<Dependency Type="AddOnInstructionDefinition" Name="{_escape_xml_attr(a.name)}"/>\n'
        for a in aois
    )
    block = f'<Dependencies>\n{deps_xml}</Dependencies>\n'
    idx = aoi_xml.rindex("</AddOnInstructionDefinition>")
    return aoi_xml[:idx] + block + aoi_xml[idx:]


_TAG_TOKEN_RE = None  # compiled lazily to avoid importing re at module load if unused


def _referenced_tag_names(rung_texts) -> set:
    """Extract candidate tag-name tokens referenced in rung text.

    A simple identifier scan, not a real ladder-logic parser: it grabs every
    identifier-like token (letters/digits/underscore) and lets the caller
    intersect against the project's actual known tag names -- instruction
    mnemonics (XIC, OTE, TON, ...) are harmless false positives here since
    they simply won't match any real tag name afterward.

    A token immediately followed by "(" (optionally with whitespace) is
    excluded: in RLL syntax this position is always an instruction, AOI, or
    JSR mnemonic being invoked, never a bare tag operand (a real tag
    reference is either standalone or followed by "[...]"/"."). Found via a
    real project where a genuine tag happened to share its name with the
    AFI (Always False Instruction) mnemonic -- "AFI()" in the rung text
    wrongly matched that unrelated real tag by name, pulling it in as
    context even though the rung has nothing to do with it. This exclusion
    is safe for AOI instance calls too (e.g. "MyAOI(MyAoiInstance,...)"):
    the AOI's own mnemonic name isn't a tag and was never meant to be
    matched here -- it's resolved separately via the instance tag's own
    data_type field (see _resolve_type_closure()).

    A token immediately preceded by "." is also excluded: in Rockwell
    address syntax "." always introduces a MEMBER name (e.g. "InputLength"
    in "MyTag[SubStruct.SomeMember].InputLength"), never a fresh,
    independent tag reference -- a real tag reference never itself follows
    a literal ".". Found via a real project: an unrelated real tag happened
    to be named "InputLength" (renamed here), coincidentally matching a
    member-access suffix of the same name in several rungs and getting
    wrongly pulled in as context.

    Three more exclusions, each found when a real project's export pulled in
    an unrelated tag that happened to share a name (verified against Studio's
    own export of the same routines):
    - A token followed by ":" (but not ST's ":=") is the module part of an
      I/O address ("TongLoader_XFR:I.DriveStatus"), never a tag; one
      preceded by ":" is its I/O type ("I").
    - A JSR's first operand is a routine name ("JSR(LS_Read,0)" next to a
      controller tag also named LS_Read).
    - ST comments and quoted string literals are not code -- "a" in
      "//... on a change of state" matched a real tag named "a".
    """
    import re
    token_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    paren_next_re = re.compile(r"\s*\(")
    jsr_target_re = re.compile(r"\bJSR\s*\(\s*$", re.IGNORECASE)
    names = set()
    for text in rung_texts:
        if not text:
            continue
        text = _strip_comments_and_strings(text)
        for m in token_re.finditer(text):
            end = m.end()
            if paren_next_re.match(text, end):
                continue
            if m.start() > 0 and text[m.start() - 1] == ".":
                continue
            if text.startswith(":", end) and not text.startswith(":=", end):
                continue
            if m.start() > 0 and text[m.start() - 1] == ":":
                continue  # the I/O type after "Module:" / "Rack:3:"
            if jsr_target_re.search(text, 0, m.start()):
                continue
            names.add(m.group())
    return names


def _strip_comments_and_strings(text: str) -> str:
    """Blank out ST comments (// to end of line, (* *), /* */) and the
    contents of single-quoted string literals ($' is an escaped quote), so
    an identifier scan only sees code. A comment left unterminated on this
    line (a multi-line block comment) is blanked to the end of the line."""
    out = []
    i, n = 0, len(text)
    while i < n:
        two = text[i:i + 2]
        if two == "//":
            break
        if two in ("(*", "/*"):
            close = "*)" if two == "(*" else "*/"
            j = text.find(close, i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        ch = text[i]
        if ch == "'":
            j = i + 1
            while j < n and text[j] != "'":
                j += 2 if text[j] == "$" else 1
            out.append("''")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _validate_array_bounds(lines, tags) -> None:
    """Flag a literal, compile-time-constant-indexed array reference
    (`SomeArray[11]`) whose index is out of bounds for the referenced tag's
    own declared `Dimensions` -- e.g. `Bay_Accum_Motor[11]` when
    `Bay_Accum_Motor` is only declared `Dimensions="11"` (valid indices are
    0..10, so index 11 is one past the end).

    Added after two real, reported bugs that neither `_validate_rll_rung_syntax()`
    nor `_validate_tag_types_resolve()` catches (see CLAUDE.md's "AOI
    parameter order"/array-bounds feedback round): an array sized one too
    small for routines that already reference its last (out-of-bounds) index,
    and a sibling array that fell out of sync in size with a related one --
    both only caught by a human noticing, not by `validate=True`.

    This is a narrow syntax-level lint, like `_validate_rll_rung_syntax()` --
    NOT a real ladder-logic interpreter:
    - Only a LITERAL integer index (`MyArray[5]`) is checked; a
      variable/expression index (`MyArray[i]`, `MyArray[SomeTag]`) is
      silently skipped, since its runtime value can't be known here.
    - A reference is only checked against a tag whose own `.dimensions` this
      call was given (top-level tags only -- a UDT member's own array bound
      isn't checked, since that needs the member's own Dimension, not the
      top-level tag's).
    - A multi-dimensional reference (`MyArray[2,3]`) is only checked when
      the number of comma-separated indices in the reference matches the
      number of comma-separated dimensions the tag declares -- a mismatched
      count is silently skipped rather than guessed at.
    - `TagName[N]` only matches when `[` immediately follows the tag name
      (no `.Member` in between) -- `MyTag.Member[5]` is a member's own array
      index, not `MyTag`'s, and is correctly not checked against `MyTag`'s
      own dimensions at all.

    Raises ValueError naming the tag, the offending index, and the valid
    range on the first out-of-bounds reference found.
    """
    dim_by_name: Dict[str, List[int]] = {}
    for t in tags:
        if not t.dimensions:
            continue
        try:
            dims = [int(d.strip()) for d in t.dimensions.split(",")]
        except ValueError:
            continue
        if dims and all(d > 0 for d in dims):
            dim_by_name[t.name] = dims

    if not dim_by_name:
        return

    ref_re = re.compile(
        r"\b(" + "|".join(re.escape(n) for n in dim_by_name) + r")\[([\d,\s]+)\]"
    )
    for text in lines:
        if not text:
            continue
        for m in ref_re.finditer(text):
            name = m.group(1)
            dims = dim_by_name[name]
            try:
                indices = [int(x.strip()) for x in m.group(2).split(",")]
            except ValueError:
                continue
            if len(indices) != len(dims):
                continue
            for idx, size in zip(indices, dims):
                if idx < 0 or idx >= size:
                    raise ValueError(
                        f"Tag {name!r} is indexed at {idx} in {m.group(0)!r}, but its "
                        f"declared Dimensions={','.join(str(d) for d in dims)!r} only "
                        f"allows indices 0..{size - 1} -- this looks like a real "
                        f"out-of-bounds array reference (only literal integer indices "
                        f"are checked, so this is not a false positive from a variable "
                        f"index)."
                    )


def _referenced_modules(rung_texts, project: RSLogix5000Content) -> list:
    """Resolve which Module dependencies a routine's rung text needs, the
    same way Studio's own "Export Routine" does (confirmed against a real
    export of a routine whose rung text references "Local:12:I.Data.0"/
    "Local:12:I.Data.1" and "VFD1:I.OutputFreq" -- Studio's own
    <Modules Use="Context"> section included exactly {"InputCard1",
    "Local", "VFD1"}).

    Standard Logix I/O tag addressing has two shapes: "ModuleName:Type..."
    (a directly-addressed module, e.g. an Ethernet-connected drive) needs
    only that module; "ModuleName:SlotNumber:Type..." (rack/chassis-slot
    addressing, e.g. a local-chassis input card) needs BOTH the chassis
    module itself (here "Local") AND whichever module actually occupies
    that slot (found via Module.parent_module == chassis name and
    Module._slot == the slot number -- here that's "InputCard1", slot 12 of
    "Local") -- confirmed exactly against the real export above (it
    included "InputCard1" and "Local" for the 3-part reference, but did NOT
    include "EthernetBridge1", the parent of the 2-part-addressed "VFD1" --
    so a directly-addressed module's own parent is NOT walked, only a slot
    occupant's rack).

    Caveat: verified against exactly one real project's one rack (a local
    chassis) plus one direct Ethernet device -- topologies with bridged/
    remote racks (ControlNet, DeviceNet, remote Ethernet chassis reached
    through an adapter) haven't been exercised and may need this extended.
    """
    import re
    io_ref_re = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*):(\d+:)?([A-Za-z]\w*)")
    modules_by_name = {m.name: m for m in project.controller.modules}
    io_owners = project.controller._io_tag_modules
    found: Dict[str, object] = {}
    for text in rung_texts:
        if not text:
            continue
        for m in io_ref_re.finditer(text):
            base, slot_part, _typ = m.group(1), m.group(2), m.group(3)
            base_module = modules_by_name.get(base)
            if base_module is None:
                continue
            # Preferred: the modules XRefs says own this I/O tag -- for a
            # rack-optimized rack that is the adapter alone, not the slot
            # module (see _io_tag_owner_modules()). The slot rule below is
            # the fallback both when no XRefs data exists for this
            # reference at all, AND (defensively, not observed in any real
            # project) when XRefs names an owner that no longer resolves to
            # a currently-known module -- better to fall back to the old
            # heuristic than silently include nothing for this reference.
            owners = io_owners.get(m.group(0))
            resolved_owners = [name for name in (owners or []) if name in modules_by_name]
            if resolved_owners:
                for name in resolved_owners:
                    found[name] = modules_by_name[name]
                continue
            found[base] = base_module
            if slot_part:
                slot_num = int(slot_part.rstrip(":"))
                occupant = next(
                    (mod for mod in project.controller.modules
                     if mod.parent_module == base and mod._slot == slot_num),
                    None,
                )
                if occupant is not None:
                    found[occupant.name] = occupant
    return list(found.values())


_GSV_RE = re.compile(r"\b[GS]SV\s*\(\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)?", re.IGNORECASE)

# GSV/SSV classes Studio's own export references as a bare
# <Name Use="Reference"> element after </Programs>, in this order. Verified
# for exactly these two (a real Export Routine/Program/Add-On Instruction of a
# test project doing GSV on each); other controller-level classes (CST,
# TimeSynchronize, Redundancy, FaultLog, ...) are left out until a real export
# shows how Studio writes them.
_GSV_CONTROLLER_OBJECTS = ("ControllerDevice", "WallClockTime")


def _referenced_gsv_objects(lines, project: RSLogix5000Content):
    """The objects a routine's GSV/SSV instructions read or write, as
    (modules, tasks, controller_objects) -- none of which the tag scan finds,
    since the class/instance operands aren't tags.

    Verified against real Studio exports of a routine doing one GSV per class:
    GSV(Module,M,...) puts M in <Modules Use="Context"> like an I/O reference
    does; GSV(Task,T,...) adds <Tasks Use="Context"><Task Use="Reference"
    Name="T">; GSV(ControllerDevice,...)/GSV(WallClockTime,...) add bare
    <ControllerDevice Use="Reference">/<WallClockTime Use="Reference">
    elements. GSV(Program,P,...) on the routine's own program added nothing --
    a different program isn't verified, so Program is not handled. Class and
    instance names match case-insensitively, as Logix names do (real rung text
    has both "WallClockTime" and "WALLCLOCKTIME").
    """
    modules_by_name = {m.name.upper(): m for m in project.controller.modules}
    tasks_by_name = {t.name.upper(): t for t in (project.controller.tasks or [])}
    objects_by_name = {o.upper(): o for o in _GSV_CONTROLLER_OBJECTS}
    modules: Dict[str, object] = {}
    tasks: Dict[str, object] = {}
    objects = set()
    for text in lines:
        if not text:
            continue
        for m in _GSV_RE.finditer(text):
            cls, instance = m.group(1).upper(), (m.group(2) or "").upper()
            if cls == "MODULE" and instance in modules_by_name:
                module = modules_by_name[instance]
                modules[module.name] = module
            elif cls == "TASK" and instance in tasks_by_name:
                task = tasks_by_name[instance]
                tasks[task.name] = task
            elif cls in objects_by_name:
                objects.add(objects_by_name[cls])
    ordered_objects = [o for o in _GSV_CONTROLLER_OBJECTS if o in objects]
    return list(modules.values()), list(tasks.values()), ordered_objects


def _controller_references_xml(tasks, controller_objects) -> str:
    """The <Tasks Use="Context"> section and bare controller-object Reference
    elements Studio writes after </Programs> (or after
    </AddOnInstructionDefinitions> in an AOI export) -- see
    _referenced_gsv_objects()."""
    xml = ""
    if tasks:
        tasks_xml = "".join(
            f'<Task Use="Reference" Name="{_escape_xml_attr(t.name)}">\n</Task>\n' for t in tasks
        )
        xml += f'<Tasks Use="Context">\n{tasks_xml}</Tasks>\n'
    for name in controller_objects:
        xml += f'<{name} Use="Reference">\n</{name}>\n'
    return xml


def _tag_base_name(ref: str) -> str:
    return re.split(r"[.\[]", ref, 1)[0]


def _tag_context_dependencies(tag, scope: str, project: RSLogix5000Content) -> List[str]:
    """Other tags that must be exported as context alongside `tag`, though
    their names never appear in the routine text: an Alias tag's target, and
    the Source/Destination tags a MESSAGE tag's configuration uses (from
    Controller._msg_config_tags, keyed by `scope` -- the program name, or ""
    for a controller tag)."""
    deps = []
    if tag.tag_type == "Alias" and tag.target:
        deps.append(_tag_base_name(tag.target))
    if tag.data_type and tag.data_type.upper() == "MESSAGE":
        deps.extend(project.controller._msg_config_tags.get((scope, tag.name), []))
    deps.extend(project.controller._axis_motion_groups.get(tag.name, []))
    return deps


def _referenced_called_routines(rung_texts, program) -> list:
    """Resolve which OTHER routines in the same program a routine's rung
    text calls via JSR (subroutine calls can't cross program boundaries in
    native ladder logic), so they can be included as empty
    <Routine Use="Reference"> stubs the way Studio's own "Export Routine"
    does -- confirmed against a real export: a routine calls
    "JSR(CalledRoutine,0);", and the real export included an empty
    <Routine Use="Reference" Name="CalledRoutine"></Routine> alongside the
    actual <Routine Use="Target" Name="...">.
    """
    import re
    jsr_re = re.compile(r"\bJSR\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)")
    routines_by_name = {r.name: r for r in (program.routines or [])}
    found: Dict[str, object] = {}
    for text in rung_texts:
        if not text:
            continue
        for m in jsr_re.finditer(text):
            name = m.group(1)
            r = routines_by_name.get(name)
            if r is not None:
                found[name] = r
    return list(found.values())


def _synthetic_aoi_data_type(aoi: "AOI") -> "DataType":
    """Build a best-effort `DataType`-shaped stand-in for a brand-new AOI's
    own instance data shape, from its Input/Output `.parameters` (NOT
    `InOut` -- see below) + `.local_tags` (each converted to a plain
    `Member` via `new_member()`) -- used only so an instance TAG typed as
    this AOI can resolve/render at all before the AOI is real in Studio
    5000 (see `_sync_data_types_map()`).

    `InOut` parameters are deliberately EXCLUDED, not just skipped for
    array/type reasons -- an `InOut` parameter is passed by reference (an
    alias to a tag supplied at the call site), so Rockwell never allocates
    real storage for it inside the instance tag's own data structure at
    all, unlike `Input`/`Output` (copied in/out, real backing storage) and
    `LocalTags` (private internal storage). Found via a real Studio 5000
    import rejection AFTER `PadChar`/`Result` were correctly changed to
    `InOut` to fix the earlier elementary-type constraint (see CLAUDE.md):
    `"Failed to set the 'Data' property (Data type mismatch...)"` on an
    instance tag, because this function was still including the now-`InOut`
    parameters as regular members -- a real object with more fields than
    Rockwell's own real instance shape has room for.

    Still deliberately NOT the same fidelity as a real AOI's own
    Comps.Dat-derived instance shape (see CLAUDE.md's own documented gaps
    in AOI instance-value decoding for a REAL AOI -- missing
    `EnableIn`/`EnableOut` in one investigation, an L5K value count that
    didn't match the named-member count, an unexplained leading value) --
    real Rockwell AOI instances carry internal layout details this
    function has no way to know without decoding an actual Studio-created
    instance, which doesn't exist yet for a brand-new AOI.

    Because of that, the returned `DataType` is marked
    `_is_synthetic_aoi_instance = True` and is used ONLY for name/type
    RESOLUTION (dependency closure, `validate=True`'s type-graph walk) --
    `Tag.to_xml()` checks this flag and deliberately renders NO `<Data>`
    element at all for an instance of such a type, rather than asserting
    a guessed value shape. Found necessary via a real Studio 5000
    rejection: a value built from this function's own member list (at the
    time, asserted as the instance's real `<Data>`) was accepted for
    validation but then rejected on import (`"Data type mismatch"`) the
    moment the referencing routine was submitted to a project where the
    AOI had, in the interim, actually been imported for real -- Studio's
    own real internal layout for the now-real AOI didn't match this
    function's guess. Omitting `<Data>` entirely sidesteps needing to
    guess that layout at all: Studio self-initializes the tag's value
    when it creates the AOI and the tag together. Any static config
    (e.g. a non-default parameter value on the instance) needs to be set
    as a follow-up tag edit once the AOI is confirmed real -- at that
    point `_sync_data_types_map()`'s `setdefault` means this function is
    never even called for that AOI again, and rendering uses the real,
    `ControllerBuilder`-decoded instance shape instead.
    """
    dt = DataType(aoi.name, aoi.name, "NoFamily", "User", [])
    dt._is_synthetic_aoi_instance = True
    for p in aoi.parameters:
        if not p.data_type or p.usage == "InOut":
            continue
        dim = _flatten_dimensions_for_synthetic_member(p.dimensions)
        dt.members.append(new_member(p.name, p.data_type, dimension=dim, radix=p.radix))
    for lt in aoi.local_tags:
        if not lt.data_type:
            continue
        dim = _flatten_dimensions_for_synthetic_member(lt.dimensions)
        dt.members.append(new_member(lt.name, lt.data_type, dimension=dim, radix=lt.radix))
    return dt


def _flatten_dimensions_for_synthetic_member(dimensions: Union[str, None]) -> int:
    """`Member.dimension` (unlike `Parameter.dimensions`/`LocalTag.dimensions`)
    is a single plain `int` -- this codebase's own UDT member model has no
    multi-dimensional shape at all (see `new_member()`). A genuinely
    multi-dimensional InOut parameter or LocalTag (e.g. `dimensions="25,30"`,
    only possible since `new_aoi_parameter()`/`new_aoi_local_tag()` started
    accepting the same comma-separated multi-dim form `new_tag()` already
    did) can't be represented as a real multi-dim `Member` here -- flattens
    to the TOTAL element count (`_count_array_elements()`, e.g. 750 for
    "25,30") as a single-dim array instead of crashing (`int("25,30")`) or
    silently dropping the member. Same "reasonable default, not real
    fidelity" spirit as the rest of this function's own docstring --
    `None`/empty still means scalar (`0`), matching `int(dimensions)`'s
    prior behavior exactly for every single-dimension case.
    """
    if not dimensions:
        return 0
    if "," in dimensions:
        return _count_array_elements(dimensions)
    return int(dimensions)


def _sync_data_types_map(project: RSLogix5000Content) -> None:
    """Register any DataType appended to `project.controller.data_types`
    (the documented way to create/register a new UDT -- see
    `export_datatype()`) into the shared name -> DataType map every
    already-built `Tag`'s own `_data_types_map` references.

    Without this, a tag whose value-rendering needs to resolve a type
    created *after* `load_acd()` returned silently gets a wrong-shaped
    fallback (`_zero_value_for_member()`'s "unknown type" branch: a bare
    scalar `0` instead of the real nested structure) instead of a real
    error -- found via a real report: appending a new struct-typed UDT
    member to an existing type with live tag instances, then exporting a
    routine referencing one of those instances in the same session. See
    CLAUDE.md "Mutating a UDT with live tag instances" for the full story.

    ALSO registers any brand-new AOI in `project.controller.aois` that has
    no existing entry (a real, already-imported AOI already has one --
    `ControllerBuilder` seeds a real synthetic instance-shape `DataType`
    for every AOI at load time, which this never overwrites) -- via
    `_synthetic_aoi_data_type()`. Without this, a routine referencing an
    instance of a brand-new (`db_new_aoi()`-created, not-yet-imported) AOI
    type could never pass `export_routine(..., validate=True)` at all, and
    the instance tag's own `<Data>` block would silently render empty --
    a real, reported blocker for the documented "new AOI + first real
    caller in the same batch" workflow (see CLAUDE.md).

    Every `Tag._data_types_map` is the SAME dict object, assigned by
    reference throughout the whole `load_acd()` build -- also exposed as
    `project.controller._data_types_map` for exactly this purpose, so
    mutating it through that one shared reference updates every tag's view
    at once; no need to walk every tag in the project. `export_routine()`
    and `export_datatype()` both call this before rendering, so callers
    following the documented "just append to `.data_types`" pattern don't
    need to do anything extra themselves.
    """
    shared_map = project.controller._data_types_map
    for dt in project.controller.data_types:
        shared_map.setdefault(dt.name.upper(), dt)
    for aoi in (project.controller.aois or []):
        key = aoi.name.upper()
        if key not in shared_map:
            shared_map[key] = _synthetic_aoi_data_type(aoi)


def _resolve_type_closure(initial_type_names: set, project: RSLogix5000Content):
    """Recursively resolve a set of DataType/AOI names to every DataType and
    AOI they transitively depend on, so a partial export is self-consistent
    the same way Studio's own "Export Routine"/"Export Component" is meant to
    be (per the user: it "only includes what is referenced ... including
    UDT, AOI, Modules, etc").

    Expands the closure through: a UDT's own members' data types (so a UDT
    containing another project UDT pulls that one in too -- e.g. a member
    whose data_type is itself a UDT name), and an AOI's own parameters' and
    local tags' data types (so an AOI using a project UDT, or nesting another
    AOI as a parameter type, pulls those in too). Order names never seen
    before are processed in a simple worklist so the recursion terminates
    even with cyclic-looking (but not actually cyclic, Logix disallows UDT
    self-reference) dependency graphs.

    Returns (data_types, aois) -- each a list in the project's own
    declaration order, filtered to the resolved closure.

    NOTE: only the "which UDTs/AOIs get included" computation is exercised
    against real data (mirrors the already-verified single-level UDT
    resolution, generalized into a transitive closure and extended to also
    search project.controller.aois, which the single-level version never
    did). The AOI wrapper's XML *placement* in export_routine() is still
    unverified -- see the comment at its one call site.
    """
    resolved_types: set = set()
    resolved_aois: set = set()
    worklist = set(initial_type_names)
    data_types_by_name = {dt.name.upper(): dt for dt in project.controller.data_types}
    aois_by_name = {a.name.upper(): a for a in (project.controller.aois or [])}

    while worklist:
        name = worklist.pop()
        if name in resolved_types or name in resolved_aois:
            continue
        dt = data_types_by_name.get(name)
        if dt is not None:
            resolved_types.add(name)
            for member in dt.members:
                if member.data_type:
                    worklist.add(member.data_type.upper())
            continue
        aoi = aois_by_name.get(name)
        if aoi is not None:
            resolved_aois.add(name)
            for p in aoi.parameters:
                if p.data_type:
                    worklist.add(p.data_type.upper())
            for lt in aoi.local_tags:
                if lt.data_type:
                    worklist.add(lt.data_type.upper())

    data_types = [dt for dt in project.controller.data_types if dt.name.upper() in resolved_types]
    aois = [a for a in (project.controller.aois or []) if a.name.upper() in resolved_aois]
    return data_types, aois


def export_routine(project: RSLogix5000Content, routine: Routine, output_path, owner: str = None,
                    validate: bool = False) -> None:
    """Export a single routine as a standalone, partial L5X file.

    Unlike ConvertAcdToL5x (which serialises the whole project), this is
    meant to be imported into an *existing* Studio 5000 project via its
    native "Import Routine" feature -- Studio 5000 itself then handles all
    the internal consistency (cross-reference index, object database,
    re-signing) that a raw ACD binary write would otherwise require. This
    sidesteps the save_acd()/patch_rungs() limitations entirely for the
    common case of editing/adding rungs (including rung comments) in an
    already-existing routine.

    Verified against a real Studio 5000 "Export Routine" output (a 2-rung
    routine referencing a controller-scope tag and two program-scope tags):
    the wrapper needs, in order: an empty <DataTypes Use="Context"> section
    (present even when no custom UDTs are referenced), a <Tags Use="Context">
    section under <Controller> with the full <Tag> definition (current
    value, description, comments -- reusing Tag.to_xml()) of every
    controller-scope tag the routine's rung text references, a
    <Programs Use="Context"> wrapper (the plain <Programs> this used to
    emit was wrong -- missing Use="Context"), a per-program
    <Tags Use="Context"> section the same way for program-scope tags, and
    a <Routines Use="Context"> wrapper around <Routine Use="Target" ...>
    (both Use= attributes were previously missing entirely). ExportOptions
    for a partial/context export also differs from a full project export --
    it includes extra "References Context Dependencies" tokens.

    Referenced tags/data types are found with a simple identifier scan of
    the rung text intersected against the project's actual known tag names
    (see _referenced_tag_names) -- not a full ladder-logic parser, but
    correct for plain tag-name operands (which is what matters for
    instruction operands). Custom UDTs used by any referenced tag are
    included in <DataTypes Use="Context"> automatically, expanded to a full
    transitive closure (a UDT containing another project UDT, or an AOI
    parameter/local tag typed with a project UDT or a nested AOI, pulls in
    that dependency too -- see _resolve_type_closure()). AOI dependencies
    (a routine calling an AOI instruction, whose instance tag's data_type is
    the AOI's own name) are resolved the same way and emitted under
    <AddOnInstructionDefinitions Use="Context">, placed right after
    <Modules Use="Context"> and before <Tags Use="Context"> -- this whole
    section's placement/shape IS now verified against a real Studio export
    (a routine that calls an AOI instruction -- see CLAUDE.md "Native-import
    escape hatches"). Module dependencies (a routine referencing an I/O tag,
    e.g. "Local:12:I.Data.0" or a direct-addressed "VFD1:I.OutputFreq") are
    resolved via _referenced_modules() and emitted as empty
    <Module Use="Reference" Name="..."> stubs under <Modules Use="Context">
    -- also verified against that same real export. Routine dependencies
    (the target routine calling another routine in the same program via
    JSR) are resolved via _referenced_called_routines() and emitted as an
    empty <Routine Use="Reference" Name="..."> stub alongside the real
    <Routine Use="Target"> -- also verified against that same export (the
    target routine calls JSR(CalledRoutine,0)). GSV/SSV operands add a
    Module, a <Tasks Use="Context"> Task reference, or a bare
    <ControllerDevice/WallClockTime Use="Reference"> element (see
    _referenced_gsv_objects()), and a referenced MESSAGE tag pulls in the
    tags its configuration uses (from XRefs.Dat, see
    _tag_context_dependencies()) -- both verified against a real export.

    ST routines are supported the same way: `Routine.to_xml()` already
    renders an ST routine's own content as <STContent><Line .../></STContent>
    (see CLAUDE.md's "Structured Text (ST) routine content" section) rather
    than <RLLContent>, and every dependency scan above (tags, modules,
    called routines) uses `_routine_lines(routine)` -- a small helper
    (shared with `diff_routine()`) that returns `.rungs` for an RLL routine
    or `._st_lines` for an ST one, since `.rungs` is simply empty for the
    latter. An ST routine's identifier syntax (member access via ".",
    instruction/JSR calls via "(") is the same as RLL's for the purposes of
    these regex-based scans, so no ST-specific scanning logic was needed --
    only routing to the right source list. ST routines have no rung-comment
    concept (`_rung_comments` only applies to RLL).

    Args:
        project: The loaded project (from load_acd()) that owns `routine`
            -- used to find which Program contains it, resolve referenced
            tags/data types, and source SoftwareRevision/SchemaRevision.
        routine: The Routine object to export (e.g.
            project.controller.programs[0].routines[0]). For an RLL
            routine, edit `.rungs` (append new rung text, or edit existing
            entries) and/or `._rung_comments` (dict of {rung_index:
            comment_text}) before calling this. For an ST routine
            (`routine.type == "ST"`), edit `._st_lines` (list[str], one
            source line each) instead -- `.rungs`/`._rung_comments` don't
            apply to ST.
        output_path: Destination .L5X file path.
        owner: Optional "Owner" attribute value (the registered Studio 5000
            license owner, e.g. "MyCompany, MyCompany" -- a real export
            included this attribute, but it's not clear whether Studio 5000
            requires it to import; omitted entirely if not supplied).
        validate: If True, runs two independent checks before writing any
            XML, each raising ValueError on the first problem found instead
            of silently producing a file only a real Studio 5000 import
            would reject:
            (1) every struct-typed name reachable from a referenced tag's
            own DataType tree actually resolves (see
            `_validate_tag_types_resolve()`) -- catches the "mutate an
            existing UDT with live tag instances, then export a routine
            referencing one in the same session" class of bug (see
            CLAUDE.md) at the point of the mistake rather than at the next
            Studio 5000 import attempt;
            (2) for an RLL routine, every rung in `routine.rungs` passes
            `_validate_rll_rung_syntax()` (unbalanced brackets, a
            one-member `"[...]"` branch group left over after an edit
            removed its sibling) -- this is a narrow syntax lint, NOT a
            real ladder-logic grammar checker, and has nothing to do with
            check (1); a rung can pass one and fail the other independently;
            (3) every LITERAL-indexed array reference (`MyArray[5]`) among
            the referenced tags is checked against that tag's own declared
            `Dimensions` via `_validate_array_bounds()` -- catches a sized-
            too-small array a routine already indexes past the end of. A
            variable/expression index (`MyArray[i]`) is silently skipped,
            not flagged. Off by default (matches every existing caller's
            behavior unchanged) since all three are an extra pass over the
            routine/type graph on every call.

    Raises:
        ValueError: if `routine` isn't found in any program of `project`, or
            (with `validate=True`) if a referenced tag's DataType tree
            contains an unresolved type name, or an RLL rung fails
            `_validate_rll_rung_syntax()`.

    Example (RLL):
        project = load_acd("MyController.ACD")
        routine = project.controller.programs[0].routines[0]
        routine.rungs.append("XIC(NewTag)OTE(AnotherTag);")
        routine._rung_comments[0] = "Explains what this rung does"
        export_routine(project, routine, "MyRoutine_export.L5X")
        # Then, in Studio 5000: right-click the Routines folder ->
        # Import Routine... -> select MyRoutine_export.L5X

    Example (ST):
        st_routine = next(r for r in project.controller.programs[0].routines if r.type == "ST")
        st_routine._st_lines.append("NewTag := AnotherTag + 1;")
        export_routine(project, st_routine, "MySTRoutine_export.L5X")
    """
    import datetime

    program = next(
        (p for p in project.controller.programs if any(r is routine for r in p.routines)),
        None,
    )
    if program is None:
        raise ValueError(
            "routine not found in any program of this project -- pass the "
            "same Routine object obtained from project.controller.programs[i].routines[j]"
        )

    _sync_data_types_map(project)

    controller_name = project.controller.name
    export_date = datetime.datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    export_options = (
        "References NoRawData L5KData DecoratedData Context Dependencies "
        "ForceProtectedEncoding AllProjDocTrans"
    )

    # ST routines keep their source in ._st_lines, not .rungs (which is empty
    # for them) -- _routine_lines() (already used by diff_routine()) picks
    # whichever one is actually populated, so every dependency scan below
    # (tags, modules, called routines) works the same way for either type.
    routine_lines = _routine_lines(routine)

    # Transitively discover every JSR-called routine (same program only --
    # native ladder logic can't cross program boundaries) reachable from the
    # target routine's own text, OR from the text of a NOT-YET-REAL called
    # routine whose own full content gets embedded below (see the render
    # site further down) -- a worklist, not a single pass, since a
    # not-yet-real routine can itself call ANOTHER not-yet-real routine. A
    # not-yet-real routine's own lines are folded into `routine_lines`
    # itself so every dependency scan below (tags, modules, UDTs/AOIs) sees
    # them too, the same way export_program() already unions every
    # routine's own dependencies across a whole Program.
    called_routines: List[Routine] = []
    _seen_routine_names = {routine.name}
    _scan_queue = [routine_lines]
    while _scan_queue:
        lines = _scan_queue.pop()
        for r in _referenced_called_routines(lines, program):
            if r.name in _seen_routine_names:
                continue
            _seen_routine_names.add(r.name)
            called_routines.append(r)
            if r._source_object_id is None:
                r_lines = _routine_lines(r)
                routine_lines = routine_lines + r_lines
                _scan_queue.append(r_lines)

    referenced_names = set(_referenced_tag_names(routine_lines))

    # An Alias tag's target must also be included -- Studio 5000's own
    # export does this too (e.g. a routine using alias "AliasTag"
    # also includes its AliasFor target "TargetTag" as its own <Tag>,
    # even though the target's own name never literally appears in the rung
    # text). Resolved iteratively since a target could itself be an alias
    # (rare, but handled for robustness); target names are stripped of any
    # trailing member/bit-index suffix (e.g. "Tag.Member" -> "Tag") to get
    # the base tag name. A referenced MESSAGE tag's configured Source/
    # Destination tags are pulled in the same way (see
    # _tag_context_dependencies()).
    while True:
        program_tags = [t for t in program.tags if t.name in referenced_names]
        controller_tags_all = [t for t in project.controller.tags if t.name in referenced_names]
        new_names = set()
        scoped = [(program.name, t) for t in program_tags] + [("", t) for t in controller_tags_all]
        for scope, t in scoped:
            for dep in _tag_context_dependencies(t, scope, project):
                if dep not in referenced_names:
                    new_names.add(dep)
        if not new_names:
            break
        referenced_names |= new_names

    # An Alias's own target can resolve to an I/O tag (e.g. MyAliasTag ->
    # "Remote_Rack1:0:I.Data.7") -- the base-name resolution above correctly
    # identifies "Remote_Rack1:0:I" as a referenced name, but that literal
    # I/O Tag object must NOT be emitted as its own <Tag> element:
    # Tag._l5x_exclude already encodes exactly this rule for a normal
    # full-project export (I/O tags never appear as standalone <Tag>
    # elements there either), but export_routine() builds its own ad-hoc tag
    # lists rather than going through that generic list-section
    # serialization, so the exclusion was never applied here. Confirmed via
    # a real Studio 5000 import rejecting exactly this: "Error creating
    # 'Tag[@Name="Remote_Rack1:0:I"]' (Invalid name.)".
    program_tags = [t for t in program_tags if not t._l5x_exclude]

    # The I/O tag's *owning Module(s)* (per the rack/slot rule in
    # _referenced_modules()) ARE what Studio references instead -- verified
    # against a real Studio export: an alias's target above needs both
    # "Remote_Rack1" (the rack) and "InputModule1" (the module occupying
    # slot 0 of that rack), even though neither name appears literally in
    # the routine's own rung text -- only in the alias's target string.
    # Collected here (any referenced_names entry that looks like an I/O tag
    # reference) and fed to _referenced_modules() below alongside the
    # routine's own rungs.
    alias_io_targets = [name for name in referenced_names if ":" in name]

    # Standard Logix scoping: a program-scope tag shadows a same-named
    # controller-scope tag for bare-name operand resolution within that
    # program. Verified against a real project: a routine's OTE(Flash)
    # resolves to the *program*-scope BOOL tag "Flash", not an unrelated
    # controller-scope tag also named "Flash" (a custom UDT) -- so a
    # controller-scope tag must be excluded here if a program-scope tag of
    # the same name is also referenced, or the export includes a completely
    # wrong, irrelevant tag.
    program_tag_names = {t.name for t in program_tags}
    controller_tags = [
        t for t in project.controller.tags
        if t.name in referenced_names and t.name not in program_tag_names
        and not t._l5x_exclude
    ]

    referenced_type_names = {t.data_type.upper() for t in controller_tags + program_tags if t.data_type}
    referenced_data_types, referenced_aois = _resolve_type_closure(referenced_type_names, project)

    # NOTE: individual <Tag>/<DataType> elements never carry a Use= attribute
    # themselves -- only the wrapping container elements (<Tags Use="Context">,
    # <DataTypes Use="Context">, <Programs Use="Context">, <Routines
    # Use="Context">, <Program Use="Context">, <Controller Use="Context">) and
    # the routine actually being targeted (<Routine Use="Target">) do.
    # Verified against a real Studio 5000 "Export Routine" output of this
    # exact routine+edit: previously this incorrectly added Use="Context" to
    # every <Tag> element, which was the actual trigger for a real Logix
    # Designer crash (0x80004003 "Invalid pointer") on import -- confirmed by
    # importing Studio 5000's own (Use=-free) export of the identical edit
    # successfully, then diffing it attribute-by-attribute against ours.
    data_types_xml = "".join(dt.to_xml() for dt in referenced_data_types)

    # Modules: verified against a real routine export -- see
    # _referenced_modules() for the rack/slot-vs-direct-addressing rule.
    # Each <Module> is an empty Use="Reference" stub (just a name), not a
    # full definition -- confirmed against the real export. Also scans
    # alias_io_targets (see above) so an alias's I/O target pulls in its
    # owning Module(s) too.
    referenced_modules = _referenced_modules(list(routine_lines) + alias_io_targets, project)
    # GSV/SSV objects -- see _referenced_gsv_objects().
    gsv_modules, gsv_tasks, gsv_objects = _referenced_gsv_objects(routine_lines, project)
    _module_names = {m.name for m in referenced_modules}
    referenced_modules += [m for m in gsv_modules if m.name not in _module_names]
    modules_xml = "".join(
        f'<Module Use="Reference" Name="{_escape_xml_attr(m.name)}">\n</Module>\n'
        for m in referenced_modules
    )
    modules_section = (
        f'<Modules Use="Context">\n{modules_xml}</Modules>\n' if referenced_modules else ""
    )

    # AOIs: placement (right after </Modules>, before <Tags>) and the
    # Use="Context" wrapper are now verified against that same real export.
    aois_xml = "".join(aoi.to_xml() for aoi in referenced_aois)
    aois_section = (
        f'<AddOnInstructionDefinitions Use="Context">\n{aois_xml}\n</AddOnInstructionDefinitions>\n'
        if referenced_aois else ""
    )

    # Routines called via JSR within the same program: empty Use="Reference"
    # stubs alongside the real Use="Target" routine -- verified against a
    # real export (the target routine calls JSR(CalledRoutine,0)). This is
    # only correct for a REAL, already-imported sibling routine -- a bare
    # Reference stub tells Studio "this already exists, don't worry about
    # its content." A JSR target created fresh via new_routine()/
    # db_new_routine() and never actually imported anywhere (no real
    # Comps.Dat object_id, see Routine._source_object_id) must be rendered
    # with its REAL content instead (no individual Use= at all, same
    # convention export_program() already uses for every routine inside its
    # own target Program) -- found via a real, severe report: a lying
    # Reference stub for a not-yet-real routine crashed Logix Designer
    # outright (a fatal 0x80042001 RxE_NOT_FOUND error, not a normal,
    # graceful "Import failed" rejection) rather than merely failing
    # validation. `called_routines` (computed transitively above, alongside
    # the dependency-scan expansion) already covers both the directly-called
    # and any further routine called from a not-yet-real routine's own text.
    called_routines_xml = "".join(
        r.to_xml() if r._source_object_id is None
        else f'<Routine Use="Reference" Name="{_escape_xml_attr(r.name)}">\n</Routine>\n'
        for r in called_routines
    )

    controller_tags_xml = "".join(t.to_xml() for t in controller_tags)
    program_tags_xml = "".join(t.to_xml() for t in program_tags)
    routine_xml = _inject_use_attr(routine.to_xml(), "Routine", "Target")

    owner_attr = f' Owner="{_escape_xml_attr(owner)}"' if owner else ""

    # A real "Export Routine" output includes an XML comment right after the
    # declaration, mirroring the routine's own <Description> (e.g. a routine
    # with description "Shift the data forward and start a new cycle if
    # needed" gets that exact text as a leading "<!--...-->" comment).
    # "--" is illegal inside an XML comment body, so it's split apart if
    # present to keep the file well-formed.
    leading_comment = ""
    if routine._description:
        # Normalize line endings to bare "\n" first -- Path.write_text()'s
        # default text-mode newline translation on Windows blindly replaces
        # every "\n" with "\r\n", including the "\n" half of an existing
        # "\r\n" pair, which doubles up into "\r\r\n" (rendered as a blank
        # line) if the raw \r\n from the ACD is left in as-is.
        safe_comment = _multiline_xml_text(routine._description).replace("--", "- -")
        leading_comment = f'<!--{safe_comment}-->\n'

    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'{leading_comment}'
        f'<RSLogix5000Content SchemaRevision="{project.schema_revision}" '
        f'SoftwareRevision="{project.software_revision}" '
        f'TargetName="{_escape_xml_attr(routine.name)}" '
        f'TargetType="Routine" TargetSubType="{_escape_xml_attr(routine.type)}"'
        f'{owner_attr} ContainsContext="true" ExportDate="{export_date}" '
        f'ExportOptions="{export_options}">\n'
        f'<Controller Use="Context" Name="{_escape_xml_attr(controller_name)}">\n'
        f'<DataTypes Use="Context">\n{data_types_xml}\n</DataTypes>\n'
        f'{modules_section}'
        f'{aois_section}'
        f'<Tags Use="Context">\n{controller_tags_xml}\n</Tags>\n'
        f'<Programs Use="Context">\n'
        f'<Program Use="Context" Name="{_escape_xml_attr(program.name)}">\n'
        f'<Tags Use="Context">\n{program_tags_xml}\n</Tags>\n'
        f'<Routines Use="Context">\n'
        f'{called_routines_xml}'
        f'{routine_xml}\n'
        f'</Routines>\n'
        f'</Program>\n'
        f'</Programs>\n'
        f'{_controller_references_xml(gsv_tasks, gsv_objects)}'
        f'</Controller>\n'
        f'</RSLogix5000Content>\n'
    )

    if validate:
        _validate_tag_types_resolve(controller_tags + program_tags, project.controller._data_types_map)
        _validate_message_tags(controller_tags + program_tags)
        if routine.type == "RLL":
            for i, rung_text in enumerate(routine.rungs):
                try:
                    _validate_rll_rung_syntax(rung_text)
                except ValueError as e:
                    raise ValueError(f"Rung {i} of routine {routine.name!r}: {e}") from e
        _validate_array_bounds(routine_lines, controller_tags + program_tags)

    Path(output_path).write_text(xml, encoding="utf-8")


def export_program(project: RSLogix5000Content, program: Program, output_path,
                    owner: str = None, validate: bool = False) -> None:
    """Export a whole Program (every one of its own routines, in full) as a
    standalone, partial L5X file, for Studio 5000's native "Import
    Program..." command (a distinct native feature from "Import Routine" --
    confirmed via the Studio 5000 help docs, see
    `import-program-and-equipment-phase-considerations.html`) -- the same
    "native-import escape hatch" strategy as `export_routine()`, just scoped
    to an entire Program instead of one Routine within it.

    Unlike `export_routine()`, the Program itself is the Target -- ALL of
    its own routines and ALL of its own program-scope tags are rendered in
    full (via `Program.to_xml()`, the same rendering already used for a
    whole-project export), not filtered down to only what one routine's
    text references. Dependency resolution (controller-scope tags, UDTs,
    AOIs, Modules) is the union across every routine in the program, using
    the exact same helper functions `export_routine()` already uses
    (`_referenced_tag_names()`, `_referenced_modules()`,
    `_resolve_type_closure()`) -- just fed the concatenation of every
    routine's own lines instead of one routine's. No `Routine
    Use="Reference"` stubs are needed for JSR calls the way `export_routine()`
    emits them -- JSR can never cross a Program boundary in native ladder
    logic (see `_referenced_called_routines()`'s own docstring), so every
    possible JSR target within this Program is already included as part of
    the Target itself.

    Calibrated against a real Studio 5000 "Export Program" output (a large,
    52-routine real program, `Motors`) supplied by the user -- confirmed
    structurally, not guessed: `TargetType="Program"` (no `TargetSubType` --
    unlike Routine/AOI targets, a Program has no sub-type), no leading
    `<!--description-->` XML comment (unlike `export_routine()`'s routine
    description comment), `<Program Use="Target" ...>` containing its own
    `<Tags>`/`<Routines>` with NO `Use=` on any individual `<Tag>`/`<Routine>`
    inside it (everything under the Target Program belongs to the target,
    not Context), and the exact same `<Modules Use="Context">`/
    `<AddOnInstructionDefinitions Use="Context">`/`<DataTypes Use="Context">`/
    controller-scope `<Tags Use="Context">` shape already verified for
    `export_routine()`.

    KNOWN, DELIBERATE GAP -- NOT implemented: the real `Motors` export also
    had a `<ChildPrograms><ChildProgram Name="Motor_Sequence"/></ChildPrograms>`
    element (Rockwell "Program Folder" nesting -- a Program can contain
    child Programs). This is real, not a guess -- but a first hypothesis
    that it's a plain `parent_id` relationship in `Comps.Dat` (the same
    mechanism used everywhere else in this codebase for object hierarchy)
    was checked directly against the real source ACD and DISPROVEN: no
    comps row named `Motor_Sequence` shares `Motors`' own `object_id` as its
    `parent_id` at all -- in fact no comps row named exactly `Motor_Sequence`
    exists in the current project (a *different*, unrelated top-level
    program `Lib_Motor_Sequence` does, suggesting the real export may have
    been taken at a moment before a rename, or that Program-folder nesting
    is tracked through some other mechanism entirely, not `Comps.Dat`
    `parent_id`). Rather than guess a mechanism real data just disproved,
    `export_program()` does not detect or emit `<ChildPrograms>` at all. If
    the target Program genuinely has child/nested programs in Studio, this
    export will be missing that element -- check for a `UseAsFolder="true"`-
    style Program in Studio's own Controller Organizer before relying on
    this for such a Program, the same way FBD/SFC routine content is a
    documented, known gap elsewhere in this codebase rather than a silent
    wrong guess.

    NOT YET VERIFIED AGAINST A REAL STUDIO 5000 IMPORT -- unlike
    `export_routine()` (which needed several real import rounds to get
    exactly right, see CLAUDE.md's "Partial/context L5X exports"), this has
    only been checked against the real Motors export's structural shape,
    never through an actual Studio 5000 import attempt. Test on a copy of
    your project first, and expect this may need further real-import-driven
    adjustment the same way every other `export_*()` function in this file
    did before it became reliable.

    Args:
        project: The loaded project that owns `program`.
        program: The Program to export -- must already be an element of
            `project.controller.programs`.
        output_path: Destination `.L5X` file path.
        owner: Optional "Owner" attribute value, as in `export_routine()`.
        validate: Before writing, run the same checks `export_routine()`
            offers, across every routine/tag in the whole program instead of
            one: (1) every struct-typed name reachable from a referenced
            controller tag's or a program tag's own DataType tree resolves;
            (2) every RLL routine's every rung passes
            `_validate_rll_rung_syntax()`; (3) every literal-indexed array
            reference among the program's tags is in bounds for that tag's
            declared `Dimensions` (`_validate_array_bounds()`). Off by
            default.

    Raises:
        ValueError: if `program` isn't found in `project.controller.programs`,
            or (with `validate=True`) an unresolved type or malformed RLL
            rung is found.

    Example:
        project = load_acd("MyController.ACD")
        program = next(p for p in project.controller.programs if p.name == "Motors")
        export_program(project, program, "Motors_export.L5X")
        # Then, in Studio 5000: right-click the Programs folder ->
        # Import Program... -> select Motors_export.L5X
    """
    import datetime

    if not any(p is program for p in project.controller.programs):
        raise ValueError(
            "program not found in project.controller.programs -- pass the "
            "same Program object obtained from project.controller.programs[i]"
        )

    _sync_data_types_map(project)

    all_lines: List[str] = []
    for routine in program.routines:
        all_lines.extend(_routine_lines(routine))

    referenced_names = set(_referenced_tag_names(all_lines))
    # Every program tag is rendered regardless of whether it's directly
    # referenced (the whole program's own tag list is part of the Target),
    # but an Alias program tag's own target (or a MESSAGE program tag's
    # configured tags) still needs pulling in as its own context, same rule
    # as export_routine().
    while True:
        controller_tags_all = [t for t in project.controller.tags if t.name in referenced_names]
        new_names = set()
        scoped = [("", t) for t in controller_tags_all] + [(program.name, t) for t in program.tags]
        for scope, t in scoped:
            for dep in _tag_context_dependencies(t, scope, project):
                if dep not in referenced_names:
                    new_names.add(dep)
        if not new_names:
            break
        referenced_names |= new_names

    alias_io_targets = [name for name in referenced_names if ":" in name]

    # Standard Logix scoping: a program-scope tag shadows a same-named
    # controller-scope tag -- same rule as export_routine(), just checked
    # against every program tag (not just referenced ones), since every
    # program tag is part of the Target here regardless.
    program_tag_names = {t.name for t in program.tags if not t._l5x_exclude}
    controller_tags = [
        t for t in project.controller.tags
        if t.name in referenced_names and t.name not in program_tag_names
        and not t._l5x_exclude
    ]

    # Every program tag's own DataType needs to resolve/be included as
    # context too, not just referenced controller tags -- the whole
    # program's tag list is part of the Target.
    referenced_type_names = {
        t.data_type.upper() for t in controller_tags + list(program.tags) if t.data_type
    }
    referenced_data_types, referenced_aois = _resolve_type_closure(referenced_type_names, project)

    data_types_xml = "".join(dt.to_xml() for dt in referenced_data_types)

    referenced_modules = _referenced_modules(all_lines + alias_io_targets, project)
    gsv_modules, gsv_tasks, gsv_objects = _referenced_gsv_objects(all_lines, project)
    _module_names = {m.name for m in referenced_modules}
    referenced_modules += [m for m in gsv_modules if m.name not in _module_names]
    modules_xml = "".join(
        f'<Module Use="Reference" Name="{_escape_xml_attr(m.name)}">\n</Module>\n'
        for m in referenced_modules
    )
    modules_section = (
        f'<Modules Use="Context">\n{modules_xml}</Modules>\n' if referenced_modules else ""
    )

    aois_xml = "".join(aoi.to_xml() for aoi in referenced_aois)
    aois_section = (
        f'<AddOnInstructionDefinitions Use="Context">\n{aois_xml}\n</AddOnInstructionDefinitions>\n'
        if referenced_aois else ""
    )

    controller_tags_xml = "".join(t.to_xml() for t in controller_tags)

    # The Program itself is the Target -- its own <Tags>/<Routines> render
    # in full via Program.to_xml() (already used for whole-project export),
    # with no Use= on any individual <Tag>/<Routine> inside it. Verified
    # against the real Motors export's own shape.
    program_xml = _inject_use_attr(program.to_xml(), "Program", "Target")

    controller_name = project.controller.name
    export_date = datetime.datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    export_options = (
        "References NoRawData L5KData DecoratedData Context Dependencies "
        "ForceProtectedEncoding AllProjDocTrans"
    )
    owner_attr = f' Owner="{_escape_xml_attr(owner)}"' if owner else ""

    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<RSLogix5000Content SchemaRevision="{project.schema_revision}" '
        f'SoftwareRevision="{project.software_revision}" '
        f'TargetName="{_escape_xml_attr(program.name)}" '
        f'TargetType="Program"'
        f'{owner_attr} ContainsContext="true" ExportDate="{export_date}" '
        f'ExportOptions="{export_options}">\n'
        f'<Controller Use="Context" Name="{_escape_xml_attr(controller_name)}">\n'
        f'<DataTypes Use="Context">\n{data_types_xml}\n</DataTypes>\n'
        f'{modules_section}'
        f'{aois_section}'
        f'<Tags Use="Context">\n{controller_tags_xml}\n</Tags>\n'
        f'<Programs Use="Context">\n'
        f'{program_xml}\n'
        f'</Programs>\n'
        f'{_controller_references_xml(gsv_tasks, gsv_objects)}'
        f'</Controller>\n'
        f'</RSLogix5000Content>\n'
    )

    if validate:
        _validate_tag_types_resolve(controller_tags + list(program.tags), project.controller._data_types_map)
        _validate_message_tags(controller_tags + list(program.tags))
        for routine in program.routines:
            if routine.type == "RLL":
                for i, rung_text in enumerate(routine.rungs):
                    try:
                        _validate_rll_rung_syntax(rung_text)
                    except ValueError as e:
                        raise ValueError(
                            f"Rung {i} of routine {routine.name!r}: {e}"
                        ) from e
        _validate_array_bounds(all_lines, controller_tags + list(program.tags))

    Path(output_path).write_text(xml, encoding="utf-8")


def export_datatype(project: RSLogix5000Content, data_type: DataType, output_path,
                     owner: str = None, validate: bool = False) -> None:
    """Export a single DataType (UDT) as a standalone, partial L5X file, for
    Studio 5000's native "Import Data Type..." command (right-click the
    Data Types folder) -- the same "native-import escape hatch" strategy
    `export_routine()` uses for rungs/tags, sidestepping the raw-binary
    `save_acd()`/`patch_rungs()` limitations (`FileInfo.Dat`'s checksum is
    enforced on open and this library cannot re-sign it) for the common
    case of creating or modifying a UDT.

    To **modify** an existing UDT: get it from `project.controller.data_types`,
    mutate its `.members` list in place (e.g. `dt.members.insert(i,
    new_member("Foo", "DINT"))` to add a field at a specific position, or
    edit/remove entries directly), then export it. To **create** a brand-new
    UDT: construct a `DataType` and append it to `project.controller.data_types`
    first, then export it the same way -- no special-casing needed for
    "new" vs "existing", matching the same pattern already proven for tags
    via the routine-carrier mechanism (see CLAUDE.md).

    Member `_byte_offset` is irrelevant here and never emitted in the XML at
    all (`Member.to_xml()` skips every underscore-prefixed field) -- Studio
    5000 recomputes each member's real physical offset from the member
    *order* you provide, the same way it would if you dragged a new row
    into the UDT editor's grid.

    Any other DataType this one depends on (a member typed as another
    project UDT, transitively) is automatically included as additional
    context via `_resolve_type_closure()` -- the same dependency-resolution
    logic already verified for `export_routine()`'s own `<DataTypes
    Use="Context">` section.

    CAUTION -- unverified wrapper shape: unlike `export_routine()` (whose
    exact XML shape was calibrated against multiple real Studio 5000
    "Export Routine" outputs and real import trial-and-error), this
    function's wrapper is a best-effort guess built by direct symmetry with
    that already-verified case -- it has NOT yet been confirmed against a
    real Studio 5000 "Export Data Type" output or a real "Import Data
    Type..." attempt. Test on a COPY of your project first, and expect this
    may need adjustment based on what Studio's importer actually accepts or
    rejects (see CLAUDE.md's "Partial/context L5X exports" section for how
    many real-import rounds it took to get export_routine()'s shape right).

    Args:
        project: The loaded project (from load_acd()) that owns `data_type`
            (or that you've just appended a brand-new `data_type` to).
        data_type: The DataType to export -- must already be an element of
            `project.controller.data_types`.
        output_path: Destination .L5X file path.
        owner: Optional "Owner" attribute value, as in export_routine().
        validate: Before writing, verify every struct-typed name reachable
            from `data_type`'s own member declarations actually resolves
            (`_validate_data_type_resolves()`) -- the `export_datatype()`
            counterpart to `export_routine(..., validate=True)`; catches a
            member typed with an unresolved/misspelled struct name up
            front instead of silently rendering it as a bare scalar. Off
            by default.

    Raises:
        ValueError: if `data_type` isn't in `project.controller.data_types`,
            or (if `validate=True`) if a member's type doesn't resolve.

    Example:
        project = load_acd("MyController.ACD")
        lug = next(dt for dt in project.controller.data_types if dt.name == "Item")
        member = new_member("NewField", "DINT", description="Added via acd-tools")
        insert_at = next(i for i, m in enumerate(lug.members) if m.name == "Z1_Item_Length") + 1
        lug.members.insert(insert_at, member)
        export_datatype(project, lug, "Item_modified.L5X")
        # Studio 5000: right-click Data Types -> Import Data Type... -> select the file
    """
    import datetime

    if not any(dt is data_type for dt in project.controller.data_types):
        raise ValueError(
            "data_type not found in project.controller.data_types -- append "
            "it there first (for a brand-new UDT) or pass the same DataType "
            "object obtained from project.controller.data_types"
        )

    _sync_data_types_map(project)

    if validate:
        _validate_data_type_resolves(data_type, project.controller._data_types_map)

    controller_name = project.controller.name
    export_date = datetime.datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    export_options = (
        "References NoRawData L5KData DecoratedData Context Dependencies "
        "ForceProtectedEncoding AllProjDocTrans"
    )

    referenced_data_types, _referenced_aois = _resolve_type_closure(
        {data_type.name.upper()}, project
    )

    # Individual <DataType> elements never carry a Use= attribute themselves
    # except the one actually being targeted -- same rule already verified
    # for export_routine()'s <Tag>/<Routine> elements (see its own docstring
    # for the real Studio 5000 crash this rule was found from).
    data_types_xml = "".join(
        _inject_use_attr(dt.to_xml(), "DataType", "Target")
        if dt is data_type else dt.to_xml()
        for dt in referenced_data_types
    )

    owner_attr = f' Owner="{_escape_xml_attr(owner)}"' if owner else ""

    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<RSLogix5000Content SchemaRevision="{project.schema_revision}" '
        f'SoftwareRevision="{project.software_revision}" '
        f'TargetName="{_escape_xml_attr(data_type.name)}" '
        f'TargetType="DataType"'
        f'{owner_attr} ContainsContext="true" ExportDate="{export_date}" '
        f'ExportOptions="{export_options}">\n'
        f'<Controller Use="Context" Name="{_escape_xml_attr(controller_name)}">\n'
        f'<DataTypes Use="Context">\n{data_types_xml}\n</DataTypes>\n'
        f'</Controller>\n'
        f'</RSLogix5000Content>\n'
    )

    Path(output_path).write_text(xml, encoding="utf-8")


# A routine living directly under an AddOnInstructionDefinition is NOT
# free-named the way a Program's routine is -- confirmed two ways: (1) a
# real Studio 5000 import of a routine named "Item_Advance_Logic" (an
# otherwise valid, well-formed export) was rejected outright with "Error
# creating 'Routine' (Invalid name for Add-On Instruction routine.)"; (2) the
# real, Rockwell-authored AOI_SNTP_QUERY ground-truth export (see CLAUDE.md's
# AOI verification notes) uses ONLY "Logic"/"Prescan" for its own routines,
# never a custom name, across every AddOnInstructionDefinition in that file
# (the target AND its own context dependencies). "Postscan"/"EnableInFalse"
# complete the set by direct symmetry with the AOI's own
# ExecutePrescan/ExecutePostscan/ExecuteEnableInFalse flags (not
# independently observed, since neither flag was "true" in that sample) --
# revisit if a real sample using either surfaces different rules.
_AOI_RESERVED_ROUTINE_NAMES = {"Logic", "Prescan", "Postscan", "EnableInFalse"}


def export_aoi(project: RSLogix5000Content, aoi: AOI, output_path,
                owner: str = None, validate: bool = False) -> None:
    """Export a single Add-On Instruction as a standalone, partial L5X file,
    for Studio 5000's native "Import Add-On Instruction..." command --
    the same "native-import escape hatch" strategy as `export_routine()`/
    `export_datatype()`, sidestepping raw-binary `save_acd()`/`patch_rungs()`
    limitations for the case of creating or extending an AOI.

    To **create** a brand-new AOI: construct one with `new_aoi()`, append it
    to `project.controller.aois`, add parameters with `new_aoi_parameter()`
    (append to `aoi.parameters` -- also see `new_aoi_enable_parameters()` for
    the real `EnableIn`/`EnableOut` system-defined pair every Studio-authored
    AOI carries), local/scratch storage with `new_aoi_local_tag()` (append to
    `aoi.local_tags`), and a logic routine with `new_routine()` (append to
    `aoi.routines`, then `Routine.insert_rung()`/`insert_st_line()` to
    populate it) -- then export it. To **modify** an existing AOI: get it
    from `project.controller.aois`, mutate `.parameters`/`.local_tags`/
    `.routines` in place, then export the same way -- no special-casing
    needed, matching the same pattern already proven for tags/UDTs/routines
    (see CLAUDE.md).

    Any DataType/AOI this one depends on (a parameter typed as a project UDT
    or another AOI, transitively) is automatically included as additional
    context via `_resolve_type_closure()` -- the same dependency-resolution
    logic already used for `export_routine()`'s/`export_datatype()`'s own
    context sections. `.local_tags` are walked for this same dependency
    resolution too (their own data types can pull in a UDT/AOI dependency).

    CAUTION -- structurally compared against one real Rockwell-authored AOI
    export (`AOI_SNTP_QUERY`, a fairly complex sample AOI), AND has since had
    real Studio 5000 import ATTEMPTS (not yet a single fully clean one) that
    found (and fixed) several more real gaps beyond the structural
    comparison: `new_aoi()`'s date format didn't match Rockwell's own
    ISO-8601-with-milliseconds convention; every real
    `<AddOnInstructionDefinition>` (target AND context) carries its own
    `<Dependencies>` block, which this wrapper didn't render at all before;
    an AOI's own routine may ONLY be named `"Logic"`/`"Prescan"`/
    `"Postscan"`/`"EnableInFalse"`, never a caller-chosen name (Studio
    rejected `"Invalid name for Add-On Instruction routine."` outright --
    see CLAUDE.md); an `Input`/`Output` parameter (unlike `InOut`) may
    NEVER be an array (Studio rejected `"Invalid array. Input or output
    parameter must be of supported elementary data type with no
    dimensions."` -- see CLAUDE.md); and an `Input`/`Output` parameter may
    ONLY use an elementary/atomic data type (`_AOI_ELEMENTARY_PARAM_TYPES`
    -- `BOOL`/`SINT`/`INT`/`DINT`/`LINT`/unsigned variants/`REAL`/`LREAL`),
    NEVER `STRING`, a UDT, or another AOI (Studio rejected `"Error creating
    'Parameter' (Input or output parameter must be of supported elementary
    data type.)"` for a STRING-typed Input parameter -- see CLAUDE.md).
    `EnableIn`/`EnableOut` (via
    `new_aoi_enable_parameters()`) and AOI `LocalTags` (via
    `new_aoi_local_tag()`) HAVE been confirmed working end-to-end in a real
    import. A GSV/SSV on `WallClockTime`/`ControllerDevice` in the AOI's own
    logic adds a bare `<WallClockTime Use="Reference">`-style element after
    `</AddOnInstructionDefinitions>`, matching a real Studio export (see
    `_referenced_gsv_objects()`). Test on a COPY of your
    project first, and expect this may still need further real-import-driven
    adjustment the same way `export_routine()` did (see CLAUDE.md's
    "Partial/context L5X exports" section for how many rounds that took).

    Args:
        project: The loaded project (from `load_acd()`/`to_controller()`)
            that owns `aoi` (or that you've just appended a brand-new `aoi`
            to).
        aoi: The AOI to export -- must already be an element of
            `project.controller.aois`.
        output_path: Destination `.L5X` file path.
        owner: Optional "Owner" attribute value, as in `export_routine()`.
        validate: Before writing, verify every struct-typed name reachable
            from `aoi.parameters`' AND `aoi.local_tags`' own declared types
            actually resolves (`_validate_aoi_parameters_resolve()`). Off by
            default.

    Raises:
        ValueError: if `aoi` isn't in `project.controller.aois`; if any of
            `aoi.routines` isn't named `"Logic"`/`"Prescan"`/`"Postscan"`/
            `"EnableInFalse"`; if any `Input`/`Output` (non-`InOut`)
            parameter is an array OR has a non-elementary data type
            (`STRING`/a UDT/another AOI); or (if `validate=True`) if a
            parameter's or local tag's type doesn't resolve. The first
            checks all run unconditionally (not gated by `validate=`) since
            they're certainties to fail a real Studio 5000 import, not
            "might be a problem" data-shape risks.
    """
    import datetime

    if not any(a is aoi for a in (project.controller.aois or [])):
        raise ValueError(
            "aoi not found in project.controller.aois -- append it there first "
            "(for a brand-new AOI) or pass the same AOI object obtained from "
            "project.controller.aois"
        )

    for routine in aoi.routines:
        if routine.name not in _AOI_RESERVED_ROUTINE_NAMES:
            raise ValueError(
                f"AOI routine name {routine.name!r} is not valid -- unlike a Program's "
                f"routine, an AddOnInstructionDefinition's own routine must be named one "
                f"of {sorted(_AOI_RESERVED_ROUTINE_NAMES)} (confirmed via a real Studio "
                f"5000 import rejection: \"Invalid name for Add-On Instruction routine.\"). "
                f"Rename it (typically to 'Logic') before exporting."
            )

    for p in aoi.parameters:
        if p.usage == "InOut":
            continue
        if p.dimensions:
            raise ValueError(
                f"AOI parameter {p.name!r} is an array (Dimensions={p.dimensions!r}) with "
                f"Usage={p.usage!r} -- Studio 5000 rejects this (\"Invalid array. Input or "
                f"output parameter must be of supported elementary data type with no "
                f"dimensions.\"). Only an InOut parameter may be an array; change Usage to "
                f"'InOut' or make {p.name!r} a scalar."
            )
        if p.data_type and p.data_type.upper() not in _AOI_ELEMENTARY_PARAM_TYPES:
            raise ValueError(
                f"AOI parameter {p.name!r} has DataType={p.data_type!r} with Usage={p.usage!r} "
                f"-- Studio 5000 rejects this (\"Error creating 'Parameter' (Input or output "
                f"parameter must be of supported elementary data type.)\"). Only an InOut "
                f"parameter may be a STRING/UDT/AOI-typed; change Usage to 'InOut' or make "
                f"{p.name!r} an elementary type ({sorted(_AOI_ELEMENTARY_PARAM_TYPES)})."
            )

    _sync_data_types_map(project)

    if validate:
        _validate_aoi_parameters_resolve(aoi, project.controller._data_types_map)

    referenced_type_names = set()
    for p in aoi.parameters:
        if p.data_type:
            referenced_type_names.add(p.data_type.upper())
    for lt in aoi.local_tags:
        if lt.data_type:
            referenced_type_names.add(lt.data_type.upper())

    referenced_data_types, referenced_aois = _resolve_type_closure(referenced_type_names, project)
    # aoi is the TARGET, never its own "Context" dependency, even if it
    # somehow ended up in the resolved closure (e.g. a LocalTag typed as
    # itself, which Logix disallows anyway, but guarded defensively).
    referenced_aois = [a for a in referenced_aois if a is not aoi]

    controller_name = project.controller.name
    export_date = datetime.datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    export_options = (
        "References NoRawData L5KData DecoratedData Context Dependencies "
        "ForceProtectedEncoding AllProjDocTrans"
    )

    data_types_xml = "".join(dt.to_xml() for dt in referenced_data_types)
    context_aois_xml = "".join(a.to_xml() for a in referenced_aois)
    # Same Use= rule already verified for export_routine()'s <Tag>/<Routine>
    # and export_datatype()'s <DataType>: only the element actually being
    # targeted carries Use="Target"; every other AOI in this wrapper is a
    # plain Context dependency with no Use= of its own.
    aoi_xml = _inject_use_attr(aoi.to_xml(), "AddOnInstructionDefinition", "Target")
    # Verified against a real Rockwell AOI export -- see
    # _inject_aoi_dependencies_xml()'s own docstring.
    aoi_xml = _inject_aoi_dependencies_xml(aoi_xml, referenced_data_types, referenced_aois)

    # A GSV/SSV on a controller object in the AOI's own logic -- verified
    # against a real Export Add-On Instruction (GSV(WallClockTime,...) ->
    # <WallClockTime Use="Reference"> right after </AddOnInstructionDefinitions>).
    # Module/Task references from an AOI's logic aren't verified, so only the
    # controller objects are emitted here.
    aoi_lines: List[str] = []
    for routine in aoi.routines:
        aoi_lines.extend(_routine_lines(routine) or [])
    _, _, gsv_objects = _referenced_gsv_objects(aoi_lines, project)

    owner_attr = f' Owner="{_escape_xml_attr(owner)}"' if owner else ""

    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<RSLogix5000Content SchemaRevision="{project.schema_revision}" '
        f'SoftwareRevision="{project.software_revision}" '
        f'TargetName="{_escape_xml_attr(aoi.name)}" '
        f'TargetType="AddOnInstructionDefinition" '
        f'TargetRevision="{_escape_xml_attr(aoi.revision)} {_escape_xml_attr(aoi.revision_extension or "")}" '
        f'TargetLastEdited="{_escape_xml_attr(aoi.edited_date)}"'
        f'{owner_attr} ContainsContext="true" ExportDate="{export_date}" '
        f'ExportOptions="{export_options}">\n'
        f'<Controller Use="Context" Name="{_escape_xml_attr(controller_name)}">\n'
        f'<DataTypes Use="Context">\n{data_types_xml}\n</DataTypes>\n'
        f'<AddOnInstructionDefinitions Use="Context">\n{context_aois_xml}{aoi_xml}\n'
        f'</AddOnInstructionDefinitions>\n'
        f'{_controller_references_xml([], gsv_objects)}'
        f'</Controller>\n'
        f'</RSLogix5000Content>\n'
    )

    Path(output_path).write_text(xml, encoding="utf-8")


# Returned Project Structures


# Import Export Interfaces
class ImportProject:
    """ "Interface to import an PLC project"""

    @abstractmethod
    def import_project(self) -> RSLogix5000Content:
        # Import Project Interface
        pass


class ExportProject:
    """ "Interface to export an PLC project"""

    @abstractmethod
    def export_project(self, project: RSLogix5000Content):
        # Export Project Interface
        pass


# Concreate examples of importing and exporting projects
@dataclass
class ImportProjectFromFile(ImportProject):
    """Import a Controller from an ACD stored on file"""

    filename: PathLike

    def import_project(self) -> RSLogix5000Content:
        # Import Project Interface
        export = ExportL5x(self.filename)
        try:
            return export.project
        finally:
            export.close()


@dataclass
class ExportProjectToFile(ExportProject):
    """Export a Controller to an ACD file"""

    filename: PathLike

    def export_project(self, project: RSLogix5000Content):
        # Concreate example of exporting a Project Object to an ACD file
        raise NotImplementedError


# Extracting/Compressing files from an ACD file Interfaces
class Extract:
    """Base class for all extract functions"""

    @abstractmethod
    def extract(self):
        # Interface for extracting database files
        pass


class Compress:
    """Base class for all compress functions"""

    @abstractmethod
    def compress(self):
        # Interface for extracting database files
        pass


# Concreate examples of extracting and compressing ACD files
@dataclass
class ExtractAcdDatabase(Extract):
    """Extract database files from a Logix ACD file"""

    filename: PathLike
    output_directory: PathLike

    def extract(self):
        # Implement the extraction of an ACD file
        unzip = Unzip(self.filename)
        unzip.write_files(self.output_directory)


@dataclass
class CompressAcdDatabase(Extract):
    """Compress database files to a Logix ACD file"""

    filename: PathLike
    output_directory: PathLike

    def compress(self):
        # Implement the compressing of an ACD file
        raise NotImplementedError


@dataclass
class ExtractAcdDatabaseRecordsToFiles(ExportProject):
    """Export all ACD databases to a raw database record tree"""

    filename: PathLike
    output_directory: PathLike

    def extract(self):
        # Implement the extraction of an ACD file
        database = AcdDatabase(self.filename, self.output_directory)
        database.extract_to_file()


@dataclass
class DumpCompsRecordsToFile(ExportProject):
    """
    Dump the Comps database to a folder. Each individual record can then be navigated and viewed.

    :param str filename: Filename of ACD file
    :param str output_directory: Location to store the records
    """

    filename: PathLike
    output_directory: PathLike

    def extract(self):
        export = ExportL5x(self.filename)
        with open(
            os.path.join(self.output_directory, "output.log"),
            "w",
        ) as log_file:
            DumpCompsRecords(export._cur, 0).dump(log_file=log_file)


@dataclass
class ConvertAcdToL5x(Extract):
    """Convert an ACD file to an L5X XML file.

    Parses the ACD binary databases (Comps.Dat, SbRegion.Dat, Comments.Dat)
    and serialises the in-memory project model to an L5X-compatible XML file
    that can be imported back into Studio 5000 Logix Designer.

    The output captures controller tags, programs, routines (ladder rungs),
    data types (UDTs), add-on instructions (AOIs), and hardware modules.

    :param PathLike acd_filename: Path to the source .ACD file.
    :param PathLike l5x_filename: Path for the output .L5X file.
    :param bool pretty_print: Pretty-print the XML output (default False).
        Off by default because minidom's pretty-printing puts whitespace-only
        lines between <Port> elements, and Studio 5000's import then reports
        "Required property 'Port' was missing" (upstream hutcheb/acd 3572c04).
        Real Studio exports are not pretty-printed either. Use True only for
        reading the file yourself.
    """

    acd_filename: PathLike
    l5x_filename: PathLike
    pretty_print: bool = False

    def extract(self):
        project = ImportProjectFromFile(self.acd_filename).import_project()
        raw_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + project.to_xml()
        if self.pretty_print:
            try:
                dom = xml.dom.minidom.parseString(raw_xml.encode("utf-8"))
                output = dom.toprettyxml(indent="  ", encoding="UTF-8").decode("utf-8")
                # minidom adds its own XML declaration; strip the duplicate header
                lines = output.splitlines()
                if lines and lines[0].startswith("<?xml"):
                    lines[0] = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                output = "\n".join(lines)
            except Exception:
                output = raw_xml
        else:
            output = raw_xml
        with open(self.l5x_filename, "w", encoding="utf-8") as f:
            f.write(output)

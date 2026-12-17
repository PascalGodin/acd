# Auto-split from the former acd/l5x/elements.py -- see CLAUDE.md's structural-cleanup notes.
import datetime
import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple, Union

from acd.l5x.message_config import message_parameters_xml
from acd.l5x.port_structures import PORT_STRUCTURES

from .base import (
    L5xElement,
    _escape_xml_attr,
    _list_section_xml,
    _multiline_xml_text,
    _sanitize_xml_text,
    _validate_rll_rung_syntax,
)
from .rendering import (
    _PRIMITIVE_RADIX,
    _SKIP_DECORATED,
    _array_index,
    _build_comments_xml,
    _decorated_primitive_value,
    _decorated_real_literal,
    _generate_decorated,
    _l5k_array_literal,
    _l5k_real_literal,
    _l5k_string_padded,
    _l5k_udt_literal,
    _string_literal_cdata,
    _tag_decorated_radix,
    _udt_array_to_xml,
    _udt_scalar_to_xml,
)
from .types import _PRIM, _clamped_string_len, _is_string_family_type, _string_family_capacity



def _type_contains_synthetic_aoi(dt, data_types_map, _seen=None) -> bool:
    """True if ``dt`` is, or (recursively) has a member typed as, a
    not-yet-real AOI's synthetic instance type. A UDT tag embedding such an
    AOI member can't get a correct <Data> value either (the AOI's real instance
    layout -- hidden BOOL host DINT, EnableIn/EnableOut -- is not guessable),
    so Studio must self-initialize the whole tag (issue #14)."""
    if dt is None:
        return False
    if getattr(dt, "_is_synthetic_aoi_instance", False):
        return True
    seen = _seen if _seen is not None else set()
    if id(dt) in seen:
        return False
    seen.add(id(dt))
    for m in getattr(dt, "members", None) or []:
        mdt = (m.data_type or "").upper()
        sub = data_types_map.get(mdt)
        if sub is not None and _type_contains_synthetic_aoi(sub, data_types_map, seen):
            return True
    return False

@dataclass
class Member(L5xElement):
    name: str
    data_type: str
    dimension: int
    radix: str
    hidden: bool
    target: Union[str, None]      # BIT members only; None omits the attribute
    # Doubles as an internal value-decode hint for a plain BOOL member (scalar
    # or array) -- see _decode_single_udt_element/_decode_scalar_member -- so
    # it is NOT None for those too, even though Studio's own L5X only ever
    # emits BitNumber= for a genuine BIT pseudo-member. to_xml() below strips
    # it back out for any non-BIT data_type; do not rely on "bit_number is
    # None" alone to mean "omit from XML" the way target does.
    bit_number: Union[int, None]
    external_access: str
    _byte_offset: int = 0
    _description: Union[str, None] = field(default=None)

    @property
    def description(self) -> Union[str, None]:
        if self._description is None:
            return None
        return ' '.join(self._description.replace('\r\n', '\n').replace('\r', '\n').split('\n')).strip()

    def to_xml(self) -> str:
        base = super().to_xml()
        if self.data_type != "BIT" and self.bit_number is not None:
            # A plain BOOL member (scalar or array) carries bit_number purely
            # as an internal data-table decode hint -- real Studio 5000 never
            # emits BitNumber= for it, only for a genuine BIT pseudo-member.
            # Found via a real UDT's BOOL[32] member ("Ons") emitting a
            # spurious BitNumber="0" not present in Studio's own export.
            base = re.sub(r'\s*BitNumber="[^"]*"', '', base, count=1)
        if not self._description:
            return base
        desc = _multiline_xml_text(self._description)
        desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        idx = base.index(">")
        return base[:idx + 1] + desc_xml + base[idx + 1:]

def new_member(name: str, data_type: str, dimension: int = 0,
               radix: Union[str, None] = None,
               description: Union[str, None] = None) -> Member:
    """Construct a new, plain (non-BIT, non-hidden) UDT `Member` for
    insertion into an existing (or brand-new) `DataType.members` list --
    e.g. to add a field to a UDT before calling `export_datatype()`.

    `radix` defaults to the conventional value for `data_type`
    (`_PRIMITIVE_RADIX` -- "Decimal" for integer types, "Float" for
    REAL/LREAL) if not given, or "NullType" for a struct-typed member
    (a UDT/AOI name, matching how a real Studio 5000 UDT member typed as
    another struct is declared).

    `dimension` must be an `int` (0 for a scalar member, matching every
    ACD-decoded Member) -- unlike `radix`/`description`, `None` is NOT a
    valid "use the default" sentinel here, even though it's an easy mistake
    to make by analogy with this function's other two params. A real caller
    made exactly this mistake (`dimension=None` for a scalar member) and it
    silently propagated all the way into an unrelated crash deep inside
    export rendering, well after this function returned -- raising here
    instead catches it immediately, at the actual point of the mistake.

    Byte offset is never included -- Member._byte_offset is a decode-only
    detail, never emitted in XML (Studio 5000 recomputes a UDT's real
    physical member layout itself on import), so a newly-authored member
    needs no offset of its own.

    Raises `ValueError` for `data_type.upper() == "BIT"` -- a BIT-overlay
    pseudo-member needs a real `target`/`bit_number` allocated against an
    existing UDT's own members (a hidden backing field, reused or newly
    created), which this function has no way to do since it isn't handed
    the owning `DataType` at all. It used to silently return a member with
    `target=None`/`bit_number=None` instead -- no exception, no warning --
    which committed/exported fine and only surfaced as a real Studio 5000
    "Import Data Type..." failure on `Target` three steps later (found via
    a real downstream report). Use `new_bit_member(data_type, name, ...)`
    instead, which allocates a real bit position the way Studio itself
    does.
    """
    if data_type.upper() == "BIT":
        raise ValueError(
            "new_member(): can't create a BIT-type member this way -- a BIT-overlay "
            "pseudo-member needs a real bit position allocated against the owning "
            "DataType's own members (a hidden backing field, reused or newly created). "
            "Use new_bit_member(data_type, name, description=None) instead."
        )
    if dimension is None:
        raise ValueError(
            "new_member(): dimension must be an int (0 for a scalar member), not None -- "
            "unlike radix/description, None is not a valid 'use the default' value here."
        )
    if radix is None:
        radix = _PRIMITIVE_RADIX.get(data_type.upper(), "NullType")
    return Member(
        name, name, data_type, dimension, radix, False, None, None,
        "Read/Write", _description=description,
    )


# Rockwell packs BIT-overlay members 8-per-byte into a hidden SINT "backing"
# member -- verified against multiple real UDTs (see CLAUDE.md's "BIT-overlay
# member Target resolution"). Used by new_bit_member() below to both find a
# free bit in an existing backing member and to size/name a newly-created one.
_BIT_BACKING_TYPE = "SINT"
_BIT_BACKING_NAME_PREFIX = "Z" * 10
_BIT_BACKING_NAME_TRUNCATE = 10


def new_bit_member(data_type: "DataType", name: str,
                    description: Union[str, None] = None) -> Member:
    """Construct a new BIT-overlay pseudo-member for `data_type`, allocating
    a real bit position the way Studio 5000 itself does -- the counterpart
    to `new_member()` for `data_type="BIT"`, which `new_member()` itself now
    refuses to build (see its own docstring for the real failure this
    replaces: a silently-broken member with no `target`/`bit_number` at all,
    committed/exported with no error, only caught by a real Studio 5000
    import rejecting the file on `Target`).

    Allocation order, mirroring Rockwell's own observed convention:
    1. Reuse a free bit in an existing HIDDEN member that already backs at
       least one other real BIT member on `data_type` (i.e. some other
       member's own `target` already points at it) and still has room --
       capacity is the backing member's own primitive size in bits (8 for
       SINT, the standard Rockwell packing for BIT groups; 16/32/64 for
       INT/DINT/LINT if a project happens to use a wider backing field).
       An arbitrary hidden member that ISN'T already backing anything is
       NEVER repurposed -- there's no way to tell from the object model
       alone whether it's actually free bit storage or something else
       entirely, so only a member with a verifiable BIT-backing role is
       ever treated as reusable.
    2. If no existing backing member has room, APPENDS a brand-new hidden
       SINT member to `data_type.members` (mutates it directly, the same
       way you'd otherwise `data_type.members.insert(...)` a `new_member()`
       result yourself) and targets bit 0 of it. Named
       `"Z"*10 + data_type.name[:10] + <next unused sequence number>`,
       mirroring the exact naming convention observed on real UDTs (e.g.
       `ZZZZZZZZZZItemWrk9`, `ZZZZZZZZZZBin_Sequen1`/`...10` -- see
       CLAUDE.md) as closely as possible, though this specific
       CREATE-a-new-backing-member path has not itself been independently
       verified against a real Studio 5000 import (the REUSE path needs no
       invented data at all -- it only points at an already-real member).
       Since Studio recomputes a UDT's actual physical layout/object IDs
       from the imported XML regardless (`Member._byte_offset` is never
       emitted, see `new_member()`), the backing member's NAME is the only
       real judgment call left here -- mirroring Rockwell's own convention
       is the closest available guess, not a confirmed requirement.

    Raises `ValueError` if `data_type` already has a member (case-
    insensitive) named `name`.
    """
    if any(m.name.lower() == name.lower() for m in data_type.members):
        raise ValueError(
            f"new_bit_member(): DataType {data_type.name!r} already has a member "
            f"named {name!r}"
        )

    used_by_backing: Dict[str, set] = {}
    for m in data_type.members:
        if m.data_type == "BIT" and m.target is not None and m.bit_number is not None:
            used_by_backing.setdefault(m.target, set()).add(m.bit_number)

    for m in data_type.members:
        if not m.hidden or m.name not in used_by_backing:
            continue
        prim = _PRIM.get(m.data_type.upper())
        if prim is None:
            continue
        capacity_bits = prim[1] * 8
        used = used_by_backing[m.name]
        free_bit = next((b for b in range(capacity_bits) if b not in used), None)
        if free_bit is not None:
            return Member(
                name, name, "BIT", 0, "Decimal", False, m.name, free_bit,
                "Read/Write", _description=description,
            )

    existing_names = {m.name.lower() for m in data_type.members}
    base_name = _BIT_BACKING_NAME_PREFIX + data_type.name[:_BIT_BACKING_NAME_TRUNCATE]
    i = 0
    while f"{base_name}{i}".lower() in existing_names:
        i += 1
    backing_name = f"{base_name}{i}"
    data_type.members.append(Member(
        backing_name, backing_name, _BIT_BACKING_TYPE, 0, "Decimal", True, None, None,
        "Read/Write",
    ))
    return Member(
        name, name, "BIT", 0, "Decimal", False, backing_name, 0,
        "Read/Write", _description=description,
    )

def new_tag(name: str, data_type: str, dimensions: Union[str, None] = None,
            description: Union[str, None] = None, value=None,
            external_access: str = "Read/Write") -> "Tag":
    """Construct a new, plain (Base, non-alias) `Tag` for insertion into
    `project.controller.tags` (controller scope) or a `Program.tags` list
    (program scope) before calling `export_routine()` -- e.g. to introduce
    a brand-new tag that new rung/ST logic references. Confirmed working
    end-to-end against real Studio 5000 (see CLAUDE.md "Native-import
    escape hatches" -- "creating a brand-new tag from scratch").

    `radix` is always derived from `data_type` (`_PRIMITIVE_RADIX`, e.g.
    "Decimal" for DINT, "Float" for REAL) -- or omitted (`None`) for a
    UDT-typed tag, matching every ACD-decoded struct-typed tag, which
    carries no Radix attribute of its own; there is no override parameter
    since a tag's Radix is never a free choice independent of its type the
    way a UDT member's occasionally is.

    `value`, if given, becomes `_initial_value` directly -- an int/float
    for a scalar primitive tag, or a dict/list matching the shape
    `_decode_udt_initial_value`/`_zero_value_for_member` would produce for
    a UDT-typed tag. Not validated against `data_type`/`dimensions` here;
    an omitted `value` (the default) simply renders as Studio's own zero
    default via the same `_zero_value_for_member`-style fallback every
    other tag's own rendering already goes through.

    `dimensions`, if given, is the comma-separated internal form (e.g.
    "10" or "4,3,2" -- NOT `Tag.to_xml()`'s own space-separated XML
    attribute rendering, which is handled automatically). Unlike
    `new_member()`'s `dimension`, `None` here really does mean "scalar" --
    `Tag.dimensions` (unlike `Member.dimension`) already uses `None` as its
    own scalar convention on every ACD-decoded tag, so there is no
    None-vs-0 ambiguity to guard against for this field.
    """
    # .get() with no default -- unlike new_member()'s "NullType" fallback --
    # returns None for a non-primitive (UDT/AOI) data_type, which is what a
    # real UDT-typed Tag.radix already is (see TagBuilder.build()).
    radix = _PRIMITIVE_RADIX.get(data_type.upper())
    return Tag(
        name, name, "Base", data_type, radix, external_access, None, dimensions,
        _comments=[("", description)] if description else [],
        _initial_value=value,
    )

@dataclass
class DataType(L5xElement):
    name: str
    family: str
    cls: str
    members: List[Member]
    _description: Union[str, None] = field(default=None)
    # Extra bytes a deleted-but-still-space-occupying member contributes to
    # this UDT's true physical size, on top of what summing visible members
    # gives -- see _get_type_size()'s docstring and DataTypeBuilder.build()
    # for how this is detected/estimated. 0 for the overwhelming majority of
    # UDTs (no deleted members at all).
    _dead_member_bytes: int = field(default=0)
    # True only for the best-effort stand-in `_synthetic_aoi_data_type()`
    # (acd/api.py) builds for a brand-new, not-yet-real AOI's instance
    # shape -- never set on a real ACD-decoded DataType (UDT or a real
    # AOI's own ControllerBuilder-seeded synthetic type). Tag.to_xml()
    # checks this to skip rendering a <Data> value entirely for an
    # instance of such a type -- see its own comment for why.
    _is_synthetic_aoi_instance: bool = field(default=False)

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "DataType"

    @property
    def _l5x_exclude(self) -> bool:
        return self.cls == "ProductDefined" or ":" in self.name

    def to_xml(self) -> str:
        base = super().to_xml()
        if not self._description:
            return base
        desc = _multiline_xml_text(self._description)
        desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        idx = base.index(">")
        return base[:idx + 1] + desc_xml + base[idx + 1:]


def new_datatype(name: str, description: Union[str, None] = None) -> DataType:
    """Construct a new, empty UDT `DataType` for insertion into
    `project.controller.data_types` -- e.g. to originate a brand-new type
    before populating it with `new_member()`/`new_bit_member()`.

    `family`/`cls` are always `"NoFamily"`/`"User"` -- the conventional
    values for a plain, user-created type (matching `DataTypeBuilder`'s own
    fallback for a real ACD-decoded type, and every hand-constructed
    `DataType` already used elsewhere in this codebase's own tests). There
    is no override parameter: `"StringFamily"` only applies to a
    string-family type, which isn't what this constructs, and `cls` values
    other than `"User"` (`"ProductDefined"`, `"IO"`) only ever apply to
    module-defined/built-in types, never a type a caller creates by hand.

    Starts with `.members` empty -- append the result of `new_member()`/
    `new_bit_member()` to populate it, the same way you already would for
    an existing UDT (see CLAUDE.md's "`export_datatype()` -- create/modify
    a UDT").
    """
    return DataType(name, name, "NoFamily", "User", [], _description=description)


def new_string_datatype(name: str, max_length: int, description: Union[str, None] = None) -> DataType:
    """Construct a new custom-length STRING-family `DataType` (e.g. a
    project's own `STRING_1500`/`STR_8192`-style type) for insertion into
    `project.controller.data_types` -- `new_datatype()` deliberately has no
    way to produce one (see its own docstring: `"StringFamily" only applies
    to a string-family type, which isn't what this constructs"`), and there
    was previously no `db_*`/constructor path to build one at all.

    Unlike `new_datatype()`, this returns a FULLY POPULATED type, not an
    empty one to build up via `new_member()` -- a string-family type's
    shape is always exactly the same two members (`LEN`: scalar `DINT`,
    `DATA`: `SINT[max_length]` with `Radix="ASCII"`), confirmed against a
    real project's own `STRING20` fixture type, so there's nothing for a
    caller to legitimately vary beyond the name/length/description already
    covered by this function's own parameters.

    `family="StringFamily"` is the ONE thing `_is_string_family_type()`
    (`elements/types.py`) checks to decide whether a type is a real string
    for Logix's own string instructions (`CONCAT`/`DTOS`/`MID`/`INSERT`/
    `FIND`/...) -- a lookalike UDT hand-built from `new_datatype()` +
    `new_member()` (LEN/DATA members, but `family="NoFamily"`) LOOKS
    identical on the surface but silently fails to work with any of them in
    Studio, a late/quiet failure mode rather than a loud one. `cls` is
    always `"User"` (a string-family type a caller creates by hand is never
    `"ProductDefined"`/`"IO"`, same reasoning as `new_datatype()`'s own
    fixed `cls`).

    `max_length` becomes `DATA`'s own `Dimension` -- `_string_family_capacity()`
    (`elements/types.py`) reads exactly this field back to determine the
    type's own character capacity, so this is the one value that actually
    matters beyond the type's name.
    """
    len_member = new_member("LEN", "DINT")
    data_member = new_member("DATA", "SINT", dimension=max_length, radix="ASCII")
    return DataType(name, name, "StringFamily", "User", [len_member, data_member],
                     _description=description)


# Maps primitive DataType names to their L5K zero-default value string.
# UDT, STRING, ALARM_DIGITAL, MESSAGE, and array types are intentionally omitted —
# they require complex structured L5K encoding that is not yet implemented.
_PRIMITIVE_L5K_ZERO: Dict[str, str] = {
    "BOOL":  "0",
    "SINT":  "0",
    "INT":   "0",
    "DINT":  "0",
    "LINT":  "0",
    "USINT": "0",
    "UINT":  "0",
    "UDINT": "0",
    "ULINT": "0",
    "REAL":  "0.00000000e+000",
    "LREAL": "0.00000000e+000",
}

@dataclass
class Tag(L5xElement):
    """`.description` (a property) is the tag's own whole-tag description,
    collapsed to one line -- for per-element/per-bit descriptions or the
    raw (uncollapsed, multi-line) whole-tag description, use `._comments`
    (a list of (path, text) tuples; path "" is the tag's own description).
    `._initial_value` is the decoded current value (int/float/list/dict
    depending on type) -- there is no separate "default value" concept
    exposed here. To edit a description, mutate the ("", ...) entry in
    `._comments` directly (no setter method exists) -- see CLAUDE.md's
    "Native-import escape hatches" for the only proven way to get a tag
    edit into a real ACD (export_routine(), not save_acd())."""

    name: str
    tag_type: str
    data_type: str
    radix: Union[str, None]
    external_access: str
    constant: Union[str, None]  # "true" for constants; None omits the attribute
    dimensions: Union[str, None]
    target: Union[str, None] = None  # AliasFor target; None for non-alias tags
    _data_table_instance: int = 0
    _comments: List[Tuple[str, str]] = field(default_factory=list)
    _initial_value: Union[List, int, float, None] = None
    _data_types_map: Dict[str, "DataType"] = field(default_factory=dict)
    # A MESSAGE tag's decoded MSG configuration (MessageParameters attributes, in
    # Studio's order), from acd.l5x.message_config. None when the tag isn't a
    # MESSAGE, was created in Python, or its configuration isn't one the decoder
    # covers -- then no <Data> is written and Studio keeps the tag's own.
    _message_params: Union[Dict[str, str], None] = None

    def __post_init__(self):
        super().__post_init__()
        if self.tag_type == "Alias":
            self._xml_attr_overrides = {"tag_type": "TagType", "target": "AliasFor"}

    @property
    def description(self) -> Union[str, None]:
        raw = next((d for p, d in self._comments if p == ''), None)
        if raw is None:
            return None
        return ' '.join(raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')).strip()

    @property
    def _l5x_exclude(self) -> bool:
        """Exclude tags with empty or non-identifier names (hex-address placeholders, etc.)."""
        return (
            not self.name
            or not (self.name[0].isalpha() or self.name[0] == "_")
            or ":" in self.name
            or self.name.startswith("__l0")
            or self.name.startswith("__CLONE")
        )

    # The real implementation lives in base.py (_sanitize_xml_text) so
    # rendering.py can share it without a model<->rendering import cycle --
    # kept as a static method here too since Tag._sanitize_xml_text(...) was
    # the existing call shape used elsewhere in this class.
    _sanitize_xml_text = staticmethod(_sanitize_xml_text)

    def to_xml(self) -> str:
        base = super().to_xml()

        # The <Tag> element's own Dimensions attribute uses SPACE-separated
        # values (e.g. Dimensions="4 3 2"), verified against a real 3D-array
        # tag's L5X export -- unlike the comma-separated storage format used
        # internally everywhere else (array indexing, <Array Dimensions=...>,
        # etc., which stays comma-separated and is unaffected by this).
        if self.dimensions:
            base = base.replace(
                f'Dimensions="{self.dimensions}"',
                f'Dimensions="{self.dimensions.replace(",", " ")}"',
            )

        # An Alias tag never shows its own DataType attribute (it has no
        # value of its own -- Studio 5000 infers the type from AliasFor) --
        # verified against real alias tags of multiple underlying types
        # (REAL, BOOL, ...). Only strip it from the opening tag itself;
        # self.data_type is still needed internally elsewhere (unused here
        # since data_xml is skipped entirely for Alias tags below).
        if self.tag_type == "Alias" and self.data_type:
            base = re.sub(r'\s*DataType="' + re.escape(self.data_type) + r'"', '', base, count=1)

        # --- Description child element ---
        # Find tag-level description: empty tag_reference means the tag itself.
        # Tags with multiple empty-ref entries (e.g. array-element bit descriptions
        # alongside the tag description) store the real tag description as the
        # longest entry — short entries like "Spare" or "End CIP" are element labels.
        candidates = [text for ref, text in self._comments if ref in ("", ".") and text]
        desc_raw = max(candidates, key=len) if candidates else None
        if desc_raw is not None:
            desc_raw = _multiline_xml_text(desc_raw)
        desc = self._sanitize_xml_text(desc_raw) if desc_raw else None
        desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>' if desc else ""

        # --- Data child element(s) ---
        # If _initial_value is available for a primitive type, emit <Data Format="Decorated">
        # with the actual values (scalar or array). Otherwise fall through to the default
        # zero-value L5K/Decorated rendering.
        # Alias tags never get a <Data> element at all (verified against real
        # alias tags) -- they have no value of their own, only a reference.
        data_xml = ""
        is_alias = self.tag_type == "Alias"

        # A tag typed as a not-yet-real AOI (see DataType._is_synthetic_aoi_instance
        # / _synthetic_aoi_data_type() in acd/api.py) gets NO <Data> element at
        # all, deliberately -- Rockwell's real internal AOI instance layout isn't
        # something we can reliably guess (see that function's own docstring),
        # and a guessed value was confirmed to trigger a real Studio 5000
        # "Data type mismatch" rejection once the AOI became real in the target
        # project but our guess didn't match Studio's own computed layout for it.
        # Omitting <Data> lets Studio self-initialize the tag when it creates
        # the AOI and the tag together, instead of asserting a shape we can't
        # verify. Once the AOI is real, _sync_data_types_map()'s setdefault
        # means this synthetic type is never used again for it -- rendering
        # then uses the real, ControllerBuilder-decoded instance shape.
        dt_key_check = self.data_type.split("[")[0].upper() if self.data_type else ""
        _resolved_dt_check = self._data_types_map.get(dt_key_check)
        is_synthetic_aoi_instance = _type_contains_synthetic_aoi(
            _resolved_dt_check, self._data_types_map
        )

        # A type in _SKIP_DECORATED (MESSAGE, ALARM_DIGITAL, AXIS_SERVO, ...)
        # gets NO <Data> element at all, regardless of whether an initial
        # value was successfully decoded -- these are Rockwell built-in
        # types with their own special, non-generic L5X serialization that
        # this library doesn't implement (the comment above _SKIP_DECORATED
        # already says "they use other formats"), but that was previously
        # only honored by the zero-value FALLBACK path (reached only when
        # self._initial_value is None). A type like MESSAGE is itself
        # usually resolvable as a real DataType (ControllerBuilder inserts
        # every RxDataTypeCollection entry, not just user ones -- see
        # "ALL_data_types_map" in builders_controller.py), so a MESSAGE tag
        # almost always HAS a decoded dict value and fell straight into the
        # generic UDT-scalar branch below instead, rendering it with the
        # same generic L5K-array-literal / <Structure> machinery used for an
        # ordinary UDT. Found via a real, well-diagnosed report: a MESSAGE
        # tag's own `Path`/`RemoteElement` members are raw SINT-array CIP
        # path bytes, not genuine string-family fields, but happened to
        # decode via the same {"LEN":...,"DATA":...} shape this generic
        # machinery uses for a real STRING-family member -- producing an L5K
        # literal (and Decorated <StructureMember DataType="STRING">
        # elements) that doesn't match Studio's own real, special-cased
        # MESSAGE serialization at all, which a real Studio 5000 import then
        # rejected outright ("Failed to set the 'Data' property (Requested
        # item could not be found.)"). These fields are also runtime-
        # populated (e.g. via COP(...) in ladder logic), never statically
        # configured, so the decoded "value" is frequently uninitialized
        # garbage anyway -- omitting <Data> entirely lets Studio keep
        # whatever the target project's own existing tag value already is,
        # the same precedent already established for a not-yet-real AOI
        # instance tag just above.
        is_skip_decorated_type = dt_key_check in _SKIP_DECORATED

        if dt_key_check == "MESSAGE" and self._message_params and not is_alias:
            data_xml = message_parameters_xml(self._message_params)

        if (
            not is_alias and not is_synthetic_aoi_instance
            and not is_skip_decorated_type and self._initial_value is not None
        ):
            dt_base = self.data_type.split("[")[0].upper() if self.data_type else ""
            iv = self._initial_value

            if not self.dimensions and isinstance(iv, dict) and _is_string_family_type(dt_base, self._data_types_map):
                # Scalar string-family tag (built-in STRING or a custom type
                # like STRING_20): Studio 5000 never uses Decorated for these
                # -- only Data Format="L5K" (array-literal [LEN,'text...'],
                # padded with $00 to the type's full capacity) and a separate
                # Data Format="String" Length="N" block with the plain quoted
                # text, verified against a real scalar STRING tag's L5X.
                text = iv.get("DATA", "")
                cap = _string_family_capacity(dt_base, self._data_types_map)
                length = _clamped_string_len(iv.get("LEN", 0), cap)
                l5k_body = f"[{length},{_l5k_string_padded(text, cap)}]"
                data_xml = (
                    f'<Data Format="L5K">\n<![CDATA[{l5k_body}]]>\n</Data>'
                    f'<Data Format="String" Length="{length}">\n'
                    f'{_string_literal_cdata(text, empty_quoted=True)}\n</Data>'
                )

            elif isinstance(iv, dict):
                # UDT scalar. Verified against a real project: this also
                # gets a <Data Format="L5K"> block alongside Decorated,
                # same as every other known-value tag shape (scalar
                # primitives, primitive arrays) -- previously only
                # Decorated was emitted here.
                #
                # <Structure DataType="..."> must preserve the real
                # DataType's own declared casing (e.g. "Timing", a project
                # UDT), not the all-uppercase dt_base used internally for
                # dict lookups -- verified against a real project's own
                # export of a "Timing"-typed tag, which a prior version
                # rendered as "TIMING". _udt_array_to_xml already got this
                # right (via its own display_name lookup); the scalar case
                # here never did.
                display_name = self._data_types_map.get(dt_base.upper())
                display_name = display_name.name if display_name is not None else dt_base
                l5k_udt_val = _l5k_udt_literal(dt_base, iv, self._data_types_map)
                body = (
                    f'<Structure DataType="{display_name}">'
                    f'{_udt_scalar_to_xml(dt_base, iv, self._data_types_map)}'
                    f'</Structure>'
                )
                data_xml = (
                    f'<Data Format="L5K">\n<![CDATA[{l5k_udt_val}]]>\n</Data>'
                    f'<Data Format="Decorated">\n{body}\n</Data>'
                )

            elif isinstance(iv, list) and iv and isinstance(iv[0], dict):
                # UDT array. Same L5K-block fix as the scalar case above --
                # verified against a real 25-element UDT array tag: the
                # real export has both L5K and Decorated blocks, previously
                # only Decorated was emitted.
                dim_str = self.dimensions or "1"
                body = _udt_array_to_xml(
                    dt_base, iv, dim_str, self._data_types_map
                )
                if body:
                    l5k_udt_val = _l5k_udt_literal(dt_base, iv, self._data_types_map)
                    data_xml = (
                        f'<Data Format="L5K">\n<![CDATA[{l5k_udt_val}]]>\n</Data>'
                        f'<Data Format="Decorated">\n{body}\n</Data>'
                    )

            elif dt_base in _PRIM:
                radix_attr = _tag_decorated_radix(self.radix, dt_base)

                if isinstance(iv, list):
                    # Array: emit every element at the tag's full declared
                    # length. A previous version omitted trailing zero
                    # elements -- that was never verified against real
                    # Studio 5000 output, and a real "Export Routine"
                    # sample directly contradicts it (a 256-element BOOL
                    # array was shown in full, not truncated). Worse: a
                    # truncated array was the likely trigger for a real
                    # Logix Designer crash (0x80004003 "Invalid pointer")
                    # during a native Import Routine attempt using a
                    # context tag built from this data -- so this is not
                    # just a cosmetic fidelity gap, do not reintroduce
                    # truncation here without solid verification first.
                    def _fmt_elem_val(val):
                        return _decorated_primitive_value(val, dt_base, radix_attr, in_array=True)

                    # NOTE: array-element comments go in the tag's standalone
                    # <Comments><Comment Operand="..."> block (see
                    # _build_comments_xml), never embedded inline here
                    # (verified: zero such occurrences in a real project).
                    # A multi-dimensional array's Index lists every
                    # dimension ("[0,1]"), as in Studio's own export.
                    try:
                        dims = [int(d) for d in (self.dimensions or "").split(",")]
                    except ValueError:
                        dims = []
                    if len(dims) < 2:
                        dims = [len(iv)]
                    elems_parts = []
                    for i in range(len(iv)):
                        val_attr = f'Value="{_fmt_elem_val(iv[i])}"'
                        elems_parts.append(
                            f'<Element Index="{_array_index(i, dims)}" {val_attr}/>'
                        )
                    elems = "".join(elems_parts)
                    dim_str = self.dimensions or "1"
                    # A primitive array tag with a known value gets BOTH a
                    # <Data Format="L5K"> block AND the <Data Format="Decorated">
                    # block, same as the scalar case below -- verified against a
                    # real 256-element BOOL array tag; previously only Decorated
                    # was emitted here, silently dropping L5K entirely (this was
                    # the likely trigger for a real Logix Designer crash during
                    # a native Import Routine attempt using this tag as context).
                    l5k_array_val = _l5k_array_literal(dt_base, iv)
                    data_xml = (
                        f'<Data Format="L5K">\n<![CDATA[{l5k_array_val}]]>\n</Data>'
                        f'<Data Format="Decorated">\n'
                        # Verified against a real project: a top-level tag's
                        # own <Array> Decorated element has no Name= attribute
                        # (unlike a nested ArrayMember inside a Structure,
                        # which does carry one) -- previously this incorrectly
                        # included Name="{self.name}".
                        f'<Array DataType="{dt_base}" '
                        f'Dimensions="{dim_str}" Radix="{radix_attr}">{elems}</Array>\n'
                        f'</Data>'
                    )
                else:
                    # Scalar primitive. Verified against a real project: a
                    # scalar tag with a known non-zero/non-default initial
                    # value gets BOTH a <Data Format="L5K"> block (like the
                    # zero-value fallback below already does) AND the
                    # <Data Format="Decorated"> block -- previously only the
                    # Decorated block was emitted, silently dropping L5K.
                    # The Decorated element itself is a <DataValue
                    # DataType="..." Radix="..." Value="..."/> -- previously
                    # this used the DataType name as the element name
                    # itself (e.g. <BOOL Name="Tag" .../>), which doesn't
                    # match Studio 5000's actual output at all.
                    val_str = _decorated_primitive_value(iv, dt_base, radix_attr, in_array=False)
                    if dt_base in ("BOOL", "BIT"):
                        l5k_val = val_str
                    elif isinstance(iv, float):
                        l5k_val = _l5k_real_literal(iv)
                    else:
                        l5k_val = str(int(iv))

                    data_xml = (
                        f'<Data Format="L5K">\n<![CDATA[{l5k_val}]]>\n</Data>'
                        f'<Data Format="Decorated">\n'
                        f'<DataValue DataType="{dt_base}" Radix="{radix_attr}" '
                        f'Value="{val_str}"/>\n'
                        f'</Data>'
                    )

        if not data_xml and not is_alias and not is_synthetic_aoi_instance and not is_skip_decorated_type:
            # Scalar primitives with no successfully-decoded initial value
            # (rare -- normally the branch above handles scalar primitives)
            # still get BOTH Format="L5K" and Format="Decorated" blocks at
            # the zero/default value, matching the pattern verified above
            # for the known-value case (e.g. a real scalar BOOL tag with
            # value 0 still shows both blocks, not just L5K).
            # Scalar STRING gets Format="L5K" (the L5K encoder handles it separately; we emit
            # nothing here — Decorated is not used for scalar STRING tags).
            # Everything else (UDTs, arrays, TIMER, COUNTER, etc.) gets Format="Decorated".
            dt_base = self.data_type.split("[")[0].upper() if self.data_type else ""
            l5k_zero = _PRIMITIVE_L5K_ZERO.get(dt_base) if not self.dimensions else None
            if l5k_zero is not None:
                zero_radix = _tag_decorated_radix(self.radix, dt_base)
                zero_value = (
                    _decorated_primitive_value(0, dt_base, zero_radix, in_array=False)
                    if dt_base in _PRIM and zero_radix in ("Binary", "ASCII") else l5k_zero
                )
                data_xml = (
                    f'<Data Format="L5K">\n<![CDATA[{l5k_zero}]]>\n</Data>'
                    f'<Data Format="Decorated">\n'
                    f'<DataValue DataType="{dt_base}" Radix="{zero_radix}" '
                    f'Value="{zero_value}"/>\n'
                    f'</Data>'
                )
            else:
                data_xml = ""

            if not data_xml and dt_base not in _SKIP_DECORATED and dt_base != "STRING":
                # Generate Decorated data for non-primitive / array types
                decorated = _generate_decorated(
                    dt_base, self.dimensions, self._data_types_map,
                    tag_name=self.name, comments=self._comments,
                )
                if decorated:
                    data_xml = decorated

        # --- Comments child element (element/member/bit descriptions) ---
        # Verified against a real L5X export: appears after <Description>
        # and before <Data>.
        comments_xml = _build_comments_xml(self.name, self._comments) if self._comments else ""

        if not desc_xml and not comments_xml and not data_xml:
            return base

        # Insert Description (if any), then Comments (if any), then Data (if any)
        # immediately after the opening tag.
        idx = base.index(">")
        return base[:idx + 1] + desc_xml + comments_xml + data_xml + base[idx + 1:]

@dataclass
class LocalTag(L5xElement):
    """Represents a local (non-public) tag inside an AOI (<LocalTag> in L5X)."""
    name: str
    data_type: str
    dimensions: Union[str, None]  # array size; None for scalars (omitted from XML)
    radix: Union[str, None]   # None for complex/UDT types (omitted from XML)
    external_access: str
    _description: Union[str, None] = field(default=None)

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "LocalTag"

    @property
    def _l5x_exclude(self) -> bool:
        """Exclude hex-address placeholders, empty names, and ACD-internal runtime tags."""
        return (
            not self.name
            or not (self.name[0].isalpha() or self.name[0] == "_")
            or ":" in self.name
            or self.name.startswith("__l0")
            or self.name.startswith("__CLONE")
        )

    def to_xml(self) -> str:
        base = super().to_xml()
        # Same SPACE-vs-comma-separated split as Tag.to_xml()/Parameter.to_xml()
        # -- needed now that a genuine multi-dimensional LocalTag (e.g.
        # "25,30") is possible; a single-dimension value has no comma and is
        # unaffected either way.
        if self.dimensions:
            base = base.replace(
                f'Dimensions="{self.dimensions}"',
                f'Dimensions="{self.dimensions.replace(",", " ")}"',
            )
        if not self._description:
            return base
        desc = _multiline_xml_text(self._description)
        desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        idx = base.index(">")
        return base[:idx + 1] + desc_xml + base[idx + 1:]

@dataclass
class Parameter(L5xElement):
    """Represents a public parameter of an AOI (<Parameter> in L5X)."""
    name: str
    tag_type: str       # always "Base"
    data_type: str
    usage: str          # "Input", "Output", or "InOut"
    radix: Union[str, None]   # None for complex types (omitted from XML)
    required: str       # "true" or "false"
    visible: str        # "true" or "false"
    external_access: Union[str, None]  # None for InOut (omitted, replaced by Constant)
    constant: Union[str, None]  # "false" for non-MESSAGE InOut, None otherwise (omitted)
    dimensions: Union[str, None]  # array size; None for scalars (omitted from XML)
    _description: Union[str, None] = field(default=None)

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "Parameter"

    @property
    def _l5x_exclude(self) -> bool:
        return (
            not self.name
            or not (self.name[0].isalpha() or self.name[0] == "_")
        )

    def to_xml(self) -> str:
        base = super().to_xml()
        # Same SPACE-separated-vs-comma-separated-internal-storage split as
        # Tag.to_xml() (see its own comment) -- needed now that a genuine
        # multi-dimensional InOut parameter (e.g. "25,30") is possible; a
        # single-dimension value has no comma and is unaffected either way.
        if self.dimensions:
            base = base.replace(
                f'Dimensions="{self.dimensions}"',
                f'Dimensions="{self.dimensions.replace(",", " ")}"',
            )
        if not self._description:
            return base
        desc = _multiline_xml_text(self._description)
        desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        idx = base.index(">")
        return base[:idx + 1] + desc_xml + base[idx + 1:]


# Rockwell's own "elementary" (atomic) data types -- the ONLY types a real
# Studio 5000 Input/Output AOI parameter may use; anything else (STRING, a
# UDT, another AOI, TIMER/COUNTER/...) requires usage="InOut". Confirmed via
# a real Studio 5000 import rejection of a STRING-typed Input parameter
# ("Error creating 'Parameter' (Input or output parameter must be of
# supported elementary data type.)") -- the same real error class as (and
# unifying with) the array-only-on-InOut rule below: an Input/Output
# parameter is passed by value/copied, so Rockwell restricts it to a single
# atomic value; anything requiring more (an array OR a structured type) must
# be passed by reference via InOut. `_PRIMITIVE_RADIX`'s own key set is
# exactly the non-BOOL half of this list (BOOL has no Radix attribute of its
# own in Rockwell's schema, so it's added separately here).
_AOI_ELEMENTARY_PARAM_TYPES = frozenset(_PRIMITIVE_RADIX) | {"BOOL"}


def new_aoi_parameter(name: str, data_type: str, usage: str = "Input",
                       dimension: Union[int, str, None] = None,
                       description: Union[str, None] = None,
                       required: Union[str, None] = None,
                       visible: Union[str, None] = None,
                       external_access: Union[str, None] = None) -> Parameter:
    """Construct a new public `Parameter` for insertion into an AOI's own
    `.parameters` list -- e.g. to add an Input/Output/InOut to a brand-new
    AOI (see `new_aoi()`) before calling `export_aoi()`.

    `usage` must be `"Input"`, `"Output"`, or `"InOut"`. `radix` is derived
    from `data_type` the same way `new_tag()` does (`None` for a UDT/AOI-
    typed parameter, matching every ACD-decoded struct-typed `Parameter`).

    `required`/`visible`/`external_access` default to this constructor's own
    original behavior when omitted (`None`): `required="true"`,
    `visible="true"`, and `external_access` following the real convention
    documented on the `Parameter` dataclass itself (Input/Output gets
    `"Read/Write"`; InOut gets `None`, replaced by `constant="false"` --
    the non-MESSAGE-type case; a MESSAGE-typed InOut parameter, which omits
    `Constant` too, isn't handled specially here). Pass an explicit string
    for any of the three to override -- e.g. to build the real `EnableIn`/
    `EnableOut` system-defined parameters every Studio-authored AOI carries
    (`Required="false"`, `Visible="false"`, `ExternalAccess="Read Only"` --
    see `new_aoi_enable_parameters()` for a ready-made pair instead of
    passing these by hand).

    `dimension`, if given, becomes the parameter's array size -- either a
    plain `int > 0` (a single dimension, e.g. `10`) or a `str` in the same
    comma-separated internal form `new_tag()`'s own `dimensions` parameter
    already uses for a genuine MULTI-dimensional array (e.g. `"25,30"` for
    a real `[25,30]` 2D array -- `new_tag()`'s own docstring has the full
    convention, including that a trailing `Tag.to_xml()`-style comma-to-
    space rendering happens automatically; not independently validated
    against real Studio 5000 dimension-count/size limits here, matching
    `new_tag()`'s own "trust the caller" convention for the string form).
    `None`/`0`/`""` means scalar, matching `Tag.dimensions`' own convention
    (not `Member.dimension`'s -- there is no `0`-means-scalar ambiguity to
    guard against here since this only ever produces a plain string-or-
    None, never a raw stored field). ONLY VALID for `usage="InOut"` -- a
    real Studio 5000 import rejects an array `Input`/`Output` parameter
    outright (`"Invalid array. Input or output parameter must be of
    supported elementary data type with no dimensions."`); raises
    `ValueError` immediately for `dimension` with any other `usage` rather
    than letting that surface only at import time. Confirmed via Rockwell's
    own Studio 5000 help (AOI Definition Editor, Parameters tab): array-ness
    is set purely through the Data Type field's own `TypeName[N]`/
    `TypeName[N,M]` syntax, the same as any regular tag -- there is no
    separate 1D-only restriction documented for an InOut parameter beyond
    the elementary-type-on-Input/Output rule above, which is why this was a
    real, not a platform, gap.

    `data_type` for `usage="Input"`/`"Output"` must be one of Rockwell's own
    "elementary" (atomic) types -- `_AOI_ELEMENTARY_PARAM_TYPES`: `BOOL`,
    `SINT`/`INT`/`DINT`/`LINT` (+ unsigned `U*` variants), `REAL`/`LREAL`.
    Confirmed via a real Studio 5000 import rejection of a STRING-typed
    Input parameter (`"Error creating 'Parameter' (Input or output
    parameter must be of supported elementary data type.)"`) -- raises
    `ValueError` immediately for any other type (`STRING`, a UDT, another
    AOI, `TIMER`/`COUNTER`/...) with `usage` other than `"InOut"`, same
    reasoning as the array check above: an `InOut` parameter is passed by
    reference, so Rockwell allows it to be a structured type OR an array;
    `Input`/`Output` are passed by value/copied and may only be a single
    scalar elementary value -- never both restrictions apply to `InOut`.
    """
    if usage not in ("Input", "Output", "InOut"):
        raise ValueError(
            f"new_aoi_parameter(): usage must be 'Input', 'Output', or 'InOut', not {usage!r}"
        )
    if usage != "InOut":
        if dimension:
            raise ValueError(
                f"new_aoi_parameter(): dimension is only valid for usage='InOut' -- Studio 5000 "
                f"rejects an array {usage} parameter (\"Invalid array. Input or output parameter "
                f"must be of supported elementary data type with no dimensions.\"). Use "
                f"usage='InOut' if {name!r} genuinely needs to be an array, or drop dimension "
                f"for a scalar {usage} parameter."
            )
        if data_type.upper() not in _AOI_ELEMENTARY_PARAM_TYPES:
            raise ValueError(
                f"new_aoi_parameter(): {usage} parameter {name!r} must be an elementary data "
                f"type ({sorted(_AOI_ELEMENTARY_PARAM_TYPES)}), not {data_type!r} -- Studio 5000 "
                f"rejects this (\"Error creating 'Parameter' (Input or output parameter must be "
                f"of supported elementary data type.)\"). Use usage='InOut' if {name!r} "
                f"genuinely needs to be a STRING/UDT/AOI-typed parameter."
            )
    radix = _PRIMITIVE_RADIX.get(data_type.upper())
    if usage == "InOut":
        default_external_access = None
        constant = "false"
    else:
        default_external_access = "Read/Write"
        constant = None
    # A str is trusted as-is (already the comma-separated internal form,
    # e.g. "25,30" for a real multi-dimensional array -- see this
    # function's own docstring); an int keeps the original single-dimension
    # behavior unchanged.
    if isinstance(dimension, str):
        dimensions = dimension if dimension else None
    else:
        dimensions = str(dimension) if dimension else None
    return Parameter(
        name, name, "Base", data_type, usage, radix,
        required if required is not None else "true",
        visible if visible is not None else "true",
        external_access if external_access is not None else default_external_access,
        constant, dimensions, _description=description,
    )


def new_aoi_enable_parameters() -> Tuple[Parameter, Parameter]:
    """Construct the `EnableIn`/`EnableOut` system-defined BOOL parameter
    pair every real Studio-authored AOI carries automatically (confirmed
    present, with these exact attributes, on every real
    `<AddOnInstructionDefinition>` checked against a real Rockwell AOI
    export -- see CLAUDE.md's AOI verification notes) -- `new_aoi()` itself
    does NOT add these, since hand-getting `Required`/`Visible`/
    `ExternalAccess` right via a bare `new_aoi_parameter()` call is easy to
    get subtly wrong.

    Returns `(enable_in, enable_out)`; append both to a new AOI's
    `.parameters` (typically first, before any user-defined parameters,
    matching real Studio placement) before calling `export_aoi()`.
    """
    enable_in = new_aoi_parameter(
        "EnableIn", "BOOL", usage="Input",
        required="false", visible="false", external_access="Read Only",
    )
    enable_out = new_aoi_parameter(
        "EnableOut", "BOOL", usage="Output",
        required="false", visible="false", external_access="Read Only",
    )
    return enable_in, enable_out


def new_aoi_local_tag(name: str, data_type: str, dimension: Union[int, str, None] = None,
                       description: Union[str, None] = None) -> LocalTag:
    """Construct a new `LocalTag` (private, non-public AOI storage -- scratch
    values/internal state that shouldn't be a visible Input/Output/InOut
    parameter) for insertion into an AOI's own `.local_tags` list -- e.g. to
    add scratch storage to a brand-new AOI (see `new_aoi()`) before calling
    `export_aoi()`.

    `radix` is derived from `data_type` the same way `new_tag()`/
    `new_aoi_parameter()` do (`None` for a UDT-typed local tag).
    `external_access` is always `"Read/Write"`, matching a real ACD-decoded
    `LocalTag` whose own extended record doesn't declare one
    (`LocalTagBuilder`'s own fallback, `acd/l5x/elements/builders_routine.py`)
    -- there is no `Usage`/`Required`/`Visible` concept for a LocalTag at
    all, unlike `Parameter`.

    `dimension`, if given, becomes the tag's array size -- either a plain
    `int > 0` (a single dimension) or a `str` in the same comma-separated
    internal form as `new_tag()`/`new_aoi_parameter()`'s own multi-
    dimensional convention (e.g. `"25,30"`); `None`/`0`/`""` means scalar.
    """
    radix = _PRIMITIVE_RADIX.get(data_type.upper())
    if isinstance(dimension, str):
        dimensions = dimension if dimension else None
    else:
        dimensions = str(dimension) if dimension else None
    return LocalTag(
        name, name, data_type, dimensions, radix, "Read/Write",
        _description=description,
    )


@dataclass
class Module(L5xElement):
    """Represents a Logix hardware module (<Module> in L5X)."""
    name: str
    catalog_number: str
    vendor: int
    product_type: int
    product_code: int
    major: int
    minor: int
    parent_module: str
    parent_mod_port_id: int
    inhibited: str
    major_fault: str
    # Private fields (not serialised as XML attributes)
    _ekey_state: str = field(default="CompatibleModule")
    _slot: int = field(default=0)
    _ip_address: str = field(default="")
    _backplane_slot: Union[int, None] = field(default=None)
    _chassis_size: Union[int, None] = field(default=None)
    _port_child_counts: Dict[int, int] = field(default_factory=dict)
    # Communications / ExtendedProperties / Description (optional)
    _description: str = field(default="")
    _comm_method: Union[str, None] = field(default=None)
    # Each entry: (name, rpi_str, conn_type_str)
    _connections: List[Tuple[str, str, str]] = field(default_factory=list)
    _extended_properties: str = field(default="")

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "Module"

    def to_xml(self) -> str:
        # Hash-named drive peripherals have no Name attribute in Logix-exported L5X.
        name_attr = "" if self.name == "?" else f'Name="{self.name}" '
        attrs = (
            f'{name_attr}'
            f'CatalogNumber="{self.catalog_number}" '
            f'Vendor="{self.vendor}" '
            f'ProductType="{self.product_type}" '
            f'ProductCode="{self.product_code}" '
            f'Major="{self.major}" '
            f'Minor="{self.minor}" '
            f'ParentModule="{self.parent_module}" '
            f'ParentModPortId="{self.parent_mod_port_id}" '
            f'Inhibited="{self.inhibited}" '
            f'MajorFault="{self.major_fault}"'
        )

        # Optional <Description>
        desc_xml = ""
        if self._description:
            desc = _multiline_xml_text(self._description)
            desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'

        ekey = f'<EKey State="{self._ekey_state}"/>'
        ports = self._build_ports_xml()

        # <Communications> section — only emitted when a CommMethod is known.
        comm_xml = ""
        if self._comm_method is not None:
            conn_parts: List[str] = []
            for (conn_name, rpi_str, conn_type) in self._connections:
                safe_name = _escape_xml_attr(conn_name)
                # Derive InputTag / OutputTag stubs based on connection type.
                if conn_type == "Output":
                    tag_stubs = (
                        '<OutputTag ExternalAccess="Read/Write">'
                        '<Comments/>'
                        '</OutputTag>'
                    )
                else:
                    # Input or InputOutput: include both stubs.
                    tag_stubs = (
                        '<InputTag ExternalAccess="Read Only">'
                        '<Comments/>'
                        '</InputTag>'
                        '<OutputTag ExternalAccess="Read/Write">'
                        '<Comments/>'
                        '</OutputTag>'
                    )
                conn_parts.append(
                    f'<Connection Name="{safe_name}" RPI="{rpi_str}" Type="{conn_type}"'
                    f' EventID="0" ProgrammaticallySendEventTrigger="false" Unicast="false">'
                    f'{tag_stubs}'
                    f'</Connection>'
                )
            joined = "".join(conn_parts)
            connections_xml = f'<Connections>{joined}</Connections>' if joined else '<Connections/>'
            comm_xml = (
                f'<Communications CommMethod="{self._comm_method}">'
                f'{connections_xml}'
                f'</Communications>'
            )

        # <ExtendedProperties> section — only emitted when public data is known.
        ext_xml = ""
        if self._extended_properties:
            ext_xml = f'<ExtendedProperties><public>{self._extended_properties}</public></ExtendedProperties>'

        return f'<Module {attrs}>{desc_xml}{ekey}{ports}{comm_xml}{ext_xml}</Module>'

    def _build_ports_xml(self) -> str:
        """Build the <Ports>...</Ports> XML section for this module.

        Looks up the port structure from PORT_STRUCTURES by (vendor, product_type,
        product_code). Falls back to <Ports/> if the catalog number is not in the table.
        """
        key = (self.vendor, self.product_type, self.product_code)
        port_defs = PORT_STRUCTURES.get(key)
        if port_defs is None:
            return '<Ports/>'

        is_root = (self.major_fault == "true")
        port_parts: List[str] = []

        for pd in port_defs:
            # --- Upstream direction ---
            # Root modules (self-parenting CPU) have all ports downstream.
            # For other modules: if upstream_fixed=True, use the static upstream_port value.
            # If upstream_fixed=False, determine from parent_mod_port_id (the port on the
            # parent module that this module connects through — when that matches port_id,
            # this port faces upstream).
            if is_root:
                upstream_str = "false"
            elif pd.upstream_fixed:
                upstream_str = "true" if pd.upstream_port else "false"
            else:
                upstream_str = "true" if pd.port_id == self.parent_mod_port_id else "false"

            # --- Address attribute ---
            if pd.address_mode == "omit":
                addr_attr = ""
            elif pd.address_mode == "slot":
                # Non-upstream ICP ports (remote chassis owner): use _backplane_slot if known.
                if upstream_str == "false" and self._backplane_slot is not None:
                    addr_attr = f' Address="{self._backplane_slot}"'
                else:
                    addr_attr = f' Address="{self._slot if self._slot != 0xFFFFFFFF else 0}"'
            elif pd.address_mode == "zero":
                addr_attr = ' Address="0"'
            else:  # "empty" — use IP from binary if present, else omit value
                addr_attr = f' Address="{self._ip_address}"'

            # --- Bus element ---
            # Bus is only emitted on downstream (Upstream="false") ports.
            # upstream ports never carry a Bus element.
            is_upstream = (upstream_str == "true")
            bus_xml = self._bus_xml(pd, is_upstream)

            if bus_xml:
                port_parts.append(
                    f'<Port Id="{pd.port_id}"{addr_attr} Type="{pd.port_type}" Upstream="{upstream_str}">\n'
                    f'{bus_xml}\n'
                    f'</Port>\n'
                )
            else:
                port_parts.append(
                    f'<Port Id="{pd.port_id}"{addr_attr} Type="{pd.port_type}" Upstream="{upstream_str}"/>\n'
                )

        return f'<Ports>\n{"".join(port_parts)}</Ports>\n'

    def _bus_xml(self, pd, is_upstream: bool) -> str:
        """Return the Bus XML string for a port, or '' if no Bus element should be emitted.

        Bus elements are only present on downstream (Upstream=false) ports.
        """
        if is_upstream:
            return ""
        mode = pd.bus_mode
        if mode == "none":
            return ""
        if mode == "always":
            return "<Bus/>"
        if mode.startswith("fixed:"):
            # Use binary chassis size when available (read from RxDataCollection);
            # fall back to the hardcoded port_structures value.
            if self._chassis_size is not None:
                return f'<Bus Size="{self._chassis_size}"/>'
            size = mode.split(":")[1]
            return f'<Bus Size="{size}"/>'
        if mode == "children_or_none":
            child_count = self._port_child_counts.get(pd.port_id, 0)
            if self._chassis_size is not None:
                child_count = max(child_count, self._chassis_size)
            if child_count == 0:
                return ""
            return f'<Bus Size="{child_count}"/>'
        # "children" mode: child count, but never less than _chassis_size when known
        # (handles remote chassis with empty slots not represented as child modules).
        child_count = self._port_child_counts.get(pd.port_id, 0)
        if self._chassis_size is not None:
            child_count = max(child_count, self._chassis_size)
        return f'<Bus Size="{child_count}"/>'

@dataclass
class Routine(L5xElement):
    """`.rungs[i]` is the plain-text ladder logic for rung i (`.type` is
    usually "RLL"; "ST" routines have their text in `._st_lines` instead,
    `.rungs` empty). `._rung_comments` maps a rung index to its comment
    text. `._rung_ids[i]` is the integer object_id patch_rungs() needs to
    identify rung i for a write-back edit -- NOT the same as its index i --
    or `None` for a rung inserted via `insert_rung()` that doesn't exist in
    the source file yet (only `export_routine()` can write that back, not
    `patch_rungs()`). Use `insert_rung()`/`delete_rung()` rather than
    mutating `.rungs`/`._rung_ids`/`._rung_comments` directly -- keeping all
    three in sync by hand is easy to get wrong."""

    name: str
    type: str
    rungs: List[str]
    _rung_ids: List[int] = field(default_factory=list)
    _rung_comments: Dict[int, str] = field(default_factory=dict)
    _description: Union[str, None] = field(default=None)
    _st_lines: List[str] = field(default_factory=list)
    # The routine's own real Comps.Dat object_id if this Routine was decoded
    # from a real ACD (ProgramBuilder/AoiBuilder set this), or None if it was
    # created fresh via new_routine()/db_new_routine() and has never actually
    # been imported into any real Studio 5000 project. See
    # _referenced_called_routines()'s own usage (acd/api.py) for why this
    # distinction is load-bearing, not just informational: a JSR-called
    # sibling routine that ISN'T real yet must never be exported as a bare
    # Use="Reference" stub (which tells Studio "this already exists, don't
    # worry about it") -- real Studio 5000 crashed outright (a fatal
    # RxE_NOT_FOUND error, not a normal import rejection) when asked to
    # resolve a Reference stub naming a routine it has no record of at all.
    _source_object_id: Union[int, None] = field(default=None)

    def to_xml(self) -> str:
        desc_xml = ""
        if self._description:
            desc = _multiline_xml_text(self._description)
            desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'

        content = ""
        if self.type == "RLL" and self.rungs:
            rung_xmls = []
            for i, rung_text in enumerate(self.rungs):
                text = (rung_text or "").strip()
                if not text:
                    continue
                comment_xml = ""
                if i in self._rung_comments:
                    comment_text = self._rung_comments[i].replace('\r\n', '\n').replace('\r', '\n')
                    comment_xml = f'<Comment><![CDATA[{comment_text}]]></Comment>'
                rung_xmls.append(
                    f'<Rung Number="{i}" Type="N">'
                    f'{comment_xml}'
                    f'<Text><![CDATA[{text}]]></Text>'
                    f'</Rung>'
                )
            if rung_xmls:
                content = f'<RLLContent>{"".join(rung_xmls)}</RLLContent>'
        elif self.type == "ST" and self._st_lines:
            line_xmls = [
                f'<Line Number="{i}"><![CDATA[{text}]]></Line>'
                for i, text in enumerate(self._st_lines)
            ]
            content = f'<STContent>{"".join(line_xmls)}</STContent>'
        return f'<Routine Name="{_escape_xml_attr(self.name)}" Type="{self.type}">{desc_xml}{content}</Routine>'

    def insert_rung(self, index: int, text: str, comment: Union[str, None] = None) -> None:
        """Insert a new rung at `index`, shifting every existing rung at or
        after that position -- including its own `_rung_comments` entry, if
        any -- up by one.

        Doing this by hand (`routine.rungs.insert(index, text)` plus
        manually re-keying every `_rung_comments` entry at or after
        `index`) is a real footgun: getting the shift boundary wrong
        silently attaches an existing comment to the wrong rung. This
        method does both atomically.

        The new rung has no real ACD object_id (it doesn't exist in the
        source file yet), so `_rung_ids` gets a `None` placeholder at this
        position to keep it the same length as `.rungs`. This is harmless
        for `export_routine()` (which only ever reads `.rungs`/
        `._rung_comments`, never `_rung_ids`) -- but `patch_rungs()` can
        only edit an EXISTING rung's text, identified by a real object_id
        in `_rung_ids`, never create a new one. Use `export_routine()` for
        a routine containing a newly-inserted rung.

        For an RLL routine, `text` is checked with `_validate_rll_rung_syntax()`
        (unbalanced brackets, a one-member `"[...]"` branch group) before
        being inserted -- raises `ValueError` instead of accepting
        obviously-malformed rung text that would only be caught later by a
        real Studio 5000 import.

        Raises `ValueError` if `self.type != "RLL"` -- an ST routine's real
        source lives in `._st_lines` (see `insert_st_line()`), not `.rungs`;
        this used to silently accept the call, writing into a slot
        `export_routine()` never reads for an ST routine, so the "edit"
        looked successful (no exception) but never actually reached the
        exported L5X, while the routine's real content stayed untouched.
        """
        if self.type != "RLL":
            raise ValueError(
                f"insert_rung() only applies to an RLL routine (routine {self.name!r} "
                f"has type {self.type!r}) -- an ST routine's source lives in "
                f"._st_lines, not .rungs; use insert_st_line() instead."
            )
        _validate_rll_rung_syntax(text)
        self.rungs.insert(index, text)
        self._rung_ids.insert(index, None)
        self._rung_comments = {
            (i + 1 if i >= index else i): c for i, c in self._rung_comments.items()
        }
        if comment is not None:
            self._rung_comments[index] = comment

    def delete_rung(self, index: int) -> None:
        """Delete the rung at `index`, dropping its own comment (if any)
        and shifting every later rung's `_rung_comments` entry down by one
        to match -- the same footgun as `insert_rung()`, in reverse.

        Raises `ValueError` if `self.type != "RLL"` -- see `insert_rung()`'s
        docstring for why this guard exists.
        """
        if self.type != "RLL":
            raise ValueError(
                f"delete_rung() only applies to an RLL routine (routine {self.name!r} "
                f"has type {self.type!r}) -- an ST routine's source lives in "
                f"._st_lines, not .rungs; use delete_st_line() instead."
            )
        del self.rungs[index]
        del self._rung_ids[index]
        self._rung_comments = {
            (i - 1 if i > index else i): c for i, c in self._rung_comments.items() if i != index
        }

    def insert_st_line(self, index: int, text: str) -> None:
        """Insert a new ST source line at `index`, shifting every existing
        line at or after that position down by one -- the ST counterpart
        to `insert_rung()`. Unlike a rung, an ST line has no per-line
        comment or object-id tracking to keep in sync, so this is a plain
        list insert, but exists (rather than just `._st_lines.insert(...)`)
        for symmetry with the RLL surface and its own type guard.

        Raises `ValueError` if `self.type != "ST"`.
        """
        if self.type != "ST":
            raise ValueError(
                f"insert_st_line() only applies to an ST routine (routine {self.name!r} "
                f"has type {self.type!r}) -- an RLL routine's source lives in "
                f".rungs, not ._st_lines; use insert_rung() instead."
            )
        self._st_lines.insert(index, text)

    def delete_st_line(self, index: int) -> None:
        """Delete the ST source line at `index` -- the ST counterpart to
        `delete_rung()`.

        Raises `ValueError` if `self.type != "ST"`.
        """
        if self.type != "ST":
            raise ValueError(
                f"delete_st_line() only applies to an ST routine (routine {self.name!r} "
                f"has type {self.type!r}) -- an RLL routine's source lives in "
                f".rungs, not ._st_lines; use delete_rung() instead."
            )
        del self._st_lines[index]


def new_routine(name: str, routine_type: str, description: Union[str, None] = None) -> "Routine":
    """Construct a new, empty `Routine` ("RLL" or "ST") for insertion into an
    existing Program's `.routines` list -- e.g. to introduce a brand-new
    routine before populating it with `insert_rung()`/`insert_st_line()`.

    `routine_type` must be exactly `"RLL"` or `"ST"` (case-sensitive, matching
    every ACD-decoded Routine's own `.type`) -- raises `ValueError` for
    anything else, rather than silently accepting a routine type this
    library can't actually populate or export (FBD/SFC routine content isn't
    supported at all, see CLAUDE.md's "Known limitations").

    The new routine starts with both `.rungs` and `._st_lines` empty -- use
    `insert_rung()` (RLL) or `insert_st_line()` (ST) to add content; both
    already raise a clear error if called against the wrong routine type
    (see CLAUDE.md's "RLL rung edit primitives silently accepted being
    called on ST routines"), so there's no separate guard needed here beyond
    picking a valid `routine_type` up front.

    If appending the result to an AOI's own `.routines` (rather than a
    Program's), `name` is NOT free-form the way a Program routine's is --
    Rockwell only accepts `"Logic"`/`"Prescan"`/`"Postscan"`/
    `"EnableInFalse"` for a routine directly under an
    AddOnInstructionDefinition (confirmed via a real Studio 5000 import
    rejection of a differently-named routine: `"Invalid name for Add-On
    Instruction routine."`) -- this constructor doesn't know which
    collection you're about to append its result to, so it can't enforce
    this itself; `export_aoi()`/`ProjectDB.new_routine(..., aoi_name=...)`
    both do. Use `aoi_name=` on `insert_rung()`/`insert_st_line()`/
    `get_routine()`/`export_routine()`/etc. (`acd.l5x.project_db`) to
    disambiguate an AOI's `"Logic"` routine from every other AOI's own
    `"Logic"` routine, instead of renaming it to something distinctive.
    """
    if routine_type not in ("RLL", "ST"):
        raise ValueError(
            f"new_routine(): routine_type must be 'RLL' or 'ST', not {routine_type!r} -- "
            "FBD/SFC routine content isn't supported by this library at all."
        )
    return Routine(name, name, routine_type, [], _description=description)


@dataclass
class AOI(L5xElement):
    name: str
    revision: str
    revision_extension: Union[str, None]  # None if absent (omitted from XML)
    vendor: Union[str, None]  # None if absent (omitted from XML)
    execute_prescan: str
    execute_postscan: str
    execute_enable_in_false: str
    created_date: str
    created_by: str
    edited_date: str
    edited_by: str
    software_revision: str
    parameters: List[Parameter]
    local_tags: List[LocalTag]
    routines: List[Routine]
    _description: Union[str, None] = field(default=None)
    _revision_note: str = field(default="")

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "AddOnInstructionDefinition"

    def to_xml(self) -> str:
        base = super().to_xml()
        idx = base.index(">")
        inject = ""
        if self._description:
            desc = _multiline_xml_text(self._description)
            inject += f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        if self._revision_note:
            note = _multiline_xml_text(self._revision_note)
            inject += f'<RevisionNote>\n<![CDATA[{note}]]>\n</RevisionNote>'
        return base[:idx + 1] + inject + base[idx + 1:]


def _normalize_execute_flag(value: Union[bool, str], param_name: str) -> str:
    """Normalize an `execute_prescan`/`execute_postscan`/
    `execute_enable_in_false`-style argument (accepts either a real `bool`
    or the literal string `"true"`/`"false"`, case-insensitive) to the
    lowercase string form these `AOI` fields are always stored/rendered
    as. Raises `ValueError` for anything else, rather than silently
    stringifying a wrong-shaped value (e.g. `1`) into something that LOOKS
    like a valid flag but isn't.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower()
    raise ValueError(
        f"{param_name} must be a bool or the string 'true'/'false' (case-insensitive), "
        f"not {value!r}."
    )


def new_aoi(name: str, description: Union[str, None] = None,
            execute_prescan: Union[bool, str] = False,
            execute_postscan: Union[bool, str] = False,
            execute_enable_in_false: Union[bool, str] = False) -> AOI:
    """Construct a new, empty `AOI` for insertion into
    `project.controller.aois` -- e.g. to originate a brand-new Add-On
    Instruction before populating it with `new_aoi_parameter()` and a logic
    routine (`new_routine()`/`Routine.insert_rung()`, or `db_new_routine(...,
    aoi_name=...)`/`db_insert_rung()` at the `db_*` layer).

    `execute_prescan`/`execute_postscan`/`execute_enable_in_false` (each a
    `bool` or `"true"`/`"false"` string, default `False`/`"false"` --
    preserving this constructor's original, pre-existing behavior) control
    whether Studio 5000 will actually CALL the correspondingly-named
    `"Prescan"`/`"Postscan"`/`"EnableInFalse"` routine if/when one is added
    via `new_routine()`/`db_new_routine(..., aoi_name=...)`. Getting this
    wrong is a SILENT failure, not a loud one: an AOI with a fully-populated
    `Prescan` routine but `ExecutePrescan="false"` imports into Studio with
    no error at all -- the routine shows up in the AOI editor, its checkbox
    just stays unticked, so the routine never actually runs. Confirmed via a
    real, Rockwell-authored AOI (`AOI_SNTP_QUERY`, verified against its own
    real L5X export AND the real ACD it lives in) that has
    `ExecutePrescan="true"` in practice -- `"false"` was never a universal
    default, just this constructor's own original fixed choice (kept as the
    DEFAULT here for backward compatibility, not because it's usually
    correct). `ProjectDB.new_routine()`/`db_new_routine()` ALSO set the
    matching flag to `"true"` automatically as a side effect of creating a
    `"Prescan"`/`"Postscan"`/`"EnableInFalse"` routine on an AOI (a routine
    with the flag off is never a state anyone actually wants) -- these
    constructor parameters are for setting a flag `True` up front (e.g. to
    match a real reference AOI exactly) or explicitly leaving one `False`
    even though the routine will be added later.

    Other fixed, non-configurable values for everything this constructor
    doesn't expose a parameter for (`revision="1.0"`, `revision_extension`/
    `vendor` both `None`; `created_by`/`edited_by` both `""`,
    `created_date`/`edited_date` both the current time in the REAL
    ISO-8601-with-milliseconds format Rockwell itself uses
    (`"2014-04-02T15:31:19.017Z"`) -- verified directly against that same
    real AOI's own L5X export (a `"%a %b %d %H:%M:%S %Y"`-style date, this
    function's own first attempt before that verification, does NOT match) --
    these are all deliberately out of scope for this constructor (a real
    caller can still edit the returned object's own fields directly before
    exporting, same as any other dataclass here). `software_revision` is a
    generic placeholder ("33.00"), NOT derived from any real project -- this
    is a pure, context-free constructor the same shape as `new_tag()`/
    `new_member()`/`new_routine()`, with no project object in scope to pull
    a real value from.

    Starts with `.parameters`/`.local_tags`/`.routines` all empty. Use
    `new_aoi_local_tag()` to build private/scratch storage for
    `.local_tags`, and `new_aoi_enable_parameters()` to build the real
    `EnableIn`/`EnableOut` system-defined parameter pair every Studio-
    authored AOI carries automatically -- neither is added here by default
    (this constructor stays a plain, empty starting point), but both exist
    specifically so a caller doesn't have to hand-construct their attributes
    (`Required="false"`/`Visible="false"`/`ExternalAccess="Read Only"` for
    the enable pair) to get a structurally complete AOI.

    NOT independently verified against a real Studio 5000 "Import Add-On
    Instruction" -- unlike `export_routine()`/`export_datatype()`, which
    each went through multiple real-import rounds before their own wrapper
    shapes were trusted, `export_aoi()`'s wrapper (see `acd/api.py`) is
    built by direct symmetry with those two ALREADY-verified wrappers, plus
    a structural (not real-import) comparison against one real Rockwell AOI
    export. Treat this whole feature as structurally plausible, not
    confirmed, until someone actually tries a real import.
    """
    now_dt = datetime.datetime.utcnow()
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now_dt.microsecond // 1000:03d}Z"
    return AOI(
        name, name, "1.0", None, None,
        _normalize_execute_flag(execute_prescan, "execute_prescan"),
        _normalize_execute_flag(execute_postscan, "execute_postscan"),
        _normalize_execute_flag(execute_enable_in_false, "execute_enable_in_false"),
        now, "", now, "", "33.00", [], [], [],
        _description=description,
    )


@dataclass
class Program(L5xElement):
    """One program (`project.controller.programs[i]`). `.routines[j].rungs`
    is where ladder text lives; `.tags` here are PROGRAM-scope tags, separate
    from `project.controller.tags` (controller-scope)."""

    name: str
    test_edits: str
    main_routine_name: Union[str, None]  # None if absent (omitted from XML)
    fault_routine_name: Union[str, None]  # None if absent (omitted from XML)
    disabled: str
    synchronize_redundancy_data_after_execution: Union[str, None]  # None → omit attr
    use_as_folder: str
    tags: List[Tag]        # Tags section before Routines (matches L5X export order)
    routines: List[Routine]
    _description: Union[str, None] = field(default=None)

    def to_xml(self) -> str:
        base = super().to_xml()
        if not self._description:
            return base
        idx = base.index(">")
        desc = _multiline_xml_text(self._description)
        inject = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        return base[: idx + 1] + inject + base[idx + 1 :]

@dataclass
class ScheduledProgram(L5xElement):
    name: str

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "ScheduledProgram"

@dataclass
class EventInfo(L5xElement):
    event_trigger: str
    enable_timeout: str

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "EventInfo"

@dataclass
class Task(L5xElement):
    name: str
    type: str
    rate: Union[str, None]  # None for CONTINUOUS tasks (omitted from XML)
    priority: str
    watchdog: str
    disable_update_outputs: str
    inhibit_task: str
    event_info: Union[EventInfo, None]  # None for non-EVENT tasks
    scheduled_programs: List[ScheduledProgram]

@dataclass
class Controller(L5xElement):
    """The controller-scope object graph (`project.controller`).

    `.tags`/`.data_types`/`.aois`/`.modules` here are CONTROLLER-scope only.
    There is no `.routines` on this class at all -- routines live inside
    programs: `.programs[i].routines[j]`, and program-scope tags live at
    `.programs[i].tags`, separate from `.tags` here. `.io_tags`/
    `.alias_tags` are convenience filtered views over `.tags`.
    """

    use: str
    name: str
    processor_type: Union[str, None]  # None if unknown (omitted from XML)
    major_rev: str
    minor_rev: str
    major_fault_program: Union[str, None]  # None if not set (omitted from XML)
    project_creation_date: str
    last_modified_date: str
    sfc_execution_control: str
    sfc_restart_position: str
    sfc_last_scan: str
    comm_path: Union[str, None]  # None if not set (omitted from XML)
    project_sn: str
    match_project_to_controller: str
    can_use_rpi_from_producer: str
    inhibit_automatic_firmware_update: str
    pass_through_configuration: str
    download_project_documentation_and_extended_properties: str
    download_project_custom_properties: str
    report_minor_overflow: str
    auto_diags_enabled: str
    web_server_enabled: str
    data_types: List[DataType]
    modules: List[Module]
    tags: List[Tag]
    programs: List[Program]
    tasks: List[Task]
    aois: List[AOI]
    # _redundancy_enabled is NOT serialised as a regular XML attribute (underscore prefix
    # skips it in the base to_xml()); it is used only to build the <RedundancyInfo> element.
    _redundancy_enabled: bool = field(default=False)
    _description: Union[str, None] = field(default=None)
    # The SAME dict object every Tag's own _data_types_map references (case-insensitive
    # name -> DataType, User + ProductDefined) -- exposed here so a caller that appends a
    # newly-authored DataType to `.data_types` (the documented way to register a new UDT,
    # see export_datatype()) has a reliable way to also register it here, keeping every
    # already-built Tag's rendering in sync. See CLAUDE.md "Mutating a UDT with live tag
    # instances" for why this needed to exist: appending to `.data_types` alone does NOT
    # update this map (it's a different collection), so a tag whose value-rendering needs
    # to resolve the new type silently got a wrong-shaped fallback instead of a real error.
    _data_types_map: Dict[str, "DataType"] = field(default_factory=dict)
    # MESSAGE tag -> names of the tags its message configuration reads/writes
    # (Source/Destination), keyed by (program name or "" for controller scope,
    # MESSAGE tag name). Read from XRefs.Dat (see _msg_config_tag_names()), since
    # those tags never appear in rung text -- Studio's own Export Routine still
    # includes them as context. Reflects the project as last saved in Studio.
    _msg_config_tags: Dict[Tuple[str, str], List[str]] = field(default_factory=dict)
    # I/O tag name ("Rack:2:O") -> names of the modules that own it, from
    # XRefs.Dat (see _io_tag_owner_modules()). Empty when unavailable.
    _io_tag_modules: Dict[str, List[str]] = field(default_factory=dict)
    # Axis tag name -> its MOTION_GROUP tag name(s), from XRefs.Dat (see
    # _axis_motion_group_tags()). Studio exports the group with the axis.
    _axis_motion_groups: Dict[str, List[str]] = field(default_factory=dict)
    # MESSAGE tag (program name or "", tag name) -> decoded MessageParameters, from
    # the tag's configuration object (see message_config._message_config_params()).
    _message_params: Dict[Tuple[str, str], Dict[str, str]] = field(default_factory=dict)

    def _attach_message_params(self) -> None:
        """Set each MESSAGE tag's ``_message_params`` from the decoded map. Called
        after the tags are (re)built -- by ControllerBuilder, and again by
        ProjectDB.to_controller(), which replaces the Tag objects from SQL."""
        for scope, tags in [("", self.tags)] + [(p.name, p.tags) for p in self.programs]:
            for t in tags:
                params = self._message_params.get((scope, t.name))
                t._message_params = (
                    dict(params) if params and (t.data_type or "").upper() == "MESSAGE" else None
                )

    def __post_init__(self):
        super().__post_init__()
        self._xml_attr_overrides = {
            "sfc_execution_control": "SFCExecutionControl",
            "sfc_restart_position": "SFCRestartPosition",
            "sfc_last_scan": "SFCLastScan",
            "project_sn": "ProjectSN",
            "can_use_rpi_from_producer": "CanUseRPIFromProducer",
        }
        self._io_tags: List[Tag] = [t for t in self.tags if ":" in t.name]
        self._alias_tags: List[Tag] = [t for t in self.tags if t.tag_type == "Alias"]

    @property
    def io_tags(self) -> List[Tag]:
        return self._io_tags

    @property
    def alias_tags(self) -> List[Tag]:
        return self._alias_tags

    def to_xml(self) -> str:
        # Studio 5000's schema fixes the <Controller> child order:
        #   Description, RedundancyInfo, Security, SafetyInfo, DataTypes, Modules,
        #   AddOnInstructionDefinitions, Tags, Programs, Tasks, CST, WallClockTime,
        #   Trends, DataLogs, TimeSynchronize, EthernetPorts
        # (checked against resources/ACDTestsWithAOI.L5X, a real Studio export).
        # The base to_xml() emits list sections in dataclass field order, which
        # puts AddOnInstructionDefinitions after Tasks; Studio rejects that on a
        # full-project import ("Element <AddOnInstructionDefinitions> is in the
        # wrong order"). Ported from upstream hutcheb/acd 96b86a6 / 5088b40.
        base = super().to_xml()
        open_tag = base[: base.index(">") + 1]
        desc_xml = ""
        if self._description:
            desc = _multiline_xml_text(self._description)
            desc_xml = f'<Description>\n<![CDATA[{desc}]]>\n</Description>'
        # RedundancyInfo: Enabled comes from binary; no pad attributes in golden.
        redundancy_enabled_str = "true" if self._redundancy_enabled else "false"
        return "".join(
            [
                open_tag,
                desc_xml,
                f'<RedundancyInfo Enabled="{redundancy_enabled_str}" KeepTestEditsOnSwitchOver="false"/>',
                '<Security Code="0" ChangesToDetect="16#ffff_ffff_ffff_ffff"/>',
                '<SafetyInfo/>',
                _list_section_xml("data_types", self.data_types),
                _list_section_xml("modules", self.modules),
                _list_section_xml("aois", self.aois),
                _list_section_xml("tags", self.tags),
                _list_section_xml("programs", self.programs),
                _list_section_xml("tasks", self.tasks),
                '<CST MasterID="0"/>',
                '<WallClockTime LocalTimeAdjustment="0" TimeZone="0"/>',
                '<Trends/>',
                '<DataLogs/>',
                '<TimeSynchronize Priority1="128" Priority2="128" PTPEnable="true"/>',
                self._ethernet_ports_xml(),
                '</Controller>',
            ]
        )

    def _ethernet_ports_xml(self) -> str:
        """<EthernetPorts> for the root CPU's integrated Ethernet port(s).

        A real export of an L8xE project carries
        ``<EthernetPorts><EthernetPort Port="1" Label="1" PortEnabled="true"/></EthernetPorts>``;
        upstream found Studio renames and deletes the CPU module on import without it.
        A CPU with no integrated Ethernet (e.g. L72) gets an empty ``<EthernetPorts/>``.
        """
        for mod in self.modules:
            if mod.major_fault != "true":
                continue  # not the root CPU
            defs = PORT_STRUCTURES.get((mod.vendor, mod.product_type, mod.product_code)) or []
            n_eth = sum(1 for d in defs if d.port_type == "Ethernet")
            if not n_eth:
                return "<EthernetPorts/>"
            inner = "".join(
                f'<EthernetPort Port="{n}" Label="{n}" PortEnabled="true"/>'
                for n in range(1, n_eth + 1)
            )
            return f"<EthernetPorts>{inner}</EthernetPorts>"
        return "<EthernetPorts/>"

@dataclass
class RSLogix5000Content(L5xElement):
    """The object returned by load_acd()/ExportL5x.project. Everything else
    hangs off `.controller` (a Controller) -- there is no top-level
    `.routines`/`.tags` shortcut here; e.g. to reach a routine's rungs:

        project.controller.programs[i].routines[j].rungs

    (Controller-scope tags/UDTs/AOIs/modules ARE directly on `.controller`
    -- see Controller's own docstring.) `save_acd()` reads
    `_raw_files`/`_file_order`/`_footer_unknown` from this object.
    """

    controller: Union[Controller, None]
    schema_revision: str
    software_revision: str
    target_name: str
    target_type: str
    contains_context: str
    export_date: str
    export_options: str

    def __post_init__(self):
        super().__post_init__()
        self._export_name = "RSLogix5000Content"

import sqlite3
import struct
import sys

import pytest
from loguru import logger as loguru_logger

from acd.database.dbextract import DbExtract
from acd.l5x.elements import (
    ControllerBuilder,
    DataType,
    Member,
    ModuleBuilder,
    ProgramBuilder,
    RoutineBuilder,
    Tag,
    _resolve_hex_oid_chain,
    _resolve_io_tag_comments,
)
from acd.l5x.export_l5x import (
    ExportL5x,
    _dedupe_comps_records,
    _iter_region_map_entries_v38,
    _iter_region_map_entries_v_pre38,
    _log_once,
    _MAX_INLINE_FAILURE_DETAILS,
    _parse_records,
    configure_logging,
)
from acd.l5x import export_l5x as export_l5x_module
from acd.zip.unzip import Unzip

from loguru import logger as log


@pytest.fixture()
def sample_acd():
    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    yield unzip


@pytest.fixture()
def sbregion_dat():
    db = DbExtract("build/SbRegion.Dat")
    yield db


@pytest.fixture()
def comps_dat():
    db = DbExtract("build/Comps.Dat").read()
    yield db


@pytest.fixture(scope="module")
def controller():
    log.level("DEBUG")
    yield ExportL5x("../resources/CuteLogix.ACD", "build").controller


def test_open_file(sample_acd, sbregion_dat):
    assert sbregion_dat


def test_parse_rungs_dat(controller):
    # Verify the B002_Timers routine (last routine of last program) contains
    # the expected rungs. Use content search rather than positional index since
    # rung ordering is controlled by region_map.unknown (canonical display order).
    rungs = controller.programs[-1].routines[-1].rungs
    assert any("XIO(b_Timer[0].DN)TON(b_Timer[0],?,?);" in r for r in rungs), (
        f"Expected TON rung not found in {rungs}"
    )


def test_rung_comment_scoped_correctly(controller):
    # Regression test for a scope_id collision bug: rung comments were
    # fetched by (comment_id, cip_type) "parent" key alone, without also
    # matching scope_id -- in a real large project this caused a routine to
    # pick up a completely unrelated routine's rung comment (e.g. a simple
    # "Flasher" routine showing a comment that actually belonged to a
    # tally/sorting routine). This fixture is too small to exercise an
    # actual collision, but this still guards against a regression in the
    # basic rung-comment lookup itself.
    #
    # This routine actually has three rung comments (rungs 3, 8, 9 -- each a
    # placeholder NOP() noting a different instruction to fill in later: JXR,
    # SFR, SFP respectively). A previous version of this test only checked
    # rung 0 because the old (buggy) rung-attribution logic collapsed every
    # rung comment in a routine onto the same wrong slot (see "Rung comments"
    # in CLAUDE.md) -- rung 0's real content is a populated SBR() instruction,
    # not a placeholder, so "Add JXR when you figure it out" on rung 0 never
    # actually made semantic sense; it was simply the first comment processed
    # winning an always-computed-as-0 slot.
    for p in controller.programs:
        for r in p.routines:
            if r.name == "R020_Program_Control":
                assert r._rung_comments == {
                    3: "Add JXR when you figure it out.",
                    8: "Add SFR when you figure it out",
                    9: "Add SFP when you figure it out",
                }
                return
    pytest.fail("R020_Program_Control routine not found")


def test_parse_datatypes_dat(controller):
    # Look up by name rather than position — list order may vary across parser versions
    string20 = next((dt for dt in controller.data_types if dt.name == "STRING20"), None)
    assert string20 is not None, "STRING20 data type not found"
    data_member = next((m for m in string20.members if m.name == "DATA"), None)
    assert data_member is not None, "DATA member not found in STRING20"


def test_parse_tags_dat(controller):
    # Look up by name rather than index — index may shift across parser versions
    toggle = next((t for t in controller.tags if t.name == "Toggle"), None)
    assert toggle is not None, "Toggle tag not found"
    assert toggle.data_type == "BOOL"


def test_scalar_primitive_tag_xml_shape(controller):
    # Regression test for bugs found while verifying export_routine()
    # against a real Studio 5000 "Export Routine" output: a scalar
    # primitive tag with a known initial value only emitted a
    # <Data Format="Decorated"> block, silently dropping the <Data
    # Format="L5K"> block a real tag always has alongside it, and (2) the
    # Decorated block used the DataType name as the XML element itself
    # (e.g. <BOOL Name="Tag" Value="1" Radix="Decimal"/>) instead of the
    # real <DataValue DataType="BOOL" Radix="Decimal" Value="1"/> shape.
    #
    # The expected value here is 0, not 1 -- a separate, much larger bug
    # (fixed in the same investigation) turned out to affect which value
    # this even is: _read_tag_initial_value() used the wrong offset (0x19E)
    # for every scalar primitive tag project-wide. Verified against a real
    # project: comparing 758 controller-scope scalar BOOL tags and 812 DINT
    # tags against Studio 5000's own values, the old 0x19E offset matched
    # only 21.4%/2.8% of the time, while the correct offset (0x1A2, the
    # same one already used for arrays -- there never was a real
    # scalar/array distinction) matched 100% for both. This test's own
    # expected value (previously asserted as 1) was itself a casualty of
    # that bug -- it was never independently verified against real ground
    # truth for this small fixture, just whatever the wrong offset happened
    # to produce.
    toggle = next((t for t in controller.tags if t.name == "Toggle"), None)
    assert toggle is not None, "Toggle tag not found"
    xml = toggle.to_xml()
    assert '<Data Format="L5K">' in xml
    assert '<DataValue DataType="BOOL" Radix="Decimal" Value="0"/>' in xml
    assert "<BOOL " not in xml


def test_parse_comments_dat():
    db: DbExtract = DbExtract("build/Comments.Dat")


def test_parse_nameless_dat():
    db: DbExtract = DbExtract("build/Nameless.Dat")


def _comps_tuple(object_id, parent_id, comp_name, record_len):
    # (object_id, parent_id, comp_name, seq_number, record_type, record) --
    # only object_id/parent_id/comp_name/record length matter for dedup.
    return (object_id, parent_id, comp_name, 0, 256, b"\x00" * record_len)


def test_dedupe_comps_records_keeps_unrelated_objects_sharing_an_object_id():
    # Regression test for a real bug found via a real project that failed to
    # load entirely (IndexError in ControllerBuilder.build()): a genuine
    # object_id collision between three UNRELATED objects with different
    # parents -- the real "RxDataTypeCollection" (small, 78 bytes) and two
    # unrelated objects with much larger records. The old dedup (keyed by
    # bare object_id, "keep the largest") silently discarded the small but
    # correct RxDataTypeCollection in favor of an unrelated, larger object.
    # Keying by (object_id, parent_id) instead must keep all three, since
    # they have different parents.
    same_oid = 3954991832
    tuples = [
        _comps_tuple(same_oid, 4240912631, "RxDataTypeCollection", 78),
        _comps_tuple(same_oid, 4259926, "B_Manual_Solution", 7410),
        _comps_tuple(same_oid, 5898330, "ZZZ_TEMPORARY_IMPORT_DATATYPE_NAME_000", 6874),
    ]

    result = _dedupe_comps_records(tuples)

    assert len(result) == 3
    names_by_parent = {t[1]: t[2] for t in result.values()}
    assert names_by_parent[4240912631] == "RxDataTypeCollection"
    assert names_by_parent[4259926] == "B_Manual_Solution"
    assert names_by_parent[5898330] == "ZZZ_TEMPORARY_IMPORT_DATATYPE_NAME_000"


def test_dedupe_comps_records_still_collapses_truncated_duplicate_under_same_parent():
    # The original scenario this dedup logic was designed for: the SAME
    # object appears twice under the SAME parent (e.g. a routine with two
    # record_type variants, one a truncated/partial parse) -- must still
    # collapse to a single entry, keeping the larger (fuller) record.
    same_oid, same_parent = 111, 222
    tuples = [
        _comps_tuple(same_oid, same_parent, "SomeRoutine", 50),   # truncated
        _comps_tuple(same_oid, same_parent, "SomeRoutine", 500),  # full
    ]

    result = _dedupe_comps_records(tuples)

    assert len(result) == 1
    kept = next(iter(result.values()))
    assert len(kept[5]) == 500


def test_controller_builder_ignores_nameless_root_object():
    # Regression test for a real bug: a project re-saved from Studio 5000
    # turned up a second parent_id=0 row sharing the real controller's own
    # record_type (256): object_id=1, comp_name="" (empty), no children, its
    # raw record all zero bytes except a couple of 0xFFFFFFFF sentinel
    # values -- isolated scratch/reserved data, not a second controller (a
    # real controller always has a real project name). ControllerBuilder's
    # "exactly one root controller node" query used to match both rows,
    # raising "Does not contain exactly one root controller node" and
    # making the whole project unloadable.
    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (999999999, 0, "", 0, 256, b"\x00" * 154),
    )
    exp._db.commit()

    controller = ControllerBuilder(cur).build()

    assert controller.name == "CuteLogix"


def test_controller_builder_skips_datatype_tombstone_with_empty_extended_records():
    # Regression test for a real, severe bug: deleting an AOI in Studio 5000
    # leaves its own implicit DataType comps entry (the synthetic instance-
    # shape record every AOI gets under RxDataTypeCollection) in place, but
    # strips ALL of its extended records, leaving a completely empty dict.
    # Before this fix, DataTypeBuilder.build() unconditionally read
    # extended_records[0x6C], raising a bare KeyError that took down the
    # ENTIRE project load (every db_* call), not a scoped failure -- any
    # project with AOI-deletion history in it can hit this on an ordinary
    # load, not just an edge case.
    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    cur.execute("SELECT object_id FROM comps WHERE comp_name='RxDataTypeCollection'")
    dt_collection_id = cur.fetchone()[0]

    # Same "count_record=1 -> 0 extended records actually parsed" shape as
    # the real tombstone: object_id/comp_name still present, zero keys.
    header = struct.pack("<IIHHH", 0, 0, 40, 999, 0)
    main_record = b"\x00" * 60
    tombstone_record = header + main_record + struct.pack("<II", 0, 1)

    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (888888888, dt_collection_id, "DeletedAoiTombstone", 0, 256, tombstone_record),
    )
    exp._db.commit()

    controller = ControllerBuilder(cur).build()  # must not raise

    assert "DELETEDAOITOMBSTONE" not in controller._data_types_map
    assert not any(dt.name == "DeletedAoiTombstone" for dt in controller.data_types)


def _connection_record(code: int, rpi: int) -> bytes:
    # Type code is a u16 at offset 90, RPI (microseconds) a u32 immediately
    # after it at offset 92 -- see ModuleBuilder.build()'s own docstring.
    record = bytearray(96)
    struct.pack_into("<H", record, 90, code)
    struct.pack_into("<I", record, 92, rpi)
    return bytes(record)


def test_module_builder_skips_hex_named_connection():
    # Regression test for a real project: a "Local" chassis module had one
    # connection whose own comp_name was a hex placeholder ("$0ce232bb$",
    # the same "unnamed internal object" convention already handled for a
    # Module's own name a few lines above in ModuleBuilder.build()) and an
    # otherwise-unrecognized CIP connection-type code (10).
    #
    # This was investigated twice. The first attempt concluded "not in a
    # real Studio 5000 L5X export of this project, so skip it" -- that
    # conclusion was correct but the REASONING was wrong (L5X silence is not
    # proof of ACD absence) and was reverted. The second, real investigation
    # (with the user directly checking Studio 5000) confirmed what this
    # actually is: a cached CIP MESSAGE connection. The project has 5 real
    # `MSG` instructions (SLC_UnitA_Write/Read, SLC_UnitB_Write/Read/
    # Read2) talking to an external SLC 5/04 over DH+ through a 1756-DHRIO
    # bridge module, all with "Cache Connections" enabled -- confirmed
    # directly in Studio's own Message Configuration dialog -- and all
    # sharing the same destination path (one DHRIO module/channel/node),
    # matching "one cached connection per unique destination", not per `MSG`
    # instruction, which is exactly why there's only one such connection
    # (not five) in a real, otherwise very large (246-module) project. Real
    # Studio 5000 output confirms this category of connection is never
    # rendered as an L5X <Connection> element at all (physical CIP I/O
    # connections only) -- fixed by skipping hex-named connections entirely
    # rather than guessing an Input/Output Type= for something that was
    # never an I/O connection to begin with. See CLAUDE.md's "Connection
    # Type / RPI" section for the full investigation.
    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    local_object_id = 3363100451
    conn_collection_id = 1867864125

    # A genuine, normally-named connection with a recognized code must still
    # come through unaffected -- this isn't a blanket "ignore odd codes" fix.
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (9001, conn_collection_id, "Standard", 0, 256, _connection_record(code=5, rpi=20000)),
    )
    # The hex-named connection with the unrecognized code -- must be excluded.
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (9002, conn_collection_id, "$0ce232bb$", 1, 256, _connection_record(code=10, rpi=0)),
    )
    exp._db.commit()

    module = ModuleBuilder(cur, local_object_id).build()

    assert module._connections == [("Standard", "20000", "Input")]


def _rx_generic_header(cip_type=999):
    # 14-byte fixed header + 60-byte opaque main_record, enough for
    # RxGeneric.from_bytes() to parse.
    header = struct.pack("<IIHHH", 0, 0, 40, cip_type, 0)
    main_record = b"\x00" * 60
    return header + main_record


def test_program_builder_resolves_main_routine_name_via_local_ref():
    # Regression test for a real, severe downstream-reported bug:
    # Program.main_routine_name was ALWAYS None, for every program in a real
    # project (13 of 13) -- Studio 5000 import of a db_export_program()
    # output for the first time then genuinely dropped the Main Routine
    # designation (confirmed by the user in a copy project first).
    #
    # The old code read a raw routine object_id from ext[0x12D] -- an
    # attribute that, checked directly against a real project, was NEVER
    # actually present in any Program's parsed extended records at all.
    #
    # The real mechanism, found by diffing a real Program's raw comps bytes
    # between two saves of the same project differing by exactly ONE change
    # (reassigning the Program's own Main Routine designation to a
    # different, non-"Main"-named routine in Studio 5000 itself): exactly 2
    # bytes changed. ext[0x01] (the same blob already used for the Disabled
    # flag) has a small, fixed-size trailing footer whose u16 at byte offset
    # `len(ext01) - 8` is a "local reference number" -- NOT the routine's own
    # object_id -- that matches a u16 field at raw offset 16 of the
    # designated routine's OWN comps record. Independently confirmed against
    # a SECOND, unrelated real program (same footer position despite
    # completely different content), and against all 13 real programs in the
    # project -- including 6 whose real main routine is NOT literally named
    # "Main" at all (e.g. "PowerUp", "Main_Motors"), ruling out
    # a "just guess the routine named Main" heuristic as a coincidence.
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE comps(object_id int, parent_id int, comp_name text, "
        "seq_number int, record_type int, record BLOB NOT NULL)"
    )
    db.execute("CREATE TABLE comments(parent int, tag_reference text, record_string text)")
    cur = db.cursor()

    PROG_ID = 900
    COLL_ID = 901
    MAIN_LOCAL_REF = 4242

    # ext01: 40 bytes: the local-ref u16 lives at len(ext01) - 8 = offset 32.
    ext01 = bytearray(40)
    struct.pack_into("<H", ext01, 32, MAIN_LOCAL_REF)
    ext01_attr = struct.pack("<II", 0x01, len(ext01)) + bytes(ext01)
    dummy_last_attr = struct.pack("<II", 0x02, 4) + b"\x00" * 4  # left unparsed by RxGeneric
    count_record = 2  # 1 parsed (0x01) + 1 left unparsed
    prog_record = (
        _rx_generic_header() + struct.pack("<II", 0, count_record) + ext01_attr + dummy_last_attr
    )

    def _routine_record(local_ref: int) -> bytes:
        rec = bytearray(20)
        struct.pack_into("<H", rec, 16, local_ref)
        return bytes(rec)

    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (PROG_ID, 0, "TestProgram", 0, 256, prog_record),
    )
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (COLL_ID, PROG_ID, "RxRoutineCollection", 0, 256, b""),
    )
    # NOT the main routine -- its own local ref doesn't match.
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (902, COLL_ID, "RoutineA", 0, 256, _routine_record(9999)),
    )
    # The real main routine -- its own local ref matches the Program's footer.
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (903, COLL_ID, "RoutineB", 0, 256, _routine_record(MAIN_LOCAL_REF)),
    )
    db.commit()

    program = ProgramBuilder(cur, PROG_ID).build()

    assert program.main_routine_name == "RoutineB"


def _program_without_footer_main_ref(cur, prog_id, coll_id):
    ext01 = bytearray(40)  # footer local ref (offset 32) left 0 -- the older-file case
    ext01_attr = struct.pack("<II", 0x01, len(ext01)) + bytes(ext01)
    dummy_last_attr = struct.pack("<II", 0x02, 4) + b"\x00" * 4
    prog_record = _rx_generic_header() + struct.pack("<II", 0, 2) + ext01_attr + dummy_last_attr
    cur.execute("INSERT INTO comps VALUES (?,?,?,?,?,?)", (prog_id, 0, "TestProgram", 0, 256, prog_record))
    cur.execute("INSERT INTO comps VALUES (?,?,?,?,?,?)", (coll_id, prog_id, "RxRoutineCollection", 0, 256, b""))
    cur.execute("INSERT INTO comps VALUES (?,?,?,?,?,?)", (902, coll_id, "RoutineA", 0, 256, bytes(20)))
    cur.execute("INSERT INTO comps VALUES (?,?,?,?,?,?)", (903, coll_id, "RoutineB", 0, 256, bytes(20)))


def _comps_db():
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE comps(object_id int, parent_id int, comp_name text, "
        "seq_number int, record_type int, record BLOB NOT NULL)"
    )
    db.execute("CREATE TABLE comments(parent int, tag_reference text, record_string text)")
    return db


def test_program_builder_main_routine_falls_back_to_xrefs():
    # The footer local ref finds nothing on older files (every program in
    # CuteLogix.ACD and a real V32 project); XRefs.Dat's program -> main
    # routine record (kind 15) has the answer.
    db = _comps_db()
    db.execute(
        "CREATE TABLE xrefs(from_id int, to_id int, access int, kind int, instruction int, "
        "bit_offset int, bit_width int, scope_id int, routine_id int, count int)"
    )
    cur = db.cursor()
    _program_without_footer_main_ref(cur, 900, 901)
    cur.execute("INSERT INTO xrefs VALUES (900, 903, 3, 15, 0, 0, -1, -1, -1, 1)")
    # Same kind, but pointing at a routine outside this program -- must be ignored.
    cur.execute("INSERT INTO xrefs VALUES (900, 5555, 3, 15, 0, 0, -1, -1, -1, 1)")

    assert ProgramBuilder(cur, 900).build().main_routine_name == "RoutineB"


def test_program_builder_main_routine_tolerates_db_without_xrefs_table():
    # A project DB built before the xrefs table existed is reused as-is by
    # open_project_db() when the .ACD hasn't changed -- must not crash.
    db = _comps_db()
    cur = db.cursor()
    _program_without_footer_main_ref(cur, 900, 901)

    assert ProgramBuilder(cur, 900).build().main_routine_name is None


def test_cutelogix_programs_resolve_main_routine():
    controller = ExportL5x("../resources/CuteLogix.ACD", "build").controller
    main = {p.name: p.main_routine_name for p in controller.programs}
    assert main == {"Instructions": "MainRoutine", "Duh": "Stupid", "Branching": "B001_Main"}


def test_routine_builder_disambiguates_colliding_object_id_by_parent():
    # Regression test for a real, downstream-reported bug: object_id is not
    # always unique in Comps.Dat (see CLAUDE.md's "object_id is not always
    # unique"). A real project had a genuinely live, normally-parented RLL
    # routine share its object_id with a completely unrelated object under a
    # different parent. RoutineBuilder.build()'s own "WHERE object_id=..."
    # re-query returned BOTH rows and blindly used fetchall()[0] -- when
    # SQLite happened to return the unrelated row first, its bytes got fed to
    # RxGeneric in the real routine's place, and the real routine vanished
    # (build() returned None) with no error anywhere.
    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    real_routine_id = 2802757537   # "B001_Main", a real RLL routine
    real_parent_id = 1543291182    # its real RxRoutineCollection

    # An unrelated object sharing the SAME object_id under a DIFFERENT
    # parent -- garbage bytes too short for RxGeneric to parse, mirroring
    # the real case (an unrelated ~12KB record whose bytes, read in the
    # real routine's place, made RxGeneric resolve to a bogus routine_type).
    # Inserted with a lower rowid than the real routine so a naive
    # "WHERE object_id=..." query (no ORDER BY) returns it FIRST, matching
    # the real, observed row order.
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (real_routine_id, 11, "\x0b", 9, 0, b"\x00" * 8),
    )
    exp._db.commit()

    # Confirm the collision itself is real: an object_id-only query is now
    # genuinely ambiguous (2 rows) -- this is what made the OLD "WHERE
    # object_id=..." + fetchall()[0] query unsafe (whichever row SQLite
    # happens to return first, which isn't something to rely on and wasn't
    # reliably reproducible in this test either -- the real bug was found
    # against a real project's own physical row order, not forced here).
    ambiguous = cur.execute(
        "SELECT parent_id FROM comps WHERE object_id=?", (real_routine_id,)
    ).fetchall()
    assert len(ambiguous) == 2

    # With the parent_id disambiguation, the real routine is found correctly
    # regardless of the collision or row order.
    fixed = RoutineBuilder(cur, real_routine_id, real_parent_id).build()
    assert fixed is not None
    assert fixed.name == "B001_Main"
    assert fixed.type == "RLL"

    # And the colliding object's own (wrong) parent correctly returns
    # nothing -- proving the filter is a real disambiguation, not a no-op.
    assert RoutineBuilder(cur, real_routine_id, 11).build() is None


def _region_map_entry(parent_id, unknown, seq_no, object_id) -> bytes:
    # Same 16-byte field order on BOTH sides of the V38 boundary -- only the
    # header size (and therefore the entries' starting offset) differs. See
    # _iter_region_map_entries_v38's own docstring for how a first attempt
    # at this got the header offset wrong by exactly one field and wrongly
    # concluded the field order itself had changed.
    return struct.pack("<IIII", parent_id, unknown, seq_no, object_id)


def test_iter_region_map_entries_v_pre38_reads_dense_16_byte_entries():
    header = b"\x00" * 78
    entries = [
        _region_map_entry(parent_id=111, unknown=0, seq_no=0xFFFFFFFF, object_id=1001),
        _region_map_entry(parent_id=111, unknown=1, seq_no=0xFFFFFFFF, object_id=1002),
    ]
    record = header + b"".join(entries)

    result = list(_iter_region_map_entries_v_pre38(record, 78, len(record)))

    assert [(r[0], r[1], r[2], r[3]) for r in result] == [
        (1001, 111, 0, 0xFFFFFFFF),
        (1002, 111, 1, 0xFFFFFFFF),
    ]


def test_iter_region_map_entries_v38_reads_dense_16_byte_entries_from_offset_7():
    # Regression test for a real Studio 5000 V38.02 project (schema revision
    # 1.0): the "Region Map" comps record no longer has a trustworthy
    # region_length field at the old pre-V38 header offset, and its entries
    # -- same 16-byte (parent_id, unknown, seq_no, object_id) tuple, SAME
    # field order as the pre-V38 layout -- start right after a 7-byte header
    # instead of the old 78-byte one. Reverse-engineered by resolving real
    # ground-truth rung TEXT (from a Studio 5000 L5X export) to real
    # object_ids via the independently-decoded SbRegion.Dat `rungs` table,
    # then confirming those specific object_ids land in the LAST field of
    # the entry at this offset -- not, as a first (wrong) attempt at this
    # concluded, the FIRST field 4 bytes earlier (which is actually the
    # PRECEDING entry's own object_id -- still a real rung id, just for the
    # wrong routine). See CLAUDE.md "Region Map format change".
    header = b"\x00" * 7
    entries = [
        _region_map_entry(parent_id=222, unknown=0, seq_no=0xFFFFFFFF, object_id=2001),
        _region_map_entry(parent_id=222, unknown=1, seq_no=0xFFFFFFFF, object_id=2002),
        _region_map_entry(parent_id=222, unknown=2, seq_no=0xFFFFFFFF, object_id=2003),
    ]
    record = header + b"".join(entries)

    result = list(_iter_region_map_entries_v38(record))

    assert [(r[0], r[1], r[2], r[3]) for r in result] == [
        (2001, 222, 0, 0xFFFFFFFF),
        (2002, 222, 1, 0xFFFFFFFF),
        (2003, 222, 2, 0xFFFFFFFF),
    ]


def test_populate_region_map_falls_back_to_v38_layout_when_header_length_is_stale():
    # End-to-end version of the two tests above: a "Region Map" comps record
    # shaped like the real V38.02 case (stale/undersized region_length at the
    # old header offset) must still populate region_map correctly via the
    # fallback layout, not silently produce an empty/wrong table -- which is
    # exactly the bug a downstream user hit (every routine's rungs/rung_ids
    # came back empty against a real V38.02 project).
    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    header = b"\x00" * 7
    entries = [
        _region_map_entry(parent_id=444, unknown=0, seq_no=0xFFFFFFFF, object_id=3001),
        _region_map_entry(parent_id=444, unknown=1, seq_no=0xFFFFFFFF, object_id=3002),
    ]
    # populate_region_map() bails out early on any record shorter than the
    # old 78-byte header, so pad well past that -- the padding lands after
    # our 2 real entries and reads back as zero-valued "entries" the
    # parent_id=444 filter below excludes. The padded length (85) must also
    # NOT happen to equal old_end (78 + whatever garbage region_length reads
    # as from the padding, here 0 -> old_end=78), or this wouldn't exercise
    # the fallback at all.
    record = header + b"".join(entries)
    record += b"\x00" * (85 - len(record))

    cur.execute("DELETE FROM comps WHERE comp_name='Region Map'")
    cur.execute(
        "INSERT INTO comps VALUES (?,?,?,?,?,?)",
        (555, 0, "Region Map", 0, 0, record),
    )
    cur.execute("DELETE FROM region_map")
    exp._db.commit()

    exp.populate_region_map()

    cur.execute(
        "SELECT object_id, parent_id, unknown, seq_no FROM region_map WHERE parent_id=444 ORDER BY unknown"
    )
    assert cur.fetchall() == [(3001, 444, 0, 0xFFFFFFFF), (3002, 444, 1, 0xFFFFFFFF)]


def test_routine_builder_recovers_rung_missing_from_region_map_via_regnlink_chain():
    # Regression test for a real, observed data-loss case (not a parsing gap):
    # two real rungs on a real V38.02 project had their Region Map entry go
    # missing entirely between two saves of the same project, even though the
    # rung's own text still decodes fine from SbRegion.Dat -- while
    # RegnLink.Dat still carried an intact, correctly-typed (routine, own_rung,
    # next_rung) link record for each. See CLAUDE.md "Region Map entries can
    # go missing independently of the format" for the full investigation
    # (including confirming, via a genuinely earlier save, that one of the two
    # rungs *was* correctly indexed before a later save dropped it).
    #
    # R020_Program_Control (routine object_id 765662755) in the real
    # CuteLogix.ACD fixture has 14 rungs, region_map-ordered 0..13. Simulate
    # losing the Region Map entry for rung index 3 (object_id 1957188902,
    # "NOP();") while its RegnLink.Dat chain record survives, pointing at the
    # real next rung (108740561, index 4) -- exactly the shape of the real
    # bug.
    routine_id = 765662755
    missing_rung = 1957188902
    real_next_rung = 108740561

    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    original_order = [row[0] for row in cur.execute(
        "SELECT object_id FROM region_map WHERE parent_id=? ORDER BY unknown", (routine_id,)
    ).fetchall()]
    assert missing_rung in original_order  # sanity: fixture shape hasn't drifted

    cur.execute("DELETE FROM region_map WHERE parent_id=? AND object_id=?", (routine_id, missing_rung))
    cur.execute(
        "INSERT INTO regnlink_chain VALUES (?,?,?)", (routine_id, missing_rung, real_next_rung)
    )
    exp._db.commit()

    routine = RoutineBuilder(cur, routine_id).build()

    assert routine is not None
    assert routine._rung_ids == original_order


def test_routine_builder_appends_recovered_rung_when_no_chain_neighbor_is_present():
    # Same recovery mechanism, but the chain's own "next" pointer isn't (and
    # no other chain record's "next" points at this rung either) -- there's
    # no position to splice into, so the recovered rung must still surface
    # (better than silently dropping real logic) via an append-at-end
    # fallback, not be lost a second time.
    routine_id = 765662755
    missing_rung = 1957188902

    unzip = Unzip("../resources/CuteLogix.ACD").write_files("build")
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur

    original_order = [row[0] for row in cur.execute(
        "SELECT object_id FROM region_map WHERE parent_id=? ORDER BY unknown", (routine_id,)
    ).fetchall()]

    cur.execute("DELETE FROM region_map WHERE parent_id=? AND object_id=?", (routine_id, missing_rung))
    # Replace whatever real chain record(s) the fixture's own RegnLink.Dat
    # produced for this rung -- both its own forward pointer AND the
    # preceding rung's real record pointing AT it -- with a single
    # controlled row whose "next" points nowhere resolvable. Isolates the
    # append-at-end fallback from the real, correctly-chained data already
    # present in this fixture (which the previous test relies on instead,
    # and which also independently resolves the same missing rung to the
    # same original position via the reverse/predecessor direction unless
    # removed here too).
    cur.execute("DELETE FROM regnlink_chain WHERE own_rung=? OR next_rung=?", (missing_rung, missing_rung))
    cur.execute(
        "INSERT INTO regnlink_chain VALUES (?,?,?)", (routine_id, missing_rung, 0xFFFFFFFF)
    )
    exp._db.commit()

    routine = RoutineBuilder(cur, routine_id).build()

    assert routine is not None
    expected = [oid for oid in original_order if oid != missing_rung] + [missing_rung]
    assert routine._rung_ids == expected


class _FakeRecord:
    def __init__(self, identifier, len_record):
        self.identifier = identifier
        self.len_record = len_record


class _FakeRecords:
    def __init__(self, records):
        self.record = records


class _FakeDat:
    def __init__(self, records):
        self.records = _FakeRecords(records)


def _patch_fake_dat(monkeypatch, records):
    class _FakeDbExtract:
        def __init__(self, path):
            self._path = path

        def read(self):
            return _FakeDat(records)

    monkeypatch.setattr(export_l5x_module, "DbExtract", _FakeDbExtract)
    monkeypatch.setattr(export_l5x_module.os.path, "exists", lambda p: True)


def test_parse_records_warning_inlines_index_and_exception_for_a_single_failure(monkeypatch, capsys):
    # Regression test for a real report: a single genuinely-dropped real
    # object (a routine's own Comps.Dat record) was indistinguishable from
    # routine multi-record padding/noise -- the warning only ever said
    # "skipped 1 unparseable record(s) of N", with no record index and no
    # real exception, anywhere, even under verbose=True.
    configure_logging(False)
    records = [
        _FakeRecord(64250, 100),
        _FakeRecord(64250, 50),
        _FakeRecord(64250, 200),
    ]
    _patch_fake_dat(monkeypatch, records)

    def parse_one(record):
        if record.len_record == 50:
            raise ValueError("requested 2 bytes, but only 0 bytes available")
        return (record.len_record,)

    result = _parse_records("fake.Dat", parse_one, "FakeLabel")
    captured = capsys.readouterr()

    assert result == [(100,), (200,)]
    assert "skipped 1 unparseable record(s) of 3" in captured.err
    assert "record 1" in captured.err
    assert "identifier=64250" in captured.err
    assert "len_record=50" in captured.err
    assert "requested 2 bytes, but only 0 bytes available" in captured.err


def test_parse_records_debug_detail_hidden_unless_verbose(monkeypatch, capsys):
    configure_logging(False)
    records = [_FakeRecord(64250, 50)]
    _patch_fake_dat(monkeypatch, records)

    def parse_one(record):
        raise ValueError("boom")

    _parse_records("fake.Dat", parse_one, "FakeLabel")
    captured = capsys.readouterr()

    # The summary WARNING line (<= _MAX_INLINE_FAILURE_DETAILS failures)
    # already carries the detail even in quiet mode -- but a per-record
    # DEBUG line should not appear twice/redundantly gate on verbose in a
    # way that breaks quiet mode's own WARNING-level guarantee.
    assert "skipped 1 unparseable record(s) of 1" in captured.err
    assert captured.err.count("boom") == 1


def test_parse_records_many_failures_summary_omits_inline_detail(monkeypatch, capsys):
    configure_logging(False)
    records = [_FakeRecord(64250, i) for i in range(_MAX_INLINE_FAILURE_DETAILS + 1)]
    _patch_fake_dat(monkeypatch, records)

    def parse_one(record):
        raise ValueError("boom")

    _parse_records("fake.Dat", parse_one, "FakeLabel")
    captured = capsys.readouterr()

    assert (
        f"skipped {_MAX_INLINE_FAILURE_DETAILS + 1} unparseable record(s) of "
        f"{_MAX_INLINE_FAILURE_DETAILS + 1}" in captured.err
    )
    assert "re-run with verbose=True" in captured.err
    # The per-record detail must not be dumped into the WARNING for a large
    # failure count -- that's exactly the noisy case this threshold exists
    # to avoid inlining.
    assert "record 0 " not in captured.err


def test_parse_records_per_record_detail_visible_under_verbose(monkeypatch, capsys):
    # configure_logging(True) is intentionally a no-op (verbose=True just
    # means "don't touch the sink") -- fine for a real process, but a prior
    # test's configure_logging(False) can leave an explicit sink bound to
    # THAT test's own (now-closed) capsys stream still registered, which
    # verbose=True's no-op wouldn't fix. Manage the sink directly here so
    # this test reliably observes DEBUG output regardless of run order,
    # same effect a real verbose=True caller gets in a real process (where
    # sys.stderr is never swapped out from under the sink like capsys does).
    loguru_logger.remove()
    loguru_logger.add(sys.stderr, level="DEBUG")
    try:
        configure_logging(True)
        records = [_FakeRecord(64250, i) for i in range(_MAX_INLINE_FAILURE_DETAILS + 1)]
        _patch_fake_dat(monkeypatch, records)

        def parse_one(record):
            raise ValueError("boom")

        _parse_records("fake.Dat", parse_one, "FakeLabel")
        captured = capsys.readouterr()

        # Every failure gets its own DEBUG line, visible under verbose=True,
        # even when there are too many to inline into the summary WARNING.
        for i in range(_MAX_INLINE_FAILURE_DETAILS + 1):
            assert f"record {i} " in captured.err
    finally:
        configure_logging(False)


def test_log_once_warns_first_time_then_debugs_on_exact_repeat(capsys):
    configure_logging(False)  # WARNING-level sink -- DEBUG repeats won't show
    _log_once("UNIQUE_MESSAGE_A")
    first = capsys.readouterr()
    assert "UNIQUE_MESSAGE_A" in first.err

    _log_once("UNIQUE_MESSAGE_A")
    second = capsys.readouterr()
    assert "UNIQUE_MESSAGE_A" not in second.err  # downgraded to DEBUG, filtered by the sink


def test_log_once_still_warns_for_a_genuinely_different_message(capsys):
    configure_logging(False)
    _log_once("UNIQUE_MESSAGE_B1")
    capsys.readouterr()

    _log_once("UNIQUE_MESSAGE_B2")
    second = capsys.readouterr()
    assert "UNIQUE_MESSAGE_B2" in second.err


def test_parse_records_repeated_identical_failure_only_warns_once(monkeypatch, capsys):
    # Regression test for a real report: the "skipped N unparseable
    # record(s)" summary is genuinely useful but repeats in full on every
    # triggering rebuild across a long session -- a second, byte-identical
    # occurrence within the same process should log at DEBUG (invisible
    # under the default WARNING-level sink), not WARNING again.
    configure_logging(False)
    records = [_FakeRecord(64250, 50)]
    _patch_fake_dat(monkeypatch, records)

    def parse_one(record):
        raise ValueError("UNIQUE_REPEATED_FAILURE")

    _parse_records("fake.Dat", parse_one, "FakeLabel")
    first = capsys.readouterr()
    assert "UNIQUE_REPEATED_FAILURE" in first.err

    _parse_records("fake.Dat", parse_one, "FakeLabel")
    second = capsys.readouterr()
    assert "UNIQUE_REPEATED_FAILURE" not in second.err


class TestResolveHexOidChain:
    def test_resolves_two_segment_chain(self):
        hex_oid_map = {0x02CA91B5: "Pt15", 0x0794E8EC: "Data"}
        assert _resolve_hex_oid_chain(".!02CA91B5.!0794E8EC", hex_oid_map) == ".Pt15.Data"

    def test_resolves_single_segment_chain(self):
        hex_oid_map = {0x02CA91B5: "Pt15"}
        assert _resolve_hex_oid_chain(".!02CA91B5", hex_oid_map) == ".Pt15"

    def test_returns_none_when_a_segment_is_unresolvable(self):
        # Only the first segment resolves -- a PARTIAL resolution is more
        # misleading than leaving the whole thing unresolved.
        hex_oid_map = {0x02CA91B5: "Pt15"}
        assert _resolve_hex_oid_chain(".!02CA91B5.!0794E8EC", hex_oid_map) is None

    def test_returns_none_for_malformed_segment(self):
        hex_oid_map = {0x02CA91B5: "Pt15"}
        assert _resolve_hex_oid_chain(".!02CA91B5.NotAHexOid", hex_oid_map) is None

    def test_returns_none_for_empty_path(self):
        assert _resolve_hex_oid_chain("", {}) is None

    def test_returns_none_for_lowercase_hex_still_resolves(self):
        # Lowercase hex digits must resolve the same as uppercase -- the raw
        # path text case isn't guaranteed one way or the other.
        hex_oid_map = {0x02CA91B5: "Pt15"}
        assert _resolve_hex_oid_chain(".!02ca91b5", hex_oid_map) == ".Pt15"


def _io_tag(name="Rack1:1:I", data_type="AB:Generic:I:0", comments=None):
    return Tag(name, name, "Base", data_type, None, "Read/Write", None, None,
               _comments=comments or [])


def test_resolve_io_tag_comments_resolves_double_hex_oid_chain():
    # The literal reported bug: a module I/O tag's comment path stored as
    # two chained ".!HEXOID" references (no literal array index anywhere)
    # came back completely unresolved from db_list_tag_comments() --
    # ".!02CA91B5.!0794E8EC" instead of a real, addressable
    # "Rack1:1:I.Pt15.Data" path.
    data_type = DataType("AB:Generic:I:0", "AB:Generic:I:0", "ProductDefined", "IO", [])
    tag = _io_tag(comments=[(".!02CA91B5.!0794E8EC", "STOP AT STATION")])
    data_types_map = {"AB:GENERIC:I:0": data_type}
    hex_oid_map = {0x02CA91B5: "Pt15", 0x0794E8EC: "Data"}

    _resolve_io_tag_comments([tag], data_types_map, hex_oid_map)

    assert tag._comments == [
        ("Rack1:1:I.Pt15.Data", "STOP AT STATION"),
    ]


def test_resolve_io_tag_comments_leaves_unresolvable_chain_unchanged_and_warns(capsys):
    from acd.l5x.export_l5x import configure_logging as _configure_logging
    _configure_logging(False)

    data_type = DataType("AB:Generic:I:0", "AB:Generic:I:0", "ProductDefined", "IO", [])
    tag = _io_tag(comments=[(".!02CA91B5.!0794E8EC", "STOP AT STATION")])
    data_types_map = {"AB:GENERIC:I:0": data_type}
    hex_oid_map = {}  # neither OID resolves

    _resolve_io_tag_comments([tag], data_types_map, hex_oid_map)

    assert tag._comments == [(".!02CA91B5.!0794E8EC", "STOP AT STATION")]
    captured = capsys.readouterr()
    assert "could not resolve I/O comment path" in captured.err


def test_resolve_io_tag_comments_still_resolves_bracket_shaped_array_index():
    # Regression coverage for the ALREADY-working case (unaffected by
    # extracting this into its own function): a ".!HEXOID[N]" path, where
    # only the literal bracketed digits matter -- the hex OID itself is
    # never even looked up for this shape.
    data_member = Member("Data", "Data", "DINT", 16, "Decimal", False, None, None, "Read/Write")
    data_type = DataType("AB:Generic:I:0", "AB:Generic:I:0", "ProductDefined", "IO",
                          [data_member])
    tag = _io_tag(comments=[(".!02CA91B5[15]", "Some point comment")])
    data_types_map = {"AB:GENERIC:I:0": data_type}

    _resolve_io_tag_comments([tag], data_types_map, {})

    assert tag._comments == [
        ("Rack1:1:I.Data[15]", "Some point comment"),
    ]


def test_resolve_io_tag_comments_skips_non_io_tags():
    tag = Tag("MyRegularTag", "MyRegularTag", "Base", "DINT", "Decimal", "Read/Write", None, None,
              _comments=[(".!02CA91B5.!0794E8EC", "should be left alone")])

    _resolve_io_tag_comments([tag], {}, {})

    assert tag._comments == [(".!02CA91B5.!0794E8EC", "should be left alone")]


def _comment(object_id, text, parent=4226613352, scope_id=174, record_type=1, tag_reference=""):
    # (seq_number, sub_record_length, object_id, record_string, record_type,
    #  parent, tag_reference, rung_content, member_ref, scope_id)
    return (0, len(text), object_id, text, record_type, parent, tag_reference, 0, 0, scope_id)


def test_is_data_exchange_id_matches_only_guid_records_of_kind_45():
    from acd.l5x.export_l5x import _is_data_exchange_id
    assert _is_data_exchange_id(_comment(45, "{E54CB399-6DE3-4560-8D52-A04DB5360D1D}"))
    assert _is_data_exchange_id(_comment(45, "'{e54cb399-6de3-4560-8d52-a04db5360d1d}'"))
    assert not _is_data_exchange_id(_comment(1, "{E54CB399-6DE3-4560-8D52-A04DB5360D1D}"))
    assert not _is_data_exchange_id(_comment(45, "Get\r\nDiverter\r\nShifts"))
    assert not _is_data_exchange_id(
        _comment(45, "{E54CB399-6DE3-4560-8D52-A04DB5360D1D}", record_type=6)
    )


def test_dedupe_comments_keeps_real_description_over_data_exchange_id():
    # A real V38 project stored each tag's DataExchangeId GUID as a comment
    # record (object_id 45) under the tag's own description key. The dedup
    # keeps the longest text, so the 38-char GUID replaced 88 real, shorter
    # descriptions (e.g. alias "GetDiverterShifts" -> "Get\r\nDiverter\r\nShifts").
    from acd.l5x.export_l5x import _dedupe_comments
    description = _comment(1, "Get\r\nDiverter\r\nShifts")
    guid = _comment(45, "{E54CB399-6DE3-4560-8D52-A04DB5360D1D}")
    assert _dedupe_comments([description, guid]) == [description]
    assert _dedupe_comments([guid, description]) == [description]
    # A tag with no description must not get the GUID as one.
    assert _dedupe_comments([guid]) == []


def test_dedupe_comments_still_keeps_longest_of_real_duplicates():
    from acd.l5x.export_l5x import _dedupe_comments
    short, longer = _comment(1, "Short"), _comment(1, "Longer text")
    assert _dedupe_comments([short, longer]) == [longer]
    other_scope = _comment(1, "Other", scope_id=999)
    assert sorted(_dedupe_comments([short, other_scope]), key=lambda t: t[9]) == [short, other_scope]


def test_dedupe_comps_records_prefers_live_over_larger_dead_copy():
    # Real bug: after Studio re-saved a modified AOI, Comps.Dat held the AOI's
    # implicit DataType twice under the same (object_id, parent_id): a freed
    # FDFD (65021) slot, 4358 bytes, and the live FAFA (64250) record, 4347
    # bytes. Size-only dedup kept the dead one, which parsed as garbage, became
    # an empty User DataType and shadowed the AOI in every routine export.
    from acd.l5x.export_l5x import _dedupe_comps_records
    dead = (7, 1, "AOI", 0, 256, b"d" * 4358, True)
    live = (7, 1, "AOI", 0, 256, b"l" * 4347, False)
    for order in ([dead, live], [live, dead]):
        out = _dedupe_comps_records(order)
        assert out[(7, 1)][5] == b"l" * 4347
        assert len(out[(7, 1)]) == 6  # the dead flag never reaches the table


def test_dedupe_comps_records_keeps_a_dead_record_when_it_is_the_only_one():
    from acd.l5x.export_l5x import _dedupe_comps_records
    only = (9, 1, "X", 0, 256, b"z" * 10, True)
    assert _dedupe_comps_records([only])[(9, 1)][5] == b"z" * 10


def test_dedupe_comps_records_still_prefers_larger_between_same_kind():
    from acd.l5x.export_l5x import _dedupe_comps_records
    a = (5, 1, "R", 0, 271, b"a" * 5, False)
    b = (5, 1, "R", 0, 259, b"b" * 9, False)
    assert _dedupe_comps_records([a, b])[(5, 1)][5] == b"b" * 9


# First 124 bytes of a real INT[30] tag's data-table record (ids only, no project content) from a project whose
# records list the 0x66 value attribute among the parsed extended records: the value blob starts right after
# that attribute's 8-byte header, at offset 124. A previous version skipped past the blob and returned the
# wrong values for most tags in such a project.
_INT_ARRAY_RECORD_HEAD = bytes.fromhex(
    "1990568fb3fb4c0428006a00410500000000000000007021160000000000000000000000000000000000ffffffff00000000"
    "970d46b0842116006a00000000000000000000003ff47f37920100000400000064000000100000001e000000000000000000"
    "0000010000006500000002000000c320660000003c000000"
)


def test_tag_value_offset_when_the_value_attribute_is_among_the_parsed_records():
    import sqlite3
    import struct
    from acd.l5x.elements.decode import _read_tag_initial_value, _tag_value_blob_offset

    values = [136, 87, 3, 0, 0, 0, 15, 0, 0, 0, 13983, 0, 0, 0, 0, 14, 19, 0, 0, 0, 30, 750, 200, 400, 10000,
              50, 10000, 0, 0, 0]
    record = _INT_ARRAY_RECORD_HEAD + struct.pack("<30h", *values) + bytes(296)
    assert _tag_value_blob_offset(record) == 124
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE comps (object_id INTEGER, record BLOB)")
    db.execute("INSERT INTO comps VALUES (7, ?)", (record,))
    assert _read_tag_initial_value(db.cursor(), 7, "INT", 30, is_array=True) == values


def test_module_parent_resolves_via_comment_id_when_blob_module_id_is_zero():
    # Regression test for issue #5: a 1734-AENTR adapter (and some other modules)
    # has 0 in the module-id field of its extended attribute 0x1, so modules
    # plugged into it could not be matched to it and fell back to parent
    # "Local". The module's id is also stored in the record's comment_id
    # (u32 at raw offset 12); it equals the blob field on every module that has one.
    import struct

    Unzip("../resources/Test_IO.ACD").write_files("build")
    exp = ExportL5x("../resources/Test_IO.ACD", "build")
    cur = exp._cur
    cur.execute(
        "SELECT parent_id, object_id, seq_number, record FROM comps WHERE comp_name='IOCARD1'"
    )
    coll_id, _, seq, rec = cur.fetchone()
    rec = bytearray(rec)
    from acd.generated.comps.rx_generic import RxGeneric

    r = RxGeneric.from_bytes(bytes(rec))
    e1 = bytes([x for x in r.extended_records if x.attribute_id == 1][0].value)
    base = bytes(rec).find(e1)
    assert base > 0

    def make(name, oid, own_id, parent_id, port, slot):
        b = bytearray(rec)
        struct.pack_into("<I", b, 12, own_id)  # comment_id
        struct.pack_into("<I", b, base + 0x2C, 0)  # blob module id left zero
        struct.pack_into("<I", b, base + 0x16, parent_id)
        struct.pack_into("<H", b, base + 0x1A, port)
        struct.pack_into("<I", b, base + 0x1C, slot)
        cur.execute(
            "INSERT INTO comps VALUES (?,?,?,?,?,?)",
            (oid, coll_id, name, seq + 1, 256, bytes(b)),
        )

    make("ADAPTER", 880001, 0x3DD, 1, 2, 0xFFFFFFFF)
    make("CHILD", 880002, 0x4EE, 0x3DD, 1, 1)
    exp._db.commit()

    controller = ControllerBuilder(cur).build()
    by_name = {m.name: m for m in controller.modules}
    assert by_name["CHILD"].parent_module == "ADAPTER"
    assert by_name["CHILD"]._slot == 1

"""Ladder rung text parsing (acd/l5x/rll.py) and the xref/rungs/tasks queries built on it."""
import sqlite3
import struct

import pytest

from acd.l5x import read_api, rll
from acd.l5x.elements.builders_controller import read_task_fields
from acd.l5x.project_db import _SCHEMA


def test_parses_instructions_through_branches():
    text = "[XIC(a.1) ,XIO(b) ]XIC(c)OTE(d);"
    ins = rll.parse_instructions(text)
    assert [(i.name, i.operands) for i in ins] == [
        ("XIC", ("a.1",)), ("XIO", ("b",)), ("XIC", ("c",)), ("OTE", ("d",))]


def test_commas_inside_brackets_and_parentheses_do_not_split():
    ins = rll.parse_instructions("MOV(Arr[i,2],Dest.Val)CPT(Out,(a+b)*Tab[1,2].X);")
    assert ins[0].operands == ("Arr[i,2]", "Dest.Val")
    assert ins[1].operands == ("Out", "(a+b)*Tab[1,2].X")


def test_quoted_text_is_not_parsed_as_instructions():
    ins = rll.parse_instructions("MOV('XIC(x),y)',Msg);")
    assert [i.name for i in ins] == ["MOV"]
    assert ins[0].operands == ("'XIC(x),y)'", "Msg")


def test_operand_tags_in_expressions_skip_literals_and_functions():
    assert rll.operand_tags("Mod:0:I.Data.3") == ["Mod:0:I.Data.3"]
    assert rll.operand_tags("SIN(x)+Tab[2].Gain*5") == ["x", "Tab[2].Gain"]
    assert rll.operand_tags("100") == []
    assert rll.operand_tags("'text'") == []


def test_access_by_instruction():
    assert rll.access_of("OTE", 0) == "write"
    assert rll.access_of("XIC", 0) == "read"
    assert rll.access_of("MOV", 0) == "read" and rll.access_of("MOV", 1) == "write"
    assert rll.access_of("MOVE", 1) == "write"
    assert rll.access_of("TON", 0) == "readwrite"
    assert rll.access_of("ADD", 2) == "write"


def test_rung_is_a_str_with_structure():
    rung = rll.Rung("XIC(a)OTE(b);", 3, "note", "Main", "Prog")
    assert rung == "XIC(a)OTE(b);" and isinstance(rung, str)
    assert (rung.rung_index, rung.comment, rung.routine, rung.program) == (3, "note", "Main", "Prog")
    assert rung.text == "XIC(a)OTE(b);" and rung.operands() == ["a", "b"]
    assert [i.name for i in rung.instructions] == ["XIC", "OTE"]
    assert rung.index("OTE") == 6  # str.index still works


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:")
    db.executescript(_SCHEMA)
    db.execute("INSERT INTO proj_meta (source_acd_path, source_acd_mtime) VALUES ('x.ACD', 0)")
    db.execute("INSERT INTO proj_programs (id, name, disabled, test_edits) VALUES (0, '', 'false', 'false')")
    db.execute("INSERT INTO proj_programs (id, name, disabled, test_edits) VALUES (1, 'Main', 'false', 'false')")
    db.execute("INSERT INTO proj_programs (id, name, disabled, test_edits) VALUES (2, 'Other', 'false', 'false')")
    db.execute("INSERT INTO proj_modules VALUES ('6ff3b345', 'Rack1')")
    db.execute("INSERT INTO proj_tags (program_id, name, tag_type, data_type_name, external_access, target) "
               "VALUES (0, 'Rack1:1:O', 'Alias', 'INT', 'Read/Write', '&6ff3b345:O.Data[1]')")
    db.execute("INSERT INTO proj_tags (program_id, name, tag_type, data_type_name, external_access, target) "
               "VALUES (0, 'Spare', 'Alias', 'BOOL', 'Read/Write', 'Motor.Run')")
    db.execute("INSERT INTO proj_routines (id, program_id, name, type) VALUES (1, 1, 'MainRoutine', 'RLL')")
    db.execute("INSERT INTO proj_routines (id, program_id, name, type) VALUES (2, 2, 'Calc', 'ST')")
    db.execute("INSERT INTO proj_routines (id, program_id, name, type) VALUES (3, 2, 'MainRoutine', 'RLL')")
    rungs = ["XIC(Motor.Run)XIO(Motor_Stop)OTE(Rack1:0:O.Data.2);",
             "XIC(Spare)MOV(Motor.Speed,Setpoint)TON(T1,?,?);",
             "XIC(Motor)OTL(Latch);",
             "XIC(MotorX.Run)OTE(Other);"]
    for i, text in enumerate(rungs):
        db.execute("INSERT INTO proj_rungs (routine_id, rung_index, text, comment) VALUES (1, ?, ?, ?)",
                   (i, text, "first" if i == 0 else None))
    db.execute("INSERT INTO proj_rungs (routine_id, rung_index, text) VALUES (3, 0, 'XIC(Motor.Run)OTE(X);')")
    db.execute("INSERT INTO proj_st_lines (routine_id, line_index, text) VALUES (2, 0, 'Setpoint := Motor.Speed * 2;')")
    db.execute("INSERT INTO proj_st_lines (routine_id, line_index, text) VALUES (2, 1, 'IF Motor.Run THEN Count := 1; END_IF;')")
    db.execute("INSERT INTO proj_tasks (id, seq, name, type, rate, priority, watchdog, inhibit_task) "
               "VALUES (1, 0, 'Fast', 'PERIODIC', '10', '5', '500', 'false')")
    db.execute("INSERT INTO proj_tasks (id, seq, name, type, rate, priority, watchdog, inhibit_task) "
               "VALUES (2, 1, 'Cont', 'CONTINUOUS', NULL, '10', '500', 'true')")
    db.execute("INSERT INTO proj_task_programs VALUES (2, 1, 'Other'), (2, 0, 'Main')")
    db.commit()
    return db


def test_rungs_returns_structured_rungs(conn):
    rs = read_api.rungs(conn, "MainRoutine", "Main")
    assert len(rs) == 4 and rs[0].comment == "first" and rs[1].comment is None
    assert rs[1].instructions[1].operands == ("Motor.Speed", "Setpoint")
    assert rs[0].program == "Main" and rs[0].routine == "MainRoutine"


def test_rungs_errors(conn):
    with pytest.raises(ValueError, match="several programs"):
        read_api.rungs(conn, "MainRoutine")
    with pytest.raises(KeyError):
        read_api.rungs(conn, "Nope")
    with pytest.raises(ValueError, match="not RLL"):
        read_api.rungs(conn, "Calc")
    assert read_api.st_lines(conn, "Calc")[0] == "Setpoint := Motor.Speed * 2;"
    with pytest.raises(ValueError, match="not ST"):
        read_api.st_lines(conn, "MainRoutine", "Main")


def _summary(refs):
    return [(r.program, r.routine, r.rung, r.instruction, r.operand_index, r.access, r.via_alias) for r in refs]


def test_xref_reports_instruction_and_access(conn):
    refs = read_api.xref(conn, "Motor.Run", follow_aliases=False)
    assert _summary(refs) == [
        ("Main", "MainRoutine", 0, "XIC", 0, "read", None),
        ("Other", "MainRoutine", 0, "XIC", 0, "read", None),
        ("Other", "Calc", 1, "ST", -1, "read", None),
    ]
    writes = read_api.xref(conn, "Rack1:0:O.Data.2")
    assert _summary(writes) == [("Main", "MainRoutine", 0, "OTE", 0, "write", None)]


def test_xref_member_matching_is_on_path_boundaries(conn):
    names = {r.operand for r in read_api.xref(conn, "Motor", follow_aliases=False)}
    assert names == {"Motor", "Motor.Run", "Motor.Speed"}          # not Motor_Stop / MotorX.Run
    assert {r.operand for r in read_api.xref(conn, "Motor", include_members=False,
                                              follow_aliases=False)} == {"Motor"}
    assert {r.operand for r in read_api.xref(conn, "motor.run", follow_aliases=False)} == {"Motor.Run"}


def test_xref_follows_aliases_and_flags_them(conn):
    refs = read_api.xref(conn, "Motor.Run")
    via = [r for r in refs if r.via_alias]
    assert [(r.operand, r.via_alias, r.rung) for r in via] == [("Spare", "Spare", 1)]
    assert read_api.xref(conn, "Motor.Run", follow_aliases=False) != refs


def test_xref_scopes_to_a_program_and_expressions(conn):
    only = read_api.xref(conn, "Motor.Run", program_name="Other", follow_aliases=False)
    assert {r.program for r in only} == {"Other"}
    assert [r.instruction for r in read_api.xref(conn, "Setpoint", follow_aliases=False)] == ["MOV", "ST"]
    assert read_api.xref(conn, "Setpoint", follow_aliases=False)[0].access == "write"


def test_tasks_with_programs_in_order(conn):
    t = read_api.tasks(conn)
    assert [(x.name, x.type, x.rate, x.inhibited, x.programs) for x in t] == [
        ("Fast", "PERIODIC", "10", False, ()), ("Cont", "CONTINUOUS", None, True, ("Main", "Other"))]
    conn.execute("DROP TABLE proj_tasks")
    assert read_api.tasks(conn) == []


def _task_record(size, shift, rate_us, type_val, priority, watchdog_us):
    rec = bytearray(size)
    struct.pack_into("<I", rec, 0x106C + shift, rate_us)
    struct.pack_into("<H", rec, 0x10F6 + shift, type_val)
    struct.pack_into("<H", rec, 0x10F8 + shift, priority)
    struct.pack_into("<I", rec, 0x110A + shift, watchdog_us)
    return bytes(rec)


@pytest.mark.parametrize("size,shift", [(4510, 0x0), (4511, 0x30)])
def test_task_fields_are_read_from_either_layout(size, shift):
    rec = _task_record(size, shift, 10000, 2, 11, 500000)
    assert read_task_fields(rec) == (10000, 2, 11, 500000, 0)


def test_task_fields_fall_back_to_the_first_layout_when_nothing_is_plausible():
    rec = bytes(4510)
    assert read_task_fields(rec) == (0, 0, 0, 0, 0)

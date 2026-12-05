"""Read-only query layer (acd/l5x/read_api.py) against a small hand-built project DB."""
import sqlite3

import pytest

from acd.l5x import read_api
from acd.l5x.project_db import _SCHEMA


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:")
    db.executescript(_SCHEMA)
    db.execute("INSERT INTO proj_meta (source_acd_path, source_acd_mtime) VALUES ('x.ACD', 0)")
    db.execute("INSERT INTO proj_programs (id, name, disabled, test_edits) VALUES (0, '', 'false', 'false')")
    db.execute("INSERT INTO proj_programs (id, name, disabled, test_edits) VALUES (1, 'MainProgram', 'false', 'false')")
    db.execute("INSERT INTO proj_modules VALUES ('6ff3b345', 'Rack1'), ('0422e789', 'Scanner')")

    def tag(program_id, name, data_type, tag_type="Base", target=None, comments=()):
        cur = db.execute(
            "INSERT INTO proj_tags (program_id, name, tag_type, data_type_name, external_access, target) "
            "VALUES (?, ?, ?, ?, 'Read/Write', ?)", (program_id, name, tag_type, data_type, target))
        for path, text in comments:
            db.execute("INSERT INTO proj_tag_comments (tag_id, path, text) VALUES (?, ?, ?)",
                       (cur.lastrowid, path, text))

    tag(0, "&6ff3b345:0:I", "AB:IB32:I:0",
        comments=[("&6ff3b345:0:I.Data.3", "Auto Stop"), ("&6ff3b345:0:I.Data.31", "Console\r\nE-Stop")])
    tag(0, "&6ff3b345:0:C", "AB:IB32:C:0")
    tag(0, "&6ff3b345:O", "AB:AEN:O:0")
    tag(0, "Rack1:1:O", "INT", "Alias", "&6ff3b345:O.Data[1]")
    tag(0, "Motor", "MotorUdt", comments=[("Motor", "Main motor"), ("Motor.Run", "Run command")])
    tag(0, "Motors", "MotorUdt[4]", comments=[("Motors[2].Fault", "Motor 2 fault")])
    tag(0, "Spare", "BOOL", "Alias", "Motor.Run")
    tag(1, "Count", "DINT", comments=[("Count", "Parts counted")])
    db.execute("INSERT INTO proj_data_types (id, name, family, cls) VALUES (1, 'MotorUdt', 'NoFamily', 'User')")
    db.execute("INSERT INTO proj_members (data_type_id, seq, name, data_type_name, dimension, hidden, external_access, description) "
               "VALUES (1, 0, 'Fault', 'BOOL', 0, 0, 'Read/Write', 'Fault from the drive')")
    db.execute("INSERT INTO proj_members (data_type_id, seq, name, data_type_name, dimension, hidden, external_access, description) "
               "VALUES (1, 1, 'Run', 'BOOL', 0, 0, 'Read/Write', 'Member Run description')")
    db.commit()
    return db


def test_module_io_bit_resolves_by_real_module_name(conn):
    assert read_api.describe(conn, "Rack1:0:I.Data.3") == "Auto Stop"
    assert read_api.describe(conn, "rack1:0:i.data.3") == "Auto Stop"


def test_single_line_collapses_whitespace(conn):
    assert read_api.describe(conn, "Rack1:0:I.Data.31") == "Console\r\nE-Stop"
    assert read_api.describe(conn, "Rack1:0:I.Data.31", single_line=True) == "Console E-Stop"


def test_uncommented_address_is_none(conn):
    assert read_api.describe(conn, "Rack1:0:I.Data.4") is None
    assert read_api.describe(conn, "NoSuchTag.1") is None
    assert read_api.describe(conn, "Unknown:0:I.Data.3") is None


def test_whole_tag_description_and_member_comment(conn):
    assert read_api.describe(conn, "Motor") == "Main motor"
    assert read_api.describe(conn, "Motor.Run") == "Run command"


def test_udt_member_description_is_the_fallback_and_ignores_array_index(conn):
    assert read_api.describe(conn, "Motors[2].Fault") == "Motor 2 fault"        # stored comment wins
    assert read_api.describe(conn, "Motors[3].Fault") == "Fault from the drive"  # member description
    assert read_api.describe(conn, "Motors[3].Nope") is None


def test_alias_falls_back_to_its_target(conn):
    assert read_api.describe(conn, "Spare") == "Run command"


def test_program_scope(conn):
    assert read_api.describe(conn, "Count", program_name="MainProgram") == "Parts counted"
    assert read_api.describe(conn, "Count") == "Parts counted"      # unique across programs: found without scope
    conn.execute("INSERT INTO proj_programs (id, name, disabled, test_edits) VALUES (2, 'Other', 'false', 'false')")
    conn.execute("INSERT INTO proj_tags (program_id, name, tag_type, data_type_name, external_access) "
                 "VALUES (2, 'Count', 'Base', 'DINT', 'Read/Write')")
    assert read_api.describe(conn, "Count") is None                 # ambiguous across programs
    assert read_api.describe(conn, "\\MainProgram.Count") == "Parts counted"
    assert read_api.describe(conn, "Count", program_name="Missing") is None


def test_operand_comments_uses_module_names_and_prefix_filter(conn):
    everything = read_api.operand_comments(conn)
    assert everything["Rack1:0:I.Data.3"] == "Auto Stop"
    assert everything["\\MainProgram.Count"] == "Parts counted"
    assert not any(k.startswith("&") for k in everything)
    assert set(read_api.operand_comments(conn, "rack1:0:i")) == {"Rack1:0:I.Data.3", "Rack1:0:I.Data.31"}
    assert set(read_api.operand_comments(conn, program_name="MainProgram")) == {"\\MainProgram.Count"}
    assert read_api.operand_comments(conn, "Rack1:0:I.Data.31", single_line=True) == {
        "Rack1:0:I.Data.31": "Console E-Stop"}
    with pytest.raises(KeyError):
        read_api.operand_comments(conn, program_name="Missing")


def test_module_tags(conn):
    tags = read_api.module_tags(conn, "rack1")
    assert [t.name for t in tags] == ["Rack1:0:C", "Rack1:0:I", "Rack1:1:O", "Rack1:O"]
    alias = [t for t in tags if t.tag_type == "Alias"][0]
    assert alias.target == "Rack1:O.Data[1]" and alias.internal_name == "Rack1:1:O"
    assert read_api.module_tags(conn, "Scanner") == []
    with pytest.raises(KeyError):
        read_api.module_tags(conn, "Nope")
    assert read_api.module_names(conn) == ["Rack1", "Scanner"]


def test_old_db_without_module_table_still_describes_plain_tags(conn):
    conn.execute("DROP TABLE proj_modules")
    assert read_api.describe(conn, "Motor.Run") == "Run command"
    assert read_api.display_name(conn, "&6ff3b345:0:I") == "&6ff3b345:0:I"


def test_describe_finds_whole_tag_description_stored_under_empty_path(conn):
    # Real ACD decoding stores a tag's own description at path "" (issue #7).
    row = conn.execute("SELECT id FROM proj_tags WHERE name='Spare'").fetchone()
    conn.execute("INSERT INTO proj_tag_comments (tag_id, path, text) VALUES (?, '', 'Operator Stop Button')", (row[0],))
    assert read_api.describe(conn, "Spare") == "Operator Stop Button"

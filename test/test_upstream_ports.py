"""Fixes ported from upstream hutcheb/acd (reviewed 2026-12-05).

Each test names the upstream commit it covers.
"""
import os
import subprocess
import sys
import xml.etree.ElementTree as ET

from acd.api import ConvertAcdToL5x, ImportProjectFromFile
from acd.l5x.catalog_numbers import CATALOG_NUMBERS
from acd.l5x.elements import ControllerBuilder
from acd.l5x.export_l5x import ExportL5x
from acd.l5x.port_structures import PORT_STRUCTURES

# Child order of <Controller> in resources/ACDTestsWithAOI.L5X (a real
# Studio 5000 export of the same project as ACDTestsWithAOI.ACD).
STUDIO_CONTROLLER_ORDER = [
    "Description", "RedundancyInfo", "Security", "SafetyInfo", "DataTypes",
    "Modules", "AddOnInstructionDefinitions", "Tags", "Programs", "Tasks",
    "CST", "WallClockTime", "Trends", "DataLogs", "TimeSynchronize",
    "EthernetPorts",
]


def _controller_xml(acd):
    project = ImportProjectFromFile(acd).import_project()
    return ET.fromstring(project.controller.to_xml())


def test_controller_child_order_matches_studio_export():
    # upstream 96b86a6: AddOnInstructionDefinitions must follow Modules, and
    # RedundancyInfo/Security/SafetyInfo must precede DataTypes.
    root = _controller_xml("../resources/ACDTestsWithAOI.ACD")
    assert [c.tag for c in root] == STUDIO_CONTROLLER_ORDER


def test_controller_sections_keep_l5x_exclude_filter():
    # Reordering must not bypass _l5x_exclude: I/O tags still stay out of <Tags>.
    root = _controller_xml("../resources/CuteLogix.ACD")
    names = [t.get("Name") for t in root.find("Tags")]
    assert names and not any(":" in n for n in names)


def test_ethernet_ports_descriptor_for_l85e():
    # upstream 5088b40: same element as the real Studio export of this project.
    root = _controller_xml("../resources/ACDTestsWithAOI.ACD")
    ports = root.find("EthernetPorts")
    assert [p.attrib for p in ports] == [{"Port": "1", "Label": "1", "PortEnabled": "true"}]


def test_controller_without_aoi_collection_still_builds():
    # upstream e72e8b7: v15-and-older projects have no RxUDIDefinitionCollection.
    exp = ExportL5x("../resources/CuteLogix.ACD", "build")
    cur = exp._cur
    cur.execute("DELETE FROM comps WHERE comp_name='RxUDIDefinitionCollection'")
    exp._db.commit()
    controller = ControllerBuilder(cur).build()
    assert controller.aois == []
    exp.close()


def test_l81e_l82e_catalog_and_ports():
    # upstream 021a83c / 2c326ec: identities from real L81E/L82E ACDs.
    assert CATALOG_NUMBERS[(1, 14, 164)] == "1756-L81E"
    assert CATALOG_NUMBERS[(1, 14, 165)] == "1756-L82E"
    for key in ((1, 14, 164), (1, 14, 165)):
        assert [p.port_type for p in PORT_STRUCTURES[key]] == ["ICP", "Ethernet"]
    assert (1, 14, 92) not in PORT_STRUCTURES  # upstream's earlier wrong guess


def test_convert_acd_to_l5x_is_compact_by_default(tmp_path):
    # upstream 3572c04: no pretty-printing unless asked for.
    out = tmp_path / "out.L5X"
    ConvertAcdToL5x("../resources/ACDTestsWithAOI.ACD", str(out)).extract()
    text = out.read_text(encoding="utf-8")
    assert not any(line.strip() == "" for line in text.splitlines())
    ET.fromstring(text.split("\n", 1)[1])


def test_export_l5x_cli_writes_the_file(tmp_path):
    # upstream 1a59534: the CLI used to pass the output path as _temp_dir.
    out = tmp_path / "sub" / "out.L5X"
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    subprocess.run(
        [sys.executable, "-m", "acd.l5x.export_l5x",
         os.path.join(repo, "resources", "CuteLogix.ACD"), str(out)],
        check=True, cwd=str(tmp_path), timeout=300,
    )
    root = ET.fromstring(out.read_text(encoding="utf-8").split("\n", 1)[1])
    assert root.find("Controller").get("Name") == "CuteLogix"

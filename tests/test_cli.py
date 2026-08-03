"""End-to-end CLI round trips through main(argv) against real tmp maps."""

from __future__ import annotations

import json

import pytest

from provenmap import cli as tool


def _run(argv: list) -> int:
    return tool.main([str(a) for a in argv])


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DESIGN.md").write_text("design\n", encoding="utf-8")
    return tmp_path


def test_init_scaffolds_a_green_stamped_map(project, capsys) -> None:
    assert _run(["init", "--by", "tester"]) == 0
    assert (project / "provenmap.json").is_file()
    assert (project / "provenmap.changelog.jsonl").is_file()
    assert _run(["validate"]) == 0
    out = capsys.readouterr().out
    assert "fence: GREEN" in out


def test_init_refuses_to_overwrite(project) -> None:
    assert _run(["init", "--by", "tester"]) == 0
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        _run(["init", "--by", "tester"])


def test_file_evidence_and_status_round_trip(project, capsys) -> None:
    _run(["init", "--by", "tester"])
    assert _run([
        "file", "A1.example", "designed",
        "--kind", "doc", "--ref", "docs/DESIGN.md", "--by", "tester",
    ]) == 0
    capsys.readouterr()  # drop init/file output before capturing status
    _run(["status", "--json"])
    st = json.loads(capsys.readouterr().out)
    item = st["arcs"][0]["items"][0]
    assert item["axes"]["designed"] is True
    assert item["progress"] == pytest.approx(0.15)
    assert st["verification_debt"] == 0


def test_filing_nonexistent_doc_is_refused(project) -> None:
    _run(["init", "--by", "tester"])
    assert _run([
        "file", "A1.example", "designed",
        "--kind", "doc", "--ref", "docs/MISSING.md", "--by", "tester",
    ]) == 1


def test_hand_edit_turns_fence_red_and_writes_refuse(project) -> None:
    _run(["init", "--by", "tester"])
    map_path = project / "provenmap.json"
    doc = json.loads(map_path.read_text(encoding="utf-8"))
    doc["arcs"][0]["title"] = "sneaky hand edit"
    map_path.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    assert _run(["validate"]) == 1
    with pytest.raises(SystemExit, match="integrity"):
        _run([
            "file", "A1.example", "designed",
            "--kind", "doc", "--ref", "docs/DESIGN.md", "--by", "tester",
        ])


def test_restamp_requires_author_ack_then_recovers(project) -> None:
    _run(["init", "--by", "tester"])
    map_path = project / "provenmap.json"
    doc = json.loads(map_path.read_text(encoding="utf-8"))
    doc["arcs"][0]["title"] = "deliberate manual edit"
    map_path.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    with pytest.raises(SystemExit, match="author-ack"):
        _run(["restamp", "--by", "tester"])
    assert _run(["restamp", "--by", "tester", "--author-ack"]) == 0
    assert _run(["validate"]) == 0


def test_set_deferred_requires_trigger_via_fence(project) -> None:
    _run(["init", "--by", "tester"])
    # without a trigger the candidate fails the fence and nothing is written
    with pytest.raises(SystemExit, match="write refused"):
        _run(["set", "A1.example", "--disposition", "deferred", "--by", "tester"])
    assert _run([
        "set", "A1.example", "--disposition", "deferred",
        "--trigger", "when the prerequisite lands", "--by", "tester",
    ]) == 0


def test_census_requires_production_roots(project) -> None:
    _run(["init", "--by", "tester"])
    map_path = project / "provenmap.json"
    doc = json.loads(map_path.read_text(encoding="utf-8"))
    doc["census"]["production_roots"] = []
    tool.stamp(doc, by="tester", reason="test")
    map_path.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    with pytest.raises(SystemExit, match="production_roots"):
        _run(["census", "A1.example"])


def test_census_end_to_end_against_a_real_tree(project, capsys) -> None:
    _run(["init", "--by", "tester"])
    src = project / "src"
    src.mkdir()
    (src / "widget.py").write_text("def make_widget():\n    return 1\n", encoding="utf-8")
    (src / "app.py").write_text("from widget import make_widget\nmake_widget()\n", encoding="utf-8")
    assert _run([
        "census", "A1.example", "--pattern", "make_widget",
        "--record", "--callsite", "src/app.py:2", "--by", "tester",
    ]) == 0
    out = capsys.readouterr().out
    assert "recorded: A1.example.connected" in out
    doc = json.loads((project / "provenmap.json").read_text(encoding="utf-8"))
    rec = doc["arcs"][0]["items"][0]["connected"][0]
    assert rec["kind"] == "callsite"
    assert "digest=" in rec["note"]


def test_file_command_refuses_hand_filed_connected_callsites(project, capsys) -> None:
    """The laundering hole the gate found: `file ITEM connected --kind callsite`
    with a hand-written digest note must refuse and point at census --record."""
    _run(["init", "--by", "tester"])
    assert _run([
        "file", "A1.example", "connected",
        "--kind", "callsite", "--ref", "docs/DESIGN.md", "--by", "tester",
        "--note", "digest=fabricated entry=docs/DESIGN.md:1",
    ]) == 1
    assert "census" in capsys.readouterr().err
    doc = json.loads((project / "provenmap.json").read_text(encoding="utf-8"))
    assert doc["arcs"][0]["items"][0]["connected"] == []


def test_file_command_still_accepts_connected_attestations(project) -> None:
    _run(["init", "--by", "tester"])
    assert _run([
        "file", "A1.example", "connected",
        "--kind", "attestation", "--ref", "maintainer claim", "--by", "tester",
        "--note", "CENSUS-PENDING: convert me",
    ]) == 0


def test_census_refuses_definition_line_end_to_end(project, capsys) -> None:
    _run(["init", "--by", "tester"])
    src = project / "src"
    src.mkdir()
    (src / "widget.py").write_text("def make_widget():\n    return 1\n", encoding="utf-8")
    (src / "app.py").write_text("from widget import make_widget\nmake_widget()\n", encoding="utf-8")
    assert _run([
        "census", "A1.example", "--pattern", "make_widget",
        "--record", "--callsite", "src/widget.py:1", "--by", "tester",
    ]) == 1
    assert "DEFINITION site" in capsys.readouterr().err

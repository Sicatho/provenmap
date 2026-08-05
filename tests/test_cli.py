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


# ------------------------------------------- attestations cannot reach DONE

def _attest_all_axes(item: str = "A1.example") -> None:
    """File a bare say-so on all four axes, the way the tool's own front door
    allows: the mechanical axes demand the CENSUS-PENDING marker, and that is
    the whole of what they demand."""
    for axis in ("designed", "built", "connected", "verified"):
        assert _run([
            "file", item, axis, "--kind", "attestation",
            "--ref", "trust me", "--by", "tester",
            "--note", "CENSUS-PENDING will census later",
        ]) == 0


def test_four_attestations_do_not_compute_DONE(project, capsys) -> None:
    """The headline defect: `provenmap` promises DONE is computed, never filed,
    and four `file --kind attestation` calls used to file it -- 100%, `DBCV
    DONE`, `fence: GREEN`. A tool that can be talked into its own conclusion
    through its own front door is the thing it exists to refuse."""
    assert _run(["init", "--by", "tester"]) == 0
    capsys.readouterr()
    _attest_all_axes()
    capsys.readouterr()

    assert _run(["status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    item = st["arcs"][0]["items"][0]

    assert item["done"] is False, "an all-attestation item must never read DONE"
    assert all(item["axes"].values()), "the axes are still true -- they are claimed"
    assert all(item["attested_axes"].values()), "and every one of them is a say-so"
    assert item["evidenced_progress"] == 0.0
    assert st["evidenced_scope_pct"] == 0.0
    # The headline stays 100% on purpose: four axes ARE filled. The second
    # number is what stops that from reading as proof.
    assert st["active_scope_pct"] == 100.0
    assert st["census_pending"] == 4


def test_the_status_display_distinguishes_a_claim_from_a_proof(project, capsys) -> None:
    """`DBCV` and `dbcv` must not look the same. The axes column was the only
    thing most readers look at, and it rendered an attestation identically to
    a grep-proven callsite."""
    assert _run(["init", "--by", "tester"]) == 0
    _attest_all_axes()
    capsys.readouterr()
    assert _run(["status"]) == 0
    out = capsys.readouterr().out
    # The ITEM ROW specifically -- the legend below it mentions DONE by name.
    row = next(line for line in out.splitlines() if "A1.example" in line)
    assert "dbcv" in row, row
    assert "DBCV" not in row
    assert "DONE" not in row, row
    assert "EVIDENCED" in out and "0.0%" in out
    assert "lowercase axis = attested only" in out


def test_real_evidence_promotes_one_axis_back_to_uppercase(project, capsys) -> None:
    """The other direction: the display must not be a blanket downgrade. A
    genuine doc on `designed` reads `D`, and only the rest stay lowercase."""
    assert _run(["init", "--by", "tester"]) == 0
    _attest_all_axes()
    assert _run([
        "file", "A1.example", "designed", "--kind", "doc",
        "--ref", "docs/DESIGN.md", "--by", "tester", "--note", "real evidence",
    ]) == 0
    capsys.readouterr()
    assert _run(["status", "--json"]) == 0
    item = json.loads(capsys.readouterr().out)["arcs"][0]["items"][0]
    assert item["attested_axes"]["designed"] is False
    assert item["attested_axes"]["built"] is True
    assert item["evidenced_progress"] > 0.0
    assert item["done"] is False


def test_the_fence_is_amber_on_unproven_claims_but_green_on_a_fresh_map(project, capsys) -> None:
    """AMBER means unproven-claim DEBT, not "a warning exists". A fresh `init`
    warns about its empty scaffold, and starting every new map at AMBER would
    teach people to ignore the colour -- which is exactly how "GREEN (0 errors,
    4 warnings)" came to read as clean."""
    assert _run(["init", "--by", "tester"]) == 0
    capsys.readouterr()
    assert _run(["validate"]) == 0
    fresh = capsys.readouterr().out
    assert "fence: GREEN" in fresh, fresh
    assert "warnings" in fresh  # the scaffold warning IS present; it is not debt

    _attest_all_axes()
    capsys.readouterr()
    assert _run(["validate"]) == 0      # still exit 0: AMBER is not RED
    amber = capsys.readouterr().out
    assert "fence: AMBER" in amber, amber
    assert "4 unproven claim(s)" in amber


def test_validate_json_carries_the_verdict_and_the_debt(project, capsys) -> None:
    """A CI consumer reading --json got only `red`, so AMBER was invisible to
    exactly the audience the colour is for."""
    assert _run(["init", "--by", "tester"]) == 0
    _attest_all_axes()
    capsys.readouterr()
    assert _run(["validate", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["red"] is False
    assert payload["verdict"] == "AMBER"
    assert payload["unproven_claims"] == 4

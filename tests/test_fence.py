"""The fence: structure and evidence integrity, never content.

RED here means exactly one thing: the map violates its own constitution
(schema break, false/duplicate/dangling claim, evidence path that does not
exist, or a hand edit outside the provenmap CLI). No test may pin a specific
item's disposition or title -- a fence that pins content turns red on every
honest change, stays red, and stops meaning anything.
"""

from __future__ import annotations

import copy

import pytest

from provenmap import cli as tool


@pytest.fixture()
def ctx(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DESIGN.md").write_text("design notes\n", encoding="utf-8")
    return tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)


def _minimal_doc() -> dict:
    """A synthetic, structurally green document for rule-by-rule tests."""
    return {
        "schema": "provenmap_v1",
        "axis_weights": {"designed": 0.15, "built": 0.35, "connected": 0.25, "verified": 0.25},
        "size_weights": {"S": 1, "M": 2, "L": 4, "XL": 8},
        "census": {"production_roots": ["src"]},
        "arcs": [
            {
                "id": "T",
                "title": "test arc",
                "disposition": "active",
                "items": [
                    {
                        "id": "T.a",
                        "title": "test item",
                        "size": "S",
                        "disposition": "active",
                        "acceptance": "synthetic",
                        "designed": [
                            {"kind": "doc", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "fence"}
                        ],
                        "built": [],
                        "connected": [],
                        "verified": [],
                    }
                ],
            }
        ],
    }


# ------------------------------------------------------------------ integrity

def test_a_stamped_map_is_green(ctx) -> None:
    doc = _minimal_doc()
    tool.stamp(doc, by="fence", reason="test")
    assert tool.integrity_state(doc) == "ok"
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=True)
    assert errors == []


def test_integrity_hash_catches_hand_edits(ctx) -> None:
    doc = _minimal_doc()
    tool.stamp(doc, by="fence", reason="test")
    tampered = copy.deepcopy(doc)
    tampered["arcs"][0]["title"] = tampered["arcs"][0]["title"] + " (tampered)"
    assert tool.integrity_state(tampered) == "mismatch"
    errors, _ = tool.validate_doc(tampered, ctx, check_integrity=True)
    assert any("hand-edited" in e or "MISMATCH" in e for e in errors)


def test_unstamped_document_is_red(ctx) -> None:
    doc = _minimal_doc()
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=True)
    assert any("UNSTAMPED" in e for e in errors)


# ------------------------------------------- evidence rules (the four axes)

def test_connected_cannot_be_asserted_without_proof(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    # a bare claim (wrong kind) is unfilable
    item["connected"] = [{"kind": "commit", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("must be a callsite" in e for e in errors)
    # a callsite without a census digest is unfilable
    item["connected"] = [{"kind": "callsite", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("census digest" in e for e in errors)
    # an attestation without the census-pending marker is unfilable
    item["connected"] = [{"kind": "attestation", "ref": "someone said so", "date": "2026-08-04", "by": "x"}]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("CENSUS-PENDING" in e for e in errors)
    # the honest forms pass
    item["connected"] = [
        {"kind": "callsite", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x", "note": "digest=abc123 hits=1"},
        {"kind": "attestation", "ref": "claim", "date": "2026-08-04", "by": "x", "note": "CENSUS-PENDING: convert me"},
    ]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert errors == []


def test_verified_demands_an_on_disk_artifact(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["verified"] = [{"kind": "artifact", "ref": "no/such/artifact_dir", "date": "2026-08-04", "by": "x"}]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("does not exist" in e for e in errors)


def test_evidence_doc_paths_must_exist(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["designed"] = [{"kind": "doc", "ref": "docs/NO_SUCH_DESIGN.md", "date": "2026-08-04", "by": "x"}]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("does not exist" in e for e in errors)


def test_done_is_computed_never_filed(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["status"] = "done"  # the one-status-field disease must be unrepresentable
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("computed field" in e for e in errors)


def test_malformed_census_block_is_red(ctx) -> None:
    doc = _minimal_doc()
    doc["census"] = {"production_roots": "src"}  # must be a list, not a string
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("census.production_roots" in e for e in errors)
    doc["census"] = {"production_roots": ["src"], "definition_pattern": "("}
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("definition_pattern" in e for e in errors)


@pytest.mark.parametrize("bad_root", ["C:/abs", "/abs", ".", "..", "src/../..", "src/", "/src", "src\\sub", ""])
def test_census_roots_must_be_plain_relative_subpaths(ctx, bad_root) -> None:
    """Roots like '.', absolute paths, or trailing slashes break the agreement
    between walking a root and prefix-matching a match line -- all RED."""
    doc = _minimal_doc()
    doc["census"] = {"production_roots": [bad_root]}
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("census.production_roots" in e for e in errors), bad_root


def test_census_root_in_both_lists_is_red(ctx) -> None:
    doc = _minimal_doc()
    doc["census"] = {"production_roots": ["src"], "aux_roots": ["src"]}
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("both production and aux" in e for e in errors)


def test_explicitly_empty_include_globs_is_red(ctx) -> None:
    doc = _minimal_doc()
    doc["census"] = {"production_roots": ["src"], "include_globs": []}
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("include_globs" in e for e in errors)


def test_done_is_computed_never_filed_at_every_level(ctx) -> None:
    """The forbidden stored fields are refused on items, arcs, AND the map root."""
    doc = _minimal_doc()
    doc["arcs"][0]["status"] = "done"
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("arc T: computed field 'status'" in e for e in errors)
    doc = _minimal_doc()
    doc["progress"] = 100
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("map: computed field 'progress'" in e for e in errors)


# ---------------------------------------------------------------- approvals

def test_absent_approval_sections_are_implicit_empty(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    assert "operator_approved" not in item
    assert "bench_approved" not in item
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert errors == []


def test_operator_approval_requires_exact_operator_byline(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["operator_approved"] = [
        {
            "kind": "operator_attestation",
            "ref": "explicit approval in review",
            "date": "2026-08-04",
            "by": "agent",
        }
    ]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("exact by=Operator" in error for error in errors)
    item["operator_approved"][0]["by"] = "Operator"
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert errors == []


def test_bench_approval_requires_a_real_artifact(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["bench_approved"] = [
        {"kind": "artifact", "ref": "no/such/bench", "date": "2026-08-04", "by": "agent"}
    ]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("artifact ref does not exist" in error for error in errors)
    item["bench_approved"][0]["ref"] = "docs/DESIGN.md"
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert errors == []


def test_approvals_do_not_change_progress_or_done(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    before_progress = tool.item_progress(item, doc["axis_weights"])
    before_done = tool.item_is_done(item)
    item["operator_approved"] = [
        {
            "kind": "operator_attestation",
            "ref": "explicit approval in review",
            "date": "2026-08-04",
            "by": "Operator",
        }
    ]
    item["bench_approved"] = [
        {"kind": "artifact", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "agent"}
    ]
    assert tool.item_progress(item, doc["axis_weights"]) == before_progress
    assert tool.item_is_done(item) is before_done
    status_item = tool.compute_status(doc)["arcs"][0]["items"][0]
    assert status_item["approvals"] == {"operator_approved": True, "bench_approved": True}


def test_dashboard_renders_approval_sections_last() -> None:
    dashboard = (tool.Path(tool.__file__).resolve().parent / "dashboard.html").read_text(encoding="utf-8")
    item_fn = dashboard[dashboard.index("function itemHtml"):dashboard.index("function renderArcs")]
    note_at = item_fn.index("<dt>Note</dt>")
    operator_at = item_fn.index('"operator_approved"')
    bench_at = item_fn.index('"bench_approved"')
    close_at = item_fn.index('h+="</dl></div></div>"')
    assert note_at < operator_at < bench_at < close_at


# ------------------------------------------------- dispositions + structure

def test_deferred_requires_trigger_and_abandoned_requires_reason(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["disposition"] = "deferred"
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("requires a trigger" in e for e in errors)
    item["disposition"] = "abandoned"
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("abandoned_date" in e for e in errors)


def test_duplicate_ids_and_unknown_deps_are_red(ctx) -> None:
    doc = _minimal_doc()
    items = doc["arcs"][0]["items"]
    items.append(copy.deepcopy(items[0]))  # duplicate id
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("duplicate id" in e for e in errors)
    items.pop()
    items[0]["deps"] = ["NO.SUCH.ITEM"]
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("unknown dep" in e for e in errors)


def test_dependency_cycles_are_red(ctx) -> None:
    doc = _minimal_doc()
    base = doc["arcs"][0]["items"][0]
    second = copy.deepcopy(base)
    second["id"] = "T.b"
    base["deps"] = ["T.b"]
    second["deps"] = ["T.a"]
    doc["arcs"][0]["items"].append(second)
    errors, _ = tool.validate_doc(doc, ctx, check_integrity=False)
    assert any("cycle" in e for e in errors)


# ------------------------------------------------------- progress algorithm

def test_progress_axes_weighting_is_realistic(ctx) -> None:
    """Built-but-unproven reads 50%, never 100%."""
    weights = {"designed": 0.15, "built": 0.35, "connected": 0.25, "verified": 0.25}
    item = _minimal_doc()["arcs"][0]["items"][0]
    assert tool.item_progress(item, weights) == pytest.approx(0.15)
    item["built"] = [{"kind": "commit", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    assert tool.item_progress(item, weights) == pytest.approx(0.50)
    assert not tool.item_is_done(item)
    item["connected"] = [{"kind": "callsite", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x", "note": "digest=a"}]
    item["verified"] = [{"kind": "artifact", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    assert tool.item_progress(item, weights) == pytest.approx(1.0)
    assert tool.item_is_done(item)


def test_deferral_never_inflates_progress(ctx) -> None:
    doc = _minimal_doc()
    done_item = doc["arcs"][0]["items"][0]
    done_item["built"] = [{"kind": "commit", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    done_item["connected"] = [{"kind": "callsite", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x", "note": "digest=a"}]
    done_item["verified"] = [{"kind": "artifact", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    deferred = copy.deepcopy(done_item)
    deferred["id"] = "T.deferred"
    deferred["disposition"] = "deferred"
    deferred["trigger"] = "synthetic trigger"
    deferred["built"] = []
    deferred["connected"] = []
    deferred["verified"] = []
    doc["arcs"][0]["items"].append(deferred)
    st = tool.compute_status(doc)
    # active scope sees only the done item -> 100; total scope includes the deferred one -> lower
    assert st["active_scope_pct"] == 100.0
    assert st["total_scope_pct"] < 100.0


def test_verification_debt_counts_built_not_verified(ctx) -> None:
    doc = _minimal_doc()
    item = doc["arcs"][0]["items"][0]
    item["built"] = [{"kind": "commit", "ref": "docs/DESIGN.md", "date": "2026-08-04", "by": "x"}]
    st = tool.compute_status(doc)
    assert st["verification_debt"] == 1
    assert item["id"] in st["verification_debt_items"]


# ------------------------------------------------------------- write custody

def test_writes_refuse_a_tampered_file() -> None:
    doc = _minimal_doc()
    tool.stamp(doc, by="fence", reason="test")
    doc["authored_by"] = "HAND-EDIT"
    with pytest.raises(SystemExit):
        tool._require_stamped(doc)


def test_write_through_refuses_a_red_candidate(ctx) -> None:
    doc = _minimal_doc()
    doc["arcs"][0]["items"][0]["designed"] = [
        {"kind": "doc", "ref": "docs/NO_SUCH_DESIGN.md", "date": "2026-08-04", "by": "x"}
    ]
    with pytest.raises(SystemExit):
        tool.write_through(doc, ctx, cmd="test", detail="red candidate", by="fence")
    assert not ctx.map_path.exists(), "a red candidate must never reach disk"

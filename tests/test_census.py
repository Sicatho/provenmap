"""Census custody: the connected axis.

A grep proves a symbol is MENTIONED under a production root. It cannot prove
production REACHES it. These pin the custody RULES with synthetic inputs --
never a real item's state, so an honest change (a module that finally gets a
caller) stays green.
"""

from __future__ import annotations

import pytest

from provenmap import cli as tool

_DECL = "src/mod.py:10:def sym("
_SELF_CALL_ONLY = [_DECL, "src/mod.py:20:sym()", "tools/harness.py:5:sym()"]
_CROSS_MODULE = [_DECL, "src/other.py:20:sym()"]


def _doc() -> dict:
    return {
        "schema": "provenmap_v1",
        "axis_weights": {"designed": 0.15, "built": 0.35, "connected": 0.25, "verified": 0.25},
        "size_weights": {"S": 1},
        "census": {"production_roots": ["src"], "aux_roots": ["tools"]},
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
                        "designed": [],
                        "built": [],
                        "connected": [],
                        "verified": [],
                    }
                ],
            }
        ],
    }


class _CensusArgs:
    """Stand-in for argparse's namespace on `census --record`."""

    def __init__(self, **kw):
        self.map = "provenmap.json"
        self.root = ""
        self.item = "T.a"
        self.pattern = ["sym"]
        self.record = True
        self.callsite = ""
        self.entry_point = ""
        self.by = "fence"
        self.limit = 50
        self.__dict__.update(kw)


def _fake_census(matches: list) -> dict:
    production = sum(1 for m in matches if m.startswith("src/"))
    return {
        "patterns": ["sym"],
        "digest": "deadbeef1234",
        "hits": len(matches),
        "production_hits": production,
        "aux_hits": len(matches) - production,
        "matches": sorted(matches),
    }


@pytest.fixture()
def census_env(monkeypatch, tmp_path):
    """cmd_census over a synthetic doc; captures what it WOULD have written."""
    doc = _doc()
    written: list = []
    src = tmp_path / "src"
    src.mkdir()
    (src / "entry.py").write_text("import mod\n\n\ndef main():\n    pass\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    monkeypatch.setattr(tool, "make_context", lambda m, r="": ctx)
    monkeypatch.setattr(tool, "load_doc", lambda c: doc)
    monkeypatch.setattr(tool, "_require_stamped", lambda d: None)
    monkeypatch.setattr(tool, "write_through", lambda d, c, **kw: written.append(kw))
    return doc, written


def test_definition_site_is_not_a_callsite(monkeypatch, census_env) -> None:
    """`def sym(...)` proves the code exists (built), never that anything calls it."""
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    assert tool.cmd_census(_CensusArgs(callsite="src/mod.py:10")) == 1
    assert written == []


def test_module_calling_its_own_symbol_is_not_a_connection(monkeypatch, census_env) -> None:
    """Every production hit inside the declaring module => the chain may be aux-only."""
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_SELF_CALL_ONLY))
    assert tool.cmd_census(_CensusArgs(callsite="src/mod.py:20")) == 1
    assert written == []


def test_zero_production_hits_refuses(monkeypatch, census_env) -> None:
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(["tools/harness.py:5:sym()"]))
    assert tool.cmd_census(_CensusArgs(callsite="tools/harness.py:5")) == 1
    assert written == []


def test_callsite_must_be_grep_real(monkeypatch, census_env) -> None:
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    assert tool.cmd_census(_CensusArgs(callsite="src/imaginary.py:1")) == 1
    assert written == []


def test_cross_module_caller_records_connected_but_as_reachability_debt(
    monkeypatch, census_env
) -> None:
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    assert tool.cmd_census(_CensusArgs(callsite="src/other.py:20")) == 0
    assert len(written) == 1
    rec = doc["arcs"][0]["items"][0]["connected"][0]
    assert rec["ref"] == "src/other.py:20"
    assert tool.REACH_MARKER in rec["note"], "an unproven path must read as debt, not proof"


def test_entry_point_must_be_grep_real(monkeypatch, census_env) -> None:
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_SELF_CALL_ONLY))
    args = _CensusArgs(callsite="src/mod.py:20", entry_point="src/no_such_module.py:1")
    assert tool.cmd_census(args) == 1
    assert written == []


def test_named_entry_point_unlocks_intramodule_call_and_is_recorded(
    monkeypatch, census_env
) -> None:
    """The escape hatch is explicit and auditable -- judgment on record, never silent."""
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_SELF_CALL_ONLY))
    assert tool.cmd_census(_CensusArgs(callsite="src/mod.py:20", entry_point="src/entry.py:1")) == 0
    rec = doc["arcs"][0]["items"][0]["connected"][0]
    assert f"{tool.REACH_EVIDENCE_PREFIX}src/entry.py:1" in rec["note"]
    assert tool.REACH_MARKER not in rec["note"]


def test_entry_point_real_rejects_missing_file_and_out_of_range_line(tmp_path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "entry.py").write_text("line1\nline2\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    cfg = tool.census_config(_doc())
    assert tool._entry_point_real(ctx, cfg, "src/entry.py:1")[0] is True
    assert tool._entry_point_real(ctx, cfg, "src/entry.py:999999")[0] is False
    assert tool._entry_point_real(ctx, cfg, "src/no_such_module.py:1")[0] is False
    assert tool._entry_point_real(ctx, cfg, "tools/harness.py:1")[0] is False  # aux is not production


def test_connected_callsite_without_reachability_evidence_warns_but_is_not_red(tmp_path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "other.py").write_text("sym()\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    doc = _doc()
    doc["arcs"][0]["items"][0]["connected"] = [
        {"kind": "callsite", "ref": "src/other.py:1", "date": "2026-08-04",
         "by": "fence", "note": "digest=abc hits=2"}
    ]
    errors, warnings = tool.validate_doc(doc, ctx, check_integrity=False)
    assert errors == [], "grep-real-but-unproven is debt, not a constitution violation"
    assert any(tool.REACH_MARKER in w for w in warnings)


def test_connected_callsite_with_entry_point_is_not_flagged(tmp_path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "other.py").write_text("sym()\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    doc = _doc()
    doc["arcs"][0]["items"][0]["connected"] = [
        {"kind": "callsite", "ref": "src/other.py:1", "date": "2026-08-04", "by": "fence",
         "note": f"digest=abc hits=2 {tool.REACH_EVIDENCE_PREFIX}src/other.py:1"}
    ]
    errors, warnings = tool.validate_doc(doc, ctx, check_integrity=False)
    assert errors == []
    assert not any(tool.REACH_MARKER in w for w in warnings)


def test_lineless_callsite_is_refused(monkeypatch, census_env) -> None:
    """A bare file path would name the whole file -- including its own def line --
    and dodge the declaration check. The form itself is refused."""
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    assert tool.cmd_census(_CensusArgs(callsite="src/mod.py")) == 1
    assert written == []


def test_record_without_callsite_is_refused(monkeypatch, census_env) -> None:
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    assert tool.cmd_census(_CensusArgs(callsite="")) == 1
    assert written == []


def test_record_without_by_is_refused(monkeypatch, census_env) -> None:
    doc, written = census_env
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    with pytest.raises(SystemExit, match="--record requires --by"):
        tool.cmd_census(_CensusArgs(callsite="src/other.py:20", by=""))
    assert written == []


def test_census_refuses_bad_roots_even_on_a_stamped_map(monkeypatch, census_env, tmp_path) -> None:
    """Defense in depth: a map stamped by an older version with an absolute or
    '.'-style root must refuse cleanly, never traceback."""
    doc, written = census_env
    doc["census"]["production_roots"] = ["."]
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    cfg = tool.census_config(doc)
    with pytest.raises(SystemExit, match="census refused"):
        tool.run_census(ctx, cfg, ["sym"])
    doc["census"]["production_roots"] = ["C:/somewhere/else"]
    cfg = tool.census_config(doc)
    with pytest.raises(SystemExit, match="census refused"):
        tool.run_census(ctx, cfg, ["sym"])


def test_nested_aux_root_carves_out_of_production_without_double_count(tmp_path) -> None:
    """aux 'src/vendor' inside production 'src': vendor hits classify as aux
    (longest prefix wins) and no file is walked twice."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("sym()\n", encoding="utf-8")
    (tmp_path / "src" / "vendor").mkdir()
    (tmp_path / "src" / "vendor" / "v.py").write_text("sym()\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    doc = _doc()
    doc["census"] = {"production_roots": ["src"], "aux_roots": ["src/vendor"]}
    cfg = tool.census_config(doc)
    result = tool.run_census(ctx, cfg, ["sym"])
    assert result["matches"] == ["src/app.py:1:sym()", "src/vendor/v.py:1:sym()"]
    assert result["production_hits"] == 1
    assert result["aux_hits"] == 1


def test_definition_pattern_and_globs_generalize_beyond_python(monkeypatch, tmp_path) -> None:
    """A JavaScript census: custom include_globs + definition_pattern thread all
    the way through custody -- the def line refuses, the caller records."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.js").write_text("function sym() {\n  return 1;\n}\n", encoding="utf-8")
    (tmp_path / "src" / "app.js").write_text("sym();\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    doc = _doc()
    doc["census"] = {
        "production_roots": ["src"],
        "include_globs": ["*.js"],
        "definition_pattern": r"^function\s",
    }
    written: list = []
    monkeypatch.setattr(tool, "make_context", lambda m, r="": ctx)
    monkeypatch.setattr(tool, "load_doc", lambda c: doc)
    monkeypatch.setattr(tool, "_require_stamped", lambda d: None)
    monkeypatch.setattr(tool, "write_through", lambda d, c, **kw: written.append(kw))
    assert tool.cmd_census(_CensusArgs(callsite="src/lib.js:1")) == 1  # definition line
    assert written == []
    assert tool.cmd_census(_CensusArgs(callsite="src/app.js:1")) == 0  # the real caller
    assert len(written) == 1


def test_aux_callsite_is_refused_even_when_production_hits_exist(monkeypatch, census_env) -> None:
    """An aux/test line can be grep-real and still never prove connected."""
    doc, written = census_env
    matches = [_DECL, "src/other.py:20:sym()", "tools/harness.py:5:sym()"]
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(matches))
    assert tool.cmd_census(_CensusArgs(callsite="tools/harness.py:5")) == 1
    assert written == []


def test_definition_blind_census_demands_the_entry_point_escape(monkeypatch, census_env) -> None:
    """If definition_pattern matches no census line, rules 1-2 are blind -- the
    tool must demand recorded judgment instead of pretending they were checked."""
    doc, written = census_env
    call_only = ["src/other.py:20:sym()"]  # no declaration line anywhere
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(call_only))
    assert tool.cmd_census(_CensusArgs(callsite="src/other.py:20")) == 1
    assert written == []
    assert tool.cmd_census(_CensusArgs(callsite="src/other.py:20", entry_point="src/entry.py:1")) == 0
    assert len(written) == 1


def test_neutered_definition_pattern_cannot_launder_a_def_line(monkeypatch, census_env) -> None:
    """The exploit from the gate: definition_pattern='$^never' made the def line
    file clean. Now a blind pattern demands --entry-point instead."""
    doc, written = census_env
    doc["census"]["definition_pattern"] = "$^never-matches"
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    assert tool.cmd_census(_CensusArgs(callsite="src/mod.py:10")) == 1  # the def line
    assert written == []


def test_census_record_refuses_an_unstamped_map(monkeypatch, tmp_path) -> None:
    """Custody may all pass, but the write still refuses without integrity."""
    doc = _doc()  # never stamped
    written: list = []
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "entry.py").write_text("x = 1\n", encoding="utf-8")
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    monkeypatch.setattr(tool, "make_context", lambda m, r="": ctx)
    monkeypatch.setattr(tool, "load_doc", lambda c: doc)
    monkeypatch.setattr(tool, "run_census", lambda c, cfg, p: _fake_census(_CROSS_MODULE))
    monkeypatch.setattr(tool, "write_through", lambda d, c, **kw: written.append(kw))
    with pytest.raises(SystemExit, match="unstamped"):
        tool.cmd_census(_CensusArgs(callsite="src/other.py:20"))
    assert written == []


def test_run_census_refuses_malformed_globs_from_a_legacy_stamp(tmp_path) -> None:
    """Defense in depth: include_globs as a bare string must refuse, not degrade
    into list('*.py') and census every file."""
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    doc = _doc()
    doc["census"]["include_globs"] = "*.py"
    cfg = tool.census_config(doc)
    with pytest.raises(SystemExit, match="census refused"):
        tool.run_census(ctx, cfg, ["sym"])


def test_run_census_walks_configured_roots_and_counts_separately(tmp_path) -> None:
    """The real census over a real (synthetic) tree: production vs aux accounting."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text("def sym():\n    pass\n", encoding="utf-8")
    (tmp_path / "src" / "caller.py").write_text("from mod import sym\nsym()\n", encoding="utf-8")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "aid.py").write_text("sym()\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mod.py").write_text("sym()\n", encoding="utf-8")  # skipped dir
    (tmp_path / "src" / "test_inline.py").write_text("sym()\n", encoding="utf-8")  # skipped file prefix
    ctx = tool.MapContext(map_path=tmp_path / "provenmap.json", root=tmp_path)
    cfg = tool.census_config(_doc())
    result = tool.run_census(ctx, cfg, ["sym"])
    assert result["production_hits"] == 3  # def line + import line + call line
    assert result["aux_hits"] == 1
    paths = {m.split(":", 1)[0] for m in result["matches"]}
    assert "tests/test_mod.py" not in paths
    assert "src/test_inline.py" not in paths
    assert len(result["digest"]) == 12

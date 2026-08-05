#!/usr/bin/env python3
"""provenmap -- an evidence-axes project map where DONE is computed, never filed.

Every item carries four INDEPENDENT axes (designed / built / connected / verified),
each FALSE unless it holds an evidence record. DONE = all four evidenced -- it is
computed at read time and refusing to store it is enforced by the fence. Writes are
schema-validated, atomic (tmp+rename), integrity-stamped, and changelogged.
Hand-editing the map breaks the integrity hash and turns `validate` RED -- by
construction, not by policy.

Commands
--------
  init                                  scaffold a fresh stamped map in the current directory
  validate  [--json]                    the fence: errors (RED) + warnings; exit 1 on RED
  status    [--json]                    computed progress, debt counters, per-arc bars
  file ITEM AXIS --kind K --ref R --by WHO [--note N] [--date YYYY-MM-DD]
                                        append one evidence record (axis rules enforced)
  approve ITEM SECTION --ref R --by WHO [--note N] [--date YYYY-MM-DD]
                                        append an operator or bench approval record
  census ITEM [--pattern P ...] [--record --callsite src/f.py:N --by WHO]
                                        grep the item's census_targets across the configured
                                        roots; --record files `connected` evidence ONLY for a
                                        real production call site present in the census output
  set ITEM --disposition D [--trigger T] [--reason R] [--successor ID] --by WHO
  pointer --item ID [--next ID,ID,...] [--note N] --by WHO
  edit --by WHO [--note N]  < new.json  full-document judgment edit (validated, restamped)
  restamp --by WHO --author-ack         re-stamp after an acknowledged manual edit (logged loudly)
  serve [--port 8777] [--no-browser]    read-only dashboard server

This tool is intentionally stdlib-only. All commands accept --map (default:
./provenmap.json); evidence paths resolve relative to the map's directory
(override with --root).
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

SCHEMA_NAME = "provenmap_v1"
AXES = ("designed", "built", "connected", "verified")
APPROVAL_SECTIONS = ("operator_approved", "bench_approved")
EVIDENCE_KINDS = {"doc", "commit", "callsite", "artifact", "attestation"}
DISPOSITIONS = {
    "active", "next", "queued", "deferred", "parked",
    "abandoned", "superseded", "sealed", "continuous",
}
# Excluded from the ACTIVE-SCOPE denominator (progress must never be inflated by deferral):
INACTIVE_DISPOSITIONS = {"deferred", "parked", "abandoned", "superseded", "sealed"}
# Excluded from even the TOTAL-SCOPE denominator (no longer work at all):
GRAVEYARD_DISPOSITIONS = {"abandoned", "superseded", "sealed"}
# Fields that are computed, never stored. Their presence in the file is a hand-edit tell.
FORBIDDEN_STORED_FIELDS = {"done", "progress", "percent", "item_progress", "status"}
CENSUS_MARKER = "CENSUS-PENDING"
# A connected filing whose note carries no `entry=` has a grep-real caller but an UNPROVEN path
# from a production entry point. It is admissible (grep beats nothing) but counted as debt --
# never silently equal to a reachability-proven connection.
REACH_MARKER = "REACHABILITY-PENDING"
REACH_EVIDENCE_PREFIX = "entry="

DEFAULT_MAP_NAME = "provenmap.json"
DEFAULT_AXIS_WEIGHTS = {"designed": 0.15, "built": 0.35, "connected": 0.25, "verified": 0.25}
DEFAULT_SIZE_WEIGHTS = {"S": 1, "M": 2, "L": 4, "XL": 8}
# A definition is not a call. `def f(...)`, `async def f(...)`, `class F(...)` declare the symbol;
# they are evidence that the code EXISTS (the built axis), never that production reaches it.
# The default pattern is Python; override per map via census.definition_pattern.
DEFAULT_DEFINITION_PATTERN = r"^(async\s+def|def|class)\s"
DEFAULT_CENSUS = {
    "production_roots": [],
    "aux_roots": [],
    "include_globs": ["*.py"],
    "skip_dir_prefixes": [".", "__pycache__", "tests", "test"],
    "skip_file_prefixes": ["test_"],
    "definition_pattern": DEFAULT_DEFINITION_PATTERN,
}


@dataclass(frozen=True)
class MapContext:
    """Where the map lives and what evidence paths resolve against."""

    map_path: Path
    root: Path

    @property
    def changelog_path(self) -> Path:
        return self.map_path.with_name(self.map_path.stem + ".changelog.jsonl")


def make_context(map_arg: str, root_arg: str = "") -> MapContext:
    map_path = Path(map_arg).resolve()
    root = Path(root_arg).resolve() if root_arg else map_path.parent
    return MapContext(map_path=map_path, root=root)


def census_config(doc: dict) -> dict:
    """The map-carried census configuration, defaults filled in."""
    cfg = dict(DEFAULT_CENSUS)
    raw = doc.get("census")
    if isinstance(raw, dict):
        for key in cfg:
            if key in raw:
                cfg[key] = raw[key]
    return cfg


def _root_prefixes(roots) -> tuple:
    return tuple(f"{str(r).rstrip('/')}/" for r in roots if str(r).strip())


def _is_production_path(cfg: dict, ref: str) -> bool:
    """Longest-prefix-wins classification, so an aux root nested under a
    production root (e.g. aux 'src/vendor' inside production 'src') carves its
    subtree OUT of production instead of being silently swallowed by it."""
    best_len = -1
    best_is_production = False
    for pfx in _root_prefixes(cfg.get("production_roots", [])):
        if ref.startswith(pfx) and len(pfx) > best_len:
            best_len, best_is_production = len(pfx), True
    for pfx in _root_prefixes(cfg.get("aux_roots", [])):
        if ref.startswith(pfx) and len(pfx) > best_len:
            best_len, best_is_production = len(pfx), False
    return best_is_production


# --------------------------------------------------------------------------- io

def canonical_payload_bytes(doc: dict) -> bytes:
    """Canonical byte form of everything except the integrity stamp itself."""
    payload = {k: v for k, v in doc.items() if k != "integrity"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_hash(doc: dict) -> str:
    return hashlib.sha256(canonical_payload_bytes(doc)).hexdigest()


def load_doc(ctx: MapContext) -> dict:
    if not ctx.map_path.is_file():
        raise SystemExit(
            f"no map at {ctx.map_path} -- run `provenmap init` to scaffold one, "
            "or pass --map <path>"
        )
    with ctx.map_path.open("r", encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise SystemExit("map root must be a JSON object")
    return doc


def integrity_state(doc: dict) -> str:
    """'ok' | 'unstamped' | 'mismatch'"""
    stamp_rec = doc.get("integrity")
    if not isinstance(stamp_rec, dict) or not stamp_rec.get("hash"):
        return "unstamped"
    return "ok" if stamp_rec.get("hash") == compute_hash(doc) else "mismatch"


def stamp(doc: dict, by: str, reason: str) -> None:
    doc["integrity"] = {
        "algo": "sha256",
        "hash": compute_hash(doc),
        "stamped_at": datetime.now().isoformat(timespec="seconds"),
        "by": by,
        "reason": reason,
    }


def atomic_save(doc: dict, path: Path) -> None:
    text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def changelog(ctx: MapContext, cmd: str, detail: str, by: str, doc: dict) -> None:
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "cmd": cmd,
        "detail": detail,
        "by": by,
        "hash": (doc.get("integrity") or {}).get("hash", ""),
    }
    with ctx.changelog_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def write_through(doc: dict, ctx: MapContext, *, cmd: str, detail: str, by: str) -> None:
    """The single write path: validate -> stamp -> atomic save -> changelog."""
    errors, _ = validate_doc(doc, ctx, check_integrity=False)
    if errors:
        for err in errors:
            print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit("write refused: the candidate document fails the fence (nothing written)")
    stamp(doc, by=by, reason=cmd)
    atomic_save(doc, ctx.map_path)
    changelog(ctx, cmd, detail, by, doc)


# ---------------------------------------------------------------- traversal

def iter_arcs(doc: dict):
    for arc in doc.get("arcs", ()) or ():
        if isinstance(arc, dict):
            yield arc


def iter_items(doc: dict):
    for arc in iter_arcs(doc):
        for item in arc.get("items", ()) or ():
            if isinstance(item, dict):
                yield arc, item


def find_item(doc: dict, item_id: str) -> tuple[dict, dict]:
    for arc, item in iter_items(doc):
        if item.get("id") == item_id:
            return arc, item
    raise SystemExit(f"unknown item id: {item_id}")


# ---------------------------------------------------------------- validation

def _ref_path_part(ref: str) -> str:
    """'src/foo.py:123-140' -> 'src/foo.py'; plain paths pass through."""
    ref = ref.strip()
    m = re.match(r"^(?P<p>[^:]+(?:\.[A-Za-z0-9_]+|/))(?::\d+(?:-\d+)?)?$", ref)
    if m:
        return m.group("p")
    return ref


def _path_exists(ctx: MapContext, ref: str) -> bool:
    part = _ref_path_part(ref)
    p = Path(part)
    if not p.is_absolute():
        p = ctx.root / part
    return p.exists()


_HASH_RE = re.compile(r"^[0-9a-f]{7,40}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_evidence(ctx: MapContext, where: str, axis: str, rec, errors: list, warnings: list) -> None:
    if not isinstance(rec, dict):
        errors.append(f"{where}: evidence record on '{axis}' is not an object")
        return
    kind = rec.get("kind")
    ref = str(rec.get("ref") or "").strip()
    if kind not in EVIDENCE_KINDS:
        errors.append(f"{where}: '{axis}' evidence has unknown kind '{kind}'")
        return
    if not ref:
        errors.append(f"{where}: '{axis}' evidence has an empty ref")
        return
    for field in ("date", "by"):
        if not str(rec.get(field) or "").strip():
            errors.append(f"{where}: '{axis}' evidence missing '{field}'")
    if rec.get("date") and not _DATE_RE.match(str(rec["date"])):
        warnings.append(f"{where}: '{axis}' evidence date '{rec.get('date')}' is not YYYY-MM-DD")

    note = str(rec.get("note") or "")
    if kind == "attestation":
        # Attestations are TEMPORARY stand-ins on the mechanical axes and must say so.
        if axis in ("connected", "verified") and CENSUS_MARKER not in note:
            errors.append(
                f"{where}: '{axis}' attestation must carry the {CENSUS_MARKER} marker "
                "(a bare claim on a mechanical axis is unfilable)"
            )
        return

    if kind == "callsite" and axis == "connected" and REACH_EVIDENCE_PREFIX not in note:
        # Grep proves a caller exists. It cannot prove production REACHES that caller: the chain
        # may dead-end in aux roots or tests. Admissible, but debt -- never silently equal to proof.
        warnings.append(
            f"{where}: '{axis}' callsite {ref} carries no reachability evidence ({REACH_MARKER}); "
            "re-file with `census --record --entry-point <production-root>/<file>:<line>` naming "
            "the production entry point that reaches it"
        )

    if kind in ("doc", "artifact"):
        if not _path_exists(ctx, ref):
            errors.append(f"{where}: '{axis}' {kind} evidence path does not exist: {ref}")
    elif kind == "callsite":
        if not _path_exists(ctx, ref):
            errors.append(f"{where}: '{axis}' callsite file does not exist: {ref}")
    elif kind == "commit":
        # commit refs may be a hash (not locally checkable without git) or a file path
        if not _HASH_RE.match(ref) and not _path_exists(ctx, ref):
            errors.append(f"{where}: '{axis}' commit evidence is neither a hash nor an existing path: {ref}")

    # Axis-specific evidence demands:
    if axis == "designed" and kind not in ("doc",):
        warnings.append(f"{where}: 'designed' evidence of kind '{kind}' (discipline expects a doc)")
    if axis == "connected":
        if kind != "callsite":
            errors.append(f"{where}: 'connected' hard evidence must be a callsite (got '{kind}')")
        elif "digest=" not in note:
            errors.append(f"{where}: 'connected' callsite evidence must carry the census digest (note 'digest=...')")
    if axis == "verified" and kind not in ("artifact",):
        errors.append(f"{where}: 'verified' hard evidence must be an artifact path (got '{kind}')")


def _validate_approval(ctx: MapContext, where: str, section: str, rec, errors: list, warnings: list) -> None:
    if not isinstance(rec, dict):
        errors.append(f"{where}: approval record on '{section}' is not an object")
        return
    ref = str(rec.get("ref") or "").strip()
    if not ref:
        errors.append(f"{where}: '{section}' approval has an empty ref")
    for field in ("date", "by"):
        if not str(rec.get(field) or "").strip():
            errors.append(f"{where}: '{section}' approval missing '{field}'")
    if rec.get("date") and not _DATE_RE.match(str(rec["date"])):
        warnings.append(f"{where}: '{section}' approval date '{rec.get('date')}' is not YYYY-MM-DD")

    if section == "operator_approved":
        if rec.get("kind") != "operator_attestation":
            errors.append(f"{where}: 'operator_approved' kind must be 'operator_attestation'")
        if rec.get("by") != "Operator":
            errors.append(f"{where}: 'operator_approved' requires exact by=Operator")
    elif section == "bench_approved":
        if rec.get("kind") != "artifact":
            errors.append(f"{where}: 'bench_approved' kind must be 'artifact'")
        if ref and not _path_exists(ctx, ref):
            errors.append(f"{where}: 'bench_approved' artifact ref does not exist: {ref}")


def _root_name_errors(kind: str, roots) -> list:
    """Census roots must be plain relative sub-paths so that walking a root and
    prefix-matching a match line always agree. '.', '..', absolute paths, and
    trailing/back slashes each break that agreement in a different way."""
    problems = []
    for root in roots:
        name = str(root)
        if not name.strip():
            problems.append(f"census.{kind}: empty root name")
        elif "\\" in name:
            problems.append(f"census.{kind} '{name}': use forward slashes")
        elif Path(name).is_absolute() or re.match(r"^[A-Za-z]:", name):
            problems.append(f"census.{kind} '{name}': must be relative to the map root, not absolute")
        elif name != name.strip("/") or name.startswith("./"):
            problems.append(f"census.{kind} '{name}': no leading/trailing slashes")
        elif name in (".", "..") or ".." in name.split("/"):
            problems.append(f"census.{kind} '{name}': '.' and '..' are not usable roots")
    return problems


def _validate_census_block(doc: dict, errors: list) -> None:
    raw = doc.get("census")
    if raw is None:
        return
    if not isinstance(raw, dict):
        errors.append("census block must be an object")
        return
    for key in ("production_roots", "aux_roots", "include_globs", "skip_dir_prefixes", "skip_file_prefixes"):
        if key in raw and not (
            isinstance(raw[key], list) and all(isinstance(v, str) for v in raw[key])
        ):
            errors.append(f"census.{key} must be a list of strings")
    if isinstance(raw.get("production_roots"), list):
        errors.extend(_root_name_errors("production_roots", raw["production_roots"]))
    if isinstance(raw.get("aux_roots"), list):
        errors.extend(_root_name_errors("aux_roots", raw["aux_roots"]))
    if isinstance(raw.get("production_roots"), list) and isinstance(raw.get("aux_roots"), list):
        both = set(map(str, raw["production_roots"])) & set(map(str, raw["aux_roots"]))
        for name in sorted(both):
            errors.append(f"census root '{name}' is listed as both production and aux")
    if isinstance(raw.get("include_globs"), list) and not raw["include_globs"]:
        errors.append("census.include_globs must be non-empty when present")
    if "definition_pattern" in raw:
        try:
            re.compile(str(raw["definition_pattern"]))
        except re.error as exc:
            errors.append(f"census.definition_pattern is not a valid regex: {exc}")


def validate_doc(doc: dict, ctx: MapContext, *, check_integrity: bool = True) -> tuple[list, list]:
    errors: list[str] = []
    warnings: list[str] = []

    if doc.get("schema") != SCHEMA_NAME:
        errors.append(f"schema must be '{SCHEMA_NAME}' (got {doc.get('schema')!r})")
    axis_weights = doc.get("axis_weights")
    if not isinstance(axis_weights, dict) or set(axis_weights) != set(AXES):
        errors.append("axis_weights must define exactly the four axes")
    elif abs(sum(axis_weights.values()) - 1.0) > 1e-9:
        errors.append("axis_weights must sum to 1.0")
    size_weights = doc.get("size_weights")
    if not isinstance(size_weights, dict) or not size_weights:
        errors.append("size_weights missing")
    _validate_census_block(doc, errors)
    for forbidden in FORBIDDEN_STORED_FIELDS & set(doc.keys()):
        errors.append(f"map: computed field '{forbidden}' is hand-set (done is computed, never filed)")

    ids: dict[str, str] = {}
    all_ids: set[str] = set()
    for arc in iter_arcs(doc):
        arc_id = str(arc.get("id") or "").strip()
        where = f"arc {arc_id or '?'}"
        if not arc_id:
            errors.append("an arc is missing its id")
            continue
        if arc_id in all_ids:
            errors.append(f"duplicate id: {arc_id}")
        all_ids.add(arc_id)
        ids[arc_id] = "arc"
        if not str(arc.get("title") or "").strip():
            errors.append(f"{where}: missing title")
        disp = arc.get("disposition")
        if disp not in DISPOSITIONS:
            errors.append(f"{where}: unknown disposition '{disp}'")
        if disp in ("deferred", "parked") and not str(arc.get("trigger") or "").strip():
            errors.append(f"{where}: disposition '{disp}' requires a trigger")
        for forbidden in FORBIDDEN_STORED_FIELDS & set(arc.keys()):
            errors.append(f"{where}: computed field '{forbidden}' is hand-set (done is computed, never filed)")

    dep_edges: dict[str, list[str]] = {}
    for arc, item in iter_items(doc):
        item_id = str(item.get("id") or "").strip()
        where = f"item {item_id or '?'} (arc {arc.get('id')})"
        if not item_id:
            errors.append(f"{where}: missing id")
            continue
        if item_id in all_ids:
            errors.append(f"duplicate id: {item_id}")
        all_ids.add(item_id)
        ids[item_id] = "item"
        if not str(item.get("title") or "").strip():
            errors.append(f"{where}: missing title")
        if not str(item.get("acceptance") or "").strip():
            warnings.append(f"{where}: no acceptance signal recorded")
        if isinstance(size_weights, dict) and item.get("size") not in size_weights:
            errors.append(f"{where}: size '{item.get('size')}' not in size_weights")
        disp = item.get("disposition")
        if disp not in DISPOSITIONS:
            errors.append(f"{where}: unknown disposition '{disp}'")
        if disp in ("deferred", "parked") and not str(item.get("trigger") or "").strip():
            errors.append(f"{where}: disposition '{disp}' requires a trigger")
        if disp == "abandoned" and not (
            str(item.get("abandoned_date") or "").strip() and str(item.get("abandoned_reason") or "").strip()
        ):
            errors.append(f"{where}: abandoned requires abandoned_date + abandoned_reason")
        if disp == "superseded" and not str(item.get("superseded_by") or "").strip():
            errors.append(f"{where}: superseded requires superseded_by")

        for forbidden in FORBIDDEN_STORED_FIELDS & set(item.keys()):
            errors.append(f"{where}: computed field '{forbidden}' is hand-set (done is computed, never filed)")

        for axis in AXES:
            recs = item.get(axis)
            if recs is None:
                errors.append(f"{where}: axis '{axis}' missing (must be a list, empty means FALSE)")
                continue
            if not isinstance(recs, list):
                errors.append(f"{where}: axis '{axis}' must be a list")
                continue
            for rec in recs:
                _validate_evidence(ctx, where, axis, rec, errors, warnings)
                if isinstance(rec, dict) and rec.get("kind") == "attestation":
                    warnings.append(f"{where}: {CENSUS_MARKER} attestation on '{axis}' ({rec.get('ref')})")

        # Approvals sit above DONE and are optional for existing items. Their absence is
        # an implicit empty section; their presence is validated independently.
        for section in APPROVAL_SECTIONS:
            recs = item.get(section, [])
            if not isinstance(recs, list):
                errors.append(f"{where}: approval section '{section}' must be a list")
                continue
            for rec in recs:
                _validate_approval(ctx, where, section, rec, errors, warnings)

        if item.get("deps"):
            dep_edges[item_id] = [str(d) for d in item.get("deps", [])]

        if axis_true(item, "verified") and not axis_true(item, "connected"):
            warnings.append(f"{where}: verified without connected (a live-path proof should imply a call site)")
        if axis_true(item, "built") and not axis_true(item, "designed"):
            warnings.append(f"{where}: built without designed (code before design -- flagging)")
        if disp == "active" and not any(axis_true(item, a) for a in AXES):
            warnings.append(f"{where}: active with zero evidence on every axis")

    for src, deps in dep_edges.items():
        for dep in deps:
            if dep not in all_ids:
                errors.append(f"item {src}: unknown dep '{dep}'")

    # dependency cycles
    state: dict[str, int] = {}

    def dfs(node: str, stack: tuple) -> None:
        state[node] = 1
        for nxt in dep_edges.get(node, ()):
            if nxt not in dep_edges and nxt not in state:
                state[nxt] = 2
                continue
            if state.get(nxt) == 1:
                errors.append(f"dependency cycle: {' -> '.join(stack + (nxt,))}")
                continue
            if state.get(nxt) is None:
                dfs(nxt, stack + (nxt,))
        state[node] = 2

    for node in list(dep_edges):
        if state.get(node) is None:
            dfs(node, (node,))

    # pointer sanity
    pointer = doc.get("current_pointer") or {}
    for key in ("active_arc", "active_item"):
        val = str(pointer.get(key) or "").strip()
        if val and val not in all_ids:
            errors.append(f"current_pointer.{key} references unknown id: {val}")
    active_item = str(pointer.get("active_item") or "").strip()
    if active_item and ids.get(active_item) == "item":
        _, itm = find_item(doc, active_item)
        if itm.get("disposition") != "active":
            warnings.append(f"current_pointer.active_item {active_item} has disposition '{itm.get('disposition')}'")
    for nxt in pointer.get("next_items", []) or []:
        if str(nxt) not in all_ids:
            errors.append(f"current_pointer.next_items references unknown id: {nxt}")

    if check_integrity:
        st = integrity_state(doc)
        if st == "unstamped":
            errors.append("integrity: file is UNSTAMPED (all writes must go through the provenmap CLI)")
        elif st == "mismatch":
            errors.append("integrity: hash MISMATCH -- the file was hand-edited outside the tool")

    return errors, warnings


# ---------------------------------------------------------------- progress

def axis_true(item: dict, axis: str) -> bool:
    recs = item.get(axis)
    return isinstance(recs, list) and len(recs) > 0


def axis_attested_only(item: dict, axis: str) -> bool:
    """The axis holds records, but every one of them is an attestation.

    An attestation is a person saying so. It is admissible -- work in flight
    has to be representable -- but it is a CLAIM, and this tool exists to keep
    claims from reading as evidence. An axis in this state is true-but-unproven.
    """
    recs = [r for r in item.get(axis) or () if isinstance(r, dict)]
    return bool(recs) and all(r.get("kind") == "attestation" for r in recs)


def item_progress(item: dict, axis_weights: dict) -> float:
    return sum(float(axis_weights.get(a, 0.0)) for a in AXES if axis_true(item, a))


def item_evidenced_progress(item: dict, axis_weights: dict) -> float:
    """Progress counting only axes backed by something other than a say-so."""
    return sum(
        float(axis_weights.get(a, 0.0))
        for a in AXES
        if axis_true(item, a) and not axis_attested_only(item, a)
    )


def item_is_done(item: dict) -> bool:
    """DONE is computed, never filed -- which has to mean attestations cannot
    reach it. Four `file --kind attestation` calls used to produce DONE at 100%
    with a green fence: the exact thing this tool was built to refuse, done
    through its own front door.
    """
    return all(
        axis_true(item, a) and not axis_attested_only(item, a) for a in AXES
    )


def compute_status(doc: dict) -> dict:
    axis_weights = doc.get("axis_weights") or {}
    size_weights = doc.get("size_weights") or {}

    def size_of(item: dict) -> float:
        return float(size_weights.get(item.get("size"), 1))

    arcs_out = []
    tot_num = tot_den = act_num = act_den = 0.0
    ev_act_num = 0.0
    verification_debt = []
    census_pending = 0
    reachability_pending = 0
    disposition_counts: dict[str, int] = {}

    for arc in iter_arcs(doc):
        a_tot_num = a_tot_den = a_act_num = a_act_den = 0.0
        a_ev_act_num = 0.0
        items_out = []
        for item in arc.get("items", ()) or ():
            disp = item.get("disposition", "queued")
            disposition_counts[disp] = disposition_counts.get(disp, 0) + 1
            prog = item_progress(item, axis_weights)
            ev_prog = item_evidenced_progress(item, axis_weights)
            w = size_of(item)
            in_graveyard = disp in GRAVEYARD_DISPOSITIONS
            in_active_scope = disp not in INACTIVE_DISPOSITIONS
            if not in_graveyard:
                a_tot_num += prog * w
                a_tot_den += w
                for rec in (r for a in AXES for r in item.get(a, []) if isinstance(r, dict)):
                    if rec.get("kind") == "attestation":
                        census_pending += 1
                for rec in (r for r in item.get("connected", []) if isinstance(r, dict)):
                    if rec.get("kind") == "callsite" and REACH_EVIDENCE_PREFIX not in str(
                        rec.get("note") or ""
                    ):
                        reachability_pending += 1
                if axis_true(item, "built") and not axis_true(item, "verified"):
                    verification_debt.append(item.get("id"))
            if in_active_scope:
                a_act_num += prog * w
                a_ev_act_num += ev_prog * w
                a_act_den += w
            items_out.append(
                {
                    "id": item.get("id"),
                    "disposition": disp,
                    "size": item.get("size"),
                    "progress": round(prog, 4),
                    "evidenced_progress": round(ev_prog, 4),
                    "done": item_is_done(item),
                    "axes": {a: axis_true(item, a) for a in AXES},
                    # Which axes are true on a say-so alone. A consumer that
                    # reads `axes` without this reads a claim as a proof.
                    "attested_axes": {a: axis_attested_only(item, a) for a in AXES},
                    "approvals": {
                        section: bool(item.get(section, []))
                        for section in APPROVAL_SECTIONS
                    },
                }
            )
        tot_num += a_tot_num
        tot_den += a_tot_den
        act_num += a_act_num
        ev_act_num += a_ev_act_num
        act_den += a_act_den
        arcs_out.append(
            {
                "id": arc.get("id"),
                "title": arc.get("title"),
                "disposition": arc.get("disposition"),
                "active_scope_pct": round(100.0 * a_act_num / a_act_den, 1) if a_act_den else 0.0,
                "evidenced_scope_pct": round(100.0 * a_ev_act_num / a_act_den, 1) if a_act_den else 0.0,
                "total_scope_pct": round(100.0 * a_tot_num / a_tot_den, 1) if a_tot_den else 0.0,
                "items": items_out,
            }
        )

    return {
        "active_scope_pct": round(100.0 * act_num / act_den, 1) if act_den else 0.0,
        # The same scope counting only axes that hold something other than a
        # say-so. When these two disagree, the difference IS the debt.
        "evidenced_scope_pct": round(100.0 * ev_act_num / act_den, 1) if act_den else 0.0,
        "total_scope_pct": round(100.0 * tot_num / tot_den, 1) if tot_den else 0.0,
        "verification_debt": len(verification_debt),
        "verification_debt_items": verification_debt,
        "census_pending": census_pending,
        "reachability_pending": reachability_pending,
        "disposition_counts": disposition_counts,
        "arcs": arcs_out,
        "current_pointer": doc.get("current_pointer") or {},
    }


# ---------------------------------------------------------------- census

def run_census(ctx: MapContext, cfg: dict, patterns: list[str]) -> dict:
    matches: list[str] = []
    production_hits = 0
    aux_hits = 0
    compiled = [re.compile(p) for p in patterns]
    include_globs = list(cfg.get("include_globs") or ["*.py"])
    skip_dirs = tuple(cfg.get("skip_dir_prefixes") or ())
    skip_files = tuple(cfg.get("skip_file_prefixes") or ())
    root_problems = _root_name_errors("production_roots", cfg.get("production_roots", [])) + \
        _root_name_errors("aux_roots", cfg.get("aux_roots", []))
    for key in ("include_globs", "skip_dir_prefixes", "skip_file_prefixes"):
        value = cfg.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            root_problems.append(f"census.{key} must be a list of strings")
    if root_problems:
        raise SystemExit("census refused -- fix the map's census block first:\n  " + "\n  ".join(root_problems))
    # Overlapping roots (e.g. an aux root nested under a production root) must not
    # double-count a file; classification is by prefix, identical to callsite custody.
    seen_files: set = set()
    for root_name in list(cfg.get("production_roots", [])) + list(cfg.get("aux_roots", [])):
        root = ctx.root / root_name
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in dirnames if not any(d.startswith(pfx) for pfx in skip_dirs)
            ]
            for fname in filenames:
                if not any(fnmatch.fnmatch(fname, g) for g in include_globs):
                    continue
                if any(fname.startswith(pfx) for pfx in skip_files):
                    continue
                fpath = Path(dirpath) / fname
                rel = fpath.relative_to(ctx.root).as_posix()
                if rel in seen_files:
                    continue
                seen_files.add(rel)
                try:
                    text = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                is_production = _is_production_path(cfg, rel)
                for lineno, line in enumerate(text.splitlines(), 1):
                    if any(c.search(line) for c in compiled):
                        matches.append(f"{rel}:{lineno}:{line.strip()[:120]}")
                        if is_production:
                            production_hits += 1
                        else:
                            aux_hits += 1
    matches.sort()
    digest = hashlib.sha256("\n".join(matches).encode("utf-8")).hexdigest()[:12]
    return {
        "patterns": patterns,
        "digest": digest,
        "hits": len(matches),
        "production_hits": production_hits,
        "aux_hits": aux_hits,
        "matches": matches,
    }


def _match_parts(match: str) -> tuple[str, str, str]:
    """Split a census match `path:lineno:text` into (path, lineno, text)."""
    path, _, rest = match.partition(":")
    lineno, _, text = rest.partition(":")
    return path, lineno, text.strip()


def _match_ref(match: str) -> str:
    path, lineno, _ = _match_parts(match)
    return f"{path}:{lineno}"


def _is_definition_match(cfg: dict, match: str) -> bool:
    pattern = re.compile(str(cfg.get("definition_pattern") or DEFAULT_DEFINITION_PATTERN))
    return bool(pattern.match(_match_parts(match)[2]))


def _definition_modules(cfg: dict, matches: list[str]) -> set[str]:
    """Modules that DECLARE a censused symbol. A declaration is not a call."""
    return {
        _match_parts(m)[0]
        for m in matches
        if _is_production_path(cfg, m) and _is_definition_match(cfg, m)
    }


def _entry_point_real(ctx: MapContext, cfg: dict, entry: str) -> tuple[bool, str]:
    """An entry point must be a real production-root line, right now -- same custody as a callsite."""
    path, _, lineno = entry.partition(":")
    if not _is_production_path(cfg, path + "/") and not _is_production_path(cfg, path):
        roots = ", ".join(cfg.get("production_roots", [])) or "(none configured)"
        return False, f"must be of the form <production-root>/<file>:<line> (production roots: {roots})"
    if not lineno.isdigit():
        return False, "must be of the form <production-root>/<file>:<line>"
    fpath = ctx.root / path
    if not fpath.is_file():
        return False, f"{path} does not exist"
    try:
        total = len(fpath.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return False, f"{path} is unreadable"
    if not 1 <= int(lineno) <= total:
        return False, f"{path} has no line {lineno}"
    return True, ""


# ---------------------------------------------------------------- commands

def cmd_init(args) -> int:
    ctx = make_context(args.map, args.root)
    if ctx.map_path.exists():
        raise SystemExit(f"refusing to overwrite existing map: {ctx.map_path}")
    doc = {
        "schema": SCHEMA_NAME,
        "authored_by": args.by,
        "authored_at": date.today().isoformat(),
        "axis_weights": dict(DEFAULT_AXIS_WEIGHTS),
        "size_weights": dict(DEFAULT_SIZE_WEIGHTS),
        "census": {
            "production_roots": [r for r in (args.production_root or []) if r.strip()] or ["src"],
            "aux_roots": [],
            "include_globs": ["*.py"],
            "skip_dir_prefixes": [".", "__pycache__", "tests", "test"],
            "skip_file_prefixes": ["test_"],
            "definition_pattern": DEFAULT_DEFINITION_PATTERN,
        },
        "current_pointer": {},
        "arcs": [
            {
                "id": "A1",
                "title": "first arc -- rename me",
                "disposition": "active",
                "summary": "Group related items into arcs. Edit freely via `provenmap edit`.",
                "items": [
                    {
                        "id": "A1.example",
                        "title": "example item -- rename me",
                        "size": "M",
                        "disposition": "active",
                        "acceptance": "what artifact would prove this works in production?",
                        "census_targets": ["the_symbol_to_grep_for"],
                        "designed": [],
                        "built": [],
                        "connected": [],
                        "verified": [],
                    }
                ],
            }
        ],
    }
    write_through(doc, ctx, cmd="init", detail="scaffolded fresh map", by=args.by)
    print(f"initialized {ctx.map_path}")
    print("next steps:")
    print("  provenmap status")
    print("  provenmap file A1.example designed --kind doc --ref docs/DESIGN.md --by you")
    print("  provenmap census A1.example")
    print("  provenmap serve")
    return 0


def cmd_validate(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    errors, warnings = validate_doc(doc, ctx, check_integrity=True)
    # AMBER is specifically UNPROVEN-CLAIM DEBT, not "there is a warning".
    # Scoping it that way matters: a fresh `init` warns about an empty scaffold,
    # and starting every new map at AMBER would teach people to ignore the
    # colour -- which is how "GREEN (0 errors, 4 warnings)" came to read as
    # clean on a map whose every axis was a say-so.
    st = compute_status(doc)
    debt = st["census_pending"] + st["reachability_pending"]
    verdict = "RED" if errors else ("AMBER" if debt else "GREEN")
    if args.json:
        print(json.dumps({
            "red": bool(errors), "verdict": verdict, "unproven_claims": debt,
            "errors": errors, "warnings": warnings,
        }, indent=2, ensure_ascii=False))
    else:
        for e in errors:
            print(f"ERROR   {e}")
        for w in warnings:
            print(f"warning {w}")
        tail = f", {debt} unproven claim(s)" if debt else ""
        # Only RED exits 1, so this changes no script's control flow.
        print(f"fence: {verdict} ({len(errors)} errors, {len(warnings)} warnings{tail})")
    return 1 if errors else 0


def cmd_status(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    st = compute_status(doc)
    if args.json:
        print(json.dumps(st, indent=2, ensure_ascii=False))
        return 0
    print(f"ACTIVE-SCOPE completion : {st['active_scope_pct']:5.1f}%")
    print(f"  of which EVIDENCED    : {st['evidenced_scope_pct']:5.1f}%   (the rest is attested -- a say-so, not a proof)")
    print(f"TOTAL-SCOPE completion  : {st['total_scope_pct']:5.1f}%")
    print(f"VERIFICATION DEBT       : {st['verification_debt']} built-but-not-verified item(s)")
    print(f"CENSUS-PENDING          : {st['census_pending']} attestation-backed claim(s)")
    print(f"REACHABILITY-PENDING    : {st['reachability_pending']} connected claim(s) with no entry point named "
          f"(naming one is your judgment on record, not a proof)")
    pointer = st.get("current_pointer") or {}
    if pointer.get("active_item"):
        print(f"pointer                 : {pointer.get('active_arc')} / {pointer.get('active_item')}")
    print()
    for arc in st["arcs"]:
        bar_w = 28
        filled = int(round(bar_w * arc["active_scope_pct"] / 100.0))
        bar = "#" * filled + "-" * (bar_w - filled)
        print(f"[{bar}] {arc['active_scope_pct']:5.1f}%  {arc['id']:<7} {arc['title']} ({arc['disposition']})")
        for item in arc["items"]:
            attested = item.get("attested_axes") or {}
            axes = "".join(
                ("." if not item["axes"][a] else (a[0].lower() if attested.get(a) else a[0].upper()))
                for a in AXES
            )
            flag = "DONE" if item["done"] else f"{int(round(item['progress'] * 100)):3d}%"
            print(f"    {axes}  {flag:>4}  {item['id']:<28} ({item['size']}, {item['disposition']})")
    if st["census_pending"]:
        print()
        print("lowercase axis = attested only (a claim on record, not evidence); "
              "no item reads DONE while any axis is attested.")
    return 0


def _require_stamped(doc: dict) -> None:
    st = integrity_state(doc)
    if st != "ok":
        raise SystemExit(
            f"refusing to write: file integrity is '{st}'. "
            "If a manual edit was deliberate, run: provenmap restamp --by YOU --author-ack"
        )


def cmd_file(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    _require_stamped(doc)
    _, item = find_item(doc, args.item)
    if args.axis not in AXES:
        raise SystemExit(f"axis must be one of {AXES}")
    if args.axis == "connected" and args.kind == "callsite":
        # Hard connected evidence exists ONLY via `census --record`, which re-greps and
        # applies the custody rules. A hand-filed callsite with a hand-written digest
        # note would bypass all three rules -- the exact laundering this axis exists
        # to prevent. Attestations (marked CENSUS-PENDING) remain the honest IOU path.
        print(
            "REFUSED: hard 'connected' evidence must be filed through `provenmap census "
            f"{args.item} --record --callsite {args.ref} --by {args.by}` -- the census "
            "proves the call site; a hand-filed one proves nothing",
            file=sys.stderr,
        )
        return 1
    rec = {
        "kind": args.kind,
        "ref": args.ref,
        "date": args.date or date.today().isoformat(),
        "by": args.by,
    }
    if args.note:
        rec["note"] = args.note
    errs: list = []
    warns: list = []
    _validate_evidence(ctx, f"item {args.item}", args.axis, rec, errs, warns)
    if errs:
        for e in errs:
            print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    item.setdefault(args.axis, []).append(rec)
    write_through(doc, ctx, cmd="file", detail=f"{args.item}.{args.axis} += {args.kind}:{args.ref}", by=args.by)
    print(f"filed: {args.item}.{args.axis} <- {args.kind} {args.ref}")
    for w in warns:
        print(f"warning {w}")
    return 0


def cmd_approve(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    _require_stamped(doc)
    _, item = find_item(doc, args.item)
    if args.section not in APPROVAL_SECTIONS:
        raise SystemExit(f"approval section must be one of {APPROVAL_SECTIONS}")
    kind = "operator_attestation" if args.section == "operator_approved" else "artifact"
    rec = {
        "kind": kind,
        "ref": args.ref,
        "date": args.date or date.today().isoformat(),
        "by": args.by,
    }
    if args.note:
        rec["note"] = args.note
    errs: list = []
    warns: list = []
    _validate_approval(ctx, f"item {args.item}", args.section, rec, errs, warns)
    if errs:
        for err in errs:
            print(f"REFUSED: {err}", file=sys.stderr)
        return 1
    item.setdefault(args.section, []).append(rec)
    write_through(
        doc,
        ctx,
        cmd="approve",
        detail=f"{args.item}.{args.section} += {kind}:{args.ref}",
        by=args.by,
    )
    print(f"approved: {args.item}.{args.section} <- {kind} {args.ref}")
    for warning in warns:
        print(f"warning {warning}")
    return 0


def cmd_census(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    cfg = census_config(doc)
    prod_roots = [r for r in cfg.get("production_roots", []) if str(r).strip()]
    if not prod_roots:
        raise SystemExit(
            "the map's census block declares no production_roots; "
            "add them via `provenmap edit` (e.g. \"census\": {\"production_roots\": [\"src\"]})"
        )
    _, item = find_item(doc, args.item)
    patterns = list(args.pattern or []) or list(item.get("census_targets") or [])
    if not patterns:
        raise SystemExit(
            f"item {args.item} declares no census_targets and no --pattern given; "
            "declare targets via `edit` (judgment) so the census is reproducible"
        )
    result = run_census(ctx, cfg, patterns)
    print(f"census {args.item}: {result['hits']} hit(s) "
          f"(production={result['production_hits']}, aux={result['aux_hits']}) digest={result['digest']}")
    for m in result["matches"][: args.limit]:
        print(f"  {m}")
    if result["hits"] > args.limit:
        print(f"  ... {result['hits'] - args.limit} more")
    if not args.record:
        return 0
    if not args.by:
        raise SystemExit("--record requires --by")
    roots_label = ", ".join(prod_roots)
    if result["production_hits"] < 1:
        print(
            f"REFUSED to record connected=true: zero hits under production roots ({roots_label}) "
            "(aux/test importers are not the production path; zero production importers = NOT connected)",
            file=sys.stderr,
        )
        return 1
    if not args.callsite:
        print(
            "REFUSED to record connected=true: pass --callsite <production-root>/<file>:<line> choosing the "
            "PRODUCTION CALLER from the census output above (never the definition site itself)",
            file=sys.stderr,
        )
        return 1
    callsite = args.callsite.strip()
    # A bare file path (no :line) would name the whole file -- including its own
    # definition line -- and dodge the declaration check below. Refuse the form.
    if not re.match(r"^.+:\d+$", callsite):
        print(
            f"REFUSED to record connected=true: --callsite {callsite!r} must be of the form "
            "<production-root>/<file>:<line> (a bare file path is not a call site)",
            file=sys.stderr,
        )
        return 1
    if not _is_production_path(cfg, callsite) or not any(
        m.startswith(callsite + ":") or ":".join(m.split(":", 2)[:2]) == callsite for m in result["matches"]
    ):
        print(
            f"REFUSED to record connected=true: --callsite {callsite} is not a production-root call line "
            "in this census output (it must be grep-real right now AND under a production root -- "
            "aux/test lines cannot prove connected)",
            file=sys.stderr,
        )
        return 1
    # A DECLARATION IS NOT A CALL. The definition site declares the symbol; that the code
    # exists is the 'built' axis. `--callsite <the def line>` must never file clean.
    chosen = [m for m in result["matches"] if _match_ref(m) == callsite]
    if any(_is_definition_match(cfg, m) for m in chosen):
        print(
            f"REFUSED to record connected=true: --callsite {callsite} is a DEFINITION site, "
            "not a call. That the code exists is the 'built' axis; "
            "'connected' demands that something on the production path CALLS it.",
            file=sys.stderr,
        )
        return 1

    # WHEN THE TOOL CANNOT SEE DECLARATIONS, IT CANNOT APPLY RULES 1-2. If the map's
    # definition_pattern matches no production line in this census, every match looks like a
    # call -- including the definition itself -- so the two declaration-based custody rules
    # are blind. Same remedy as the self-call case: demand the recorded judgment escape.
    production_matches = [m for m in result["matches"] if _is_production_path(cfg, m)]
    if production_matches and not any(_is_definition_match(cfg, m) for m in production_matches) \
            and not (args.entry_point or "").strip():
        print(
            "REFUSED to record connected=true: the map's census.definition_pattern matched no line in "
            "this census output, so declaration-vs-call custody cannot be checked mechanically "
            "(the definition may live outside the censused tree, or the pattern may not fit this "
            "language). Name the production entry point explicitly: --entry-point "
            "<production-root>/<file>:<line> (recorded, auditable, and your judgment on record).",
            file=sys.stderr,
        )
        return 1

    # A MODULE CALLING ITSELF IS NOT A CONNECTION. If every production hit lies inside the module
    # that declares the symbol, nothing else in production reaches it -- the chain can still be
    # aux- or test-only. (The specimen that forced this rule: a module whose only callers were
    # itself and the test harness filed `connected` clean for weeks.) Escapable ONLY by naming
    # the production entry point explicitly, so the claim is recorded and auditable, never silent.
    def_modules = _definition_modules(cfg, result["matches"])
    external = [
        m for m in result["matches"]
        if _is_production_path(cfg, m) and _match_parts(m)[0] not in def_modules
    ]
    if def_modules and not external and not args.entry_point:
        print(
            f"REFUSED to record connected=true: every production hit is inside the declaring module(s) "
            f"{sorted(def_modules)} -- a module referencing its own symbol is not evidence that "
            "production reaches it. If a production entry point really does reach this call, name it: "
            "--entry-point <production-root>/<file>:<line> (recorded, auditable, and your judgment on record).",
            file=sys.stderr,
        )
        return 1

    entry = (args.entry_point or "").strip()
    if entry:
        ok, why = _entry_point_real(ctx, cfg, entry)
        if not ok:
            print(f"REFUSED to record connected=true: --entry-point {entry} {why}", file=sys.stderr)
            return 1

    _require_stamped(doc)
    ref = callsite
    reach = f"{REACH_EVIDENCE_PREFIX}{entry}" if entry else REACH_MARKER
    note = (
        f"digest={result['digest']} hits={result['hits']} "
        f"(production={result['production_hits']}, aux={result['aux_hits']}) patterns={'|'.join(patterns)} "
        f"{reach}"
    )
    item.setdefault("connected", []).append(
        {"kind": "callsite", "ref": ref, "date": date.today().isoformat(), "by": args.by, "note": note}
    )
    write_through(doc, ctx, cmd="census", detail=f"{args.item}.connected += callsite:{ref} {note}", by=args.by)
    print(f"recorded: {args.item}.connected <- callsite {ref} ({note})")
    return 0


def cmd_set(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    _require_stamped(doc)
    _, item = find_item(doc, args.item)
    if args.disposition not in DISPOSITIONS:
        raise SystemExit(f"disposition must be one of {sorted(DISPOSITIONS)}")
    item["disposition"] = args.disposition
    if args.trigger:
        item["trigger"] = args.trigger
    if args.disposition == "abandoned":
        if not args.reason:
            raise SystemExit("abandoned requires --reason")
        item["abandoned_reason"] = args.reason
        item["abandoned_date"] = date.today().isoformat()
    if args.disposition == "superseded":
        if not args.successor:
            raise SystemExit("superseded requires --successor")
        item["superseded_by"] = args.successor
    write_through(doc, ctx, cmd="set", detail=f"{args.item}.disposition = {args.disposition}", by=args.by)
    print(f"set: {args.item} -> {args.disposition}")
    return 0


def cmd_pointer(args) -> int:
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    _require_stamped(doc)
    arc, item = find_item(doc, args.item)
    pointer = doc.setdefault("current_pointer", {})
    pointer["active_arc"] = arc.get("id")
    pointer["active_item"] = args.item
    if args.next is not None:
        pointer["next_items"] = [s.strip() for s in args.next.split(",") if s.strip()]
    if args.note:
        pointer["note"] = args.note
    write_through(doc, ctx, cmd="pointer", detail=f"active={args.item}", by=args.by)
    print(f"pointer: {arc.get('id')} / {args.item}")
    return 0


def cmd_edit(args) -> int:
    ctx = make_context(args.map, args.root)
    raw = sys.stdin.read()
    try:
        candidate = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"stdin is not valid JSON: {exc}")
    if not isinstance(candidate, dict):
        raise SystemExit("candidate root must be an object")
    write_through(
        candidate,
        ctx,
        cmd="edit",
        detail=args.note or "full-document judgment edit",
        by=args.by,
    )
    print("edit accepted, validated, stamped.")
    return 0


def cmd_restamp(args) -> int:
    if not args.author_ack:
        raise SystemExit("restamp requires --author-ack (acknowledging a deliberate manual edit)")
    ctx = make_context(args.map, args.root)
    doc = load_doc(ctx)
    write_through(doc, ctx, cmd="restamp", detail="MANUAL EDIT ACKNOWLEDGED by author", by=args.by)
    print("restamped. The manual edit is now on the record (the changelog).")
    return 0


def cmd_serve(args) -> int:
    import threading
    import webbrowser
    from http import HTTPStatus
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    ctx = make_context(args.map, args.root)
    dashboard_path = Path(__file__).resolve().parent / "dashboard.html"

    class Handler(BaseHTTPRequestHandler):
        server_version = "Provenmap/1.0"

        def do_GET(self):  # noqa: N802
            route = self.path.split("?", 1)[0]
            try:
                if route in ("/", "/index.html"):
                    self._send(200, "text/html; charset=utf-8", dashboard_path.read_bytes())
                elif route == "/map.json":
                    self._send(200, "application/json; charset=utf-8", ctx.map_path.read_bytes())
                elif route == "/api/validate":
                    doc = load_doc(ctx)
                    errors, warnings = validate_doc(doc, ctx, check_integrity=True)
                    body = json.dumps({"red": bool(errors), "errors": errors, "warnings": warnings})
                    self._send(200, "application/json; charset=utf-8", body.encode("utf-8"))
                elif route == "/api/status":
                    body = json.dumps(compute_status(load_doc(ctx)))
                    self._send(200, "application/json; charset=utf-8", body.encode("utf-8"))
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except Exception as exc:  # defensive: the dashboard must never take the tool down
                self._send(500, "application/json; charset=utf-8", json.dumps({"error": str(exc)}).encode("utf-8"))

        def do_POST(self):  # noqa: N802
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED, "read-only server: all writes go through the provenmap CLI")

        def log_message(self, fmt, *a):  # quiet
            pass

        def _send(self, code, ctype, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{server.server_port}/"
    print(f"provenmap dashboard: {url}  (read-only; writes only via the provenmap CLI; Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping.")
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------- main

def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--map", default=DEFAULT_MAP_NAME, help=f"path to the map file (default: ./{DEFAULT_MAP_NAME})")
    p.add_argument("--root", default="", help="directory evidence paths resolve against (default: the map's directory)")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="provenmap",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="scaffold a fresh stamped map")
    p.add_argument("--by", default="author")
    p.add_argument("--production-root", action="append", dest="production_root",
                   help="a directory whose files count as the production path (repeatable; default: src)")
    _add_common(p)
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("validate", help="run the fence")
    p.add_argument("--json", action="store_true")
    _add_common(p)
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("status", help="computed progress + debt counters")
    p.add_argument("--json", action="store_true")
    _add_common(p)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("file", help="append one evidence record")
    p.add_argument("item")
    p.add_argument("axis", choices=AXES)
    p.add_argument("--kind", required=True, choices=sorted(EVIDENCE_KINDS))
    p.add_argument("--ref", required=True)
    p.add_argument("--by", required=True)
    p.add_argument("--note", default="")
    p.add_argument("--date", default="")
    _add_common(p)
    p.set_defaults(fn=cmd_file)

    p = sub.add_parser("approve", help="append an operator or bench approval record above DONE")
    p.add_argument("item")
    p.add_argument("section", choices=APPROVAL_SECTIONS)
    p.add_argument("--ref", required=True)
    p.add_argument("--by", required=True)
    p.add_argument("--note", default="")
    p.add_argument("--date", default="")
    _add_common(p)
    p.set_defaults(fn=cmd_approve)

    p = sub.add_parser("census", help="grep-prove (or refuse) the connected axis")
    p.add_argument("item")
    p.add_argument("--pattern", action="append")
    p.add_argument("--record", action="store_true")
    p.add_argument("--callsite", default="", help="<production-root>/<file>:<line> -- the production caller to record (must appear in the census output; never a definition line)")
    p.add_argument("--entry-point", dest="entry_point", default="", help="<production-root>/<file>:<line> -- the PRODUCTION ENTRY POINT this call site is reachable from. Without it the filing is recorded REACHABILITY-PENDING.")
    p.add_argument("--by", default="")
    p.add_argument("--limit", type=int, default=12)
    _add_common(p)
    p.set_defaults(fn=cmd_census)

    p = sub.add_parser("set", help="change a disposition (intent, never progress)")
    p.add_argument("item")
    p.add_argument("--disposition", required=True)
    p.add_argument("--trigger", default="")
    p.add_argument("--reason", default="")
    p.add_argument("--successor", default="")
    p.add_argument("--by", required=True)
    _add_common(p)
    p.set_defaults(fn=cmd_set)

    p = sub.add_parser("pointer", help="move the current pointer")
    p.add_argument("--item", required=True)
    p.add_argument("--next", default=None)
    p.add_argument("--note", default="")
    p.add_argument("--by", required=True)
    _add_common(p)
    p.set_defaults(fn=cmd_pointer)

    p = sub.add_parser("edit", help="full-document judgment edit from stdin (validated + restamped)")
    p.add_argument("--by", required=True)
    p.add_argument("--note", default="")
    _add_common(p)
    p.set_defaults(fn=cmd_edit)

    p = sub.add_parser("restamp", help="re-stamp after an acknowledged manual edit")
    p.add_argument("--by", required=True)
    p.add_argument("--author-ack", action="store_true")
    _add_common(p)
    p.set_defaults(fn=cmd_restamp)

    p = sub.add_parser("serve", help="read-only dashboard server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8777)
    p.add_argument("--no-browser", action="store_true")
    _add_common(p)
    p.set_defaults(fn=cmd_serve)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())

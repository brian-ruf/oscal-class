"""
Referential (hierarchy-reconstructing) profile merge — MergeStrategy.

Covers the ``as-is`` case where two imports select a parent control and its
enhancement respectively, from a common source catalog, via different import
branches.

Mini fixtures reproduce the overlay-chain scenario (the full tailored chain lives
in tests/test-data/overlay-chain-tailored/ — see TestTailoredOverlayChain):

    top-profile (as-is, use-first)
      ├── branch-a-profile  -> catalog, includes ac-3        (parent)
      └── branch-b-profile  -> catalog, includes ac-3.14     (child only)

In the source catalog ac-3.14 is an enhancement of ac-3. Per the OSCAL
profile-resolution rule that an explicitly-selected child control implicitly
selects its ancestor controls, branch-b's selection of ac-3.14 pulls ac-3 into
scope, so the enhancement nests under its parent in BOTH merge strategies for this
nested source. The REFERENTIAL-vs-POSITIONAL distinction (REFERENTIAL reconstructs
control→control containment; POSITIONAL keeps the immediate-import structure)
therefore now only diverges for flat/dotted sources where the parent is not an
ancestor of the child in the source tree.
"""

import json
import os

import pytest

from oscal import Profile
from oscal.oscal_controls import MergeStrategy, ResolutionStatus


# ---------------------------------------------------------------------------
# Fixtures: a mini catalog + two branch profiles + a top overlay profile
# ---------------------------------------------------------------------------
def _catalog():
    return {
        "catalog": {
            "uuid": "aaaaaaaa-0000-4000-8000-000000000001",
            "metadata": {
                "title": "Mini Source Catalog",
                "last-modified": "2026-01-01T00:00:00Z",
                "version": "1.0",
                "oscal-version": "1.1.2",
            },
            "groups": [
                {"id": "ac", "class": "family", "title": "Access Control", "controls": [
                    {"id": "ac-1", "title": "Policy and Procedures"},
                    {"id": "ac-3", "title": "Access Enforcement", "controls": [
                        {"id": "ac-3.14", "title": "Individual Access"},
                    ]},
                ]},
            ],
        }
    }


def _branch_profile(uuid, cat_href, ids):
    return {
        "profile": {
            "uuid": uuid,
            "metadata": {
                "title": f"Branch {uuid[-1]}",
                "last-modified": "2026-01-01T00:00:00Z",
                "version": "1.0",
                "oscal-version": "1.1.2",
            },
            "imports": [
                {"href": cat_href, "include-controls": [{"with-ids": ids}]},
            ],
            "merge": {"as-is": True, "combine": {"method": "use-first"}},
        }
    }


def _top_profile(uuid, a_href, b_href):
    return {
        "profile": {
            "uuid": uuid,
            "metadata": {
                "title": "Top Overlay",
                "last-modified": "2026-01-01T00:00:00Z",
                "version": "1.0",
                "oscal-version": "1.1.2",
            },
            "imports": [
                {"href": a_href, "include-all": {}},
                {"href": b_href, "include-all": {}},
            ],
            "merge": {"as-is": True, "combine": {"method": "use-first"}},
        }
    }


def _write(tmp_path, name, doc):
    path = os.path.join(str(tmp_path), name)
    with open(path, "w") as fh:
        json.dump(doc, fh)
    return path


@pytest.fixture
def top(tmp_path):
    cat = _write(tmp_path, "catalog.json", _catalog())
    a = _write(tmp_path, "branch-a.json",
               _branch_profile("bbbbbbbb-0000-4000-8000-00000000000a", cat, ["ac-3"]))
    b = _write(tmp_path, "branch-b.json",
               _branch_profile("cccccccc-0000-4000-8000-00000000000b", cat, ["ac-3.14"]))
    top_path = _write(tmp_path, "top.json",
                      _top_profile("dddddddd-0000-4000-8000-00000000000c", a, b))
    return Profile.load(top_path)


def _path_to(nodes, tid, path=()):
    for n in nodes:
        if n["id"] == tid:
            return path + (n["id"],)
        r = _path_to(n.get("children", []), tid, path + (n["id"],))
        if r:
            return r
    return None


def _count_controls(nodes):
    total = 0
    for n in nodes:
        if not n["group"]:
            total += 1
        total += _count_controls(n.get("children", []))
    return total


# ===========================================================================
# Default strategy + the peer-vs-nest distinction
# ===========================================================================
class TestReferentialDefault:

    def test_default_is_referential(self, top):
        assert top.merge_strategy == MergeStrategy.REFERENTIAL

    def test_referential_nests_enhancement_under_parent(self, top):
        # ac-3.14 nests under ac-3 (which itself sits under group ac).
        assert _path_to(top.controls_tree, "ac-3.14") == ("ac", "ac-3", "ac-3.14")
        assert _path_to(top.controls_tree, "ac-3") == ("ac", "ac-3")

    def test_positional_also_nests_via_implicit_ancestor(self, top):
        # Ancestor inclusion puts ac-3 in branch-b's scope, so the source nesting is
        # preserved under POSITIONAL too (no orphan peer for a nested source).
        top.merge_strategy = MergeStrategy.POSITIONAL
        assert _path_to(top.controls_tree, "ac-3.14") == ("ac", "ac-3", "ac-3.14")
        assert _path_to(top.controls_tree, "ac-3") == ("ac", "ac-3")

    def test_strategy_preserves_control_set(self, top):
        ref_n = _count_controls(top.controls_tree)
        top.merge_strategy = MergeStrategy.POSITIONAL
        pos_n = _count_controls(top.controls_tree)
        assert ref_n == pos_n == 2   # ac-3, ac-3.14 (ac-1 selected by neither branch)


# ===========================================================================
# Strategy switch invalidates resolution and rebuilds the tree
# ===========================================================================
class TestStrategySwitch:

    def test_switch_invalidates_resolution(self, top):
        assert top.resolve() == ResolutionStatus.RESOLVED
        assert top.catalog is not None
        top.merge_strategy = MergeStrategy.POSITIONAL
        assert top.resolution_status == ResolutionStatus.UNRESOLVED
        assert top.catalog is None

    def test_switch_rebuilds_tree_immediately(self, top):
        # No explicit resolve()/getter call between the switch and the read: the tree is
        # rebuilt on access. (For this nested source both strategies nest ac-3.14 under
        # ac-3 because ancestor inclusion pulls ac-3 into scope.)
        assert _path_to(top.controls_tree, "ac-3.14") == ("ac", "ac-3", "ac-3.14")
        top.merge_strategy = MergeStrategy.POSITIONAL
        assert _path_to(top.controls_tree, "ac-3.14") == ("ac", "ac-3", "ac-3.14")

    def test_setting_same_strategy_is_noop(self, top):
        top.resolve()
        cat = top.catalog
        top.merge_strategy = MergeStrategy.REFERENTIAL   # unchanged default
        assert top.catalog is cat                        # resolution not dropped

    def test_referential_resolve_makes_true_enhancement(self, top):
        top.resolve()
        ac3 = top.catalog.get_control_by_id("ac-3")
        assert "ac-3.14" in [c.get("id") for c in ac3.get("controls", [])]

    def test_positional_resolve_nests_via_ancestor(self, top):
        # ac-3 is implicitly in scope (ancestor of the selected ac-3.14), so the resolved
        # catalog nests the enhancement under its parent even under POSITIONAL.
        top.merge_strategy = MergeStrategy.POSITIONAL
        top.resolve()
        ac3 = top.catalog.get_control_by_id("ac-3")
        assert "ac-3.14" in [c.get("id") for c in ac3.get("controls", [])]
        assert top.catalog.get_control_by_id("ac-3.14") is not None


# ===========================================================================
# Tailored overlay chain (synthetic replica of a real agency dataset)
# ===========================================================================
# tests/test-data/overlay-chain-tailored/ — see its _generate.py for the shape:
#   combined ─┬─ baseline ─────────┬─ tailoring ─► base-catalog   (set-params + alters)
#             │                    └─ overlay-catalog             (flat, rel=parent links)
#             └─ privacy-overlay ──┬─ tailoring ─► base-catalog   (shared: diamond)
#                                  └─ overlay-catalog
_CHAIN = os.path.join(os.path.dirname(__file__), "..", "test-data", "overlay-chain-tailored")

_CHAIN_EXPECTED_IDS = {
    "ac-1", "ac-2", "ac-2.1", "ac-2_ov-01", "ac-2_ov-02", "ac-2.2_ov-01",
    "ac-3", "ac-3.14", "ca-7", "pt-1", "pt-2", "pt-2.1", "sa-1_ov-01",
}

# overlay id -> (group, resource-fragment of its rel=parent link)
_CHAIN_OVERLAY = {
    "ac-2_ov-01": ("ac", "ac-2"),
    "ac-2_ov-02": ("ac", "ac-2"),
    "ac-2.2_ov-01": ("ac", "ac-2.2"),
    "sa-1_ov-01": ("sa", "sa-1"),
}


def _chain(name="combined-profile.json"):
    return Profile.load(os.path.join(_CHAIN, name))


def _tree_ids(nodes):
    out = set()
    for n in nodes:
        if not n["group"]:
            out.add(n["id"])
        out |= _tree_ids(n.get("children", []))
    return out


@pytest.fixture(scope="module")
def chain_resolved():
    p = _chain()
    assert p.resolve() == ResolutionStatus.RESOLVED
    return p


class TestTailoredOverlayChain:

    # --- fixture sanity -----------------------------------------------------

    @pytest.mark.parametrize("name", [
        "base-catalog.json", "overlay-catalog.json", "tailoring-profile.json",
        "baseline-profile.json", "privacy-overlay-profile.json", "combined-profile.json"])
    def test_fixture_valid(self, name):
        from oscal import OSCAL
        assert OSCAL.load(os.path.join(_CHAIN, name)).is_valid

    def test_overlay_catalog_is_flat(self):
        # The overlay carries no parent controls: every control sits directly in its group
        # and points at its base control only through a rel=parent link.
        with open(os.path.join(_CHAIN, "overlay-catalog.json")) as fh:
            cat = json.load(fh)["catalog"]
        seen = {}
        for g in cat["groups"]:
            for c in g["controls"]:
                assert "controls" not in c
                frag = [lk["resource-fragment"] for lk in c["links"] if lk["rel"] == "parent"]
                seen[c["id"]] = (g["id"], frag[0])
        assert seen == _CHAIN_OVERLAY

    # --- selection / organization ---------------------------------------------

    def test_referential_nests_child_only_selection_under_parent(self):
        p = _chain()
        assert _path_to(p.controls_tree, "ac-3.14") == ("ac", "ac-3", "ac-3.14")
        assert _path_to(p.controls_tree, "pt-2.1") == ("pt", "pt-2", "pt-2.1")

    def test_positional_also_nests_via_ancestor_inclusion(self):
        p = _chain()
        p.merge_strategy = MergeStrategy.POSITIONAL
        assert _path_to(p.controls_tree, "ac-3.14") == ("ac", "ac-3", "ac-3.14")
        assert _path_to(p.controls_tree, "pt-2.1") == ("pt", "pt-2", "pt-2.1")

    def test_expected_control_set(self):
        assert _tree_ids(_chain().controls_tree) == _CHAIN_EXPECTED_IDS

    def test_strategy_preserves_control_set(self):
        p = _chain()
        ref = _tree_ids(p.controls_tree)
        p.merge_strategy = MergeStrategy.POSITIONAL
        assert _tree_ids(p.controls_tree) == ref
        assert _count_controls(p.controls_tree) == len(ref)

    @pytest.mark.parametrize("strategy", [MergeStrategy.REFERENTIAL,
                                          MergeStrategy.POSITIONAL])
    def test_flat_overlay_controls_are_group_peers(self, strategy):
        # rel=parent links are NOT structural: re-nesting follows only containment in the
        # source catalog, so flat overlay controls stay peers in their family group.
        p = _chain()
        p.merge_strategy = strategy
        for cid, (group, _frag) in _CHAIN_OVERLAY.items():
            assert _path_to(p.controls_tree, cid) == (group, cid)

    def test_link_targets_not_pulled_in(self):
        # A rel=parent link does not select its target: ac-2.2 and sa-1 are never selected
        # from the base catalog, so they are absent even though overlay controls link to
        # them. (ac-2 is present only because the baseline selects it directly.)
        ids = _tree_ids(_chain().controls_tree)
        assert "ac-2.2" not in ids and "sa-1" not in ids

    # --- resolved content -------------------------------------------------------

    def test_resolved_control_set(self, chain_resolved):
        got = {c["id"] for c in chain_resolved.catalog.get_control_list()}
        assert got == _CHAIN_EXPECTED_IDS

    def test_parent_links_preserved_in_resolved_catalog(self, chain_resolved):
        cat = chain_resolved.catalog
        for cid, (_group, frag) in _CHAIN_OVERLAY.items():
            c = cat.get_control_by_id(cid, depth=0)
            parents = [lk for lk in c.get("links", []) if lk["rel"] == "parent"]
            assert [lk["resource-fragment"] for lk in parents] == [frag]

    def test_set_parameters_carried_three_levels(self, chain_resolved):
        cat = chain_resolved.catalog
        ac1 = cat.get_control_by_id("ac-1", depth=0)
        ca7 = cat.get_control_by_id("ca-7", depth=0)
        assert {p["id"]: p.get("values") for p in ac1["params"]} == \
            {"ac-1_prm_1": ["all agency personnel"]}
        assert {p["id"]: p.get("values") for p in ca7["params"]} == \
            {"ca-7_prm_1": ["monthly"]}

    def test_alters_carried_three_levels(self, chain_resolved):
        ca7 = chain_resolved.catalog.get_control_by_id("ca-7", depth=0)
        items = ca7["parts"][0]["parts"]
        assert [i["id"] for i in items] == ["ca-7_smt.a", "ca-7_smt.b"]
        assert "continuous diagnostics program" in items[1]["prose"]

    def test_resolved_catalog_valid(self, chain_resolved):
        assert chain_resolved.catalog.is_valid

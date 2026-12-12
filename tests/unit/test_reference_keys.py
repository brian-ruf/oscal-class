"""
Phase-3 (references) key resolution: how uniqueness / index keys are built from data.

Rules pinned here:
  * a ``.`` (self) key-field on a FIELD reads its JSON value key (document-id → identifier);
  * a handled rule never skips an item silently — unusable key data yields an
    ``unevaluable-key`` finding; a rule that cannot run at all logs an application warning;
  * composite keys treat an absent OPTIONAL part as "" (option B), so unscoped duplicates
    are caught; a single-part optional key that is absent means "not participating";
  * non-string key data is compared as a string, with an application warning;
  * ``index-has-key`` on a multi-valued key-field checks EACH value;
  * an index with no entries still exists, so references into it are reported.
"""
import json
import logging

import pytest

from oscal import OSCAL, Catalog
from oscal.oscal_content import OSCAL as OSCALBase

DOI = "http://www.doi.org/"
P1 = "11111111-2222-4333-8444-555555555555"
P2 = "22222222-2222-4333-8444-555555555555"
BAD = "99999999-9999-4999-8999-999999999999"
DOC_ID_RULES = {"oscal-unique-metadata-doc-id", "oscal-metadata-unique-document-id"}


def _catalog(**metadata):
    doc = json.loads(json.dumps(Catalog.new("Ref Keys")._dict))
    doc["catalog"]["metadata"].update(metadata)
    return OSCAL.loads(json.dumps(doc))


def _findings(doc, error_type=None):
    return [f for f in doc.reference_findings
            if error_type is None or f["error-type"] == error_type]


# ===========================================================================
# document-id uniqueness: (scheme, identifier) pair, option B for missing scheme
# ===========================================================================
class TestDocumentIdUniqueness:

    def test_distinct_identifiers_same_scheme_ok(self):
        doc = _catalog(**{"document-ids": [{"scheme": DOI, "identifier": "a"},
                                           {"scheme": DOI, "identifier": "b"}]})
        assert _findings(doc) == []
        assert doc.validation_status["references"] is True

    def test_exact_duplicate_pair_flagged(self):
        doc = _catalog(**{"document-ids": [{"scheme": DOI, "identifier": "a"}] * 2})
        dups = _findings(doc, "duplicate-key")
        assert {f["rule-id"] for f in dups} == DOC_ID_RULES      # NIST declares it twice
        assert all(f["value"] == f"{DOI},a" and f["field"] == "@scheme,." for f in dups)
        assert doc.validation_status["references"] is False
        assert doc.is_valid is True                             # references never gate it

    def test_unscoped_duplicate_flagged(self):
        doc = _catalog(**{"document-ids": [{"identifier": "a"}] * 2})
        assert {f["value"] for f in _findings(doc, "duplicate-key")} == {",a"}

    def test_unscoped_and_scoped_same_identifier_distinct(self):
        doc = _catalog(**{"document-ids": [{"identifier": "a"},
                                           {"scheme": DOI, "identifier": "a"}]})
        assert _findings(doc) == []

    def test_unscoped_distinct_ok(self):
        doc = _catalog(**{"document-ids": [{"identifier": "a"}, {"identifier": "b"}]})
        assert _findings(doc) == []

    def test_missing_identifier_is_unevaluable_not_skipped(self):
        doc = _catalog(**{"document-ids": [{"scheme": DOI},
                                           {"scheme": DOI, "identifier": "a"}]})
        unev = _findings(doc, "unevaluable-key")
        assert {f["rule-id"] for f in unev} == DOC_ID_RULES
        assert all("required key-field '.' is missing" in f["detail"] for f in unev)


# ===========================================================================
# option B on other composite keys (props: @name,@ns,@class,@group,@value)
# ===========================================================================
class TestCompositeOptionalParts:

    def test_duplicate_props_without_optional_parts_flagged(self):
        doc = _catalog(props=[{"name": "keywords", "value": "x"}] * 2)
        dups = _findings(doc, "duplicate-key")
        assert [f["rule-id"] for f in dups] == ["oscal-unique-metadata-property"]

    def test_props_differing_in_optional_part_distinct(self):
        doc = _catalog(props=[{"name": "keywords", "value": "x"},
                              {"name": "keywords", "value": "x", "class": "c"}])
        assert _findings(doc) == []


# ===========================================================================
# index-has-key: multi-valued keys and empty indexes
# ===========================================================================
class TestIndexHasKey:

    @staticmethod
    def _with_action(parties, party_uuids):
        md = {"roles": [{"id": "owner", "title": "Owner"}],
              "actions": [{"uuid": "33333333-2222-4333-8444-555555555555", "type": "approval",
                           "system": "http://csrc.nist.gov/ns/oscal",
                           "responsible-parties": [{"role-id": "owner",
                                                    "party-uuids": party_uuids}]}]}
        if parties:
            md["parties"] = [{"uuid": u, "type": "person", "name": "P"} for u in parties]
        return _catalog(**md)

    def test_every_value_resolves(self):
        assert _findings(self._with_action([P1, P2], [P1, P2])) == []

    def test_each_value_checked(self):
        found = _findings(self._with_action([P1], [P1, BAD]), "unresolved-reference")
        assert [f["value"] for f in found] == [BAD]

    def test_reference_into_empty_index_reported(self):
        # No parties at all: the party index exists but is EMPTY — previously skipped.
        found = _findings(self._with_action([], [BAD]), "unresolved-reference")
        assert [f["value"] for f in found] == [BAD]


# ===========================================================================
# _ref_key_tuple — direct unit tests on crafted index nodes
# ===========================================================================
def _flag(name, required):
    return {"structure-type": "flag", "use-name": name, "min-occurs": "1" if required else "0"}


_IDX = {"structure-type": "assembly", "children": [_flag("opt", False), _flag("req", True)]}
_K_OPT = [{"kind": "flag", "flag": "opt"}]
_K_REQ = [{"kind": "flag", "flag": "req"}]


class TestRefKeyTuple:

    def test_composite_all_present(self):
        assert OSCALBase._ref_key_tuple(_IDX, {"opt": "a", "req": "b"},
                                        [_K_OPT, _K_REQ]) == ("ok", ("a", "b"))

    def test_composite_optional_absent_is_empty_string(self):
        assert OSCALBase._ref_key_tuple(_IDX, {"req": "b"},
                                        [_K_OPT, _K_REQ]) == ("ok", ("", "b"))

    def test_composite_required_absent_is_unusable(self):
        status, reason = OSCALBase._ref_key_tuple(_IDX, {"opt": "a"}, [_K_OPT, _K_REQ])
        assert status == "unusable" and "'@req' is missing" in reason

    def test_single_optional_absent_not_participating(self):
        assert OSCALBase._ref_key_tuple(_IDX, {}, [_K_OPT]) == ("n/a", None)

    def test_single_required_absent_is_unusable(self):
        assert OSCALBase._ref_key_tuple(_IDX, {}, [_K_REQ])[0] == "unusable"

    @pytest.mark.parametrize("val", [{"x": 1}, ["a", "b"]])
    def test_non_scalar_part_is_unusable(self, val):
        assert OSCALBase._ref_key_tuple(_IDX, {"req": val}, [_K_REQ])[0] == "unusable"

    @pytest.mark.parametrize("val, as_str", [(5, "5"), (1.5, "1.5"), (True, "True")])
    def test_non_string_part_compared_as_string_with_warning(self, val, as_str, caplog):
        with caplog.at_level(logging.WARNING):
            got = OSCALBase._ref_key_tuple(_IDX, {"req": val}, [_K_OPT, _K_REQ], "rule-x")
        assert got == ("ok", ("", as_str))
        assert "non-string data" in caplog.text and "rule-x" in caplog.text

    def test_unknown_optionality_warns_and_treats_as_required(self, caplog):
        with caplog.at_level(logging.WARNING):
            got = OSCALBase._ref_key_tuple({"children": []}, {},
                                           [[{"kind": "flag", "flag": "ghost"}]], "rule-y")
        assert got[0] == "unusable"
        assert "cannot determine whether key-field '@ghost'" in caplog.text

    def test_self_on_field_reads_value_key(self):
        field = {"structure-type": "field", "json-value-key": "identifier",
                 "children": [_flag("scheme", False)]}
        assert OSCALBase._ref_key_tuple(field, {"scheme": DOI, "identifier": "a"},
                                        [[{"kind": "flag", "flag": "scheme"}],
                                         [{"kind": "self"}]]) == ("ok", (DOI, "a"))

    def test_self_on_bare_scalar_item(self):
        field = {"structure-type": "field", "children": []}
        assert OSCALBase._ref_key_tuple(field, "v", [[{"kind": "self"}]]) == ("ok", ("v",))

    def test_multi_value_expanded_only_when_requested(self):
        idx = {"structure-type": "assembly",
               "children": [{"structure-type": "field", "use-name": "u", "group-as": "us",
                             "min-occurs": "1", "max-occurs": "unbounded", "children": []}]}
        key = [[{"kind": "elem", "elem": "u", "names": None}]]
        item = {"us": ["a", "b"]}
        assert OSCALBase._ref_key_tuple(idx, item, key)[0] == "unusable"
        assert OSCALBase._ref_key_tuple(idx, item, key, expand_multi=True) == \
            ("multi", [("a",), ("b",)])


class TestUnevaluableIndexWarning:

    def test_index_has_key_without_index_warns(self, caplog):
        # A handled index-has-key whose named index has no evaluable definition cannot do
        # its job: application warning (once per index), no finding.
        nodes = {"structure-type": "assembly", "use-name": "root", "children": [
            {"structure-type": "assembly", "use-name": "ref", "group-as": "refs",
             "min-occurs": "0", "max-occurs": "unbounded",
             "children": [_flag("target", True)]}],
            "constraints": [{
                "type": "index-has-key", "id": "rule-z", "level": "ERROR",
                "validation-level": "references",
                "ref-spec": {"family": "index-has-key", "name": "no-such-index",
                             "target": [{"kind": "elem", "elem": "ref"}],
                             "keys": [[{"kind": "flag", "flag": "target"}]]}}]}
        doc = Catalog.new("Warn")
        with caplog.at_level(logging.WARNING):
            found = doc._eval_references({"refs": [{"target": "a"}, {"target": "b"}]},
                                         nodes, "/root")
        assert [f for f in found if f.get("rule-id") == "rule-z"] == []
        assert caplog.text.count("index 'no-such-index'") == 1

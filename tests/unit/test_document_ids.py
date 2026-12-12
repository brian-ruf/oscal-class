"""
Unit tests for the metadata ``document-ids`` getters on the core OSCAL class:
``document_ids()`` (list, safe copies) and ``document_id(scheme)`` (single identifier).

OSCAL facts these tests pin down:
  * ``document-id`` is a metaschema FIELD; ``identifier`` is its value (JSON value key),
    ``scheme`` is an optional ``uri`` flag.
  * The metaschema uniqueness rule keys on the (scheme, identifier) PAIR, so several
    identifiers may share one scheme — the single-value getter returns the first and warns.
"""
import json
import logging

import pytest

from oscal import OSCAL, Catalog, Profile


DOI = "http://www.doi.org/"
LOCAL = "https://example.test/cms"


def _with_ids(ids, model_cls=Catalog):
    """A fresh document of *model_cls* whose metadata carries *ids* (loaded from JSON)."""
    base = model_cls.new("Doc IDs")
    doc = json.loads(json.dumps(base._dict))
    doc[base.model]["metadata"]["document-ids"] = ids
    return OSCAL.loads(json.dumps(doc))


# ===========================================================================
# document_ids()
# ===========================================================================
class TestDocumentIds:

    def test_none_present_returns_empty_list(self):
        assert Catalog.new("No IDs").document_ids() == []

    def test_lists_all_in_document_order(self):
        ids = [{"scheme": DOI, "identifier": "10.1/a"},
               {"scheme": LOCAL, "identifier": "CMS-7"},
               {"identifier": "unscoped-1"}]
        assert _with_ids(ids).document_ids() == ids

    def test_entries_missing_scheme_or_identifier_still_listed(self):
        ids = [{"identifier": "only-id"}, {"scheme": DOI}]
        assert _with_ids(ids).document_ids() == ids

    def test_returns_detached_copies(self):
        doc = _with_ids([{"scheme": DOI, "identifier": "10.1/a"}])
        got = doc.document_ids()
        got[0]["identifier"] = "tampered"
        got.append({"identifier": "extra"})
        assert doc.document_ids() == [{"scheme": DOI, "identifier": "10.1/a"}]

    def test_works_on_other_models(self):
        doc = _with_ids([{"scheme": DOI, "identifier": "10.1/p"}], model_cls=Profile)
        assert doc.document_ids() == [{"scheme": DOI, "identifier": "10.1/p"}]


# ===========================================================================
# document_id(scheme)
# ===========================================================================
class TestDocumentIdByScheme:

    @pytest.fixture
    def doc(self):
        return _with_ids([{"scheme": DOI, "identifier": "10.1/a"},
                          {"scheme": LOCAL, "identifier": "CMS-7"},
                          {"identifier": "unscoped-1"}])

    def test_by_scheme(self, doc):
        assert doc.document_id(DOI) == "10.1/a"
        assert doc.document_id(LOCAL) == "CMS-7"

    def test_none_returns_unscoped_identifier(self, doc):
        assert doc.document_id() == "unscoped-1"
        assert doc.document_id(None) == "unscoped-1"

    def test_unknown_scheme_returns_none(self, doc):
        assert doc.document_id("https://nope.test/") is None

    def test_scheme_match_is_exact(self, doc):
        # No normalization: a trailing-slash difference is a different scheme.
        assert doc.document_id("http://www.doi.org") is None

    def test_no_document_ids_returns_none(self):
        empty = Catalog.new("No IDs")
        assert empty.document_id(DOI) is None
        assert empty.document_id() is None

    def test_no_unscoped_entry_returns_none(self):
        assert _with_ids([{"scheme": DOI, "identifier": "a"}]).document_id() is None

    def test_entry_without_identifier_ignored(self):
        doc = _with_ids([{"scheme": DOI}, {"scheme": DOI, "identifier": "real"}])
        assert doc.document_id(DOI) == "real"

    def test_empty_identifier_ignored(self):
        assert _with_ids([{"scheme": DOI, "identifier": ""}]).document_id(DOI) is None

    def test_multiple_for_scheme_returns_first_and_warns(self, caplog):
        doc = _with_ids([{"scheme": DOI, "identifier": "first"},
                         {"scheme": DOI, "identifier": "second"}])
        with caplog.at_level(logging.WARNING):
            assert doc.document_id(DOI) == "first"
        assert "2 document-ids" in caplog.text

    def test_multiple_unscoped_returns_first_and_warns(self, caplog):
        doc = _with_ids([{"identifier": "u1"}, {"identifier": "u2"}])
        with caplog.at_level(logging.WARNING):
            assert doc.document_id() == "u1"
        assert "no scheme" in caplog.text

    def test_single_match_does_not_warn(self, doc, caplog):
        with caplog.at_level(logging.WARNING):
            doc.document_id(DOI)
        assert "document-ids have" not in caplog.text

    @pytest.mark.parametrize("bad", ["", "   ", 42, ["http://www.doi.org/"], {"s": 1}])
    def test_invalid_scheme_argument_returns_none(self, doc, bad, caplog):
        with caplog.at_level(logging.ERROR):
            assert doc.document_id(bad) is None
        assert "must be a non-empty string or None" in caplog.text


# ===========================================================================
# Round-trip: the getters read the same values after JSON -> XML -> JSON
# ===========================================================================
class TestDocumentIdsRoundTrip:

    @pytest.mark.parametrize("fmt", ["xml", "yaml", "json"])
    def test_getters_survive_format_round_trip(self, fmt):
        ids = [{"scheme": DOI, "identifier": "10.1/a"},
               {"scheme": DOI, "identifier": "10.1/b"},
               {"identifier": "unscoped-1"}]
        reloaded = OSCAL.loads(_with_ids(ids).dumps(format=fmt))
        assert reloaded.document_ids() == ids
        assert reloaded.document_id(DOI) == "10.1/a"
        assert reloaded.document_id() == "unscoped-1"


# ===========================================================================
# add_document_id(identifier, scheme=None)
# ===========================================================================
class TestAddDocumentId:

    def test_add_with_scheme(self):
        doc = Catalog.new("Add")
        assert doc.add_document_id("10.1/a", DOI) == [{"scheme": DOI, "identifier": "10.1/a"}]

    @pytest.mark.parametrize("scheme", [None, ""])
    def test_no_or_empty_scheme_is_omitted(self, scheme):
        doc = Catalog.new("Add")
        assert doc.add_document_id("local-1", scheme) == [{"identifier": "local-1"}]

    def test_scheme_defaults_to_none(self):
        doc = Catalog.new("Add")
        assert doc.add_document_id("local-1") == [{"identifier": "local-1"}]

    def test_appends_in_order(self):
        doc = Catalog.new("Add")
        doc.add_document_id("a", DOI)
        doc.add_document_id("b", DOI)          # same scheme, different identifier: legal
        doc.add_document_id("c")
        assert [d["identifier"] for d in doc.document_ids()] == ["a", "b", "c"]
        assert doc.document_id(DOI) == "a"

    def test_result_is_valid_and_referentially_clean(self):
        doc = Catalog.new("Add")
        doc.add_document_id("a", DOI)
        doc.add_document_id("a")
        doc.validate()
        assert doc.is_valid and doc.validation_status["references"] is True

    def test_returns_detached_copy(self):
        doc = Catalog.new("Add")
        got = doc.add_document_id("a", DOI)
        got[0]["identifier"] = "tampered"
        assert doc.document_id(DOI) == "a"

    def test_mutation_restamps_and_marks_unsaved(self):
        doc = Catalog.new("Add")
        before = doc.uuid
        doc.add_document_id("a", DOI)
        assert doc.uuid != before and doc.is_unsaved

    # --- rejected input: nothing changes ---

    @pytest.mark.parametrize("identifier", ["", " lead", "trail ", " both "])
    def test_identifier_fails_string_datatype(self, identifier, caplog):
        doc = Catalog.new("Add")
        with caplog.at_level(logging.ERROR):
            assert doc.add_document_id(identifier, DOI) is None
        assert "is not a valid string" in caplog.text
        assert doc.document_ids() == []

    @pytest.mark.parametrize("scheme", ["not a uri", "doi.org", " http://www.doi.org/"])
    def test_scheme_fails_uri_datatype(self, scheme, caplog):
        doc = Catalog.new("Add")
        with caplog.at_level(logging.ERROR):
            assert doc.add_document_id("a", scheme) is None
        assert "is not a valid uri" in caplog.text
        assert doc.document_ids() == []

    @pytest.mark.parametrize("identifier", [None, 5, ["a"]])
    def test_identifier_wrong_type(self, identifier):
        assert Catalog.new("Add").add_document_id(identifier) is None

    @pytest.mark.parametrize("scheme", [5, ["x"], {"s": 1}])
    def test_scheme_wrong_type(self, scheme):
        assert Catalog.new("Add").add_document_id("a", scheme) is None

    @pytest.mark.parametrize("scheme", [DOI, None])
    def test_duplicate_pair_rejected(self, scheme, caplog):
        doc = Catalog.new("Add")
        doc.add_document_id("a", scheme)
        with caplog.at_level(logging.ERROR):
            assert doc.add_document_id("a", scheme) is None
        assert "already exists" in caplog.text
        assert len(doc.document_ids()) == 1

    def test_empty_scheme_duplicates_unscoped(self):
        doc = Catalog.new("Add")
        doc.add_document_id("a")
        assert doc.add_document_id("a", "") is None

    def test_read_only_content_rejected(self):
        doc = Catalog.new("Add")
        doc.is_read_only = True
        assert doc.add_document_id("a", DOI) is None

    @pytest.mark.parametrize("fmt", ["xml", "yaml", "json"])
    def test_added_ids_round_trip(self, fmt):
        doc = Catalog.new("Add")
        doc.add_document_id("a", DOI)
        doc.add_document_id("u")
        reloaded = OSCAL.loads(doc.dumps(format=fmt))
        assert reloaded.document_ids() == doc.document_ids()

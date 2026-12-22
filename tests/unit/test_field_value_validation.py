"""
Validation of a FIELD's own value (the JSON value key) and of field shape.

A metaschema field always has a value. In JSON, a field that declares flags is an object
whose value sits under its ``json-value-key`` (``document-id`` → ``identifier``,
``telephone-number`` → ``number``); a field without flags is a bare scalar. Previously
the validator never looked at the value key, so a missing/empty/padded value — or a
flagged field given as a bare string — passed ``is_valid``.
"""
import json

import pytest

from oscal import OSCAL, Catalog, SSP

DOI = "http://www.doi.org/"
PARTY = {"uuid": "11111111-2222-4333-8444-555555555555", "type": "organization", "name": "Org"}


def _catalog_with_metadata(**overrides):
    doc = json.loads(json.dumps(Catalog.new("Field Values")._dict))
    doc["catalog"]["metadata"].update(overrides)
    return OSCAL.loads(json.dumps(doc))


def _errors(doc):
    return [(e["error-type"], e.get("field")) for e in doc.validation_errors]


# ===========================================================================
# json-value-key presence + datatype
# ===========================================================================
class TestValueKey:

    @pytest.mark.parametrize("ids", [
        [{"scheme": DOI, "identifier": "10.1/a"}],
        [{"identifier": "unscoped"}],
        [{"identifier": "a"}, {"scheme": DOI, "identifier": "a"}],
    ])
    def test_valid_document_ids(self, ids):
        doc = _catalog_with_metadata(**{"document-ids": ids})
        assert doc.is_valid and _errors(doc) == []

    def test_missing_identifier_is_missing_required(self):
        doc = _catalog_with_metadata(**{"document-ids": [{"scheme": DOI}]})
        assert ("missing-required", "identifier") in _errors(doc)
        assert doc.is_valid is False
        assert doc.is_minimally_valid is False          # structural → blocks imports

    @pytest.mark.parametrize("bad", ["", " leading", "trailing ", " both "])
    def test_identifier_must_satisfy_string_datatype(self, bad):
        doc = _catalog_with_metadata(**{"document-ids": [{"identifier": bad}]})
        assert ("invalid-type", "identifier") in _errors(doc)
        assert doc.is_valid is False
        assert doc.is_minimally_valid is True           # value-quality, not structural

    @pytest.mark.parametrize("val", [["x"], {"x": 1}])
    def test_non_scalar_identifier_is_invalid_structure(self, val):
        doc = _catalog_with_metadata(**{"document-ids": [{"identifier": val}]})
        assert ("invalid-structure", "identifier") in _errors(doc)

    def test_missing_telephone_number(self):
        party = dict(PARTY, **{"telephone-numbers": [{"type": "office"}]})
        doc = _catalog_with_metadata(parties=[party])
        assert ("missing-required", "number") in _errors(doc)

    def test_telephone_number_present_is_clean(self):
        party = dict(PARTY, **{"telephone-numbers": [{"number": "8775550100"}]})
        assert _catalog_with_metadata(parties=[party]).is_valid


# ===========================================================================
# shape: flagged field as bare scalar / flagless field as object
# ===========================================================================
class TestFieldShape:

    def test_document_id_bare_string(self):
        doc = _catalog_with_metadata(**{"document-ids": ["10.1/a"]})
        assert ("invalid-structure", "document-id") in _errors(doc)
        assert doc.validation_status["structure"] is False
        assert doc.is_minimally_valid is False

    def test_telephone_number_bare_string(self):
        party = dict(PARTY, **{"telephone-numbers": ["8775550100"]})
        doc = _catalog_with_metadata(parties=[party])
        assert ("invalid-structure", "telephone-number") in _errors(doc)

    def test_flagless_field_given_as_object(self):
        doc = _catalog_with_metadata(version={})
        assert ("invalid-structure", "version") in _errors(doc)

    def test_flagless_field_as_string_is_clean(self):
        assert _catalog_with_metadata(version="2.0").is_valid


# ===========================================================================
# XML -> JSON: an EMPTY flagless element converts to "" (not {})
# ===========================================================================
class TestEmptyFlaglessElementConversion:

    def test_ssp_template_empty_description_is_string(self):
        # The SSP template carries <description><p></p></description>.
        ssp = SSP.new("Empty Elements")
        sc = ssp._dict["system-security-plan"]["system-characteristics"]
        assert sc["description"] == ""

    def test_ssp_template_information_type_title_placeholder(self):
        # An empty markup-line title is invalid (NIST: ^[^\n]+$), so the template carries
        # the same "[not-specified]" placeholder it uses elsewhere.
        ssp = SSP.new("Placeholder")
        info = ssp._dict["system-security-plan"]["system-characteristics"]["system-information"]
        assert info["information-types"][0]["title"] == "[not-specified]"

    @pytest.mark.parametrize("model", ["Catalog", "Profile", "SSP", "ComponentDefinition",
                                       "AssessmentPlan", "AssessmentResults", "POAM",
                                       "Mapping"])
    def test_every_model_template_is_valid(self, model):
        import oscal
        assert getattr(oscal, model).new("T").is_valid

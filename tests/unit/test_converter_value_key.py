"""
Regression tests: XML -> JSON binding of FIELDS that carry a ``json-value-key``.

A field that DECLARES flags (``document-id``, ``telephone-number``, ...) is always the
object form ``{<json-value-key>: value, ...flags}`` in OSCAL JSON — even when none of its
flags is present on a given instance. Previously such an instance collapsed to a bare
string on JSON -> XML -> JSON. Fields that declare no flags (``title``, ``remarks``)
must still come back as plain scalars.
"""
import json

import pytest

from oscal import OSCAL, Catalog


def _round_trip_metadata(**metadata_overrides):
    base = Catalog.new("Value Key")
    doc = json.loads(json.dumps(base._dict))
    doc["catalog"]["metadata"].update(metadata_overrides)
    xml = OSCAL.loads(json.dumps(doc)).dumps(format="xml")
    return OSCAL.loads(xml)._dict["catalog"]["metadata"]


class TestFlaggedFieldKeepsObjectForm:

    @pytest.mark.parametrize("ids", [
        [{"identifier": "unscoped"}],
        [{"scheme": "http://www.doi.org/", "identifier": "10.1/a"}, {"identifier": "u"}],
        [{"identifier": "u1"}, {"identifier": "u2"}],
    ])
    def test_document_id_without_scheme(self, ids):
        assert _round_trip_metadata(**{"document-ids": ids})["document-ids"] == ids

    def test_telephone_number_without_type(self):
        party = {"uuid": "11111111-2222-4333-8444-555555555555", "type": "organization",
                 "name": "Org", "telephone-numbers": [{"number": "8775550100"},
                                                      {"type": "office", "number": "1"}]}
        md = _round_trip_metadata(parties=[party])
        assert md["parties"][0]["telephone-numbers"] == party["telephone-numbers"]

    def test_round_trip_result_is_valid(self):
        base = Catalog.new("Value Key")
        doc = json.loads(json.dumps(base._dict))
        doc["catalog"]["metadata"]["document-ids"] = [{"identifier": "u"}]
        reloaded = OSCAL.loads(OSCAL.loads(json.dumps(doc)).dumps(format="xml"))
        assert reloaded.is_valid


class TestFlaglessFieldStaysScalar:

    def test_title_and_remarks_stay_strings(self):
        md = _round_trip_metadata(title="Plain Title", remarks="Some remarks.")
        assert md["title"] == "Plain Title"
        assert md["remarks"] == "Some remarks."

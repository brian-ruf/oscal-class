"""
Datatype enforcement on every scalar the validator reaches (commit B of the document-ids
work: "no silent skip" applied to datatype checks).

Rules pinned here:
  * each item of a plain-value list (``party-uuids``, ``email-addresses``, ``addr-lines``,
    ``role-ids``, ``urls``…) is checked against the field's datatype, like a single value;
  * the empty string is checked like any other value — no OSCAL string datatype accepts it,
    and ``markup-line`` (NIST ``^[^\\n]+$``) does not either; ``markup-multiline`` does;
  * the JSON type is enforced from the datatype's base type (string / integer / number /
    boolean), with ``non-negative-integer`` >= 0 and ``positive-integer`` >= 1;
  * an assembly or flagged field given as a scalar, a flag given as an object or array,
    and a plain-value list item given as a nested array are ``invalid-structure``;
  * a datatype check that cannot run (unknown datatype, uncompilable pattern) logs an
    application warning instead of passing silently.
"""
import json
import logging

import pytest

from oscal import OSCAL, Catalog, Profile, SSP
from oscal import oscal_content
from oscal.oscal_content import _check_datatype, _apply_matches

P1 = "11111111-2222-4333-8444-555555555555"
ACTION_UUID = "33333333-2222-4333-8444-555555555555"


def _reload(doc_dict):
    return OSCAL.loads(json.dumps(doc_dict))


def _catalog(**metadata):
    doc = json.loads(json.dumps(Catalog.new("Datatypes")._dict))
    doc["catalog"]["metadata"].update(metadata)
    return _reload(doc)


def _party(**extra):
    return dict({"uuid": P1, "type": "organization", "name": "Org"}, **extra)


def _errors(doc):
    return [(e["error-type"], e.get("field"), e.get("value")) for e in doc.validation_errors]


def _action(party_uuids):
    return {"roles": [{"id": "owner", "title": "Owner"}],
            "parties": [_party()],
            "actions": [{"uuid": ACTION_UUID, "type": "approval",
                         "system": "http://csrc.nist.gov/ns/oscal",
                         "responsible-parties": [{"role-id": "owner",
                                                  "party-uuids": party_uuids}]}]}


# ===========================================================================
# Item 3: every item of a plain-value list is type-checked
# ===========================================================================
class TestPlainValueListItems:

    def test_valid_lists_are_clean(self):
        doc = _catalog(parties=[_party(**{
            "email-addresses": ["a@example.gov", "b@example.gov"],
            "addresses": [{"addr-lines": ["1 Main St", "Suite 2"], "city": "X"}]})])
        assert doc.is_valid and _errors(doc) == []

    def test_each_party_uuid_item_checked(self):
        doc = _catalog(**_action([P1, "not-a-uuid"]))
        assert ("invalid-type", "party-uuid", "not-a-uuid") in _errors(doc)
        assert doc.is_valid is False

    def test_bad_email_item(self):
        # The datatype was looked up under a misspelled key, so emails were never checked.
        doc = _catalog(parties=[_party(**{"email-addresses": ["ok@example.gov", "nope"]})])
        assert ("invalid-type", "email-address", "nope") in _errors(doc)

    @pytest.mark.parametrize("line", ["", " padded", "padded "])
    def test_addr_line_item_string_datatype(self, line):
        doc = _catalog(parties=[_party(addresses=[{"addr-lines": ["1 Main St", line]}])])
        assert ("invalid-type", "addr-line", line) in _errors(doc)

    def test_role_ids_item_token(self):
        ssp = json.loads(json.dumps(SSP.new("Roles")._dict))
        ssp["system-security-plan"]["system-implementation"]["users"][0]["role-ids"] = \
            ["system-owner", "has space"]
        assert ("invalid-type", "role-id", "has space") in _errors(_reload(ssp))

    def test_error_location_names_the_item(self):
        doc = _catalog(parties=[_party(**{"email-addresses": ["ok@example.gov", "nope"]})])
        err = next(e for e in doc.validation_errors if e["value"] == "nope")
        assert err["location"].endswith("/email-addresses[1]")

    def test_non_string_item_is_invalid_type(self):
        doc = _catalog(**_action([P1, 42]))
        err = next(e for e in doc.validation_errors if e["value"] == 42)
        assert err["error-type"] == "invalid-type"
        assert err["expected"]["json-type"] == "string"
        assert err["expected"]["actual-json-type"] == "integer"

    def test_nested_array_item_is_invalid_structure(self):
        doc = _catalog(**_action([P1, [P1]]))
        assert ("invalid-structure", "party-uuid", "array") in _errors(doc)
        assert doc.is_minimally_valid is False

    def test_uri_list_item_repaired_in_place(self):
        # location urls are uri; a backslash path is repaired like a uri flag is.
        loc = {"uuid": P1, "urls": ["https://example.gov/a\\b"]}
        doc = _catalog(locations=[loc])
        assert doc._dict["catalog"]["metadata"]["locations"][0]["urls"] == \
            ["https://example.gov/a/b"]

    def test_bad_uri_list_item(self):
        doc = _catalog(locations=[{"uuid": P1, "urls": ["https://ok.gov/", "not a uri"]}])
        # repaired spaces still leave a relative value, which is not a uri
        assert ("invalid-type", "url", "not%20a%20uri") in _errors(doc)

    @pytest.mark.parametrize("fmt", ["xml", "yaml", "json"])
    def test_list_items_round_trip_and_stay_valid(self, fmt):
        doc = _catalog(parties=[_party(**{
            "email-addresses": ["a@example.gov"],
            "addresses": [{"addr-lines": ["1 Main St", "Suite 2"]}]})])
        reloaded = OSCAL.loads(doc.dumps(format=fmt))
        party = reloaded._dict["catalog"]["metadata"]["parties"][0]
        assert party["email-addresses"] == ["a@example.gov"]
        assert party["addresses"][0]["addr-lines"] == ["1 Main St", "Suite 2"]
        assert reloaded.is_valid


# ===========================================================================
# Item 4: the empty string is no longer skipped
# ===========================================================================
class TestEmptyStringChecked:

    def test_empty_flag(self):
        doc = _catalog(roles=[{"id": "", "title": "Empty id"}])
        assert ("invalid-type", "@id", "") in _errors(doc)

    def test_empty_prop_value(self):
        doc = _catalog(props=[{"name": "keywords", "value": ""}])
        assert ("invalid-type", "@value", "") in _errors(doc)

    def test_empty_single_field(self):
        assert ("invalid-type", "version", "") in _errors(_catalog(version=""))

    def test_empty_markup_line_title(self):
        assert ("invalid-type", "title", "") in _errors(_catalog(title=""))

    def test_multiline_markup_line_title(self):
        assert ("invalid-type", "title", "a\nb") in _errors(_catalog(title="a\nb"))

    def test_empty_markup_multiline_is_allowed(self):
        assert _catalog(remarks="").is_valid

    def test_empty_value_is_not_structural(self):
        doc = _catalog(version="")
        assert doc.is_valid is False and doc.is_minimally_valid is True


# ===========================================================================
# JSON types from the datatype's base type
# ===========================================================================
def _ssp_with_ports(**port_range):
    ssp = json.loads(json.dumps(SSP.new("Ports")._dict))
    comp = ssp["system-security-plan"]["system-implementation"]["components"][0]
    comp["protocols"] = [{"name": "https", "port-ranges": [port_range]}]
    return _reload(ssp)


class TestJsonTypes:

    def test_non_negative_integer_flags_valid(self):
        assert _ssp_with_ports(start=0, end=443, transport="TCP").is_valid

    @pytest.mark.parametrize("start, actual", [("443", "string"), (4.5, "number"),
                                               (True, "boolean")])
    def test_non_negative_integer_wrong_json_type(self, start, actual):
        doc = _ssp_with_ports(start=start, end=443, transport="TCP")
        err = next(e for e in doc.validation_errors if e["field"] == "@start")
        assert err["error-type"] == "invalid-type"
        assert err["expected"]["actual-json-type"] == actual

    def test_non_negative_integer_minimum(self):
        doc = _ssp_with_ports(start=-1, end=443, transport="TCP")
        err = next(e for e in doc.validation_errors if e["field"] == "@start")
        assert err["expected"]["minimum"] == 0

    @pytest.mark.parametrize("fmt", ["xml", "yaml", "json"])
    def test_integers_round_trip_as_integers(self, fmt):
        doc = _ssp_with_ports(start=80, end=443, transport="TCP")
        reloaded = OSCAL.loads(doc.dumps(format=fmt))
        comp = reloaded._dict["system-security-plan"]["system-implementation"]["components"][0]
        assert comp["protocols"][0]["port-ranges"][0] == {"start": 80, "end": 443,
                                                           "transport": "TCP"}
        assert reloaded.is_valid

    def test_boolean_field(self):
        assert Profile.new("Bool").is_valid                       # merge.as-is = true
        prof = json.loads(json.dumps(Profile.new("Bool")._dict))
        prof["profile"]["merge"]["as-is"] = "true"
        assert ("invalid-type", "as-is", "true") in _errors(_reload(prof))

    def test_flag_given_as_object_is_invalid_structure(self):
        doc = _catalog(roles=[{"id": {"x": 1}, "title": "Obj id"}])
        assert ("invalid-structure", "@id", "object") in _errors(doc)

    def test_assembly_given_as_scalar_is_invalid_structure(self):
        cat = json.loads(json.dumps(Catalog.new("Scalar")._dict))
        cat["catalog"]["back-matter"] = "nope"
        assert ("invalid-structure", "back-matter", "nope") in _errors(_reload(cat))

    def test_assembly_list_item_given_as_scalar_is_invalid_structure(self):
        doc = _catalog(roles=["owner"])
        assert ("invalid-structure", "role", "owner") in _errors(doc)


# ===========================================================================
# _check_datatype / _apply_matches directly
# ===========================================================================
class TestCheckDatatype:

    @pytest.mark.parametrize("value, datatype", [
        ("x", "string"), ("a@b", "email-address"), ("Title", "markup-line"),
        ("", "markup-multiline"), (0, "non-negative-integer"), (1, "positive-integer"),
        (-3, "integer"), (1.5, "decimal"), (2, "decimal"), (False, "boolean"),
    ])
    def test_accepts(self, value, datatype):
        assert _check_datatype(value, datatype, "/x", "f") is None

    @pytest.mark.parametrize("value, datatype", [
        ("", "string"), ("", "token"), ("", "uuid"), ("", "uri"), ("", "markup-line"),
        ("", "date-time-with-timezone"), ("", "email-address"),
        (0, "positive-integer"), (-1, "non-negative-integer"), (True, "integer"),
        ("1", "integer"), ("1.5", "decimal"), (True, "decimal"), ("true", "boolean"),
        (1, "boolean"), (5, "string"), (None, "string"),
    ])
    def test_rejects(self, value, datatype):
        err = _check_datatype(value, datatype, "/x", "f", "id-1")
        assert err["error-type"] == "invalid-type"
        assert err["identifier"] == "id-1" and err["value"] == value

    def test_unknown_datatype_warns_once(self, caplog):
        oscal_content._CHECK_WARNED.discard(("datatype-unknown", "no-such-type"))
        with caplog.at_level(logging.WARNING):
            assert _check_datatype("x", "no-such-type", "/x", "f") is None
            assert _check_datatype("y", "no-such-type", "/x", "f") is None
        assert caplog.text.count("'no-such-type' is not a known OSCAL datatype") == 1

    def test_uncompilable_matches_regex_warns(self, caplog):
        oscal_content._CHECK_WARNED.discard(("matches-regex", "[z-a]"))
        with caplog.at_level(logging.WARNING):
            assert _apply_matches("x", "[z-a]", None, "/x", "f", None) is None
        assert "does not compile" in caplog.text

    def test_matches_evaluates_empty_string(self):
        err = _apply_matches("", r"[A-Z]+", None, "/x", "f", None)
        assert err["error-type"] == "matches"

    def test_matches_regex_on_boolean_uses_lexical_form(self):
        assert _apply_matches(True, r"true|false", None, "/x", "f", None) is None
        assert _apply_matches(5, r"[0-9]+", None, "/x", "f", None) is None

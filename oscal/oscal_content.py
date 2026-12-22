"""
oscal_content — OSCAL base class and shared content operations.

Defines the ``OSCAL`` base class used by all eight model classes for creating,
loading, manipulating, validating, and format-converting OSCAL content. All
published OSCAL versions, formats, and models can be validated and converted;
newly published versions can be "learned" by updating the OSCAL Support
database. This module also drives import resolution and Metapath/JSON query
support, and defines the library exception hierarchy (``OSCALError`` and its
subclasses, e.g. ``UnsupportedModelOperation``).

Two supporting modules are imported and re-exported here so existing
``from .oscal_content import ...`` call sites keep working:

* ``oscal_helpers`` — model-agnostic dict/markup helpers (props/links, UUID
  generation/validation, id lookups, depth-limited safe copies).
* ``oscal_source`` — source acquisition and reference/import resolution
  (``OscalRef``, ``load_content``/``load_source``, ``classify_source``, href
  resolution, and the ``ImportState``/``ImportFailureCode``/``ImportLoadError``/
  ``ImportFailure`` types).

See https://github.com/brian-ruf/oscal-class for more details.

Module constants:
    INDENT (int): Number of spaces used for indentation in pretty-printed output.
    OSCAL_DEFAULT_XML_NAMESPACE (str): The NIST OSCAL XML namespace URI
        (re-exported from ``oscal_support``).
    OSCAL_FORMATS (list): Supported serialization formats
        (re-exported from ``oscal_support``).
    OSCAL_DATATYPES (dict): OSCAL Metaschema data type definitions
        (re-exported from ``oscal_datatypes``).
"""
from __future__         import annotations
import os
import re
import json
import copy
import base64
import hashlib
import contextvars
from contextlib         import contextmanager
import yaml
import logging
from typing             import Optional, Any, Literal, Protocol, runtime_checkable
from dataclasses        import dataclass
from datetime           import datetime
from functools          import wraps
from enum               import Enum, IntEnum
from urllib.parse       import urlparse
from xml.etree          import ElementTree

from .helpers.data    import detect_data_format, safe_load, safe_load_xml, xpath_atomic
from .helpers.lfs     import getfile, chkdir, putfile, normalize_content
from .oscal_support     import get_support, OSCAL_DEFAULT_XML_NAMESPACE, OSCAL_FORMATS
from .oscal_datatypes   import oscal_date_time_with_timezone, OSCAL_DATATYPES, normalize_uri_reference
from .metaschema_parser import _parse_matches_target, _extract_oscal_namespace_condition
from .oscal_registry    import get_registry
from .oscal_cache       import CacheDirective, CACHE_NEVER
from .oscal_converter   import (
    OSCALConverter, _markup_to_md, OSCALPath, native_path,
)
# Model-agnostic dict/markup helpers live in oscal_helpers; imported (and thereby
# re-exported) here so existing ``from .oscal_content import ...`` call sites in
# the model modules keep working after the extraction.
from .oscal_helpers     import (  # noqa: F401  (re-exported for callers)
    new_uuid, _is_valid_uuid, prune_tree_copy, _collect_ids, _find_part_by_id,
    _find_model_element, append_props, append_prop, get_props, append_links,
    append_link, oscal_markdown_to_html_tree, _format_table_helper,
    MEDIA_TYPES, _infer_media_type,
)
# Source acquisition and reference/import-resolution machinery lives in
# oscal_source; imported (and thereby re-exported) here so existing
# ``from .oscal_content import load_content`` (etc.) call sites in the model
# modules, workspace, and tests keep working after the extraction.
from .oscal_source      import (  # noqa: F401  (re-exported for callers)
    OscalRef, _normalize_refs, ImportState, ImportFailureCode, ImportLoadError,
    ImportFailure, load_content, load_source, load_source_bytes, classify_source,
    _resolve_href, _canonicalize_ref, _oscal_format_variants, _find_import_candidates,
    _pick_import_target, _remove_import_from_dict, _hrefs_from_dict_spec,
    _backmatter_resource, _resource_info_from_element,
)
from .oscal_resequence  import resequence_oscal
from .oscal_references   import (  # noqa: F401  (re-exported for callers)
    evaluate_library_reference_rules, library_reference_rules,
    evaluate_global_identifier_uniqueness,
)

logger = logging.getLogger(__name__)

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Constants
INDENT = 2 # Number of spaces to use for indentation in pretty-printed output
# OSCAL Default Namespace for XML processing
_NSMAP = {"": OSCAL_DEFAULT_XML_NAMESPACE} # XML namespace map

# Maps each OSCAL model to the XPath locations and attribute names that carry
# references to other OSCAL documents.  Tuple: (element_xpath, attribute_name).
_IMPORT_PATTERNS: dict[str, list[tuple[str, str]]] = {
    "profile": [
        ("/*/import",                                    "href"),
    ],
    "component-definition": [
        ("/*/import-component-definition",               "href"),
        ("/*/component/control-implementation",          "source"),
        ("/*/capability/control-implementation",         "source"),
    ],
    "system-security-plan": [
        ("/*/import-profile",                            "href"),
    ],
    "assessment-plan": [
        ("/*/import-ssp",                                "href"),
    ],
    "plan-of-action-and-milestones": [
        ("/*/import-ssp",                                "href"),
    ],
    "assessment-results": [
        ("/*/import-ap",                                 "href"),
    ],
    "mapping-collection": [
        ("/*/mapping/source",                            "href"),
        ("/*/mapping/target",                            "href"),
    ],
}

# JSON/YAML import patterns.  Each spec is a dict with:
#   path   : key in the model root object that holds the collection
#   key    : key within each item that holds the href value
#   single : True when the path is a single object, not a list (e.g. import-profile)
#   each   : intermediate collection key for two-level nesting (cDef components)
#   subkey : intermediate object key one level inside each item (mapping source/target)
_IMPORT_PATTERNS_DICT: dict[str, list[dict]] = {
    "profile": [
        {"path": "imports",                          "key": "href"},
    ],
    "component-definition": [
        {"path": "import-component-definitions",     "key": "href"},
        {"path": "components",   "each": "control-implementations", "key": "source"},
        {"path": "capabilities", "each": "control-implementations", "key": "source"},
    ],
    "system-security-plan": [
        {"path": "import-profile",           "key": "href", "single": True},
    ],
    "assessment-plan": [
        {"path": "import-ssp",               "key": "href", "single": True},
    ],
    "plan-of-action-and-milestones": [
        {"path": "import-ssp",               "key": "href", "single": True},
    ],
    "assessment-results": [
        {"path": "import-ap",                "key": "href", "single": True},
    ],
    "mapping-collection": [
        {"path": "mappings", "subkey": "source-resource", "key": "href"},
        {"path": "mappings", "subkey": "target-resource", "key": "href"},
    ],
}

# Per-model spec for the *primary document import* — the single first-level import
# location that add_import/remove_import operate on. Distinct from _IMPORT_PATTERNS_DICT
# (which enumerates every OSCAL-document reference for resolution): this table describes
# only the top-level import statement(s) and their cardinality.
#   path    : model-root key holding the import(s); None ⇒ the model has no top-level import
#   single  : True when the path is a single object (import-profile/-ssp/-ap), else a list
#   href    : key within an import entry that carries the href
#   min/max : allowed cardinality of the import; max None ⇒ unbounded
# Cardinality rule: when min == max the count is fixed and both add and remove are
# invalid (catalog 0/0, mapping-collection 0/0, SSP/AP/AR 1/1); such imports are set via
# the retry_import modify path. Otherwise add is allowed while count < max and remove
# while count > min (counting only imports with a non-empty, non-"#" href).
# ``allowed_imports`` is the set of OSCAL models a first-level import added/updated via
# add_import/update_import may reference; the add/update type gate rejects anything else
# (see _reject_import_type). Models with no addable imports (catalog, mapping-collection —
# path None) carry an empty set. cDef's set is only {component-definition}: the catalog/
# profile objects that appear in a cDef's *import tree* come from control-implementation
# @source references (a separate, future add/update mechanism), never via
# import-component-definition. resolve_imports still discovers the full tree regardless.
_IMPORT_SPEC: dict[str, dict] = {
    "catalog":                       {"path": None,                           "single": False, "href": "href", "min": 0, "max": 0,    "allowed_imports": set()},
    "profile":                       {"path": "imports",                      "single": False, "href": "href", "min": 1, "max": None, "allowed_imports": {"catalog", "profile"}},
    "component-definition":          {"path": "import-component-definitions", "single": False, "href": "href", "min": 0, "max": None, "allowed_imports": {"component-definition"}},
    "system-security-plan":          {"path": "import-profile",               "single": True,  "href": "href", "min": 1, "max": 1,    "allowed_imports": {"catalog", "profile"}},
    "assessment-plan":               {"path": "import-ssp",                   "single": True,  "href": "href", "min": 1, "max": 1,    "allowed_imports": {"system-security-plan"}},
    "assessment-results":            {"path": "import-ap",                    "single": True,  "href": "href", "min": 1, "max": 1,    "allowed_imports": {"assessment-plan"}},
    "plan-of-action-and-milestones": {"path": "import-ssp",                   "single": True,  "href": "href", "min": 0, "max": 1,    "allowed_imports": {"system-security-plan"}},
    "mapping-collection":            {"path": None,                           "single": False, "href": "href", "min": 0, "max": 0,    "allowed_imports": set()},
}

# Conditional origin states — not progressive; freshness is time-based and computed on demand.
class OriginState(Enum):
    """Origin/freshness state of a document's source (not progressive).

    Freshness is time-based and computed on demand rather than stored.

    Members:
        LOCAL (str): "local" — local file system source; always accessible.
        REMOTE_UNCACHED (str): "remote-uncached" — remote source with no local cache copy.
        REMOTE_FRESH (str): "remote-fresh" — remote source cached and within its TTL.
        REMOTE_STALE (str): "remote-stale" — remote source cached but past its TTL.
    """
    LOCAL           = "local"           # Local file system — always accessible
    REMOTE_UNCACHED = "remote-uncached" # Remote content, no local cache copy
    REMOTE_FRESH    = "remote-fresh"    # Remote content, cached and within TTL
    REMOTE_STALE    = "remote-stale"    # Remote content, cached but TTL exceeded


# How the content's declared OSCAL version was resolved against available support
# (not progressive; a qualifier on the validation/conversion path).
class VersionSupport(Enum):
    """Whether the content's declared OSCAL version was supported as-is.

    Set during initial validation once the model/version are identified. A
    ``CLOSEST_MATCH`` or ``UNSUPPORTED`` result means the requested version was not
    available locally and could not be acquired from the bundled database or NIST.

    Members:
        EXACT (str): "exact" — the declared OSCAL version's support was available (or
            was successfully acquired); validation/conversion used that exact version.
        CLOSEST_MATCH (str): "closest-match" — the declared version was unavailable;
            the closest available version within the same OSCAL major was substituted.
            ``requested_oscal_version`` and ``resolved_oscal_version`` differ.
        UNSUPPORTED (str): "unsupported" — the declared version/model could not be
            supported at all; the document cannot advance past ``ACQUIRED``.
    """
    EXACT         = "exact"
    CLOSEST_MATCH = "closest-match"
    UNSUPPORTED   = "unsupported"


_CHECK_WARNED: set = set()   # keys of "check cannot run" warnings already logged


def _warn_check_once(key: tuple, message: str) -> None:
    """Application warning, once per *key*: a validation check cannot do its job."""
    if key not in _CHECK_WARNED:
        _CHECK_WARNED.add(key)
        logger.warning(message)


def _json_type_name(value: Any) -> str:
    """The JSON type name of a Python value (bool before int: bool subclasses int)."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    return "array" if isinstance(value, list) else "object"


def _check_datatype(value: Any, datatype: str, location: str, field: str,
                    identifier: str | None = None) -> dict | None:
    """Validate a scalar *value* against an OSCAL *datatype*, as the NIST JSON schema does.

    Two checks, both producing ``invalid-type``:

    * **JSON type** from the datatype's ``base-type`` — ``string`` types need a JSON string,
      ``integer`` an integer (``non-negative-integer`` >= 0, ``positive-integer`` >= 1),
      ``number`` an integer or float, ``boolean`` a boolean.
    * **pattern** — a string value must fully match the ``json-pattern``. The empty string
      is checked like any other value (no OSCAL pattern accepts it); a type without a
      pattern (``markup-multiline``, ``uri-reference``'s format-only) accepts any string.

    Returns the error dict, or ``None`` when the value is acceptable. A datatype that is
    unknown, or whose pattern does not compile, cannot be checked: that is logged as an
    application warning (once per datatype) rather than skipped silently.
    ``identifier`` is the id/uuid of the nearest enclosing identifiable object.
    """
    type_info = OSCAL_DATATYPES.get(datatype)
    if not type_info:
        _warn_check_once(("datatype-unknown", datatype),
                         f"Datatype '{datatype}' is not a known OSCAL datatype; "
                         f"values of this type are not checked.")
        return None

    def _err(expected_extra: dict) -> dict:
        return {
            "error-type": "invalid-type",
            "location":   location,
            "identifier": identifier,
            "field":      field,
            "value":      value,
            "expected": {
                "type":        datatype,
                **expected_extra,
                "description": type_info.get("documentation", ""),
            },
        }

    base = type_info.get("base-type", "string")
    actual = _json_type_name(value)
    accepted = {"string": {"string"}, "integer": {"integer"},
                "number": {"integer", "number"}, "boolean": {"boolean"}}.get(base, {base})
    if actual not in accepted:
        return _err({"json-type": base, "actual-json-type": actual})

    if base == "integer":
        minimum = {"non-negative-integer": 0, "positive-integer": 1}.get(datatype)
        if minimum is not None and value < minimum:
            return _err({"json-type": base, "minimum": minimum})
        return None
    if base != "string":
        return None   # number / boolean: the JSON type is the whole check

    pattern = type_info.get("json-pattern", "")
    if not pattern:
        return None
    try:
        if re.fullmatch(pattern, value) is None:
            return _err({"pattern": pattern})
    except re.error as exc:
        _warn_check_once(("datatype-pattern", datatype),
                         f"Datatype '{datatype}' json-pattern does not compile ({exc}); "
                         f"values of this type are not checked.")
    return None


_OSCAL_NS = "http://csrc.nist.gov/ns/oscal" # OSCAL default namespace for props, parts and any other `ns` qualified elements.


# Validation error types that, on their own, do NOT block import resolution. When a
# document is not strictly valid but *every* validation error is of a type in this
# allow-list, imports are still resolved (import_list is populated) — the document's
# structure is navigable, so its references can be followed. Structural error types
# (missing-required, cardinality, choice) are intentionally excluded: they can leave the
# tree ambiguous or incomplete, so they still block. See docs/VALIDATION.md and the
# ``oscal_import_nonblocking_errors`` memory note. Tune via ``OSCAL.import_nonblocking_error_types``.
IMPORT_NONBLOCKING_ERROR_TYPES: frozenset = frozenset(
    {"allowed-values", "invalid-type", "matches", "has-cardinality", "constraint-violation",
     "unresolved-reference", "duplicate-key", "unevaluable-key"})


# Ordering (most-actionable first) used to roll several per-attempt ``ImportFailureCode``s up
# into a single per-item / per-entry ``outcome`` — the one most useful when prompting the user
# for an alternative source. Auth comes first (supply credentials / a different source), then a
# reachable-but-invalid document (actionable: we have content + the reason), then "not found"
# (supply the correct location), then empty, then transport (maybe transient), then scheme and
# duplicate. Codes absent from this list rank last, in enum order.
_IMPORT_CODE_PRECEDENCE: tuple = (
    ImportFailureCode.REMOTE_AUTH_REQUIRED,
    ImportFailureCode.CONTENT_INVALID,
    ImportFailureCode.RESOURCE_NO_VIABLE_CONTENT,
    ImportFailureCode.BAD_REFERENCE,
    ImportFailureCode.FRAGMENT_INVALID_UUID,
    ImportFailureCode.REMOTE_NOT_FOUND,
    ImportFailureCode.LOCAL_NOT_FOUND,
    ImportFailureCode.RESOURCE_NOT_FOUND,
    ImportFailureCode.CONTENT_EMPTY,
    ImportFailureCode.REMOTE_UNREACHABLE,
    ImportFailureCode.REMOTE_UNSUPPORTED,
    ImportFailureCode.ALREADY_IMPORTED,
)


def _most_actionable_code(codes: "list[ImportFailureCode]") -> "ImportFailureCode | None":
    """Pick the most-actionable ``ImportFailureCode`` from *codes* per ``_IMPORT_CODE_PRECEDENCE``.

    Returns None for an empty list. Codes not in the precedence table rank after those that are.
    """
    present = [c for c in codes if c is not None]
    if not present:
        return None
    rank = {c: i for i, c in enumerate(_IMPORT_CODE_PRECEDENCE)}
    return min(present, key=lambda c: rank.get(c, len(_IMPORT_CODE_PRECEDENCE)))


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Link / back-matter-resource content acquisition
# ---------------------------------------------------------------------------
# OSCAL ``hash/@algorithm`` values mapped to the hashlib constructor that verifies them.
# A hash whose algorithm is absent from this map is treated as unsupported (never a silent
# pass). Covers the SHA-2 and SHA-3 families the OSCAL metaschema enumerates.
_HASH_ALGORITHMS: dict = {
    "SHA-224": hashlib.sha224, "SHA-256": hashlib.sha256,
    "SHA-384": hashlib.sha384, "SHA-512": hashlib.sha512,
    "SHA3-224": hashlib.sha3_224, "SHA3-256": hashlib.sha3_256,
    "SHA3-384": hashlib.sha3_384, "SHA3-512": hashlib.sha3_512,
}

# ``integrity-verification-status`` values on an acquisition result. Non-gating: a failed or
# absent check never blocks content delivery, it only reports.
INTEGRITY_VALID                  = "valid"                    # a supported hash matched
INTEGRITY_NOT_VALID              = "not-valid"                # a supported hash mismatched
INTEGRITY_NO_SUPPORTED_ALGORITHMS = "no-supported-algorithms"  # hashes present, none supported
INTEGRITY_NO_HASH                = "no-hash"                   # no hash to check (incl. base64)
INTEGRITY_NOT_APPLICABLE         = "not-applicable"            # nothing acquired (failure)


def _media_type_tokens(media_type: "str | None") -> "list[str] | None":
    """Parse the ``media_type`` acquisition argument into a list of lowercased patterns.

    Returns None when no *constraint* is expressed: the argument is empty, or any token is a
    total wildcard (``*`` or ``*/*``) — a total wildcard means "no preference", so it must
    behave exactly like omitting the argument (never a preference for typed sources). Otherwise
    returns the comma-separated patterns (whitespace-trimmed, lowercased, empties dropped).
    """
    if not media_type:
        return None
    tokens = [t.strip().lower() for t in media_type.split(",")]
    tokens = [t for t in tokens if t]
    if not tokens or any(t in ("*", "*/*") for t in tokens):
        return None
    return tokens


def _media_type_matches(tokens: "list[str] | None", candidate: "str | None") -> bool:
    """True when *candidate*'s media type satisfies any pattern in *tokens*.

    Matching is case-insensitive on the type essence (parameters after ``;`` are ignored).
    A ``type/*`` subtype wildcard matches any candidate of that type family. ``tokens`` of
    None means "no constraint" (see :func:`_media_type_tokens`) and always matches; a
    candidate with no declared media type matches only the no-constraint case (a concrete or
    subtype-wildcard pattern requires a declared type to match against).
    """
    if tokens is None:
        return True
    if not candidate:
        return False
    essence = candidate.split(";", 1)[0].strip().lower()
    for pat in tokens:
        if pat == essence:
            return True
        if pat.endswith("/*") and essence.startswith(pat[:-1]):  # "image/*" -> prefix "image/"
            return True
    return False


def _embed_link_resources(doc: "OSCAL", obj: Any) -> Any:
    """Embed referenced back-matter resources into ``links`` anywhere within *obj*, in place.

    Walks *obj* and, for every ``links`` entry whose ``href`` is a ``#uuid`` fragment that
    resolves to a ``back-matter.resource`` (in scope, via :meth:`OSCAL.get_resource_by_uuid`
    — so an imported resource resolves too), inserts a ``resource`` key holding that resource.
    The embedded copy has its ``base64.value`` stripped (the ``base64`` element is kept as a
    *stub* — ``filename`` / ``media-type`` retained — so the caller knows embedded content
    exists and its type without carrying a potentially huge payload; the bytes are obtained
    separately via :meth:`OSCAL.link_content`).

    Fragments that do not resolve to a resource (dangling, or naming a non-resource object)
    are left untouched — no ``resource`` key is added. Mutates *obj* in place (callers pass a
    safe copy) and returns it.
    """
    if isinstance(obj, dict):
        for value in obj.values():            # recurse first; the embedded resource isn't re-walked
            _embed_link_resources(doc, value)
        links = obj.get("links")
        if isinstance(links, list):
            for link in links:
                if not isinstance(link, dict) or "resource" in link:
                    continue
                href = str(link.get("href", ""))
                if not href.startswith("#"):
                    continue
                resource = doc.get_resource_by_uuid(href[1:])
                if resource is None:
                    continue
                b64 = resource.get("base64")
                if isinstance(b64, dict):
                    b64.pop("value", None)     # keep filename/media-type stub, drop the payload
                link["resource"] = resource
    elif isinstance(obj, list):
        for item in obj:
            _embed_link_resources(doc, item)
    return obj


def _constraint_conditions_met(constraint: dict, instance: dict) -> bool:
    """Return True when all conditions on a constraint are satisfied by *instance*.

    Condition types:
      namespace   – ``@ns`` flag must be in the allowed namespace values list.
                    Absent ``@ns`` is treated as the OSCAL default namespace per spec.
      flag-equals – a flag must equal a specific value (from an ``@f='v'`` target
                    predicate).
      flag-in     – a flag must be one of a set of values (from an ``@f=('v1','v2')``
                    target predicate). An absent flag never matches, so the guarded
                    constraint does not apply — e.g. the ``vendor-name``-only allowed
                    values scoped to ``@type=('software','hardware','service')`` must not
                    fire on props that carry no such ``type`` flag.

    An absent or unrecognised condition type is treated as satisfied (fail-open).
    """
    for cond in constraint.get("conditions", []):
        ctype = cond.get("type")
        if ctype == "namespace":
            # Absent @ns defaults to the OSCAL namespace per OSCAL specification
            ns_val = instance.get("ns") or _OSCAL_NS
            allowed = cond.get("values", [])
            if ns_val not in allowed:
                return False
        elif ctype == "flag-equals":
            flag = cond.get("flag", "")
            expected = cond.get("value", "")
            if instance.get(flag) != expected:
                return False
        elif ctype == "flag-in":
            flag = cond.get("flag", "")
            if instance.get(flag) not in cond.get("values", []):
                return False
    return True


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# L2 allowed-values — union semantics (step-2 prototype, not yet wired into the walk)
#
# A single flag is frequently governed by SEVERAL allowed-values constraints: one general
# set plus context-scoped sets (e.g. a component's props accept `vendor-name` only when the
# component `@type` is software/hardware/service). The correct L2 rule is UNION over the
# in-scope constraints, not "fails any one":
#   * a constraint is in scope when its *context-gate* conditions hold against the
#     DEFINITION-context object (the node the constraint was declared on — e.g. the
#     component) AND its *target-filter* conditions hold against the matched leaf object
#     (e.g. the prop's namespace);
#   * `allow-other` is least-restrictive — if ANY in-scope constraint permits others, the
#     flag accepts anything (value-checking is short-circuited) while the value sets remain
#     in the index for later GUI use;
#   * with no in-scope constraint there is NO L2 opinion (not an error).
# Conditions are partitioned here with a prototype heuristic (flag-equals/flag-in are
# context-gates, namespace is a target-filter); Phase 0 of the build plan moves that
# partition into the index so the evaluator is fed pre-tagged conditions.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
_CONTEXT_GATE_CONDITION_TYPES = frozenset({"flag-equals", "flag-in"})


def _partition_conditions(constraint: dict) -> tuple:
    """Split a constraint's conditions into ``(context_gates, target_filters)``.

    Context-gates are predicates on the constraint's definition-node flags (they decide
    whether the constraint is in scope for the current context object). Target-filters
    (currently only ``namespace``) decide whether a matched leaf value is governed.
    """
    gates, filters = [], []
    for cond in constraint.get("conditions", []) or []:
        if cond.get("type") in _CONTEXT_GATE_CONDITION_TYPES:
            gates.append(cond)
        else:
            filters.append(cond)
    return gates, filters


def _context_gates_met(gates: list, context_obj: Any) -> bool:
    """True when every context-gate holds against ``context_obj`` (its own flags).

    An absent flag never satisfies a gate, so a context-scoped constraint simply does not
    apply to a context that lacks the gating flag (it is excluded from the union).
    """
    if not gates:
        return True
    if not isinstance(context_obj, dict):
        return False
    for g in gates:
        flag = g.get("flag", "")
        actual = context_obj.get(flag)
        if g.get("type") == "flag-equals":
            if actual is None or str(actual) != str(g.get("value", "")):
                return False
        elif g.get("type") == "flag-in":
            if actual is None or str(actual) not in {str(v) for v in g.get("values", [])}:
                return False
    return True


def _target_filters_met(filters: list, leaf_obj: Any) -> bool:
    """True when target-filters admit ``leaf_obj`` (currently only ``namespace``).

    A prop/part with no explicit ``@ns`` defaults to the OSCAL namespace, so a namespace
    filter that lists the OSCAL ns (or allows absent) admits it; a different (vendor)
    namespace is not governed by an OSCAL allowed-values set.
    """
    for f in filters:
        if f.get("type") == "namespace":
            allowed = f.get("values", [])
            ns_val = (leaf_obj or {}).get("ns") if isinstance(leaf_obj, dict) else None
            if ns_val is None:
                ns_val = _OSCAL_NS  # OSCAL default per spec
            if ns_val not in allowed:
                return False
    return True


def _resolve_flag_allowed_values(constraints: list, context_obj: Any,
                                 leaf_obj: Any = None) -> dict:
    """Resolve the union of in-scope allowed-values for one flag.

    Args:
        constraints: the allowed-values constraints governing the flag.
        context_obj: the DEFINITION-context instance (gates are evaluated against this).
        leaf_obj: the matched target instance carrying the flag (target-filters apply here);
            defaults to ``context_obj`` for self/own-flag constraints.

    Returns:
        ``{"governed": bool, "allow_other": bool, "allowed": set, "constraint_ids": list}``.
        ``governed`` is False when no allowed-values constraint is in scope (no L2 opinion).
    """
    if leaf_obj is None:
        leaf_obj = context_obj
    allowed: set = set()
    ids: list = []
    allow_other = False
    governed = False
    for con in constraints:
        if con.get("type") != "allowed-values":
            continue
        gates, filters = _partition_conditions(con)
        if not _context_gates_met(gates, context_obj):
            continue
        if not _target_filters_met(filters, leaf_obj):
            continue
        governed = True
        ids.append(con.get("id"))
        if con.get("allow-other"):
            allow_other = True
        allowed |= {v.get("value") for v in con.get("values", [])}
    return {"governed": governed, "allow_other": allow_other,
            "allowed": allowed, "constraint_ids": ids}


def _flag_value_allowed(value: Any, resolved: dict) -> bool:
    """True when ``value`` satisfies a resolved allowed-values union.

    No governing constraint ⇒ no L2 opinion (True). ``allow_other`` ⇒ least-restrictive
    shortcut (True). Otherwise the value must be in the union of in-scope value sets.
    """
    if not resolved.get("governed"):
        return True
    if resolved.get("allow_other"):
        return True
    return value in resolved.get("allowed", set())


def _self_gate_ok(gate: list, instance: dict) -> bool:
    """True when every ``(flag, [vals])`` self-gate holds against *instance*."""
    for flag, vals in gate or []:
        if str(instance.get(flag)) not in {str(v) for v in vals}:
            return False
    return True


def _matches_resolve_value(spec: dict, instance: dict, value_key: str):
    """Resolve the scalar value a ``matches`` check applies to, per its ``match-spec``.

    Returns the scalar value (any JSON scalar, including ``""``), or ``None`` when the target
    does not apply here (gate not met, flag/field absent, or a non-scalar — whose shape is
    reported by the structural walk). Only the self/own-flag L2 shapes are handled
    (child-path ``matches`` targets are deferred to L3).
    """
    def _scalar(v):
        return None if isinstance(v, (dict, list)) else v

    if not isinstance(instance, dict) and spec.get("kind") == "self":
        # a bare scalar field value with no flags
        return _scalar(instance)
    if not isinstance(instance, dict):
        return None
    kind = spec.get("kind")
    if not _self_gate_ok(spec.get("gate", []), instance):
        return None
    if kind == "flag":
        return _scalar(instance.get(spec.get("flag")))
    if kind == "self":
        return _scalar(instance.get(value_key)) if value_key else None
    return None


def _apply_matches(value: Any, regex: str | None, datatype: str | None,
                   location: str, field: str, identifier: str | None) -> dict | None:
    """Apply a ``matches`` regex and/or datatype to *value*; return an error dict or None.

    The regex must match the whole value (Metaschema ``matches`` is anchored) and is applied
    to the value's lexical form (``true``/``false`` for booleans, ``str()`` otherwise); the
    datatype reuses the shared OSCAL datatype check via :func:`_check_datatype`. The empty
    string is evaluated like any other value. An uncompilable regex is logged as an
    application warning (the rule cannot run), not skipped silently.
    """
    if value is None or isinstance(value, (dict, list)):
        return None
    if regex:
        lexical = ("true" if value else "false") if isinstance(value, bool) else str(value)
        try:
            if re.fullmatch(regex, lexical) is None:
                return {
                    "error-type": "matches",
                    "location":   location,
                    "identifier": identifier,
                    "field":      field,
                    "value":      value,
                    "expected":   {"regex": regex},
                }
        except re.error as exc:
            # not a document error, but the rule cannot do its job: say so
            _warn_check_once(("matches-regex", regex),
                             f"matches regex {regex!r} does not compile ({exc}); "
                             f"values it governs are not checked against it.")
    if datatype:
        err = _check_datatype(value, datatype, location, field, identifier)
        if err:
            err["error-type"] = "matches"
            err["expected"]["via"] = "matches"
            return err
    return None


def _field_declares_flags(node: dict) -> bool:
    """Whether a metaschema index *node* declares flag children.

    A FIELD that declares flags is always a JSON object (``{<value-key>: value, ...flags}``),
    even when no flag is present on a given instance; a field without flags is a bare
    scalar in JSON.
    """
    return any(isinstance(c, dict) and c.get("structure-type") == "flag"
               for c in node.get("children") or [])


def _field_value_key(node: dict) -> str | None:
    """The JSON key that carries a flagged FIELD's value, or None when it is keyed by a
    flag (``json-value-key-flag``) or *node* is not a field. Metaschema's default key is
    ``STRVALUE`` when a flagged field declares neither."""
    if node.get("structure-type") != "field":
        return None
    if node.get("json-value-key"):
        return node["json-value-key"]
    if node.get("json-value-key-flag"):
        return None
    return "STRVALUE" if _field_declares_flags(node) else None


def _find_child_index(node: dict, elem: str) -> dict | None:
    """Return *node*'s child index node whose use-name/name is *elem* (descends into
    ``choice`` groupings), or None. Used to resolve an element step's JSON key."""
    for ch in node.get("children", []) or []:
        if ch.get("structure-type") == "choice":
            found = _find_child_index(ch, elem)
            if found is not None:
                return found
        elif (ch.get("use-name") or ch.get("name")) == elem:
            return ch
    return None


def _count_cardinality_target(node_index: dict, instance: Any, spec: dict):
    """Count the child elements matching a ``has-cardinality`` ``card-spec`` under
    *instance*. Returns the count, or None when not applicable (gate unmet / non-dict)."""
    if not isinstance(instance, dict):
        return None
    if not _self_gate_ok(spec.get("self_gate", []), instance):
        return None
    step = spec["step"]
    child_idx = _find_child_index(node_index, step["elem"])
    jkey = (child_idx.get("group-as") or child_idx.get("use-name")) if child_idx else None
    jkey = jkey or step["elem"]
    val = instance.get(jkey)
    items = val if isinstance(val, list) else ([val] if isinstance(val, dict) else [])
    names = step.get("names")
    return sum(1 for it in items
               if names is None or (isinstance(it, dict) and str(it.get("name")) in names))


def _resolve_path_pairs(node_index: dict, instance: Any, steps: list) -> list:
    """Resolve a forward path (list of step dicts) from *instance*, returning the reached
    ``(index_node, value)`` pairs. Element steps use the index for JSON keys (so a collection's
    ``group-as`` plural key is honoured); flag steps read the flag off the current dict(s);
    ``self`` stays put. Shared by the expect evaluator and the referential-integrity pass."""
    frontier = [(node_index, instance)]
    for st in steps:
        nf = []
        for nidx, inst in frontier:
            kind = st.get("kind")
            if kind == "self":
                nf.append((nidx, inst))
            elif kind == "flag":
                if isinstance(inst, dict):
                    v = inst.get(st["flag"])
                    if v is not None:
                        nf.append((None, v))
            else:  # element
                if not isinstance(inst, dict):
                    continue
                child_idx = _find_child_index(nidx, st["elem"]) if nidx else None
                jkey = (child_idx.get("group-as") or child_idx.get("use-name")) if child_idx else st["elem"]
                val = inst.get(jkey)
                items = val if isinstance(val, list) else ([val] if val is not None else [])
                names = st.get("names")
                for it in items:
                    if names is None or (isinstance(it, dict) and str(it.get("name")) in names):
                        nf.append((child_idx, it))
        frontier = nf
    return frontier


def _resolve_test_path(node_index: dict, instance: Any, steps: list) -> list:
    """Resolve a forward path and return just the reached values (see
    :func:`_resolve_path_pairs`)."""
    return [v for _, v in _resolve_path_pairs(node_index, instance, steps)]


def _eval_test_bool(ast: dict, node_index: dict, instance: Any) -> bool:
    """Evaluate a restricted expect-test AST (and/or/not/exists/eq) against *instance*.

    Unknown ops default to True (pass) — the classifier only promotes fully-parseable
    tests, so this is a defensive no-false-positive guard.
    """
    if not ast:
        return True
    op = ast.get("op")
    if op == "or":
        return any(_eval_test_bool(a, node_index, instance) for a in ast.get("args", []))
    if op == "and":
        return all(_eval_test_bool(a, node_index, instance) for a in ast.get("args", []))
    if op == "not":
        return not _eval_test_bool(ast.get("arg"), node_index, instance)
    if op == "exists":
        return len(_resolve_test_path(node_index, instance, ast.get("path", []))) > 0
    if op == "eq":
        vals = {str(v) for v in ast.get("values", [])}
        return any(str(r) in vals for r in _resolve_test_path(node_index, instance, ast.get("path", [])))
    return True


def _find_gate_context(gates: list, chain: list) -> Any:
    """Nearest instance in ``chain`` (nearest-first) that carries every gate flag.

    A context-gate (e.g. ``(.)[@type=…]``) is evaluated at the constraint's definition
    node — the object ``(.)`` points at — which is, by construction, the nearest enclosing
    object that owns the gating flag. Returns ``None`` when no instance in scope carries
    the flags (the guarded constraint then simply does not apply here).
    """
    if not gates:
        return chain[0] if chain else None
    need = {g.get("flag") for g in gates}
    for inst in chain:
        if isinstance(inst, dict) and need <= set(inst.keys()):
            return inst
    return None


def _l2b_in_scope(spec: dict, current_use_name: str, current_inst: Any,
                  ancestors: list) -> bool:
    """True when an L2-B element-``@name``-gated constraint applies to the current leaf.

    ``spec`` is the reverse-match spec produced by the parser (``metaschema_parser.
    _parse_l2b_target``): ``{"leaf", "segments": [{"axis", "elem", "names"}, …]}``. The last
    segment is the *governed* element — its element name must equal ``current_use_name`` and
    its ``@name`` predicate (if any) must match ``current_inst`` (e.g. a
    ``prop[@name='method']/@value`` constraint governs only props named ``method``). The
    earlier segments are matched up the ``ancestors`` chain (nearest-first
    ``(use_name, instance)`` pairs), honoring child (``/``) vs descendant (``//``) axes and
    ``@name`` gates.
    """
    segs = spec.get("segments") or []
    if not segs:
        return False

    def _name_ok(inst, names):
        return names is None or (isinstance(inst, dict) and str(inst.get("name")) in names)

    gov = segs[-1]
    if current_use_name != gov.get("elem"):
        return False
    if not _name_ok(current_inst, gov.get("names")):
        return False

    ci = 0
    axis = segs[-1].get("axis")          # how the governed element connects upward
    for seg in reversed(segs[:-1]):
        if axis == "child":
            if ci >= len(ancestors):
                return False
            un, inst = ancestors[ci]
            if un != seg.get("elem") or not _name_ok(inst, seg.get("names")):
                return False
            ci += 1
        else:  # descendant: match some ancestor at or above the current position
            found = -1
            for j in range(ci, len(ancestors)):
                un, inst = ancestors[j]
                if un == seg.get("elem") and _name_ok(inst, seg.get("names")):
                    found = j
                    break
            if found < 0:
                return False
            ci = found + 1
        axis = seg.get("axis")
    return True


def _resolve_allowed_values_union(constraints: list, chain: list) -> dict:
    """Union-resolve the L2 allowed-values for one flag against an ancestor chain.

    ``chain`` is nearest-first ``(use_name, instance)`` pairs: ``chain[0]`` is the flag's
    own object (the governed element), then each enclosing element up to the document root.
    For each L2 (``valid``) allowed-values constraint, in scope when:

      * (L2-A) its context-gates hold at the nearest chain instance owning the gate flags
        — what ``(.)`` resolves to; and/or
      * (L2-B) its cached ``l2b-spec`` reverse-matches the ancestor chain (element-``@name``
        gate); and
      * its target-filters (``namespace``) hold against the leaf object (``chain[0]``).

    In-scope constraints contribute their value sets to the union; ``allow-other`` is
    least-restrictive. ``fully-compliant`` (L3) constraints are skipped. Returns
    ``{"governed", "allow_other", "allowed", "entries", "constraint_ids"}``; ``governed`` is
    False when nothing is in scope (⇒ no L2 opinion).
    """
    instances = [inst for _, inst in chain]
    leaf_obj = instances[0] if instances else {}
    ancestors = chain[1:]
    cur_use_name = chain[0][0] if chain else None
    allowed: set = set()
    entries: dict = {}
    ids: list = []
    allow_other = False
    governed = False
    for con in constraints:
        if con.get("type") != "allowed-values":
            continue
        if con.get("validation-level") == "fully-compliant":
            continue
        filters = _partition_conditions(con)[1]
        if not _target_filters_met(filters, leaf_obj):
            continue
        spec = con.get("l2b-spec")
        if spec is not None:
            if not _l2b_in_scope(spec, cur_use_name, leaf_obj, ancestors):
                continue
        else:
            gates = _partition_conditions(con)[0]
            ctx = _find_gate_context(gates, instances)
            if gates and ctx is None:
                continue
            if not _context_gates_met(gates, ctx or {}):
                continue
        governed = True
        ids.append(con.get("id"))
        if con.get("allow-other"):
            allow_other = True
        for v in con.get("values", []):
            val = v.get("value")
            allowed.add(val)
            entries.setdefault(val, v.get("description", ""))
    return {"governed": governed, "allow_other": allow_other, "allowed": allowed,
            "entries": entries, "constraint_ids": ids}


# Progressive content validation states. Each level implies all prior levels passed.
class ContentState(IntEnum):
    """Progressive content-processing state; each level implies all prior levels passed.

    Members (ordered by increasing progress):
        NONE (int): -1 — no content / uninitialized.
        NOT_AVAILABLE (int): 0 — content could not be acquired.
        ACQUIRED (int): 1 — content was acquired (non-empty string).
        WELL_FORMED (int): 2 — content is well-formed XML, JSON, or YAML.
        VALID (int): 3 — content passes OSCAL schema validation (minimum for view/edit).
        IMPORTS_RESOLVED (int): 4 — all imported OSCAL documents resolved successfully.
    """
    NONE             = -1  # No content / uninitialized
    NOT_AVAILABLE    = 0  # Unable to acquire content
    ACQUIRED         = 1  # Content was acquired (non-empty string)
    WELL_FORMED      = 2  # Content is well-formed XML, JSON, or YAML
    VALID            = 3  # Content passes OSCAL schema validation (minimum for viewing/editing)
    IMPORTS_RESOLVED = 4  # All imported OSCAL documents resolved successfully
    # FUTURE: CORE_METASCHEMA_VALID = 5, ADDITIONAL_METASCHEMA_VALID = 6

@runtime_checkable
class _ReadableSource(Protocol):
    """Protocol for file-like objects that provide read()."""

    def read(self, size: int = -1) -> Any:
        """Read up to ``size`` bytes/characters from the source (``-1`` reads all)."""
        ...

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Factory Methods and Initializers
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def requires(**conditions):
    """Decorator factory gating a method on instance attribute/property values.

    The wrapped method runs only when every ``attr == expected`` condition holds
    on ``self``; otherwise it logs an error and returns None.

    Args:
        **conditions: Mapping of instance attribute/property name to its required
            value (e.g. ``writable=True``, ``is_remote=True``).

    Returns:
        Callable: A decorator that wraps the target method with the guard.

    Example:
        >>> @requires(is_read_only=False)
        ... def mutate(self): ...
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(self, *args, **kwargs):
            for attr, expected in conditions.items():
                actual = getattr(self, attr, None)
                if actual != expected:
                    logger.error(f"'{fn.__name__}' on {self.model} requires {attr}={expected} (got {actual})")
                    return None
            return fn(self, *args, **kwargs)
        return wrapper
    return decorator

# -----------------------------------------------------------------------------
def if_update_successful(fn):
    """Decorator marking content dirty after a successful mutation.

    Wraps a mutation method; when it returns a non-None result, sets
    ``self.is_unsaved = True`` and updates ``self.last_modified``.

    Args:
        fn (Callable, required): The mutation method to wrap.

    Returns:
        Callable: The wrapped method.
    """
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        result = fn(self, *args, **kwargs)
        if result is not None:
            self.is_unsaved = True
            self.last_modified = oscal_date_time_with_timezone()
            self._on_content_mutated()
        return result
    return wrapper

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Model-class registry — model name → subclass, populated by the model modules
# (oscal_controls, oscal_implementation, oscal_assessment) at import time. Kept
# here (rather than importing the subclasses) to avoid an import cycle; lets the
# base factory methods return the correct typed instance.
_MODEL_REGISTRY: dict[str, type] = {}


def register_model(model_name: str, cls: type) -> None:
    """Register an OSCAL model subclass so factory methods return typed instances.

    Args:
        model_name (str, required): The OSCAL model name (e.g. "catalog").
        cls (type, required): The ``OSCAL`` subclass implementing that model.
    """
    _MODEL_REGISTRY[model_name] = cls


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Library exception hierarchy
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
class OSCALError(Exception):
    """Base class for every error intentionally raised by the oscal library.

    Catch this at an application boundary to handle any library-originated
    failure uniformly — typically to log the developer-facing detail and show
    the end user a friendly message — without also swallowing unrelated Python
    errors. Instances expose two messages:

    * ``developer_message`` — precise, actionable detail for logs/telemetry.
    * ``user_message`` — a safe, generic sentence suitable for end users.

    ``str(err)`` returns the developer message.
    """

    #: Generic, end-user-safe fallback. Subclasses may override.
    default_user_message = "The requested OSCAL operation could not be completed."

    @property
    def developer_message(self) -> str:
        """str: Precise, actionable detail for developers (the default ``str``)."""
        return super().__str__()

    @property
    def user_message(self) -> str:
        """str: A safe, generic message that omits internal detail."""
        return self.default_user_message


class UnsupportedModelOperation(OSCALError, AttributeError):
    """Raised when a method/attribute valid for *some* OSCAL model is accessed on
    a model that does not define it (e.g. calling ``add_control`` on an SSP).

    Also raised — with an empty ``valid_on`` — for names no OSCAL model defines,
    which almost always indicates a typo.

    This subclasses :class:`AttributeError` as well as :class:`OSCALError` so that
    ``hasattr(obj, name)`` and ``getattr(obj, name, default)`` keep their normal
    semantics (return ``False`` / the default rather than propagating), while the
    error remains catchable as an ``OSCALError``.

    Attributes:
        method (str): The attribute/method name that was accessed.
        model (str): The model name of the instance it was accessed on.
        valid_on (list[str]): Model names that *do* define the name (may be empty).
    """

    default_user_message = "This action isn't available for this type of OSCAL document."

    def __init__(self, method: str, model: str, valid_on: "list[str] | None" = None):
        """Initialize the error.

        Args:
            method (str, required): The attribute/method name that was accessed.
            model (str, required): The model name of the instance it was used on.
            valid_on (list[str], optional): Model names that define ``method``.
        """
        self.method = method
        self.model = model or "OSCAL"
        self.valid_on = sorted(valid_on) if valid_on else []
        super().__init__(self.developer_message)

    @property
    def developer_message(self) -> str:
        """str: Which model was called, the missing operation, and where it's valid."""
        if self.valid_on:
            return (
                f"{self.model!r} model has no operation {self.method!r}; "
                f"it is defined on: {', '.join(self.valid_on)}."
            )
        return (
            f"{self.model!r} model has no operation {self.method!r} "
            f"(no OSCAL model defines it — likely a typo)."
        )


class TransactionError(OSCALError):
    """Raised when an :meth:`OSCAL.transaction` block cannot be committed.

    A transaction aborts — rolling every enrolled document back to its pre-transaction
    state — when commit-time checks fail: a structural metaschema failure, a *dangling*
    cross-reference (a referenced id/uuid that resolves nowhere in scope), or an
    *unverifiable* import-eligible reference (one that could only live in an imported
    document, checked while the import tree is unresolved) when the caller did not opt in
    via ``allow_unresolved_refs``. The offending items are carried on :attr:`problems`
    for inspection/telemetry.

    Attributes:
        problems (list): The specific failures (``_RefProblem`` entries or validation
            error dicts) that caused the abort; empty for a plain guard failure.
    """

    default_user_message = "The changes could not be saved because they failed validation."

    def __init__(self, message: str, problems: "list | None" = None):
        """Initialize the error.

        Args:
            message (str, required): Developer-facing detail (the default ``str``).
            problems (list, optional): The failures that triggered the abort.
        """
        self.problems = problems or []
        super().__init__(message)


class _TxnAbort(Exception):
    """Internal control-flow signal raised by :meth:`Transaction.abort`.

    Unwinds the ``with`` block and rolls the transaction back *without* surfacing an
    exception to the caller — an explicit, exception-free abort. Never escapes
    :meth:`OSCAL.transaction`; not part of the public API.
    """

    def __init__(self, reason: str = ""):
        self.reason = reason
        super().__init__(reason)


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Current actor (view/session) — identifies who is performing mutations, so a
# Workspace's write locks can be enforced per view on shared documents.
_current_actor: "contextvars.ContextVar[str | None]" = contextvars.ContextVar(
    "oscal_current_actor", default=None
)


def current_actor() -> "str | None":
    """Return the current actor (view/session) id, or None when unset.

    Returns:
        str | None: The actor id activated by :func:`use_actor`, else None.
    """
    return _current_actor.get()


@contextmanager
def use_actor(actor: "str | None"):
    """Set the current actor for the duration of the ``with`` block.

    Mutations performed inside the block are attributed to ``actor``; a document
    write-locked by a *different* actor is read-only within the block.

    Args:
        actor (str | None, required): The actor (view/session) id.

    Yields:
        str | None: The activated actor id.
    """
    token = _current_actor.set(actor)
    try:
        yield actor
    finally:
        _current_actor.reset(token)


@dataclass
class ImportResult:
    """Outcome of an :meth:`OSCAL.add_import` or :meth:`OSCAL.update_import` call.

    Attributes:
        status (str): One of "added", "replaced", "updated", "duplicate", "invalid", or
            "error". "added"/"replaced"/"updated" are the success cases (``ok`` is True):
            "added"/"replaced" come from :meth:`add_import` (new entry vs placeholder
            filled), while :meth:`update_import` returns "replaced" when it repointed the
            import at a new/other resource and "updated" when it modified the existing
            resource in place. "duplicate" means the href already appears among this
            document's own imports. "invalid" means the operation is not permitted by this
            model's import cardinality (e.g. a catalog has no imports). "error" is a
            bad-input or read-only failure.
        entry (dict | None): The import entry — the newly added/replaced/updated entry, or
            the conflicting existing import for "duplicate".
        resource (dict | None): The back-matter resource referenced by the import
            (created, reused, or updated). None for "duplicate"/"invalid"/"error".
        message (str): Human-readable detail, primarily for the non-success statuses.
    """
    status: str
    entry: Optional[dict] = None
    resource: Optional[dict] = None
    message: str = ""

    @property
    def ok(self) -> bool:
        """bool: True when an import was added, replaced, or updated."""
        return self.status in ("added", "replaced", "updated")

    @property
    def is_duplicate(self) -> bool:
        """bool: True when the href already matched one of this document's imports."""
        return self.status == "duplicate"

    @property
    def is_invalid(self) -> bool:
        """bool: True when the model's import cardinality forbids the operation."""
        return self.status == "invalid"

    @property
    def is_updated(self) -> bool:
        """bool: True when an existing resource was modified in place (update_import)."""
        return self.status == "updated"


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Transactions — atomic, validated, all-or-nothing batches of mutations.
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
@dataclass(frozen=True)
class _Reference:
    """A cross-reference discovered in a document, for commit-time integrity checking.

    Attributes:
        value (str): The bare id/uuid referenced (no leading ``#``).
        kinds (tuple): Candidate element kinds (subset of ``_RESOLVE_KINDS``); empty
            means "any kind".
        local_only (bool): True when the referent MUST live in this document (e.g. an
            SSP ``component-uuid``); False when it may resolve through the import tree.
        location (str): Human-readable JSON location of the reference, for diagnostics.
    """
    value: str
    kinds: tuple
    local_only: bool
    location: str


@dataclass(frozen=True)
class _RefProblem:
    """A referential-integrity problem found at commit.

    Attributes:
        status (str): ``"dangle"`` (resolves nowhere in scope) or ``"unverifiable"``
            (import-eligible, but the import tree is unresolved so it cannot be checked).
        reference (_Reference): The offending reference.
        document_uuid (str): Root uuid of the document the reference was found in.
    """
    status: str
    reference: _Reference
    document_uuid: str


class Savepoint:
    """A named point within a :class:`Transaction` to which state can be rolled back.

    Created by :meth:`Transaction.savepoint`; pass it to :meth:`Transaction.rollback_to`
    to undo mutations made since the savepoint while keeping the surrounding transaction
    open. Holds a deep-copied snapshot of every enrolled document's content at the moment
    of creation. Treat it as an opaque token.
    """

    __slots__ = ("name", "_snapshots", "_seq")

    def __init__(self, name: str, snapshots: dict, seq: int):
        self.name = name
        self._snapshots = snapshots   # id(doc) -> deepcopy(doc._dict)
        self._seq = seq               # position in the owning transaction's stack


class Transaction:
    """Coordinator for an atomic, validated batch of mutations (see :meth:`OSCAL.transaction`).

    A transaction defers each mutation's revision stamp and validation to a single commit:
    mutations accumulate on the live document(s), and on clean exit the transaction runs
    referential-integrity and (optionally) structural metaschema validation, then applies
    one coalesced revision stamp per changed document. On any failure or exception it rolls
    every enrolled document back to its pre-transaction content — all-or-nothing.

    The object is a *coordinator* over one or more *participant* documents. Today only the
    root document participates; the participant machinery (snapshots, dirty-tracking,
    two-phase commit) is in place so cross-import-tree (multi-document) transactions can be
    enabled later without restructuring — see :meth:`enroll`.

    Attribute access not found on the transaction delegates to the root document, so a
    document's own mutators can be called on the handle (``tx.add_component(...)`` ==
    ``doc.add_component(...)``), mirroring a database session.
    """

    def __init__(self, root: "OSCAL", *, validate: bool = True, check_refs: bool = True,
                 strict_refs: bool = True, stamp: bool = True,
                 allow_unresolved_refs: bool = False):
        self.root                  = root
        self.do_validate           = validate
        self.do_check_refs         = check_refs
        self.strict_refs           = strict_refs
        self.do_stamp              = stamp
        self.allow_unresolved_refs = allow_unresolved_refs
        self._participants: dict[int, "OSCAL"] = {}
        self._entry:        dict[int, dict]    = {}   # id(doc) -> capture at enroll
        self._dirty:        set[int]           = set()
        self._savepoints:   list[Savepoint]    = []
        self._active                           = True

    # -- content capture / restore -------------------------------------------
    @staticmethod
    def _capture(doc: "OSCAL") -> dict:
        """Snapshot a participant's content and identity bookkeeping for rollback."""
        return {
            "dict":          copy.deepcopy(doc._dict),
            "uuid":          doc.uuid,
            "last_modified": doc.last_modified,
            "is_unsaved":    doc.is_unsaved,
        }

    @staticmethod
    def _restore(doc: "OSCAL", snap: dict) -> None:
        """Restore a participant from a :meth:`_capture` snapshot and drop derived caches."""
        doc._dict          = copy.deepcopy(snap["dict"])
        doc.uuid           = snap["uuid"]
        doc.last_modified  = snap["last_modified"]
        doc.is_unsaved     = snap["is_unsaved"]
        doc._identity_override = {}
        doc._import_tree   = None   # invalidate the derived import tree cache

    # -- enrollment / dirty-tracking -----------------------------------------
    def enroll(self, doc: "OSCAL") -> "Transaction":
        """Enroll a document as a participant (idempotent). Only the root in v1.

        Cross-document (import-tree) mutation is deferred: enrolling any document other
        than the root raises :class:`TransactionError`. The coordinator/participant design
        is already multi-document; this guard is the only thing to lift when cross-import
        writes are enabled.
        """
        if doc is not self.root and id(doc) not in self._participants:
            raise TransactionError(
                "Cross-document transactions are not yet enabled; only the root document "
                "may be enrolled in a transaction."
            )
        if id(doc) not in self._participants:
            self._participants[id(doc)] = doc
            self._entry[id(doc)] = Transaction._capture(doc)
            doc._txn = self
        return self

    def mark_dirty(self, doc: "OSCAL") -> None:
        """Record that ``doc`` was mutated during this transaction (drives the commit stamp)."""
        self._dirty.add(id(doc))

    # -- savepoints -----------------------------------------------------------
    def savepoint(self, name: "str | None" = None) -> Savepoint:
        """Create a savepoint capturing all participants' current content."""
        snaps = {did: copy.deepcopy(doc._dict) for did, doc in self._participants.items()}
        sp = Savepoint(name or f"sp{len(self._savepoints)}", snaps, len(self._savepoints))
        self._savepoints.append(sp)
        return sp

    def rollback_to(self, sp: Savepoint) -> None:
        """Restore all participants to ``sp`` and discard it and any later savepoints."""
        for did, doc in self._participants.items():
            if did in sp._snapshots:
                doc._dict = copy.deepcopy(sp._snapshots[did])
                doc._import_tree = None
        self._savepoints = self._savepoints[:sp._seq]

    def release_savepoint(self, sp: Savepoint) -> None:
        """Keep changes made since ``sp`` but drop it (and later savepoints) from the stack."""
        self._savepoints = self._savepoints[:sp._seq]

    def abort(self, reason: str = "") -> None:
        """Abort the transaction: roll back and exit the ``with`` block without raising."""
        raise _TxnAbort(reason)

    @property
    def dirty(self) -> bool:
        """bool: True if any participant was mutated during the transaction."""
        return bool(self._dirty)

    # -- delegation to the root document -------------------------------------
    def __getattr__(self, name: str):
        # Only reached for names not found on the Transaction itself; forward to the root
        # document so its mutators are callable on the handle. Guard against recursion
        # before ``root`` is assigned.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        root = self.__dict__.get("root")
        if root is None:
            raise AttributeError(name)
        return getattr(root, name)

    # -- commit / rollback (driven by OSCAL.transaction) ---------------------
    def _rollback_all(self) -> None:
        """Restore every participant to its pre-transaction state and end the transaction."""
        for did, doc in self._participants.items():
            Transaction._restore(doc, self._entry[did])
            doc._txn = None
        self._active = False

    def _finish(self) -> None:
        """Detach the transaction from its participants after a successful commit."""
        for doc in self._participants.values():
            doc._txn = None
        self._active = False

    def _commit(self) -> None:
        """Validate all participants and apply one coalesced stamp each; raise on failure.

        Runs in three phases across every participant: (1) referential integrity —
        dangling references abort unconditionally, unverifiable import-eligible references
        abort unless ``allow_unresolved_refs``; (2) structural metaschema validation when
        ``validate`` is set; (3) one revision stamp per dirty participant. Raising leaves
        the live content mutated — the caller (:meth:`OSCAL.transaction`) rolls back.
        """
        # Phase 1 — referential integrity (reads local scope + import tree; never resolves).
        if self.do_check_refs:
            problems: list = []
            for doc in self._participants.values():
                problems.extend(doc._run_reference_check())
            dangles = [p for p in problems if p.status == "dangle"]
            unver   = [p for p in problems if p.status == "unverifiable"]
            if dangles:
                detail = "; ".join(
                    f"{p.reference.value!r} at {p.reference.location}" for p in dangles[:5]
                )
                raise TransactionError(
                    f"{len(dangles)} dangling reference(s) — resolves nowhere in scope: {detail}",
                    problems=dangles,
                )
            if unver and not self.allow_unresolved_refs:
                first = unver[0].reference
                raise TransactionError(
                    f"{len(unver)} import-eligible reference(s) cannot be verified because the "
                    f"import tree is unresolved; resolve imports or pass allow_unresolved_refs=True "
                    f"(first: {first.value!r} at {first.location})",
                    problems=unver,
                )
            for p in unver:
                logger.warning(
                    f"transaction: unverified import-eligible reference {p.reference.value!r} "
                    f"at {p.reference.location} (imports unresolved; permitted by "
                    f"allow_unresolved_refs)."
                )
        # Phase 2 — structural metaschema validation.
        if self.do_validate:
            for doc in self._participants.values():
                if not doc.validate():
                    raise TransactionError(
                        f"structural validation failed for {doc.model or 'document'} "
                        f"{doc.uuid or ''}".strip(),
                        problems=list(getattr(doc, "validation_errors", []) or []),
                    )
        # Phase 3 — one coalesced revision stamp per changed participant.
        if self.do_stamp:
            for did in self._dirty:
                self._participants[did]._stamp_revision()
        self._finish()


# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# OSCAL CLASS
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
class OSCAL:
    """Base class for all OSCAL model documents.

    Provides loading, saving, validation, format conversion (XML/JSON/YAML),
    import resolution, and query support shared by every OSCAL model. Content is
    held internally as a JSON-primary dict (``self._dict``); the XML tree
    (``self._tree``) is a transient, derived view built on demand for XML
    serialization and released afterward (it persists only in the degraded case
    where XML was loaded but could not be converted to a dict). Do not instantiate
    directly; use the factory classmethods ``load``, ``loads``, or ``new``, or a
    model subclass.

        Attributes (Content Location):
            href_original: The original href as provided (e.g., in an import statement)
            is_valid_href: True if the href is accessible and the content was loaded successfully
            href         : Working href (may differ from href_original after redirect/retry)

        Attributes (Class States):
            is_valid    : True if the content passed OSCAL validation, False otherwise
            is_local    : True if the source is a local file, False if it's remote (http/https)
            is_cached   : True if remote content has a local cache copy, False otherwise
            is_canonical: True if this is canonical/published content; forces read-only
            is_read_only: True if the content may not be mutated (property; True whenever
                          is_canonical is set, else reflects the loader/caller flag)
            is_unsaved  : True if there are unsaved modifications, False otherwise

        Attributes (Caching and Expiration):
            loaded: Timestamp of when the content was loaded (datetime object)
            ttl: Time to live for cached content in seconds (0 or less means never expire)

        Attributes (Content and Summary):
            content        : The raw content as a string in its original format
            original_format: The original format of the content (xml, json, yaml)
            model          : The identified OSCAL model (e.g., "catalog", "profile")
            oscal_version  : The OSCAL version from the metadata (if available)
            last_modified  : The last modified date from the metadata (if available)
            title          : The title from the metadata (if available)
            published      : The publication date from the metadata (if available)
            version        : The version from the metadata (if available)
            remarks        : Any remarks from the metadata (if available)

        Attributes (Processing Objects):
            self.import_list = [] # An array of dictionaries representing imported OSCAL content

        Properties:
            is_editable: True if the content can be modified, False otherwise

    Cross-model operation guard:
        Many mutation/query methods are only valid for certain models (e.g.
        ``resolve`` on a Profile, ``append_component`` on an SSP). Calling one on a
        model that does not define it does not raise a bare ``AttributeError``:
        ``__getattr__`` raises :class:`UnsupportedModelOperation` (an ``OSCALError``
        and ``AttributeError``) reporting which models — if any — define the name,
        logs that detail, and records it on ``self.errors``. Use :meth:`supports`
        to check before calling. Applications catch :class:`OSCALError` at their
        boundary and show the user ``err.user_message`` instead of internals.

    """

    # Validation error types that do not, by themselves, block import resolution. Class
    # attribute (shared default = module-level :data:`IMPORT_NONBLOCKING_ERROR_TYPES`);
    # override on an instance or subclass to widen/narrow the allow-list. Consumed by
    # :attr:`import_blocking_errors` and the import gate in :meth:`validate`.
    import_nonblocking_error_types: frozenset = IMPORT_NONBLOCKING_ERROR_TYPES

    def __init_common__(self, ttl: int = 0, support_db_conn: str = "", support_db_type: str = ""):

        logger.debug("Initializing common OSCAL class properties...")

        # Content Location
        self._origin      : str = ""     # Origin of the content (e.g. "load", "acquire", "new")
        self.href         : str = ""     # Working href
        self.href_original: str = ""     # The original href as provided (e.g., in an import statement)
        self.is_valid_href: bool = False # True if the href is accessible and the contant was able to be fetched.
        self._refs: list[OscalRef] = []

        # Class States
        self.content_state: ContentState = ContentState.NONE  # progressive validation state
        self.is_local    : bool = True  # source is local file (vs http/https)
        self.is_cached   : bool = False # remote content has a local cache copy
        self.is_canonical: bool = False # canonical/published content — always read-only
        self._is_read_only: bool = True # backing store for the is_read_only property
        self.is_unsaved  : bool = True  # True when there are unsaved modifications

        # Caching and Expiration
        self.loaded: datetime = datetime.now() # Timestamp of when the content was loaded
        self.ttl: int = 0 # Seconds (0 or less = forever): Time to live for cached content

        # Content and Summary
        # self.original_content: str = "" # The raw content as a string in its original format
        self.original_format : str = ""
        self.model           : str = ""
        self.oscal_version   : str = ""
        # OSCAL-version support resolution (see VersionSupport). requested = the version
        # the content declares; resolved = the version whose support was actually used
        # (differs only for CLOSEST_MATCH).
        self.version_support        : VersionSupport = VersionSupport.EXACT
        self.requested_oscal_version: str = ""
        self.resolved_oscal_version : str = ""
        self.uuid            : str = ""   # root document UUID (as loaded)
        self.last_modified   : str = ""
        self.title           : str = ""
        self.published       : str = ""
        self.version         : str = ""
        self.remarks         : str = ""

        # Processing Objects
        self.import_list: list = []    # Flat list of direct imports (one level)
        self._import_tree: dict | None = None  # Cached recursive import tree (None = not yet built)
        self._dict: dict | None = None # JSON/YAML constructs
        self._tree = None              # XML constructs
        self._oscal_path: OSCALPath | None = None  # Lazily built metaschema-aware path engine
        # Object registry (identity map) — composite content-identity key captured at load,
        # shared instance used to dedup imports across the tree. Default is the process-global.
        self._identity: tuple | None = None
        self._registry = get_registry()
        self._workspace = None  # back-reference to the owning Workspace, if any
        # Explicit uuid/last-modified set by the current mutation; consumed by the
        # post-mutation revision stamp so an explicit value wins over the auto-stamp.
        self._identity_override: dict = {}
        # Active transaction (Transaction) coordinating this document's mutations, or None.
        # When set, mutations defer their revision stamp/validation to a single commit.
        self._txn: "Transaction | None" = None

        # Validation Status
        self.validation_status: dict[str, bool | None] = {
            "well-formed":    None,  # content is parseable and OSCAL model/version is identified
            "structure":      None,  # all required fields and hierarchy are present
            "data-types":     None,  # every field/flag value matches its declared OSCAL datatype
            "allowed-values": None,  # every constrained value is within its enumerated set
            "cardinality":    None,  # all arrays satisfy their min-occurs/max-occurs bounds
            "choice":         None,  # every choice is mutually exclusive (at most one member) and has a member when one is required
            "constraints":    None,  # L2 metaschema constraint families: matches / has-cardinality / expect
            "references":     None,  # Phase-3 referential integrity + uniqueness (separate dimension; NOT in is_valid)
        }
        self.validation_errors: list[dict] = []  # structured errors from the most recent validate() call
        # L3 (full-compliance) result, set only by validate_full(): None = not yet
        # evaluated, True/False once the XML/XPath pass has run. is_fully_compliant
        # exposes this as a tri-state. Reset to None whenever validate() re-runs.
        self._fully_compliant: bool | None = None
        self.full_validation_errors: list[dict] = []  # L3 errors from the most recent validate_full()
        # Identifier indexes built during the validation walk (one pass, not a second
        # traversal). Each maps an id/uuid value -> list of occurrence records
        # {"value", "key", "path"} where "key" is the containing collection's JSON key and
        # "path" is the JSON path to the object carrying the identifier. A value with more
        # than one record is a duplicate (consumed by the future uniqueness check).
        self._id_index: dict[str, list[dict]] = {}
        self._uuid_index: dict[str, list[dict]] = {}
        self.errors = {} # A dictionary to hold any acquisition, validation or importing errors encountered during processing

        # Get the OSCAL support object
        self._support = get_support()

        # Call subclass initialization hook (no-op in base; overridden by subclasses)
        self._init_common()

    # -------------------------------------------------------------------------
    def _init_common(self):
        """Subclass initialization hook. Override in model-specific subclasses
        to initialize attributes that are not part of the base OSCAL class.
        Always call super()._init_common() at the start of the override.
        """

    # -------------------------------------------------------------------------
    def _upgrade_to_model_class(self) -> "OSCAL":
        """Re-class a base ``OSCAL`` instance to its model subclass, if registered.

        The factory methods (``load``/``loads``/``acquire``) create a base ``OSCAL``
        because the model isn't known until the content is parsed. Once
        ``self.model`` is identified, this swaps ``__class__`` to the registered
        subclass (e.g. ``Catalog``) and runs its ``_init_common`` hook so
        subclass-specific attributes are set up. A no-op when already a subclass
        (e.g. ``Catalog.load``) or when the model is unregistered.

        Returns:
            OSCAL: ``self`` (possibly re-classed to a model subclass).
        """
        if type(self) is OSCAL:
            klass = _MODEL_REGISTRY.get(self.model)
            if klass is not None and klass is not OSCAL:
                self.__class__ = klass
                self._init_common()
        return self

    # -------------------------------------------------------------------------
    def _export_state(self) -> dict:
        """Return a JSON-serializable snapshot of derived state for persistence.

        Captures state that would otherwise have to be re-determined after a
        workspace save/reload — currently validation results and dirty-state.
        Subclasses override this (calling ``super()._export_state()``) to add their
        own derived attributes and, in future, computed indexes.

        Returns:
            dict: The persistable derived state.
        """
        return {
            "validation_status": self.validation_status,
            "validation_errors": self.validation_errors,
            "errors":            self.errors,
            "is_unsaved":        self.is_unsaved,
            "last_modified":     self.last_modified,
            "version_support":         self.version_support.value,
            "requested_oscal_version": self.requested_oscal_version,
            "resolved_oscal_version":  self.resolved_oscal_version,
        }

    # -------------------------------------------------------------------------
    def _import_state(self, state: dict) -> None:
        """Restore derived state produced by :meth:`_export_state`.

        Args:
            state (dict, required): The persisted state dict (may be empty).
        """
        if not state:
            return
        self.validation_status = state.get("validation_status", self.validation_status)
        self.validation_errors = state.get("validation_errors", [])
        self.errors = state.get("errors", {})
        self.is_unsaved = state.get("is_unsaved", self.is_unsaved)
        self.last_modified = state.get("last_modified", self.last_modified)
        self.requested_oscal_version = state.get("requested_oscal_version", self.requested_oscal_version)
        self.resolved_oscal_version = state.get("resolved_oscal_version", self.resolved_oscal_version)
        raw_vs = state.get("version_support")
        if raw_vs is not None:
            try:
                self.version_support = VersionSupport(raw_vs)
            except ValueError:
                pass

    # =========================================================================
    # Cross-model operation guard
    # -------------------------------------------------------------------------
    def supports(self, name: str) -> bool:
        """Return True if this model exposes ``name`` as a method or attribute.

        Lets callers look before they leap when an operation is only valid for
        some OSCAL models::

            if doc.supports("add_control"):
                doc.add_control(...)

        Only class-level (shared, model-defined) members count; per-instance
        attributes set at runtime are ignored, so the check reflects the model's
        capabilities rather than incidental state.

        Args:
            name (str, required): The method/attribute name to test.

        Returns:
            bool: True if the model defines ``name``.
        """
        return hasattr(type(self), name)

    def __getattr__(self, name: str):
        """Turn access to an undefined member into an actionable, catchable error.

        Python calls this only when normal attribute lookup fails, so it adds no
        overhead to valid calls. Rather than the bare ``AttributeError`` Python
        would raise, it reports *which* OSCAL models (if any) define ``name`` —
        distinguishing a wrong-model call from a typo — logs that detail for
        developers, and raises :class:`UnsupportedModelOperation`. Applications
        catch :class:`OSCALError` at their boundary to keep running and show the
        end user ``err.user_message`` instead of internals.

        Args:
            name (str, required): The attribute name that could not be found.

        Raises:
            UnsupportedModelOperation: For any non-dunder missing attribute.
            AttributeError: For missing dunder names, so protocol probing
                (copy/deepcopy/pickle) fails normally.
        """
        # Let dunder probing (copy, deepcopy, pickle, etc.) fail the normal way,
        # and avoid recursion before __init_common__ has populated instance state.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        model = self.__dict__.get("model") or type(self).__name__
        valid_on = [
            m for m, cls in _MODEL_REGISTRY.items() if hasattr(cls, name)
        ]
        error = UnsupportedModelOperation(name, model, valid_on)

        # Capture for developers two ways: the library logger, and the instance's
        # own error record (when initialized) so a caller can inspect it later.
        logger.error(error.developer_message)
        errors = self.__dict__.get("errors")
        if isinstance(errors, dict):
            errors.setdefault("unsupported_operations", []).append(
                {"method": name, "model": model, "valid_on": error.valid_on}
            )

        raise error

    # =========================================================================
    # Content state properties (progressive — each implies all prior levels passed)
    @property
    def is_acquired(self) -> bool:
        """bool: True once content has been acquired (``content_state >= ACQUIRED``)."""
        return self.content_state >= ContentState.ACQUIRED

    # -------------------------------------------------------------------------
    @property
    def is_well_formed(self) -> bool:
        """bool: True when content is well-formed (``content_state >= WELL_FORMED``)."""
        return self.content_state >= ContentState.WELL_FORMED

    # -------------------------------------------------------------------------
    @property
    def is_valid(self) -> bool:
        """bool: True when content passes **L2 (``valid``)** validation (``content_state >= VALID``).

        L2 validity requires every phase to pass with the checks the library evaluates
        natively on the JSON: structure, cardinality, choice, data-types, and the
        **natively-evaluable** allowed-values (those tagged ``valid`` in the metaschema
        index). Ancestor/cross-path-scoped allowed-values (tagged ``fully-compliant``/L3)
        and the other constraint families (``matches``/``expect``/``is-unique``/…) are
        **not** enforced here — they are deferred to :meth:`validate_full` and reflected by
        :attr:`is_fully_compliant`. This tier is designed to meet or exceed the guarantees
        of the NIST-published OSCAL JSON Schema. For gating that only needs structural
        soundness (tree building, import resolution), use :attr:`is_minimally_valid`.
        """
        return self.content_state >= ContentState.VALID

    # -------------------------------------------------------------------------
    @property
    def is_fully_compliant(self) -> bool | None:
        """bool | None: Tri-state L3 (``fully-compliant``) conformance.

        L3 is the strictest tier: L2 validity **plus** every constraint the automatic walk
        defers — ancestor/cross-path allowed-values and the ``matches``/``expect``/
        ``is-unique``/``index``/``index-has-key``/``has-cardinality`` families — evaluated
        against XML with a real Metapath/XPath engine by :meth:`validate_full`.

        Returns:
            * ``False`` when the document is not even L2-:attr:`is_valid` (it cannot be
              fully compliant).
            * ``None`` when L2 passes but full validation has not been run yet (unknown).
            * ``True`` / ``False`` once :meth:`validate_full` has evaluated the L3 checks.
        """
        if not self.is_valid:
            return False
        return self._fully_compliant

    # -------------------------------------------------------------------------
    @property
    def reference_findings(self) -> list[dict]:
        """list[dict]: Phase-3 referential-integrity / uniqueness findings from the most recent
        :meth:`validate` — the ``unresolved-reference`` / ``duplicate-key`` /
        ``unevaluable-key`` subset of
        :attr:`validation_errors`. Each carries ``level`` (ERROR/WARNING/INFORMATIONAL) and
        ``rule-source`` (``metaschema``/``library``). These form a separate dimension reported by
        ``validation_status['references']`` and do **not** affect :attr:`is_valid`."""
        return [e for e in self.validation_errors
                if e.get("error-type") in ("unresolved-reference", "duplicate-key",
                                           "unevaluable-key")]

    # -------------------------------------------------------------------------
    @property
    def is_minimally_valid(self) -> bool:
        """bool: True when content is well-formed and has no *structural* validation errors.

        Minimal validity is the reliable, operational bar: the document is well-formed and
        free of structural errors (``missing-required`` / ``cardinality`` / ``choice``),
        i.e. its hierarchy is complete and navigable. Value-quality errors (``allowed-values``,
        ``invalid-type``) do not affect it — those are the gap between minimal and full
        (:attr:`is_valid`) validity. Summary trees and import resolution gate on this, not
        on full validity. Structural vs value-quality is the same split used by
        :attr:`import_blocking_errors` / :attr:`import_nonblocking_error_types`.
        """
        return self.is_well_formed and not self.import_blocking_errors

    # -------------------------------------------------------------------------
    @property
    def imports_resolved(self) -> bool:
        """bool: True when all imports resolved (``content_state >= IMPORTS_RESOLVED``)."""
        return self.content_state >= ContentState.IMPORTS_RESOLVED

    # -------------------------------------------------------------------------
    @property
    def import_blocking_errors(self) -> list[dict]:
        """list[dict]: Validation errors that block import resolution.

        Every error from the most recent :meth:`validate` whose ``error-type`` is *not*
        on the non-blocking allow-list (:attr:`import_nonblocking_error_types`). Empty
        when the document is valid, or when its only errors are non-blocking (e.g.
        ``allowed-values`` / ``invalid-type``) — in which case :meth:`validate` still
        resolves imports so ``import_list`` is populated. See docs/VALIDATION.md.
        """
        allow = self.import_nonblocking_error_types
        return [e for e in self.validation_errors if e.get("error-type") not in allow]

    # -------------------------------------------------------------------------
    @classmethod
    def loads(cls, content: str | dict, *, href: str | None = None):
        """Initialize an instance from in-memory OSCAL content.

        Args:
            content (str | dict, required): OSCAL content already in memory, as a
                serialized string or a dict.
            href (str | None, optional): URI identifying the original content
                source. Keyword-only. Defaults to None.

        Returns:
            OSCAL: A new instance populated from the content.
        """
        instance = cls.__new__(cls)
        instance.__init_common__()
        instance._origin       = "loads"
        instance.href_original = href if href else ""

        normalized_content = json.dumps(content) if isinstance(content, dict) else content
        if instance.initial_validation(normalized_content):
            instance.is_read_only = False

        return instance._upgrade_to_model_class()

    # -------------------------------------------------------------------------
    @classmethod
    def load(cls, source: str | os.PathLike | _ReadableSource, *, href: str | None = None):
        """Initialize an instance from a local file path or file-like object.

        Aligns with Python's conventional ``load(...)`` behavior (cf. ``json.load`` /
        ``pickle.load``): the source is a **local** path or a file-like object. Use
        ``loads(...)`` for in-memory strings/dicts, and ``acquire(...)`` for URI/reference
        sources (``http``/``https``/``file``/``ftp``/…) — ``load`` does not fetch remotely.

        Args:
            source (str | os.PathLike | file-like, required): A filesystem path or an
                object with a ``read()`` method.
            href (str | None, optional): URI label identifying the source; defaults to
                the path or the object's ``name``. Keyword-only. Defaults to None.

        Returns:
            OSCAL: A new instance populated from the loaded content.

        Raises:
            TypeError: If ``source`` is neither path-like nor file-like.
        """
        instance = cls.__new__(cls)
        instance.__init_common__()
        instance._origin = "load"

        content = ""
        resolved_href = href if href else ""

        if isinstance(source, _ReadableSource):
            payload = source.read()
            if isinstance(payload, (bytes, bytearray)):
                content = payload.decode("utf-8", errors="replace")
            else:
                content = str(payload)
            if not resolved_href:
                resolved_href = str(getattr(source, "name", ""))
        elif isinstance(source, (str, os.PathLike)):
            path = os.fspath(source)
            # load() reads local sources only. A string carrying a real URI scheme (length
            # > 1, so a Windows drive letter like "C:" is still a path) is a remote source —
            # flag the misuse clearly instead of silently reading a nonexistent file and
            # reporting "format unknown"; the caller should use acquire().
            if isinstance(source, str):
                scheme = urlparse(source).scheme
                if scheme and len(scheme) > 1:
                    logger.error(f"load() received a URL ('{source}') but reads local files only; "
                                 "use acquire() for http/https/file/URI sources.")
            content = getfile(path)
            if not resolved_href:
                resolved_href = path
        else:
            raise TypeError(
                f"load() expected path-like or file-like object — got {type(source).__name__}"
            )

        instance.href_original = resolved_href
        if instance.initial_validation(content):
            instance.is_read_only = False

        return instance._upgrade_to_model_class()

    # -------------------------------------------------------------------------
    @classmethod
    def acquire(cls, source: str | dict | OscalRef | list, *, cache: "CacheDirective | None" = None):
        """
        Acquire OSCAL content from one or more URI/reference sources.

        The sources are treated as an ordered fallback list; the first that
        resolves successfully is used.

        Args:
            source (str | dict | OscalRef | list, required): The reference(s) to
                acquire. May be a URI/path string, an ``OscalRef``, a reference dict
                containing at least ``"href"``, or a list mixing any of these.
            cache (CacheDirective | None, optional): Caching directive applied to
                remote fetches (e.g. ``CacheDirective.never()``,
                ``CacheDirective.refresh_now()``). Keyword-only. Defaults to the
                standard 24h behavior.

        Returns:
            OSCAL: A new instance populated from the first resolvable source.
        """

        instance = cls.__new__(cls)
        instance.__init_common__()
        instance._origin       = "acquire"
        instance._refs = _normalize_refs(source)

        instance.href_original = instance._refs[0].href if instance._refs else ""
        content = load_content(instance._refs, cache_directive=cache)
        instance.initial_validation(content)
        return instance._upgrade_to_model_class()

    # -------------------------------------------------------------------------
    @classmethod
    def from_string(cls, content: str, *, href: str | None = None):
        """Explicit constructor for in-memory OSCAL string content.

        Args:
            content (str, required): Serialized OSCAL content.
            href (str | None, optional): URI identifying the source. Keyword-only.
                Defaults to None.

        Returns:
            OSCAL: A new instance (delegates to :meth:`loads`).
        """
        return cls.loads(content, href=href)

    # # -------------------------------------------------------------------------
    # @classmethod
    # def from_dict(cls, content: dict, *, href: str | None = None):
    #     """Explicit constructor for in-memory OSCAL dictionary content."""
    #     return cls.loads(content, href=href)

    # -------------------------------------------------------------------------
    @classmethod
    def open(cls, source: str | os.PathLike | dict | OscalRef | list | _ReadableSource,
             *, href: str | None = None):
        """Universal constructor — inspects the source type and delegates to
        the appropriate loader.

        Delegates to:
            load()    — file-like objects (anything with .read()), PathLike
                        objects, and bare string paths (no URI scheme)
            acquire() — URI strings (http/https/file/ftp/...), OscalRef,
                        reference dicts, and fallback lists

        Args:
            source (str | os.PathLike | dict | OscalRef | list | file-like, required):
                Any supported OSCAL source. String values with a URI scheme are
                acquired; bare paths and file-like objects are loaded.
            href (str | None, optional): URI label passed through to ``load()`` when
                applicable. Keyword-only. Defaults to None.

        Returns:
            OSCAL: A new instance from the appropriate loader.
        """
        if isinstance(source, _ReadableSource) or isinstance(source, os.PathLike):
            return cls.load(source, href=href)
        if isinstance(source, str):
            parsed = urlparse(source)
            if parsed.scheme and len(parsed.scheme) > 1:
                return cls.acquire(source)
            return cls.load(source, href=href)
        # OscalRef, dict with href, or list — all handled by acquire
        return cls.acquire(source)

    # -------------------------------------------------------------------------
    @classmethod
    def new(cls, title: str, version: str = "", published: str = ""):
        """Create a new OSCAL document from a template.

        Must be called on a specific model class (``Catalog.new()``,
        ``Profile.new()``, etc.), not on ``OSCAL`` directly. The new document is given its
        own fresh root ``uuid`` and ``last-modified`` (:meth:`_stamp_revision`) so it never
        carries the packaged stub template's shared placeholder uuid.

        Args:
            title (str, required): Document title (stored in metadata).
            version (str, optional): Document version (stored in metadata).
                Defaults to "".
            published (str, optional): Publication date (stored in metadata).
                Defaults to "".

        Returns:
            OSCAL: A new editable instance of the model subclass.

        Raises:
            TypeError: If called on the ``OSCAL`` base class instead of a subclass.
        """
        if cls is OSCAL:
            raise TypeError(
                "OSCAL.new() requires a specific model class. "
                "Use Catalog.new(), Profile.new(), etc."
            )
        # The OSCAL model name rarely equals the lowercased class name (e.g. SSP ->
        # system-security-plan, Mapping -> mapping-collection). Use the authoritative
        # class->name mapping from the model registry; only catalog/profile coincide with
        # the lowercased class name, so a bare .lower() silently stubbed the other six.
        model    = next((name for name, kls in _MODEL_REGISTRY.items() if kls is cls),
                        cls.__name__.lower())
        instance = create_new_oscal_content(model, title, version, published)
        if instance is None:
            instance = cls.__new__(cls)
            instance.__init_common__()
            instance._origin = "new"
            instance.model   = model
            return instance
        instance.__class__ = cls
        instance._init_common()
        instance._origin      = "new"
        instance.is_read_only = False
        # The template ships a fixed placeholder uuid (shared by every new document of a
        # model); give this instance its own identity so it never leaks into real content.
        instance._stamp_revision()
        return instance

    # -------------------------------------------------------------------------
    def dump(self, filename: str="", format: str="", pretty_print: bool=False) -> bool:
        """
        Write the current OSCAL content to a file.
        With no parameters, saves to the original location in the original format.
        This will save to any valid filename, even if the file extension does not match the format.
        Output keys/elements are emitted in canonical metaschema order (see :meth:`dumps`).

        Args:
            filename (str, optional): Path to write to. Defaults to the original
                source location when empty.
            format (str, optional): Output format — one of ``OSCAL_FORMATS``
                ("xml", "json", "yaml", "yml"). Defaults to the original format when empty.
            pretty_print (bool, optional): Whether to pretty-print the output.
                Defaults to False.

        Returns:
            bool: True if the write succeeded, False otherwise.
        """
        status = False
        content = ""

        # if no format is passed, use the original format if it is valid
        if format == "":
            logger.debug("No format specified for dump; will use original format if valid.")
            format = self.original_format
            if format not in OSCAL_FORMATS:
                logger.error(f"No format specified and original format ({format}) is not a valid OSCAL format. Cannot save without a valid format.")
                return False

        # if no filename is passed, use the original location if available
        if filename == "":
            logger.debug("No filename specified for dump; will use original location if available.")
            filename = self.href if self.href else self.href_original
            if filename == "":
                logger.error("No filename specified and no valid original location available. Cannot save without a filename.")
                return False

        # Ensure the directory exists
        file_path = os.path.dirname(os.path.abspath(filename))
        if not chkdir(file_path, make_if_not_present=True):
            logger.error(f"Directory does not exist and could not be created: {os.path.dirname(file_path)}")
            return False

        logger.debug(f"Writing content as {filename} in OSCAL {format.upper()} format.")
        content = self.dumps(format=format, pretty_print=pretty_print)

        if not content:
            logger.error(f"Serialization to {format.upper()} produced no content. Cannot save.")
            return False

        status = putfile(filename, content)

        if status:
            logger.info(f"Content successfully written to {filename}.")
        else:
            logger.error(f"Failed to write content to {filename}.")

        return status

    # -------------------------------------------------------------------------
    def __repr__(self):
        """A concise string representation showing key metadata and validation status."""
        ret_value = ""
        ret_value += "✅" if self.is_valid else "⚠️"

        ret_value += f" OSCAL[{self.model}:{self.oscal_version} {self.original_format.upper()}] {self.title})"

        return ret_value

    # -------------------------------------------------------------------------
    def __bool__(self) -> bool:
        """Return True if the content is valid, False otherwise."""
        return self.content_state >= ContentState.VALID

    # -------------------------------------------------------------------------
    def __str__(self):
        """A more detailed string representation showing key metadata and validation status."""
        ret_value = ""
        ret_value += "✅" if self.content_state >= ContentState.VALID else "⚠️"
        ret_value += f" {self.model}:" if self.model else ""
        ret_value += f" {self.title}" if self.title else " [Untitled]"
        ret_value += f" | Version: {self.version}" if self.version else ""
        ret_value += f" | Published: {self.published}" if self.published else ""
        ret_value += f"\nSource File: {self.href_original}" if self.href_original else ""
        if self.content_state < ContentState.VALID:
            next_val = self.content_state.value + 1
            if next_val in ContentState._value2member_map_:
                ret_value += f"\nFailed at: {ContentState(next_val).name}"
        if self.content_state >= ContentState.IMPORTS_RESOLVED:
            ret_value += f"\nImports Resolved: {len(self.import_list)} import(s) found."
            for child in self.import_list:
                href   = child.get("href_valid") or child.get("href_original", "")
                status = child.get("status", ImportState.NOT_LOADED)
                ret_value += f"\n    [{status}] {href}"
                failure = child.get("failure")
                if failure:
                    ret_value += f" — {failure.message}"
                for item in child.get("href_list", []):
                    item_href   = item.get("href", "")
                    item_status = item.get("status")
                    marker      = "" if item.get("original", True) else " [retry]"
                    if item_status:
                        ret_value += f"\n        [{item_status}]{marker} {item_href}"
                    else:
                        ret_value += f"\n        [not tried]{marker} {item_href}"

        return ret_value

    # -------------------------------------------------------------------------
    def _import_entry_view(self, entry: dict) -> dict:
        """Safe copy of an import_list entry, shaped like an import_tree node.

        The live ``object`` is replaced by ``object_uuid`` plus the six object-summary
        fields (see :attr:`import_tree` for the full field schema); only the recursive
        ``imports`` key is omitted, since these are flat entry lists. Callers cannot
        mutate resolution state through the copy, and the (potentially large) imported
        documents stay out of the payload; use :meth:`get_oscal_object` with
        ``object_uuid`` to obtain the live document when one is actually needed.
        """
        obj = entry.get("object")
        view = {k: v for k, v in entry.items() if k != "object"}
        view["object_uuid"] = obj.uuid if obj is not None else None
        view.update(self._object_summary(obj))
        return copy.deepcopy(view)

    # -------------------------------------------------------------------------
    @property
    def failed_imports(self) -> list[dict]:
        """Return import_list entries that failed, each carrying a populated 'failure' field.

        These are blocking: while any failed import remains, content_state stays
        at VALID and imports_resolved is False.

        Each entry is a safe copy shaped like an :attr:`import_tree` node (same field
        schema, but a flat list without the recursive ``imports`` key). Exception: a
        failed import never acquires its document, so for every entry here ``object_uuid``
        is always ``None`` and the six summary fields (``model``, ``title``,
        ``oscal_version``, ``version``, ``published``, ``last_modified``) are always ``""``.
        """
        return [self._import_entry_view(e) for e in self.import_list if e.get("failure") is not None]

    # -------------------------------------------------------------------------
    @property
    def duplicate_imports(self) -> list[dict]:
        """Return import_list entries detected as duplicates of an earlier import.

        Duplicates are non-blocking — they do NOT prevent imports_resolved from
        becoming True — but they remain available for the caller to act on via
        retry_import (supply a different source), ignore_import, or remove_import.

        Each entry is a safe copy shaped like an :attr:`import_tree` node (same field
        schema, but a flat list without the recursive ``imports`` key). Exception: a
        duplicate entry holds no document of its own (the original READY entry carries
        it), so for every entry here ``object_uuid`` is always ``None`` and the six
        summary fields (``model``, ``title``, ``oscal_version``, ``version``,
        ``published``, ``last_modified``) are always ``""``.
        """
        return [self._import_entry_view(e) for e in self.import_list
                if e.get("status") == ImportState.DUPLICATE]

    # -------------------------------------------------------------------------
    @property
    def unresolved_imports(self) -> list[dict]:
        """Return import_list entries that still warrant user attention.

        Includes failed imports (INVALID) and duplicates (DUPLICATE).  Excludes
        READY (resolved) and IGNORED (explicitly dismissed by the caller).

        This is the signal a UI should use to decide whether to keep showing
        import-resolution affordances.  It stays non-empty while there is still
        something the user can act on — even when ``imports_resolved`` is already
        True because the only remaining items are non-blocking duplicates.
        Once every entry is READY or IGNORED, this list is empty and the
        resolution UI can close.

        Each entry is a safe copy shaped like an :attr:`import_tree` node (same field
        schema, but a flat list without the recursive ``imports`` key). Exception:
        unresolved entries (failed or duplicate) never carry a loaded document, so for
        every entry here ``object_uuid`` is always ``None`` and the six summary fields
        (``model``, ``title``, ``oscal_version``, ``version``, ``published``,
        ``last_modified``) are always ``""``.
        """
        actionable = (ImportState.INVALID, ImportState.DUPLICATE)
        return [self._import_entry_view(e) for e in self.import_list
                if e.get("status") in actionable]

    # -------------------------------------------------------------------------
    def retry_import(self, failed_href: str, replacement_href: str) -> bool:
        """Retry a failed import identified by href, using a replacement source.

        The failed import is matched by href (original or previously resolved),
        then re-attempted using ``replacement_href`` (resolved relative to this
        document's location).

        Args:
            failed_href (str, required): The href of the failed import to retry.
            replacement_href (str, required): The replacement href to attempt.

        Returns:
            bool: True if the import was successfully resolved on retry, False otherwise.
        """
        if not failed_href or not replacement_href:
            logger.warning("retry_import requires both failed_href and replacement_href.")
            return False

        candidates = _find_import_candidates(self.import_list, failed_href)
        if not candidates:
            logger.warning(f"Failed import href '{failed_href}' not found. Cannot retry.")
            return False
        target_entry = _pick_import_target(candidates)

        src = self.href or self.href_original
        if src:
            parsed_src = urlparse(src)
            if parsed_src.scheme and len(parsed_src.scheme) > 1:
                base_path = src.rsplit("/", 1)[0] + "/"
            else:
                base_path = os.path.dirname(os.path.abspath(src))
        else:
            base_path = os.getcwd()

        resolved = _resolve_href(base_path, replacement_href)
        logger.info(f"Retrying import '{failed_href}' with replacement '{resolved}'")

        # Reject immediately if the replacement resolves to a file already held by a
        # different READY import.  The target_entry itself is excluded from the check
        # so that retrying with the same file that was previously successful (e.g.
        # restoring an entry after it was accidentally overwritten) is not blocked.
        already_loaded: set[str] = {
            e["href_valid"]
            for e in self.import_list
            if e.get("status") == ImportState.READY
            and e is not target_entry
            and e.get("href_valid")
        }
        if resolved in already_loaded:
            msg = f"'{resolved}' is already loaded by another import in this document."
            retry_item: dict = {
                "href": resolved, "original": False, "status": ImportState.INVALID,
                "outcome": ImportFailureCode.ALREADY_IMPORTED, "message": msg,
                "attempts": [{"uri": resolved, "status": ImportState.INVALID,
                              "code": ImportFailureCode.ALREADY_IMPORTED,
                              "http_status": None, "validation": None, "message": msg}]}
            target_entry["href_valid"] = ""
            target_entry["object"]     = None
            target_entry["is_valid"]   = False
            target_entry["status"]     = ImportState.INVALID
            target_entry["failure"]    = ImportFailure(
                code=ImportFailureCode.ALREADY_IMPORTED,
                href_original=target_entry.get("href_original", failed_href),
                uri=resolved,
                message=msg,
            )
            target_entry.setdefault("href_list", []).append(retry_item)
            self._import_tree = None
            self._after_import_resolution_changed()
            return False

        retry_item: dict = {"href": resolved, "original": False,
                            "status": ImportState.NOT_ATTEMPTED, "outcome": None,
                            "message": "", "attempts": []}
        attempt: dict = {"uri": resolved, "status": ImportState.INVALID, "code": None,
                         "http_status": None, "validation": None, "message": ""}
        try:
            child = OSCAL.acquire(resolved)
            if child.is_minimally_valid:
                attempt.update(status=ImportState.READY, code=None,
                               validation=self._validation_summary(child))
                retry_item["status"]        = ImportState.READY
                retry_item["outcome"]       = None
                target_entry["href_valid"]  = resolved
                target_entry["object"]      = child
                target_entry["is_valid"]    = True
                target_entry["is_local"]    = child.is_local
                target_entry["is_remote"]   = child.is_remote
                target_entry["is_cached"]   = child.is_cached
                target_entry["status"]      = ImportState.READY
                target_entry["failure"]     = None
            else:
                val = self._validation_summary(child)
                msg = "Replacement content loaded but is not minimally-valid OSCAL"
                attempt.update(code=ImportFailureCode.CONTENT_INVALID, validation=val, message=msg)
                retry_item["status"]       = ImportState.INVALID
                retry_item["outcome"]      = ImportFailureCode.CONTENT_INVALID
                retry_item["message"]      = msg
                target_entry["href_valid"] = ""
                target_entry["object"]     = None
                target_entry["is_valid"]   = False
                target_entry["status"]     = ImportState.INVALID
                target_entry["failure"]    = ImportFailure(
                    code=ImportFailureCode.CONTENT_INVALID,
                    href_original=target_entry.get("href_original", failed_href),
                    uri=resolved,
                    validation=val,
                    message=msg,
                )
        except ImportLoadError as exc:
            attempt.update(code=exc.code, http_status=getattr(exc, "http_status", None),
                           message=str(exc))
            retry_item["status"]       = ImportState.INVALID
            retry_item["outcome"]      = exc.code
            retry_item["message"]      = str(exc)
            target_entry["href_valid"] = ""
            target_entry["object"]     = None
            target_entry["is_valid"]   = False
            target_entry["status"]     = ImportState.INVALID
            target_entry["failure"]    = ImportFailure(
                code=exc.code,
                href_original=target_entry.get("href_original", failed_href),
                uri=exc.uri,
                http_status=getattr(exc, "http_status", None),
                message=str(exc),
            )
        retry_item["attempts"].append(attempt)
        target_entry.setdefault("href_list", []).append(retry_item)
        self._import_tree = None
        self._after_import_resolution_changed()
        return target_entry["status"] == ImportState.READY

    # -------------------------------------------------------------------------
    def retry_imports(self, failed_href: str, replacement_href: str) -> bool:
        """Compatibility alias for :meth:`retry_import` (plural method name).

        Args:
            failed_href (str, required): The href of the failed import to retry.
            replacement_href (str, required): The replacement href to attempt.

        Returns:
            bool: True if the import was successfully resolved on retry, False otherwise.
        """
        return self.retry_import(failed_href, replacement_href)

    # -------------------------------------------------------------------------
    def _refresh_content_state(self) -> None:
        """Recompute content_state after import_list has been mutated.

        Advances to IMPORTS_RESOLVED when no INVALID entries remain.
        Reverts to VALID when an entry that was previously resolved has become INVALID.
        DUPLICATE and IGNORED entries are treated as non-blocking.
        """
        has_invalid = any(e.get("status") == ImportState.INVALID for e in self.import_list)
        if self.is_valid and not has_invalid:
            self.content_state = ContentState.IMPORTS_RESOLVED
        elif self.content_state >= ContentState.IMPORTS_RESOLVED:
            self.content_state = ContentState.VALID

    # -------------------------------------------------------------------------
    def ignore_import(self, href: str) -> bool:
        """Mark an import as intentionally ignored.

        The entry remains in import_list with status IGNORED.  Like DUPLICATE,
        IGNORED entries are treated as non-blocking: once all remaining entries
        are READY, DUPLICATE, or IGNORED, content_state advances to
        IMPORTS_RESOLVED.

        Typical use: the caller presents a DUPLICATE entry to the user and the
        user explicitly chooses to ignore it rather than supply a replacement.

        The same priority ordering used by retry_import applies when multiple
        entries share the same href — DUPLICATE and INVALID are preferred over
        READY.

        Args:
            href: Any href that identifies the entry (href_original, href_valid,
                  failure.uri, or an href_list item href).

        Returns:
            True if an entry was found and updated, False if no match was found.
        """
        candidates = _find_import_candidates(self.import_list, href)
        if not candidates:
            logger.warning(f"ignore_import: href '{href}' not found in import_list.")
            return False

        target = _pick_import_target(candidates)
        target["status"]  = ImportState.IGNORED
        target["failure"] = None

        # Update the cached tree node in-place rather than discarding the tree.
        # import_list[i] corresponds to import_tree["imports"][i], so the index
        # is the reliable key.
        if self._import_tree is not None:
            idx = self.import_list.index(target)
            tree_imports = self._import_tree.get("imports", [])
            if idx < len(tree_imports):
                tree_imports[idx]["status"]  = ImportState.IGNORED
                tree_imports[idx]["failure"] = None

        self._after_import_resolution_changed()
        logger.info(f"ignore_import: '{href}' marked as IGNORED.")
        return True

    # -------------------------------------------------------------------------
    def remove_import(self, href: str) -> bool:
        """Remove a first-level import statement from this document.

        Operates only on this document's own imports, never on descendants. The
        import *statement* is deleted from ``self._dict``; any back-matter resource
        it referenced via a URI fragment (``href="#uuid"``) is intentionally
        preserved. The affected part of the import tree is refreshed and any
        model-specific derived state (e.g. a Profile's resolved catalog) is reset
        via :meth:`_after_imports_changed`.

        Cardinality is enforced from :data:`_IMPORT_SPEC`:

        * Models with no top-level import (catalog, mapping-collection) — invalid.
        * Fixed-cardinality models where ``min == max`` (SSP/AP/AR require exactly
          one) — invalid; change that import with :meth:`retry_import` instead.
        * Otherwise the removal is rejected when it would drop the count of *real*
          imports (non-empty, non-``"#"`` href) below the model's minimum. Removing
          an empty placeholder is always allowed for variable-cardinality models.

        Args:
            href: Any href that identifies the import — its literal href (including
                a ``"#uuid"`` fragment or an empty ``""``/``"#"`` placeholder), or
                the resolved target href of the back-matter resource it references.

        Returns:
            True if an import was found and removed; False if not found, the
            cardinality forbids removal, or the content is read-only.
        """
        if not self._can_mutate("remove_import"):
            return False

        spec = _IMPORT_SPEC.get(self.model)
        if not spec or spec["path"] is None:
            logger.warning(f"remove_import: the {self.model} model has no top-level imports.")
            return False
        if spec["min"] == spec["max"]:
            logger.warning(
                f"remove_import: the {self.model} model requires exactly {spec['min']} "
                "import(s); its import is fixed — modify it with retry_import instead."
            )
            return False

        # Prefer an import_list entry (resolution-aware: DUPLICATE/INVALID are targeted
        # over READY when several share an href) so problematic imports are removed and
        # any prior retry_import fix on a sibling is preserved. Fall back to the raw
        # content when nothing is resolved yet (e.g. removing an empty placeholder).
        list_target = _pick_import_target(_find_import_candidates(self.import_list, href))
        if list_target is not None:
            target_href = str(list_target.get("href_original", "")).strip()
        else:
            raw_target = self._find_import_entry(href)
            if raw_target is None:
                logger.warning(f"remove_import: href '{href}' not found in this document's imports.")
                return False
            target_href = str(raw_target.get(spec["href"], "")).strip()

        is_placeholder = target_href in ("", "#")
        if not is_placeholder and self._real_import_count() - 1 < spec["min"]:
            logger.warning(
                f"remove_import: the {self.model} model requires at least {spec['min']} "
                f"import(s); '{href}' cannot be removed."
            )
            return False

        if list_target is not None:
            idx = self.import_list.index(list_target)
            dict_removed = _remove_import_from_dict(self._dict, self.model, self.import_list, list_target)
            # Keep the cached tree in step (import_list[i] ↔ import_tree.imports[i]).
            if self._import_tree is not None:
                tree_imports = self._import_tree.get("imports", [])
                if idx < len(tree_imports):
                    tree_imports.pop(idx)
            self.import_list.remove(list_target)
        else:
            dict_removed = self._remove_import_entry(spec, raw_target)
            self._import_tree = None

        if not dict_removed:
            logger.warning(
                f"remove_import: import statement for '{href}' could not be located "
                "in document content."
            )
            return False

        self.is_unsaved = True
        self._after_imports_changed()
        logger.info(f"remove_import: '{href}' removed from {self.model}.")
        return True

    # -------------------------------------------------------------------------
    # First-level import manipulation (add / remove) — shared across all models.
    # -------------------------------------------------------------------------
    def add_import(self, href: str, uuid: str = "", title: str = "", description: str = "",
                   props: list = [], version: str = "", remarks: str = "", *,
                   include_all: bool = False) -> ImportResult:
        """Add a first-level import to this document, backed by a back-matter resource.

        Uniform across every model; legality is governed by :data:`_IMPORT_SPEC`:

        * Models with no top-level import (catalog, mapping-collection) — ``invalid``.
        * Fixed-cardinality models where ``min == max`` (SSP/AP/AR) — ``invalid``; set
          their single import with :meth:`retry_import` instead of add/remove.
        * Otherwise an import is added while the count of *real* imports is below the
          model's ``max`` (unbounded when ``max`` is None).

        The import references a back-matter ``resource`` by UUID fragment
        (``href="#<uuid>"``): if a resource whose ``rlink`` already targets ``href``
        exists it is reused, otherwise one is created via :meth:`append_resource` with
        which this method shares its resource parameters (``uuid``/``title``/
        ``description``/``props``/``remarks``). The ``href`` becomes the resource's
        single ``rlink`` (with a best-effort ``media-type`` inferred from it), and
        ``version`` is appended to ``props`` as a ``prop`` named ``"version"``. An empty
        placeholder import (href ``""``/``"#"``) is filled in place; otherwise the entry
        is appended (list models) or set (single-import models). After placement the
        import tree and any derived state are refreshed via :meth:`_after_imports_changed`.

        Args:
            href (str, required): Reference to the imported OSCAL file (XML/JSON/YAML);
                becomes the created resource's ``rlink`` href.
            uuid (str, optional): UUID for the created resource; generated when empty.
                Ignored when an existing resource is reused. Mirrors :meth:`append_resource`.
            title (str, optional): Title for the created resource.
            description (str, optional): Description for the created resource.
            props (list, optional): Property dicts for the created resource; ``version``
                (below) is appended to these. Mirrors :meth:`append_resource`.
            version (str, optional): Convenience — appended to ``props`` as a ``prop``
                named ``"version"`` (resources have no native version field).
            remarks (str, optional): Remarks (markdown) for the created resource.
            include_all (bool, optional): Keyword-only, profile-only. When True a new
                profile import selects all controls via ``include-all`` instead of the
                default empty ``include-controls``/``with-ids`` placeholder. Ignored by
                models whose imports carry no selection. Defaults to False.

        Returns:
            ImportResult: ``status`` of "added", "replaced", "duplicate", "invalid",
                or "error", with the relevant ``entry`` and ``resource``.
        """
        if not href:
            logger.error("add_import: 'href' is required.")
            return ImportResult("error", message="'href' is required.")

        if not self._can_mutate("add_import"):
            return ImportResult("error", message="content is read-only or unavailable.")

        spec = _IMPORT_SPEC.get(self.model)
        if not spec or spec["path"] is None:
            return ImportResult(
                "invalid",
                message=f"the {self.model} model has no top-level imports; add_import is not applicable.",
            )
        if spec["min"] == spec["max"]:
            return ImportResult(
                "invalid",
                message=(f"the {self.model} model requires exactly {spec['min']} import(s); "
                         "its import is fixed — modify it with retry_import instead of add/remove."),
            )
        if spec["max"] is not None and self._real_import_count() >= spec["max"]:
            return ImportResult(
                "invalid",
                message=(f"the {self.model} model allows at most {spec['max']} import(s); "
                         "remove one before adding another."),
            )

        # Block duplicates among this document's own imports.
        existing = self._find_duplicate_import(href)
        if existing is not None:
            logger.error(f"add_import: '{href}' is already imported by this {self.model}.")
            return ImportResult("duplicate", entry=existing, message=f"'{href}' is already imported.")

        # Enforce import-type rules: only appropriate models may be imported here.
        rejected = self._reject_import_type(spec, href)
        if rejected is not None:
            logger.error(f"add_import: {rejected.message}")
            return rejected

        # Reuse a back-matter resource already targeting this href, else create one
        # through the shared append_resource path. The href becomes the resource's
        # single rlink and version is folded into props.
        resource = self._find_resource_by_href(href)
        if resource is None:
            rlink: dict[str, Any] = {"href": href}
            media_type = _infer_media_type(href)
            if media_type:
                rlink["media-type"] = media_type
            else:
                logger.debug(f"add_import: could not infer media-type for '{href}'.")
            res_props = list(props or [])
            if version:
                res_props.append({"name": "version", "value": version})
            created = self.append_resource(
                uuid=uuid, title=title, description=description,
                props=res_props, rlinks=[rlink], remarks=remarks,
            )
            if created is None:
                logger.error(f"add_import: failed to add back-matter resource for '{href}'.")
                return ImportResult("error", message="failed to add back-matter resource.")
            # append_resource returns a safe copy; carry the live stored resource so the
            # import fragment and the ImportResult reference the same object.
            resource = self._find_resource_by_href(href) or created

        import_entry: dict[str, Any] = {spec["href"]: f"#{resource['uuid']}"}
        import_entry.update(self._new_import_body(include_all=include_all))

        status = self._place_import_entry(spec, import_entry)
        if status is None:
            logger.error(f"add_import: failed to place import entry for '{href}'.")
            return ImportResult("error", message="failed to place import entry.")

        # Refresh the import tree so the new import is loaded/validated, then reset
        # any model-specific derived state.
        self._import_tree = None
        self.resolve_imports()
        self._after_imports_changed()
        logger.info(f"add_import: {status} import '{href}' as resource {resource['uuid']}.")
        return ImportResult(status, entry=import_entry, resource=resource)

    # -------------------------------------------------------------------------
    def update_import(self, *, title: Optional[str] = None, description: Optional[str] = None,
                      props: Optional[list] = None, rlinks: Optional[list] = None,
                      remarks: Optional[str] = None, new_resource: bool = True) -> ImportResult:
        """Modify the single import of a one-import model (SSP, AP, AR, or POA&M).

        These models carry exactly one import (POA&M: at most one), so :meth:`add_import`
        and :meth:`remove_import` do not apply — this is how their import is changed. It
        takes the same resource fields as :meth:`update_resource` (``title``,
        ``description``, ``props``, ``rlinks``, ``remarks`` — ``None`` leaves a field
        unchanged; arrays replace wholesale) plus ``new_resource``. The behavior depends
        on what the existing import points at:

        * **No import yet** (only possible for POA&M): the call is forwarded to
          :meth:`add_import` (``new_resource`` does not apply and is omitted); the import
          target's href is taken from the first supplied ``rlink``.
        * **Import is a direct URI** (or an empty ``""``/``"#"`` placeholder): a new
          back-matter resource is created (via :meth:`append_resource`) — its ``rlink`` is
          the supplied ``rlinks`` when given, otherwise the existing URI — and the import's
          href is repointed to that resource's ``#uuid``. (``new_resource`` does not apply:
          there is no backing resource to update.) Status: "replaced".
        * **Import is a ``#uuid`` fragment**:

          - ``new_resource=True`` (default): a brand-new resource with a new UUID is
            created via :meth:`append_resource` from the supplied fields, and the import's
            href is repointed to it. The prior resource is **left in place** — it is not
            deleted, because other content may reference it (including OSCAL documents not
            currently loaded that import this one and cite that resource by UUID). Because
            the new resource is built only from the fields you pass, supply ``rlinks`` (and
            any props) for the new target; read the old resource first with
            :meth:`get_resource_by_uuid` if you want to carry values forward. Status:
            "replaced".
          - ``new_resource=False``: the existing resource is edited in place via
            :meth:`update_resource` (same wholesale array-replacement semantics and
            data-loss caveats — see that method). The import's href is unchanged. Status:
            "updated".

        Args:
            title (str | None, optional): Resource title; ``""`` removes it.
            description (str | None, optional): Resource description; ``""`` removes it.
            props (list | None, optional): Replacement property dicts.
            rlinks (list | None, optional): Replacement ``rlink`` dicts (``href`` plus
                optional ``media-type``/``hashes``). Also the source of the import target's
                href when creating a resource or bootstrapping a POA&M import.
            remarks (str | None, optional): Resource remarks (markdown); ``""`` removes it.
            new_resource (bool, optional): When the import already references a ``#uuid``
                resource, True (default) creates a new resource and repoints; False edits
                the existing resource in place. Ignored for the direct-URI/placeholder and
                no-import cases. Defaults to True.

        Returns:
            ImportResult: ``status`` "added"/"replaced"/"updated" on success (``ok`` True),
                or "invalid"/"error" otherwise, carrying the import ``entry`` and the
                created/updated ``resource``.
        """
        if not self._can_mutate("update_import"):
            return ImportResult("error", message="content is read-only or unavailable.")

        spec = _IMPORT_SPEC.get(self.model)
        if not spec or spec["path"] is None or spec["max"] != 1:
            return ImportResult(
                "invalid",
                message=("update_import applies only to single-import models "
                         "(system-security-plan, assessment-plan, assessment-results, "
                         "plan-of-action-and-milestones)."),
            )

        # Enforce import-type rules when repointing to a new target (supplied via rlinks).
        # (The no-import bootstrap path below delegates to add_import, which gates its own
        # href; the in-place metadata edit with no rlinks leaves the target unchanged.)
        if rlinks:
            rejected = self._reject_import_type(spec, str(rlinks[0].get("href", "")).strip())
            if rejected is not None:
                logger.error(f"update_import: {rejected.message}")
                return rejected

        key = spec["href"]
        entries = self._import_entries()

        # No import present. Only POA&M (min 0) can legitimately be here; bootstrap via
        # add_import using the href from the supplied rlink.
        if not entries:
            if spec["min"] != 0:
                return ImportResult("error", message=f"the {self.model} is missing its required import.")
            target_href = str(rlinks[0].get("href", "")).strip() if rlinks else ""
            if not target_href:
                return ImportResult(
                    "error",
                    message="no existing import and no rlink href supplied to create one.",
                )
            return self.add_import(
                target_href, title=title or "", description=description or "",
                props=list(props or []), remarks=remarks or "",
            )

        imp = entries[0]
        current = str(imp.get(key, "")).strip()

        if current.startswith("#") and len(current) > 1 and not new_resource:
            # Edit the existing resource in place; the import href is unchanged.
            resource = self.update_resource(
                current[1:], title=title, description=description,
                props=props, rlinks=rlinks, remarks=remarks,
            )
            if resource is None:
                return ImportResult(
                    "error",
                    message=f"could not update resource '{current[1:]}' referenced by the import.",
                )
            status = "updated"
        else:
            # Create a new resource and repoint the import's href at it. Covers: an
            # existing #uuid fragment with new_resource=True, a direct-URI import, and an
            # empty/# placeholder. The prior resource (if any) is intentionally preserved.
            fallback_uri = current if (current and not current.startswith("#")) else ""
            resource = self._make_import_resource(rlinks, title, description, props, remarks, fallback_uri)
            if resource is None:
                return ImportResult("error", message="failed to create back-matter resource for the import.")
            if not self.put(f"{spec['path']}/{key}", f"#{resource['uuid']}"):
                return ImportResult("error", message="failed to repoint the import href.")
            status = "replaced"

        self._import_tree = None
        self.resolve_imports()
        self._after_imports_changed()
        entry_copy = copy.deepcopy(self._import_entries()[0]) if self._import_entries() else None
        logger.info(f"update_import: {status} import for {self.model}.")
        return ImportResult(status, entry=entry_copy, resource=resource)

    # -------------------------------------------------------------------------
    def _make_import_resource(self, rlinks: Optional[list], title: Optional[str],
                              description: Optional[str], props: Optional[list],
                              remarks: Optional[str], fallback_uri: str) -> Optional[dict]:
        """Create a back-matter resource for an import target via :meth:`append_resource`.

        The resource's ``rlinks`` are the supplied *rlinks* (key-filtered) when given,
        else a single rlink to *fallback_uri* (with inferred media-type) when non-empty,
        else none. Returns the created resource (safe copy), or None on failure.
        """
        if rlinks:
            rls = [
                {k: v for k, v in rl.items() if k in ("href", "media-type", "hashes")}
                for rl in rlinks
            ]
        elif fallback_uri:
            rl: dict[str, Any] = {"href": fallback_uri}
            media_type = _infer_media_type(fallback_uri)
            if media_type:
                rl["media-type"] = media_type
            rls = [rl]
        else:
            rls = []
        return self.append_resource(
            title=title or "", description=description or "",
            props=list(props or []), rlinks=rls, remarks=remarks or "",
        )

    # -------------------------------------------------------------------------
    def _new_import_body(self, include_all: bool = False) -> dict:
        """Extra keys to seed a new import entry beyond its href.

        Base returns ``{}`` (most models' imports carry no body);
        :class:`~oscal.oscal_controls.Profile` overrides this to supply a control
        selection. ``include_all`` is honored only by models that support it.
        """
        return {}

    # -------------------------------------------------------------------------
    def _import_root(self) -> dict:
        """The live model-root dict (``self._dict[self.model]``), or ``{}``."""
        if isinstance(self._dict, dict):
            root = self._dict.get(self.model)
            if isinstance(root, dict):
                return root
        return {}

    # -------------------------------------------------------------------------
    def _import_entries(self) -> list[dict]:
        """Raw first-level import entry dicts currently present in the content.

        A single-object import location (import-profile/-ssp/-ap) is wrapped in a
        one-element list; a missing or empty location yields ``[]``.
        """
        spec = _IMPORT_SPEC.get(self.model)
        if not spec or spec["path"] is None:
            return []
        item = self._import_root().get(spec["path"])
        if spec["single"]:
            return [item] if isinstance(item, dict) else []
        return [e for e in item if isinstance(e, dict)] if isinstance(item, list) else []

    # -------------------------------------------------------------------------
    def _real_import_count(self) -> int:
        """Count first-level imports with a real (non-empty, non-``"#"``) href."""
        spec = _IMPORT_SPEC.get(self.model)
        key = spec["href"] if spec else "href"
        return sum(1 for e in self._import_entries()
                   if str(e.get(key, "")).strip() not in ("", "#"))

    # -------------------------------------------------------------------------
    def _find_import_entry(self, href: str) -> Optional[dict]:
        """Return the raw first-level import entry identified by *href*, or None.

        Matches an import whose literal href equals *href* (covering ``""``/``"#"``
        placeholders and ``"#uuid"`` fragments), or whose referenced back-matter
        resource resolves to the same target as *href*.
        """
        spec = _IMPORT_SPEC.get(self.model)
        if not spec:
            return None
        key = spec["href"]
        entries = self._import_entries()

        # 1) literal href match (placeholders, fragments, or direct href).
        for imp in entries:
            if str(imp.get(key, "")).strip() == str(href).strip():
                return imp

        # 2) resolved-target match (import references a resource whose rlink → href).
        resolved = self._resolve_import_href(href)
        resources = self._import_root().get("back-matter", {}).get("resources", [])
        res_by_uuid = {r.get("uuid"): r for r in resources if isinstance(r, dict)}
        for imp in entries:
            imp_href = str(imp.get(key, "")).strip()
            if imp_href.startswith("#"):
                res = res_by_uuid.get(imp_href[1:])
                for rlink in (res.get("rlinks", []) if res else []):
                    if self._resolve_import_href(str(rlink.get("href", ""))) == resolved:
                        return imp
            elif imp_href and self._resolve_import_href(imp_href) == resolved:
                return imp
        return None

    # -------------------------------------------------------------------------
    def _remove_import_entry(self, spec: dict, target: dict) -> bool:
        """Delete the *target* import entry from the content per its model *spec*."""
        path = spec["path"]
        root = self._import_root()
        if spec["single"]:
            if root.get(path) is target or root.get(path) == target:
                del root[path]
                return True
            return False
        container = root.get(path)
        if isinstance(container, list):
            for i, imp in enumerate(container):
                if imp is target:
                    container.pop(i)
                    return True
        return False

    # -------------------------------------------------------------------------
    def _import_base_path(self) -> str:
        """Directory/base URL used to resolve this document's relative import hrefs.

        The directory of this document's own href (or working directory when it has no
        href). Shared by :meth:`resolve_imports` and the add/update import type gate.
        """
        src = self.href or self.href_original
        if not src:
            return os.getcwd()
        parsed_src = urlparse(src)
        if parsed_src.scheme and len(parsed_src.scheme) > 1:  # real URL (not a drive letter)
            return src.rsplit("/", 1)[0] + "/"
        return os.path.dirname(os.path.abspath(src))

    # -------------------------------------------------------------------------
    def _peek_import_model(self, href: str) -> Optional[str]:
        """Best-effort load of *href* (relative to this document) → its OSCAL model.

        Returns the imported document's ``model``, or None when it is a fragment ref, is
        blank, or cannot be loaded/classified. The load is registry-shared with
        :meth:`resolve_imports`, so a subsequent resolve reuses it rather than re-fetching.
        Used by the add/update import type gate to reject inappropriate imports before
        committing them.
        """
        if not href or href.startswith("#"):
            return None
        resolved = _resolve_href(self._import_base_path(), href)
        try:
            return self._acquire_shared(resolved).model or None
        except Exception as exc:  # load failures are handled downstream by resolve_imports
            logger.debug(f"_peek_import_model: could not load '{href}': {exc}")
            return None

    # -------------------------------------------------------------------------
    def _reject_import_type(self, spec: dict, href: str) -> Optional["ImportResult"]:
        """Return an ``invalid`` ImportResult when *href*'s model is not importable here.

        Enforces per-model import-type rules (``spec['allowed_imports']``): the target is
        loaded (best-effort) and its model checked against the allow-set. Only a
        *positively determined* disallowed model is rejected; an undeterminable target
        (unreachable/not-yet-OSCAL) is left to :meth:`resolve_imports` to flag. Returns
        None when the import type is acceptable (or cannot be determined).
        """
        allowed = spec.get("allowed_imports")
        if not allowed or not href or href.startswith("#"):
            return None
        model = self._peek_import_model(href)
        if model is not None and model not in allowed:
            return ImportResult(
                "invalid",
                message=(f"a {self.model} may import only "
                         f"{', '.join(sorted(allowed))}; '{href}' is a {model}."),
            )
        return None

    # -------------------------------------------------------------------------
    def _place_import_entry(self, spec: dict, import_entry: dict) -> Optional[str]:
        """Insert *import_entry* into the content, replacing an empty placeholder.

        Returns "replaced" when an existing placeholder/single-import slot was
        overwritten, "added" when a new entry was appended/created, or None on failure.
        """
        path = spec["path"]
        key = spec["href"]
        if spec["single"]:
            existed = path in self._import_root()
            if not self.put(path, import_entry, mode="replace"):
                return None
            return "replaced" if existed else "added"

        imports = self._import_root().get(path, [])
        placeholder_idx = next(
            (i for i, imp in enumerate(imports)
             if isinstance(imp, dict) and str(imp.get(key, "")).strip() in ("", "#")),
            None,
        )
        if placeholder_idx is not None:
            if not self.put(f"{path}/{placeholder_idx}", import_entry, mode="replace"):
                return None
            return "replaced"
        if not self.put(path, import_entry, mode="insert"):
            return None
        return "added"

    # -------------------------------------------------------------------------
    def _find_resource_by_href(self, href: str) -> Optional[dict]:
        """Return a back-matter resource whose ``rlink`` resolves to *href*, or None."""
        resolved = self._resolve_import_href(href)
        for res in self._import_root().get("back-matter", {}).get("resources", []):
            if not isinstance(res, dict):
                continue
            for rlink in res.get("rlinks", []):
                if isinstance(rlink, dict) and \
                        self._resolve_import_href(str(rlink.get("href", ""))) == resolved:
                    return res
        return None

    # -------------------------------------------------------------------------
    def _find_duplicate_import(self, href: str) -> Optional[dict]:
        """Return this document's own import that already targets *href*, or None.

        Fragment imports (``href="#uuid"``) are followed through back-matter to their
        ``rlink`` target(s); direct imports are compared by resolved href. Empty
        placeholders never count as duplicates.
        """
        spec = _IMPORT_SPEC.get(self.model)
        if not spec or spec["path"] is None:
            return None
        key = spec["href"]
        resolved_new = self._resolve_import_href(href)
        resources = self._import_root().get("back-matter", {}).get("resources", [])
        res_by_uuid = {r.get("uuid"): r for r in resources if isinstance(r, dict)}

        for imp in self._import_entries():
            imp_href = str(imp.get(key, "")).strip()
            if imp_href in ("", "#"):
                continue
            targets: list[str] = []
            if imp_href.startswith("#"):
                res = res_by_uuid.get(imp_href[1:])
                for rlink in (res.get("rlinks", []) if res else []):
                    rl_href = str(rlink.get("href", "")).strip()
                    if rl_href:
                        targets.append(self._resolve_import_href(rl_href))
            else:
                targets.append(self._resolve_import_href(imp_href))
            if resolved_new in targets:
                return imp
        return None

    # -------------------------------------------------------------------------
    def _after_imports_changed(self) -> None:
        """Refresh derived state after a first-level import was added or removed.

        Base behavior: recompute content_state from the (already updated) import_list,
        then fire :meth:`_on_content_mutated` so any model-specific derived state resets.
        The caller is responsible for bringing the import tree itself up to date first —
        :meth:`add_import` re-resolves so the new import is loaded, while
        :meth:`remove_import` patches import_list/import_tree in place (preserving any
        prior :meth:`retry_import` fix on a sibling). Subclasses with derived structures
        (e.g. :class:`~oscal.oscal_controls.Profile` with its controls_tree / resolved
        catalog) override this to rebuild them.
        """
        self._refresh_content_state()
        self._on_content_mutated()

    # -------------------------------------------------------------------------
    def _after_import_resolution_changed(self) -> None:
        """Refresh derived state after an import's *resolution* changed without editing the
        document (e.g. :meth:`retry_import` supplied a replacement source, or
        :meth:`ignore_import` marked an entry ignored).

        Distinct from :meth:`_after_imports_changed`: that hook is for structural edits to the
        document's own ``imports`` (add/remove), so it re-stamps the revision via
        :meth:`_on_content_mutated`. Resolution changes do **not** edit ``_dict`` — the same
        document now simply points at a located/ignored source — so this hook must NOT re-stamp
        the root uuid/last-modified. Base behavior is just to recompute ``content_state``;
        subclasses with derived structures (e.g. :class:`~oscal.oscal_controls.Profile` with its
        ``controls_tree``) override this to rebuild them from the updated ``import_list``.
        """
        self._refresh_content_state()

    # -------------------------------------------------------------------------
    def _identity_key(self) -> tuple | None:
        """Return this document's composite content-identity key, or None.

        The key is ``(root-uuid, last-modified, published)``, captured during
        :meth:`initial_validation`. Two objects with the same key are the same
        content revision regardless of format or location. Returns None when the
        root UUID is unavailable (the object then does not participate in dedup).

        Returns:
            tuple | None: The identity key, or None.
        """
        return self._identity

    # -------------------------------------------------------------------------
    def _document_signature(self) -> tuple:
        """Return the required-metadata signature used to distinguish documents that
        share a root UUID: ``(title, oscal-version, last-modified, version)``.

        Two documents with the same UUID and the same signature are the same document
        (a legitimate duplicate import); a differing signature means a UUID collision
        between genuinely different documents.
        """
        return (self.title, self.oscal_version, self.last_modified, self.version)

    # -------------------------------------------------------------------------
    def _reassign_uuid(self, new_uuid_value: str) -> None:
        """Reassign this document's root UUID (both ``_dict`` and cached attributes).

        Used to recover from a root-UUID collision between distinct documents so
        resolution can continue. Importers reference documents by href (or back-matter
        resource uuid), not by root uuid, so changing the root uuid is safe here.
        """
        if isinstance(self._dict, dict) and isinstance(self._dict.get(self.model), dict):
            self._dict[self.model]["uuid"] = new_uuid_value
        self.uuid = new_uuid_value
        self._identity = (new_uuid_value, self.last_modified, self.published) if new_uuid_value else None

    # -------------------------------------------------------------------------
    def _acquire_shared(self, resolved: str, cache_directive: "CacheDirective | None" = None) -> "OSCAL":
        """Load — or reuse from the registry — the OSCAL object for a resolved href.

        Checks the object registry by canonical href first (reuses without a fetch);
        on a miss, loads via :meth:`acquire`, and if the loaded content matches an
        already-registered content identity (e.g. the same catalog reached by a
        different href or format), reuses that instance and drops the freshly loaded
        duplicate. Newly loaded, identity-bearing objects are registered.

        A ``refresh`` or ``CACHE_NEVER`` cache directive **bypasses the in-memory
        registry** (both the href fast-path and identity dedup) so the content is
        genuinely reloaded (hitting the disk cache with the directive); the freshly
        loaded object then replaces the registry entry.

        Args:
            resolved (str, required): The resolved (absolute) href to load.
            cache_directive (CacheDirective | None, optional): Caching directive
                applied to the fetch. Defaults to the standard 24h behavior.

        Returns:
            OSCAL: The shared or newly loaded object.

        Raises:
            ImportLoadError: Propagated from :meth:`acquire` when the content cannot
                be loaded.
        """
        canonical = _canonicalize_ref(resolved)
        # A refresh/never directive must reload the content, so it bypasses the
        # in-memory registry (both the href fast-path and identity dedup below).
        force_reload = cache_directive is not None and (
            cache_directive.refresh or cache_directive.ttl == CACHE_NEVER
        )

        if not force_reload:
            hit = self._registry.get(href=canonical)
            if hit is not None:
                logger.debug(f"registry: reusing object for '{canonical}' (href hit).")
                return hit

        child = OSCAL.acquire(resolved, cache=cache_directive)
        child._registry = self._registry

        if child.is_minimally_valid:
            key = child._identity_key()
            if key is not None:
                if not force_reload:
                    existing = self._registry.get(key=key)
                    if existing is not None:
                        # Same identity key. Confirm it is truly the same document by
                        # comparing required metadata (title, oscal-version, last-modified,
                        # version). If they match, it is a legitimate duplicate import and
                        # we reuse the shared instance.
                        if child._document_signature() == existing._document_signature():
                            logger.info(
                                f"registry: '{canonical}' is the same content as an "
                                "already-loaded object (identity hit) — reusing."
                            )
                            self._registry.alias_href(canonical, existing)
                            return existing
                        # Otherwise two genuinely different documents share a root UUID.
                        # Reassign this (subsequent) one a fresh uuid so resolution can
                        # continue, and warn — the content should be corrected.
                        old_uuid = child.uuid
                        replacement = new_uuid()
                        child._reassign_uuid(replacement)
                        key = child._identity_key()
                        logger.warning(
                            f"registry: root UUID collision — '{canonical}' shares uuid "
                            f"'{old_uuid}' with a different document (metadata differs). "
                            f"Reassigned it to '{replacement}' to continue; fix the "
                            "source content to use unique UUIDs."
                        )
                self._registry.register(child, key=key, href=canonical)
            else:
                logger.debug(f"registry: '{canonical}' has no identity key; not deduped.")
        return child

    # -------------------------------------------------------------------------
    def resolve_imports(self, base_path: str = "", *, cache_directive: "CacheDirective | None" = None) -> list:
        """
        Discover and load every OSCAL document referenced by this document's
        import declarations.  Populates (and returns) self.import_list.

        Because ``validate()`` resolves imports, loading a document cascades this
        depth-first down the whole import tree. Two guards prevent runaway on shared
        or circular graphs: the object registry ensures a file loaded via multiple
        branches (a diamond) is held once, and an import that resolves back to an
        ancestor still being resolved (a cycle) is marked ``ImportState.CYCLIC`` and
        not loaded — the ancestor stays valid and recursion stops there.

        A ``cache_directive`` is applied to this document's direct imports; a
        ``refresh`` or ``CACHE_NEVER`` directive bypasses the in-memory registry so
        the imported content is genuinely reloaded rather than reused.

        Recognised import locations by model:
            profile                    → import/@href
            component-definition       → import-component-definition/@href,
                                         component/control-implementation/@source,
                                         capability/control-implementation/@source
            system-security-plan       → import-profile/@href
            assessment-plan            → import-ssp/@href
            plan-of-action-and-milestones → import-ssp/@href
            assessment-results         → import-ap/@href
            mapping-collection         → mapping/source/@href,
                                         mapping/target/@href

        Args:
            base_path (str, optional): Directory used to resolve relative hrefs.
                Defaults to the directory of this document's own href.
            cache_directive (CacheDirective | None, optional): Caching directive
                applied to this document's direct import fetches. Keyword-only.
                Defaults to the standard 24h behavior.

        Returns:
            list[dict]: self.import_list, one entry per discovered reference.
        """
        self_canonical = _canonicalize_ref(self.href or self.href_original)
        # Register self by content identity before resolving imports. Root-UUID collision
        # detection in :meth:`_acquire_shared` only fires against *already-registered*
        # objects; a root document is loaded (not acquired) and so is otherwise never
        # registered. Without this, a profile that imports another document sharing its
        # root uuid (e.g. a FedRAMP profile importing a sibling/tailoring profile emitted
        # with the same uuid) would not get that import uuid-reassigned — and
        # ``get_oscal_object`` would then resolve the import's controls back to this
        # document, breaking the fetch (previously a stack overflow; now "not found").
        registered_self = self._register_self_by_identity()
        self._registry.enter_resolving(self_canonical)
        try:
            return self._resolve_imports_inner(base_path, cache_directive)
        finally:
            self._registry.exit_resolving(self_canonical)
            # Drop the transient self-registration so the registry keeps its role as a
            # shared-import cache (roots are loaded, not shared) — the reassignment of any
            # colliding child has already been applied and persists on that child.
            if registered_self:
                self._registry.forget(self)

    # -------------------------------------------------------------------------
    def _register_self_by_identity(self) -> bool:
        """Transiently register this document under its content-identity key (key-only).

        Enables :meth:`_acquire_shared` to detect an imported document that collides with
        this document's own root uuid while its imports resolve. Registers by key only
        (not href) so collision/identity dedup sees it without altering href fast-path
        resolution. Returns True when it added a registration (so the caller drops it
        afterward); False when there is no identity key or an entry already exists.
        """
        key = self._identity_key()
        if key is None or self._registry.get(key=key) is not None:
            return False
        self._registry.register(self, key=key)
        return True

    # -------------------------------------------------------------------------
    def _resolve_imports_inner(self, base_path: str = "", cache_directive: "CacheDirective | None" = None) -> list:
        """Core of :meth:`resolve_imports`, wrapped for cycle-stack management."""
        self.import_list = []
        self._import_tree = None  # invalidate cached tree whenever imports are re-resolved

        # --- resolve base directory for relative hrefs ---
        if not base_path:
            base_path = self._import_base_path()

        # --- collect raw hrefs from dict ---
        raw_hrefs: list[str] = []

        if self._dict is None:
            logger.warning("resolve_imports: no content available.")
            return self.import_list

        dict_patterns = _IMPORT_PATTERNS_DICT.get(self.model, [])
        if not dict_patterns:
            logger.debug(f"resolve_imports: no dict patterns defined for model '{self.model}'.")
        root_obj = self._dict.get(self.model, {})
        for spec in dict_patterns:
            raw_hrefs.extend(_hrefs_from_dict_spec(root_obj, spec))

        if not raw_hrefs:
            logger.debug(f"resolve_imports: no import references found in '{self.model}'.")
            if self.content_state >= ContentState.VALID:
                self.content_state = ContentState.IMPORTS_RESOLVED
            return self.import_list

        # --- load each referenced document (shared for both branches) ---
        loaded_hrefs: set[str] = set()  # tracks resolved hrefs already loaded this pass
        for raw_href in raw_hrefs:
            # A back-matter fragment ref (#uuid) is not itself a loadable location — it is
            # resolved through the cited resource's rlinks, which are appended below. So the
            # fragment is never placed in href_list: for a valid resource the list holds only
            # the resolved rlinks; for a missing/invalid resource it stays blank. A direct
            # href seeds the list with itself.
            entry: dict = {
                "href_original": raw_href,
                "href_valid":    "",
                "href_list":     [] if raw_href.startswith("#") else [
                    {"href": raw_href, "original": True,
                     "status": ImportState.NOT_ATTEMPTED, "outcome": None,
                     "message": "", "attempts": []}],
                "status":        ImportState.NOT_LOADED,
                "is_valid":      False,
                "is_local":      None,
                "is_remote":     None,
                "is_cached":     False,
                "object":        None,
                "failure":       None,  # ImportFailure instance when status is INVALID
            }

            # --- Fragment ref: resolve through back-matter ---
            if raw_href.startswith("#"):
                fragment = raw_href[1:]

                if not _is_valid_uuid(fragment):
                    entry["status"]  = ImportState.INVALID
                    entry["failure"] = ImportFailure(
                        code=ImportFailureCode.FRAGMENT_INVALID_UUID,
                        href_original=raw_href,
                        message=f"Fragment '{fragment}' is not a valid UUID",
                    )
                    logger.error(f"resolve_imports: fragment '{raw_href}' is not a valid UUID.")
                    self.import_list.append(entry)
                    continue

                resource_info = _backmatter_resource(self, fragment)

                # Not in this document's own back-matter: look across the resolved import tree
                # (this doc + imported docs, cycle-safe) before declaring the reference dangling.
                # A resource found in an imported document still supplies the content (relocate).
                if resource_info is None:
                    found = self.find_in_import_tree(fragment, kinds=["resource"])
                    if found is not None:
                        resource_info = _resource_info_from_element(found.get("element", {}))
                        entry["relocated_from"] = found.get("object_uuid")
                        logger.info(
                            f"resolve_imports: fragment '{raw_href}' resolved to a resource in "
                            f"imported document '{found.get('object_uuid')}' (relocated)."
                        )

                if resource_info is None:
                    # The fragment is a well-formed UUID but its target is not present anywhere
                    # in scope — a dangling internal reference, distinct from a missing file/URL.
                    entry["status"]  = ImportState.INVALID
                    entry["failure"] = ImportFailure(
                        code=ImportFailureCode.BAD_REFERENCE,
                        href_original=raw_href,
                        resource_uuid=fragment,
                        message=(f"Fragment '#{fragment}' does not reference any back-matter "
                                 "resource in scope (this document or its resolved imports)."),
                    )
                    logger.error(
                        f"resolve_imports: fragment '{raw_href}' is a bad reference — no "
                        "back-matter resource with that UUID exists in scope."
                    )
                    self.import_list.append(entry)
                    continue

                if not resource_info["rlinks"] and not resource_info["has_base64"]:
                    entry["status"]  = ImportState.INVALID
                    entry["failure"] = ImportFailure(
                        code=ImportFailureCode.RESOURCE_NO_VIABLE_CONTENT,
                        href_original=raw_href,
                        resource_uuid=fragment,
                        resource_title=resource_info.get("title", ""),
                        resource_description=resource_info.get("description", ""),
                        message=f"Back-matter resource '{fragment}' has no rlinks or base64 content",
                    )
                    logger.error(f"resolve_imports: resource '{fragment}' has no viable content.")
                    self.import_list.append(entry)
                    continue

                # Append back-matter rlinks to href_list; base64 fallback is future work
                for rl in resource_info["rlinks"]:
                    entry["href_list"].append({**rl, "original": True,
                                               "status": ImportState.NOT_ATTEMPTED,
                                               "outcome": None, "message": "", "attempts": []})

                # Stash resource metadata so the failure record can carry it
                entry["resource_uuid"]        = fragment
                entry["resource_title"]       = resource_info.get("title", "")
                entry["resource_description"] = resource_info.get("description", "")

            # --- Try each href_list item in order; use the first that yields valid OSCAL ---
            rlinks_tried: list[str] = []
            last_load_error: ImportLoadError | None = None
            cyclic = False

            for item in entry["href_list"]:
                if item["href"].startswith("#"):
                    continue  # fragment placeholder — stays NOT_ATTEMPTED
                primary  = _resolve_href(base_path, item["href"])
                attempts = [primary] + [_resolve_href(base_path, v) for v in _oscal_format_variants(item["href"])]
                item_attempts: list = item.setdefault("attempts", [])
                for resolved in attempts:
                    # Cycle guard: this href resolves to an ancestor still being resolved
                    # higher on the stack. Flag CYCLIC and do not load (avoids a loop).
                    if self._registry.is_resolving(_canonicalize_ref(resolved)):
                        cyclic = True
                        entry["href_valid"] = resolved
                        item_attempts.append({
                            "uri": resolved, "status": ImportState.CYCLIC, "code": None,
                            "http_status": None, "validation": None,
                            "message": "resolves to an ancestor still being resolved (cyclic)"})
                        break
                    rlinks_tried.append(resolved)
                    try:
                        child = self._acquire_shared(resolved, cache_directive)
                        if child.is_minimally_valid:
                            item_attempts.append({
                                "uri": resolved, "status": ImportState.READY, "code": None,
                                "http_status": None, "message": "",
                                "validation": self._validation_summary(child)})
                            item["status"]      = ImportState.READY
                            item["outcome"]     = None
                            item["message"]     = ""
                            entry["href_valid"] = resolved
                            entry["object"]     = child
                            entry["is_valid"]   = True
                            entry["is_local"]   = child.is_local
                            entry["is_remote"]  = child.is_remote
                            entry["is_cached"]  = child.is_cached
                            entry["status"]     = ImportState.READY
                            last_load_error     = None
                            break
                        # Reachable but not minimally valid — carry the validation ladder so the
                        # caller sees exactly where it failed (same levels as a local load).
                        item_attempts.append({
                            "uri": resolved, "status": ImportState.INVALID,
                            "code": ImportFailureCode.CONTENT_INVALID, "http_status": None,
                            "message": "loaded but is not minimally-valid OSCAL",
                            "validation": self._validation_summary(child)})
                        logger.warning(f"resolve_imports: '{resolved}' loaded but is not minimally valid.")
                    except ImportLoadError as exc:
                        item_attempts.append({
                            "uri": resolved, "status": ImportState.INVALID, "code": exc.code,
                            "http_status": getattr(exc, "http_status", None),
                            "message": str(exc), "validation": None})
                        last_load_error = exc
                        logger.warning(f"resolve_imports: load error for '{resolved}': {exc}")
                        # Auth/unsupported errors won't improve by trying format variants
                        if exc.code in (ImportFailureCode.REMOTE_AUTH_REQUIRED,
                                        ImportFailureCode.REMOTE_UNSUPPORTED):
                            break
                    except Exception as exc:
                        item_attempts.append({
                            "uri": resolved, "status": ImportState.INVALID,
                            "code": ImportFailureCode.CONTENT_EMPTY, "http_status": None,
                            "message": str(exc), "validation": None})
                        logger.warning(f"resolve_imports: could not load '{resolved}': {exc}")
                # Roll this item's attempts up into its status/outcome/message (a READY item was
                # already finalized inline above and is left untouched).
                if item["status"] != ImportState.READY:
                    self._summarize_href_item(item)
                if cyclic or entry["status"] == ImportState.READY:
                    break

            if cyclic:
                entry["status"] = ImportState.CYCLIC
                logger.info(
                    f"resolve_imports: '{raw_href}' resolves to an ancestor still being "
                    f"resolved ('{entry['href_valid']}') — marking CYCLIC."
                )
            elif entry["status"] != ImportState.READY:
                entry["status"] = ImportState.INVALID
                # Choose the most-actionable failure across every attempt of every candidate
                # (best for prompting the user), carrying its uri / http_status / validation.
                failed = [a for it in entry["href_list"] for a in it.get("attempts", [])
                          if a.get("status") == ImportState.INVALID]
                best_code = _most_actionable_code([a.get("code") for a in failed])
                chosen = next((a for a in failed if a.get("code") == best_code), None)
                if chosen is not None:
                    failure_code = best_code
                    failure_uri  = chosen.get("uri", "")
                    failure_msg  = chosen.get("message", "")
                    failure_http = chosen.get("http_status")
                    failure_val  = chosen.get("validation")
                elif last_load_error is not None:
                    failure_code = last_load_error.code
                    failure_uri  = last_load_error.uri
                    failure_msg  = str(last_load_error)
                    failure_http = getattr(last_load_error, "http_status", None)
                    failure_val  = None
                else:
                    failure_code = ImportFailureCode.CONTENT_INVALID
                    failure_uri  = rlinks_tried[-1] if rlinks_tried else ""
                    failure_msg  = "All candidates failed OSCAL validation"
                    failure_http = None
                    failure_val  = None

                if raw_href.startswith("#"):
                    entry["failure"] = ImportFailure(
                        code=failure_code,
                        href_original=raw_href,
                        resource_uuid=entry.get("resource_uuid", ""),
                        resource_title=entry.get("resource_title", ""),
                        resource_description=entry.get("resource_description", ""),
                        rlinks_tried=rlinks_tried,
                        uri=failure_uri,
                        http_status=failure_http,
                        validation=failure_val,
                        message=failure_msg,
                    )
                else:
                    entry["failure"] = ImportFailure(
                        code=failure_code,
                        href_original=raw_href,
                        rlinks_tried=rlinks_tried,
                        uri=failure_uri,
                        http_status=failure_http,
                        validation=failure_val,
                        message=failure_msg,
                    )

                logger.error(
                    f"resolve_imports: all candidates for '{raw_href}' failed. "
                    f"Tried: {rlinks_tried}"
                )

            else:
                # Loaded successfully — check whether this resolved href was already loaded
                # by an earlier import in this same document.  If so, mark DUPLICATE and
                # release the object rather than holding a second reference.
                if entry["href_valid"] in loaded_hrefs:
                    entry["status"]    = ImportState.DUPLICATE
                    entry["object"]    = None
                    entry["is_valid"]  = False
                    entry["is_local"]  = None
                    entry["is_remote"] = None
                    entry["is_cached"] = False
                    logger.info(
                        f"resolve_imports: '{raw_href}' resolves to already-imported "
                        f"'{entry['href_valid']}' — marking DUPLICATE."
                    )
                else:
                    loaded_hrefs.add(entry["href_valid"])

            self.import_list.append(entry)

        logger.info(
            f"resolve_imports: {len(self.import_list)} reference(s) found in '{self.model}'."
        )

        failed = sum(1 for e in self.import_list if e["status"] == ImportState.INVALID)
        if self.content_state >= ContentState.VALID and failed == 0:
            self.content_state = ContentState.IMPORTS_RESOLVED

        return self.import_list

    # -------------------------------------------------------------------------
    @staticmethod
    def _object_summary(obj: "OSCAL | None") -> dict:
        """Summary metadata for an imported object, embedded in each import-tree node.

        Because the tree no longer carries the live object, it surfaces the key
        identifying fields the caller would otherwise reach through it. Populated only
        when the object was successfully acquired; otherwise every value is an empty
        string. ``oscal_version`` is the clean OSCAL version (the internal ``v`` prefix
        on ``OSCAL.oscal_version`` is stripped) to match the raw ``version``/``published``
        values.
        """
        if obj is None:
            return {"model": "", "title": "", "oscal_version": "",
                    "version": "", "published": "", "last_modified": "",
                    "validation": OSCAL._validation_summary(None)}
        oscal_version = obj.oscal_version[1:] if obj.oscal_version.startswith("v") else obj.oscal_version
        return {
            "model":         obj.model,
            "title":         obj.title,
            "oscal_version": oscal_version,
            "version":       obj.version,
            "published":     obj.published,
            "last_modified": obj.last_modified,
            # Granular content-health per node. The node's own `status`/`is_valid` gate on
            # MINIMAL validity (structural soundness) only — L2/L3 findings never block an
            # import — so this surfaces the full ladder (L2 `is_valid`, L3 `is_fully_compliant`,
            # per-phase `status`) plus a local `error_count`. It stays lightweight: the heavy
            # error lists are fetched separately via get_validation_errors(include_imports=True).
            "validation": OSCAL._validation_summary(obj),
        }

    # -------------------------------------------------------------------------
    @staticmethod
    def _validation_summary(obj: "OSCAL | None") -> dict:
        """The validation-level ladder for *obj*, aligned with local validation levels.

        Shared by :meth:`_object_summary` (import-tree nodes) and the per-attempt records in
        :meth:`resolve_imports` so a reachable-but-invalid source reports exactly the same
        levels a locally-loaded document does: ``is_minimally_valid`` / ``is_valid`` (L2) /
        ``is_fully_compliant`` (L3 tri-state) / ``status`` (per-phase dict) / ``error_count``
        (local). An absent object yields the empty/false shape.
        """
        if obj is None:
            return {"is_minimally_valid": False, "is_valid": False,
                    "is_fully_compliant": None, "status": {}, "error_count": 0}
        return {
            "is_minimally_valid": obj.is_minimally_valid,
            "is_valid":           obj.is_valid,
            "is_fully_compliant": obj.is_fully_compliant,
            "status":             dict(obj.validation_status),
            "error_count":        len(obj.validation_errors or []),
        }

    # -------------------------------------------------------------------------
    @staticmethod
    def _summarize_href_item(item: dict) -> None:
        """Roll an ``href_list`` item's per-attempt records up into status/outcome/message.

        A READY item is finalized inline during resolution and never passed here. With no
        attempts the item keeps its default ``NOT_ATTEMPTED``. A purely cyclic item becomes
        ``CYCLIC``. Otherwise the item is ``INVALID`` with ``outcome`` = the most-actionable
        ``ImportFailureCode`` across its failed attempts (see :func:`_most_actionable_code`)
        and the matching attempt's message.
        """
        attempts = item.get("attempts") or []
        if not attempts:
            return  # stays NOT_ATTEMPTED
        invalid = [a for a in attempts if a.get("status") == ImportState.INVALID]
        if not invalid:
            if any(a.get("status") == ImportState.CYCLIC for a in attempts):
                item["status"]  = ImportState.CYCLIC
                item["outcome"] = None
                item["message"] = "resolves to an ancestor still being resolved (cyclic)"
            return
        best = _most_actionable_code([a.get("code") for a in invalid])
        chosen = next((a for a in invalid if a.get("code") == best), invalid[-1])
        item["status"]  = ImportState.INVALID
        item["outcome"] = best
        item["message"] = chosen.get("message", "")

    # -------------------------------------------------------------------------
    def _build_import_tree_recursive(self, _path: frozenset | None = None) -> list:
        """Walk import_list recursively and return a nested tree of import nodes.

        Each node is a copy of the flat import_list entry with the live ``object``
        replaced by ``object_uuid`` plus the summary fields from
        :meth:`_object_summary`, and an added ``imports`` key holding the same
        structure for that child's own imports. See :attr:`import_tree` for the full
        node schema. Path-based cycle detection prevents infinite recursion on
        circular refs.
        """
        if _path is None:
            _path = frozenset()

        result = []
        for entry in self.import_list:
            child: OSCAL | None = entry.get("object")
            # The tree carries only the object's UUID, never the live OSCAL object —
            # keeping the (potentially large) documents out of the serialized tree.
            # Use get_oscal_object(uuid) to fetch the live instance when needed.
            node = {k: v for k, v in entry.items() if k != "object"}
            node["object_uuid"] = child.uuid if child is not None else None
            node.update(self._object_summary(child))
            child_href: str = entry.get("href_valid") or entry.get("href_original", "")

            if child is not None and child_href and child_href not in _path:
                node["imports"] = child._build_import_tree_recursive(_path | {child_href})
            else:
                if child_href in _path:
                    logger.warning(f"import_tree: circular reference detected at '{child_href}' — stopping recursion.")
                node["imports"] = []

            result.append(node)
        return result

    # -------------------------------------------------------------------------
    @property
    def import_tree(self) -> dict:
        """Recursive import tree built lazily on first access and cached.

        Returns a root node dict representing this document, with an ``imports`` key
        holding the first-level imports; each import is a node of the same shape,
        recursively. The tree is a SAFE COPY of the cached structure — mutating it does
        not affect the cache; use :meth:`rebuild_import_tree` to force a fresh traversal.

        The tree carries no live OSCAL objects, so it stays small and safe to
        serialize/transmit. Instead, each node identifies its document by UUID and
        summary metadata; call :meth:`get_oscal_object` with ``object_uuid`` to obtain
        the live instance when one is actually needed.

        Each node (root and every import) has these keys:

        * ``href_original`` (str): the import href as written in the source document.
        * ``href_valid`` (str): the resolved href actually loaded, if any.
        * ``href_list`` (list[dict]): one entry per candidate source for this import (the
          direct href, or each back-matter rlink; a retry appends another). Each item carries:
          ``href`` / ``original`` (bool) / optional ``media-type``; ``status`` (ImportState:
          ``READY`` | ``INVALID`` | ``NOT_ATTEMPTED`` | ``CYCLIC``); ``outcome``
          (ImportFailureCode when not READY, else None); ``message``; and ``attempts`` — the
          concrete URIs actually tried (primary + format variants), each
          ``{uri, status, code (ImportFailureCode|None), http_status (int|None), message,
          validation (ladder dict|None)}``. ``validation`` is populated when a URI was
          reachable but not minimally-valid (``code == CONTENT_INVALID``), so the caller can
          see exactly why a reachable source was rejected when prompting for an alternative.
        * ``status`` (ImportState): READY, INVALID, DUPLICATE, or IGNORED. READY means the
          document loaded and is at least MINIMALLY valid (structurally sound); L2/L3 findings
          never make a node INVALID — see ``validation`` for content health.
        * ``is_valid`` / ``is_local`` / ``is_remote`` / ``is_cached`` (bool): provenance.
        * ``validation`` (dict): granular content-health for the node's document —
          ``is_minimally_valid`` / ``is_valid`` (L2) / ``is_fully_compliant`` (L3 tri-state) /
          ``status`` (per-phase dict) / ``error_count`` (local). The full error lists are NOT
          here (they can be large); fetch them with
          :meth:`get_validation_errors` (``include_imports=True``), which links back by
          ``object_uuid``.
        * ``object_uuid`` (str | None): the imported document's root UUID, or None when
          it was not acquired. Pass to :meth:`get_oscal_object` for the live object.
        * ``model`` (str): the imported document's model type (e.g. "catalog").
        * ``title`` (str): the imported document's metadata title.
        * ``oscal_version`` (str): the OSCAL version (no ``v`` prefix, e.g. "1.1.3").
        * ``version`` (str): the document's own metadata version.
        * ``published`` (str): the metadata publication timestamp (RFC-3339), if present.
        * ``last_modified`` (str): the metadata last-modified timestamp (RFC-3339).
        * ``failure`` (ImportFailure | None): the failure record when ``status`` is
          INVALID, else None.
        * ``imports`` (list[dict]): child import nodes (empty when none or unacquired).

        The six summary fields (``model``, ``title``, ``oscal_version``, ``version``,
        ``published``, ``last_modified``) are populated only when the object was
        successfully acquired; otherwise each is an empty string ``""``.

        This is the single source of truth for the node/entry field schema. The import
        getters :attr:`failed_imports`, :attr:`duplicate_imports`, and
        :attr:`unresolved_imports` return these same per-entry fields as flat lists
        (without the recursive ``imports`` key). Note that those getters only ever hold
        failed or duplicate entries, which carry no loaded document — so in their results
        ``object_uuid`` is always ``None`` and the six summary fields are always ``""``.
        """
        if self._import_tree is None:
            _working_href = self.href or self.href_original
            _root_status = ImportState.READY if self.is_minimally_valid else ImportState.INVALID
            _root_href_list: list[dict] = [
                {"href": _working_href, "status": _root_status, "original": True,
                 "outcome": None, "message": "", "attempts": []}
            ]
            if self.href_original and self.href_original != _working_href:
                _root_href_list.append({"href": self.href_original, "original": True,
                                        "status": ImportState.NOT_ATTEMPTED, "outcome": None,
                                        "message": "", "attempts": []})
            self._import_tree = {
                "href_original": self.href_original,
                "href_valid":    _working_href,
                "href_list":     _root_href_list,
                # Gate on MINIMAL validity (structural soundness), matching how imported
                # children are marked READY in resolve_imports. L2/L3 findings (allowed-values,
                # matches, …) do NOT make a node INVALID — they surface under `validation`.
                "status":        ImportState.READY if self.is_minimally_valid else ImportState.INVALID,
                "is_valid":      self.is_valid,
                "is_local":      self.is_local,
                "is_remote":     self.is_remote,
                "is_cached":     self.is_cached,
                "object_uuid":   self.uuid,
                **self._object_summary(self if self.is_acquired else None),
                "failure":       None,
                "imports":       self._build_import_tree_recursive(),
            }
        return copy.deepcopy(self._import_tree)

    # -------------------------------------------------------------------------
    def rebuild_import_tree(self) -> dict:
        """Discard the cached import tree and rebuild it from the current import_list.

        Returns:
            dict: The freshly built root node of the recursive import tree.
        """
        self._import_tree = None
        return self.import_tree

    # -------------------------------------------------------------------------
    def get_validation_errors(self, include_imports: bool = False):
        """Return validation errors for this document, optionally across the import tree.

        Validation never *blocks* an import — resolution gates on minimal validity — so a
        structurally-sound imported document can still carry L2/L3 findings. This is how a
        caller pulls those findings, locally or for the whole chain.

        Args:
            include_imports (bool, optional): When False (default), return a flat list of
                THIS document's own (local) validation errors — a safe copy of
                :attr:`validation_errors`. When True, return a hierarchical structure that
                mirrors :attr:`import_tree`: a root node for this document plus a child node
                per import (recursively), each carrying only that one document's local errors.

        The tree form is produced on demand and kept **separate** from :attr:`import_tree`
        (which stays lightweight, carrying only each node's ``validation.error_count``) because
        the full error lists can be large. The two structures cross-reference by
        ``object_uuid``/``href_valid``. Circular imports stop the recursion with a ``cyclic``
        flag (same path guard as :attr:`import_tree`); unloaded/failed/duplicate imports appear
        as stub nodes (``object_uuid`` None, empty ``errors``) whose ``status`` names the reason.

        Returns:
            list[dict]: the local errors when ``include_imports`` is False.
            dict: otherwise a tree node::

                {
                  "object_uuid", "href_original", "href_valid", "model", "title", "status",
                  "error_count",          # this node's local error count
                  "subtree_error_count",  # local + every descendant
                  "errors": [ ...local validation errors (safe copy)... ],
                  "imports": [ <same node shape>, ... ]   # mirrors import order
                }
        """
        if not include_imports:
            return copy.deepcopy(self.validation_errors or [])
        return self._build_validation_error_tree()

    # -------------------------------------------------------------------------
    def _build_validation_error_tree(self, _path: frozenset | None = None) -> dict:
        """Recursive worker for :meth:`get_validation_errors` (include_imports=True).

        Emits one node per document, mirroring :attr:`import_tree` and linking to it by
        ``object_uuid``. Each node holds only this document's local errors; children come
        from ``import_list``. ``_path`` carries resolved hrefs already on the stack so a
        circular import stops rather than looping.
        """
        if _path is None:
            _path = frozenset()

        local = copy.deepcopy(self.validation_errors or [])
        self_href = self.href or self.href_original
        node = {
            "object_uuid":         self.uuid,
            "href_original":       self.href_original,
            "href_valid":          self_href,
            "model":               self.model,
            "title":               self.title,
            "status":              ImportState.READY if self.is_minimally_valid else ImportState.INVALID,
            "error_count":         len(local),
            "subtree_error_count": len(local),
            "errors":              local,
            "imports":             [],
        }

        path = _path | ({self_href} if self_href else set())
        for entry in self.import_list:
            child = entry.get("object")
            child_href = entry.get("href_valid") or entry.get("href_original", "")
            if child is None:
                # Unloaded / failed / duplicate / ignored import: a stub that links to the
                # import entry; the reason lives in the import tree node's `failure`.
                child_node = {
                    "object_uuid": None,
                    "href_original": entry.get("href_original", ""),
                    "href_valid":  entry.get("href_valid", ""),
                    "model": "", "title": "",
                    "status": entry.get("status"),
                    "error_count": 0, "subtree_error_count": 0,
                    "errors": [], "imports": [],
                }
            elif child_href and child_href in path:
                # Circular import: link the node but do not recurse (avoid an infinite loop).
                child_node = {
                    "object_uuid": child.uuid,
                    "href_original": entry.get("href_original", ""),
                    "href_valid":  entry.get("href_valid", ""),
                    "model": child.model, "title": child.title,
                    "status": entry.get("status"),
                    "error_count": len(child.validation_errors or []),
                    "subtree_error_count": 0,
                    "errors": [], "imports": [], "cyclic": True,
                }
            else:
                child_node = child._build_validation_error_tree(path)
                # Re-key the node to the PARENT's import entry so it lines up with the
                # corresponding import_tree node (href as written in this document).
                child_node["href_original"] = entry.get("href_original", child_node["href_original"])
                child_node["href_valid"]    = entry.get("href_valid", child_node["href_valid"])
                child_node["status"]        = entry.get("status", child_node["status"])
            node["subtree_error_count"] += child_node.get("subtree_error_count", 0)
            node["imports"].append(child_node)
        return node

    # -------------------------------------------------------------------------
    def _import_base_path(self) -> str:
        """Base directory (or base URL) used to resolve this document's relative import hrefs.

        Mirrors the base-path logic in :meth:`resolve_imports`.

        Returns:
            str: The directory of this document's own href, or the current working
                directory when the document has no source location.
        """
        src = self.href or self.href_original
        if src:
            parsed = urlparse(src)
            if parsed.scheme and len(parsed.scheme) > 1:
                return src.rsplit("/", 1)[0] + "/"
            return os.path.dirname(os.path.abspath(src))
        return os.getcwd()

    # -------------------------------------------------------------------------
    def _resolve_import_href(self, href: str) -> str:
        """Resolve a (possibly relative) import href against this document's base path.

        Args:
            href (str, required): The href to resolve.

        Returns:
            str: The resolved absolute path or URL.
        """
        return _resolve_href(self._import_base_path(), href)

    # -------------------------------------------------------------------------
    @property
    def is_remote(self) -> bool:
        """bool: True when the content originates from a remote source (not a local file)."""
        return not self.is_local

    # -------------------------------------------------------------------------
    @property
    def is_cache_expired(self) -> bool:
        """True when remote cached content has exceeded its TTL."""
        if self.is_local or not self.is_cached or self.ttl <= 0:
            return False
        return (datetime.now() - self.loaded).total_seconds() > self.ttl

    # -------------------------------------------------------------------------
    @property
    def origin_state(self) -> OriginState:
        """Computed from is_local, is_cached, and TTL. Changes over time for cached remote content."""
        if self.is_local:
            return OriginState.LOCAL
        if not self.is_cached:
            return OriginState.REMOTE_UNCACHED
        return OriginState.REMOTE_STALE if self.is_cache_expired else OriginState.REMOTE_FRESH

    # -------------------------------------------------------------------------
    @property
    def is_fresh(self) -> bool:
        """True when content is local or cached and within its TTL."""
        return self.origin_state in (OriginState.LOCAL, OriginState.REMOTE_FRESH)

    # -------------------------------------------------------------------------
    @property
    def is_stale(self) -> bool:
        """True when remote cached content has exceeded its TTL."""
        return self.origin_state == OriginState.REMOTE_STALE

    # -------------------------------------------------------------------------
    @property
    def is_read_only(self) -> bool:
        """bool: True when the content may not be mutated (most-restrictive-wins).

        Read-only when any of these hold: the underlying writable flag is set,
        the content is canonical/published (``is_canonical``), or the document is
        write-locked by a *different* actor in its workspace (see
        :meth:`_locked_by_other`). Because every mutation gate checks this property,
        canonical status and workspace locks are enforced uniformly.
        """
        return self._is_read_only or self.is_canonical or self._locked_by_other()

    @is_read_only.setter
    def is_read_only(self, value: bool) -> None:
        self._is_read_only = bool(value)

    # -------------------------------------------------------------------------
    def _locked_by_other(self) -> bool:
        """Return True when this document is write-locked by a different actor.

        Consults the owning workspace's lock manager (if any) against the current
        actor (:func:`current_actor`). Always False for documents not owned by a
        workspace, or when no lock is held, or when the current actor holds the lock.

        Returns:
            bool: True when another actor holds the write lock.
        """
        ws = self._workspace
        if ws is None:
            return False
        try:
            holder = ws.lock_holder(self)
        except Exception:
            return False
        return holder is not None and holder != current_actor()

    # -------------------------------------------------------------------------
    @property
    def is_editable(self) -> bool:
        """Can this content be modified?"""
        return self.content_state >= ContentState.VALID and self.is_local and not self.is_read_only

    # -------------------------------------------------------------------------
    def initial_validation(self, content: str) -> bool:
        """
        Perform initial validation of content and advance the content state.

        Detects the format, checks that the content is a recognized, well-formed
        OSCAL format (XML, JSON, or YAML), identifies the model/version and extracts
        summary metadata, then invokes full OSCAL schema validation. Updates
        ``self.content_state`` progressively as each stage passes.

        Args:
            content (str, required): The raw OSCAL content to validate.

        Returns:
            bool: True if initial validation is successful, False otherwise.
        """
        logger.debug("Performing initial validation of content...")
        self.content_state = ContentState.NONE   # reset for each validation attempt
        status = False
        oscal_root = ""
        oscal_version = ""

        # --- Defensive normalization ---
        # Accept bytes (decode as UTF-8, which also strips a BOM via 'utf-8-sig') and strip
        # a leading UTF-8 BOM from str input. Content handed in from an external fetch (an API
        # response with no file extension, a re-encoded file) is detected by its actual data;
        # a stray BOM otherwise misdetects JSON as YAML, and raw bytes crash format detection.
        if isinstance(content, (bytes, bytearray)):
            content = bytes(content).decode("utf-8-sig", errors="replace")
            logger.debug("Content was bytes; decoded as UTF-8 for detection.")
        elif isinstance(content, str) and content[:1] == "\ufeff":
            content = content.lstrip("\ufeff")
            logger.debug("Stripped a leading UTF-8 BOM from string content.")

        # --- Step: acquired ---
        if not content or not content.strip():
            logger.error("No content to validate — source may be empty or unreadable.")
            self.content_state = ContentState.NOT_AVAILABLE
            return False
        self.content_state = ContentState.ACQUIRED

        # --- Step: well-formed ---
        self.original_format = detect_data_format(content)
        logger.debug(f"Detected content format: {self.original_format}")

        if self.original_format in OSCAL_FORMATS:
            logger.debug(f"{self.original_format} is an OSCAL format.")

            if self.original_format == "xml":
                self._tree = safe_load_xml(content)
                if self._tree is not None:
                    status = True
                    # Only the model (root element) and OSCAL version are read from XML here —
                    # both are required to select the metaschema converter below. All summary
                    # metadata is populated after XML→JSON conversion so it carries the JSON
                    # (CommonMark) text form; the XML tree is consulted only as a fallback if
                    # conversion fails (see _populate_summary_from_tree).
                    oscal_root = xpath_atomic(self._tree, _NSMAP, "/*/name()")
                    oscal_version = "v" + xpath_atomic(self._tree, _NSMAP, "/*/metadata/oscal-version/text()")
                else:
                    status = False
                    logger.error("Content is not well-formed XML.")

            elif self.original_format in ("json", "yaml"):
                loaded = safe_load(content, self.original_format)
                if isinstance(loaded, dict):
                    self._dict = loaded
                    logger.debug(f"Loaded content into dictionary for format {self.original_format}.")
                    status = True
                    oscal_root = next(iter(self._dict.keys())) if self._dict else ""
                    root_obj = self._dict.get(oscal_root, {})
                    metadata = root_obj.get('metadata', {}) if isinstance(root_obj, dict) else {}
                    oscal_version = f"v{metadata.get('oscal-version', '')}"
                else:
                    status = False
                    logger.error(f"Content is not well-formed {self.original_format.upper()}.")

        else:
            logger.error(f"Content is not a recognized OSCAL format (detected: '{self.original_format}').")
            status = False

        if status:
            self.requested_oscal_version = oscal_version
            resolved_version = oscal_version

            # Guard: content with no parseable oscal-version (e.g. a non-OSCAL or error page
            # whose metadata/oscal-version is absent yields the bare string "v"). Such content
            # cannot be supported and must NOT trigger acquisition — otherwise every failed
            # import candidate would hammer the bundle/NIST trying to "acquire" an empty version.
            if self._support._semver_major(oscal_version) < 0:
                self.version_support = VersionSupport.UNSUPPORTED
                self.resolved_oscal_version = ""
                logger.error(
                    f"Content declares no usable OSCAL version (got {oscal_version!r}); "
                    "cannot identify a metaschema — marking unsupported."
                )
                status = False

        if status:
            # Resolve the version we will validate/convert against to one that actually has a
            # processed metaschema INDEX for this model. The version registry may list versions
            # (e.g. early 1.0.x) that ship no index; those are substituted with the closest
            # indexed version OFFLINE — only a genuinely newer release is acquired (bundled DB,
            # then NIST). See OSCALSupport.resolve_validation_version.
            resolved_version, outcome = self._support.resolve_validation_version(oscal_version, oscal_root)
            if outcome == "closest-match":
                self.version_support = VersionSupport.CLOSEST_MATCH
                logger.warning(
                    f"OSCAL version '{oscal_version}' has no local metaschema index for "
                    f"'{oscal_root}'; validating and converting against the closest available "
                    f"version '{resolved_version}'."
                )
            elif outcome == "unavailable":
                self.version_support = VersionSupport.UNSUPPORTED
                self.resolved_oscal_version = ""
                logger.error(
                    f"OSCAL version '{oscal_version}' is not supported and could not be acquired."
                )
                status = False

            if status:
                self.oscal_version = resolved_version
                self.resolved_oscal_version = resolved_version
                if oscal_root in self._support.list_models(self.oscal_version):
                    self.model = oscal_root
                    logger.debug(
                        f"OSCAL model '{self.model}' identified (declared version "
                        f"'{self.requested_oscal_version}', using support version '{self.oscal_version}')."
                    )
                    status = True
                else:
                    logger.error(
                        f"Root element '{oscal_root}' is not a recognized OSCAL model "
                        f"for version '{self.oscal_version}'."
                    )
                    self.version_support = VersionSupport.UNSUPPORTED
                    status = False

        self.validation_status["well-formed"] = status
        if status:
            self.content_state = ContentState.WELL_FORMED

        # For XML sources, immediately convert to dict so all manipulation operates on JSON-native data.
        if status and self.original_format == "xml":
            converter = OSCALConverter.from_support(self.model, self.oscal_version, self._support)
            if converter is not None:
                xml_string = self._xml_serializer()
                json_string = converter.xml_to_json(xml_string)
                if json_string is not None:
                    self._dict = json.loads(json_string)
                    logger.debug("XML source converted to dict.")
                else:
                    logger.warning("XML→dict conversion failed; dict-based manipulation unavailable.")
            else:
                logger.warning(f"No metaschema converter for {self.model} {self.oscal_version}; dict unavailable.")

        # Populate summary metadata attributes. Normal path: from the converted JSON dict, so all
        # text — including the markup fields title and remarks — keeps its JSON (CommonMark) form.
        # Once the dict is authoritative the parsed XML tree is released (rebuildable on demand via
        # _build_tree()). Fallback: if conversion did not produce a dict, read from the XML tree so
        # error reports stay as complete as possible; markup fields are converted to CommonMark there
        # too, so title/remarks always hold Markdown regardless of path.
        if status:
            if self._dict is not None:
                self._populate_summary_from_dict()
                if self.original_format == "xml":
                    self._tree = None
                    logger.debug("XML tree released after summary extraction.")
            elif self._tree is not None:
                logger.warning("Populating summary metadata from XML tree (conversion unavailable).")
                self._populate_summary_from_tree()

        if status and self._dict is not None:
            self.validate(format="json")

        return status

    # -------------------------------------------------------------------------
    def _populate_summary_from_dict(self) -> None:
        """Populate summary metadata attributes from the JSON dict (``self._dict``).

        This is the normal path used for every successfully-parsed document (JSON/YAML
        sources, and XML sources after XML→JSON conversion). All text — including the
        markup fields ``title`` and ``remarks`` — is taken verbatim from the JSON, so it
        keeps its OSCAL CommonMark (Markdown) form. Also builds the composite
        content-identity key used by the object registry.
        """
        root_obj = self._dict.get(self.model, {}) if isinstance(self._dict, dict) else {}
        metadata = root_obj.get('metadata', {}) if isinstance(root_obj, dict) else {}
        self.title         = metadata.get('title', '')
        self.version       = metadata.get('version', '')
        self.published     = metadata.get('published', '')
        self.last_modified = metadata.get('last-modified', '')
        self.remarks       = metadata.get('remarks', '')
        self.uuid          = root_obj.get('uuid', '') if isinstance(root_obj, dict) else ''
        # Composite content-identity key for the object registry: same tuple means the
        # same content revision regardless of format or location.
        self._identity = (self.uuid, self.last_modified, self.published) if self.uuid else None

    # -------------------------------------------------------------------------
    def _populate_summary_from_tree(self) -> None:
        """Fallback: populate summary metadata attributes from the XML tree (``self._tree``).

        Used only when XML→JSON conversion did not produce a dict, so that error reports
        remain as complete as possible. The markup fields ``title`` (markup-line) and
        ``remarks`` (markup-multiline) are converted to OSCAL CommonMark so the attributes
        always hold Markdown, consistent with the normal path. Plain-value fields are read
        as text.
        """
        self.title         = self._markup_from_tree("title", "markup-line")
        self.version       = xpath_atomic(self._tree, _NSMAP, "/*/metadata/version/text()")
        self.published     = xpath_atomic(self._tree, _NSMAP, "/*/metadata/published/text()")
        self.last_modified = xpath_atomic(self._tree, _NSMAP, "/*/metadata/last-modified/text()")
        self.remarks       = self._markup_from_tree("remarks", "markup-multiline")
        self.uuid          = xpath_atomic(self._tree, _NSMAP, "/*/@uuid")
        self._identity = (self.uuid, self.last_modified, self.published) if self.uuid else None

    # -------------------------------------------------------------------------
    def _markup_from_tree(self, field: str, datatype: str) -> str:
        """Return metadata markup field ``field`` from the XML tree as OSCAL CommonMark.

        Locates ``/*/metadata/<field>`` in ``self._tree`` and converts its markup content
        to Markdown via :func:`_markup_to_md`. Returns ``""`` when the element is absent.
        """
        element = self._tree.find(f"{{*}}metadata/{{*}}{field}")
        if element is None:
            return ""
        return _markup_to_md(element, datatype)

    # -------------------------------------------------------------------------
    def validate(self, format: str = "") -> bool:
        """Validate OSCAL content against the metaschema index in sequenced phases.

        Phases (each recorded in ``validation_status``):
          structure      – all required fields and hierarchy are present
          data-types     – every leaf value matches its declared OSCAL datatype
          allowed-values – every constrained value is within its enumerated set
          cardinality    – every array satisfies its min-occurs/max-occurs bounds
          choice         – every choice is mutually exclusive (at most one member present) and has a member when one is required

        ``validation_status["well-formed"]`` is set by ``initial_validation()``, not here.
        All phases always run regardless of earlier failures, giving a complete picture
        of issues in a single call.  The format argument is accepted for API
        compatibility but does not alter the validation path — ``_dict`` is always the
        authoritative representation.

        Returns True only when every phase passes (content_state reaches VALID).
        """
        for phase in ("structure", "data-types", "allowed-values", "cardinality", "choice", "constraints", "references"):
            self.validation_status[phase] = None
        self.validation_errors = []
        # Any prior L3 result is invalidated by re-running the L2 walk.
        self._fully_compliant = None
        self.full_validation_errors = []
        # Rebuilt by the walk below (same single traversal).
        self._id_index = {}
        self._uuid_index = {}

        if format and format not in OSCAL_FORMATS:
            logger.error(f"Validation format '{format}' is not a recognized OSCAL format.")
            return False

        if self._dict is None:
            logger.error("No dict content available for validation.")
            return False

        index = self._support.get_metaschema_index(self.oscal_version, self.model)
        if index is None:
            logger.warning("Metaschema index unavailable; treating all validation phases as passed.")
            for phase in ("structure", "data-types", "allowed-values", "cardinality", "choice", "constraints", "references"):
                self.validation_status[phase] = True
            self.content_state = ContentState.VALID
            if self.content_state < ContentState.IMPORTS_RESOLVED:
                self.resolve_imports()
            return True

        model_nodes  = index.get("nodes")
        model_instance = self._dict.get(self.model)

        if not isinstance(model_instance, dict) or model_nodes is None:
            logger.warning("Cannot locate model root or index nodes; treating all phases as passed.")
            for phase in ("structure", "data-types", "allowed-values", "cardinality", "choice", "constraints", "references"):
                self.validation_status[phase] = True
            self.content_state = ContentState.VALID
            if self.content_state < ContentState.IMPORTS_RESOLVED:
                self.resolve_imports()
            return True

        logger.debug("Validating content against metaschema index (all phases)...")
        errors: list[dict] = []
        self._walk_instance(model_instance, model_nodes, errors, f"/{self.model}")

        # Phase 3 — JSON-native referential integrity + uniqueness. A separate dimension:
        # its findings are appended to validation_errors (so consumers surface them, each
        # tagged with `level` and `rule-source`) but their error-types are NOT in any
        # is_valid-gating phase, so is_valid is unaffected (see `_phases` below).
        reference_findings = self._eval_references(model_instance, model_nodes, f"/{self.model}")
        errors.extend(reference_findings)

        struct_errors      = [e for e in errors
                              if e["error-type"] in ("missing-required", "invalid-structure")]
        dtype_errors       = [e for e in errors if e["error-type"] == "invalid-type"]
        av_errors          = [e for e in errors if e["error-type"] == "allowed-values"]
        cardinality_errors = [e for e in errors if e["error-type"] == "cardinality"]
        choice_errors      = [e for e in errors if e["error-type"] == "choice"]
        # L2 metaschema constraint families (regex/datatype `matches`, `has-cardinality`,
        # and `expect`) report under their own phase so they do not perturb the structural
        # or pure datatype/allowed-values phase flags.
        constraint_errors  = [e for e in errors
                              if e["error-type"] in ("matches", "has-cardinality", "constraint-violation")]

        self.validation_status["structure"]      = (len(struct_errors)      == 0)
        self.validation_status["data-types"]     = (len(dtype_errors)       == 0)
        self.validation_status["allowed-values"] = (len(av_errors)          == 0)
        self.validation_status["cardinality"]    = (len(cardinality_errors) == 0)
        self.validation_status["choice"]         = (len(choice_errors)      == 0)
        self.validation_status["constraints"]    = (len(constraint_errors)  == 0)
        # Referential dimension: fails only on ERROR-level findings; WARNING/INFORMATIONAL
        # are advisory and leave the status True. Excluded from the is_valid `_phases` gate.
        ref_errors = [e for e in reference_findings if e.get("level", "ERROR") == "ERROR"]
        self.validation_status["references"]     = (len(ref_errors)         == 0)
        # Differentiate rule origin uniformly: metaschema-walk errors are metaschema-defined;
        # library findings already set rule-source="library".
        for e in errors:
            e.setdefault("rule-source", "metaschema")
        self.validation_errors = errors

        for e in errors:
            logger.debug(
                f"[{e['error-type']}] {e.get('location', '')} "
                f"field={e.get('field', '')} value={e.get('value')!r}"
            )

        _phases = ("structure", "data-types", "allowed-values", "cardinality", "choice", "constraints")
        all_passed = all(self.validation_status[p] for p in _phases)
        if all_passed:
            self.content_state = ContentState.VALID
            logger.debug("All validation phases passed.")
        else:
            self.content_state = ContentState.WELL_FORMED
            failed = [p for p in _phases if not self.validation_status[p]]
            logger.info(f"Validation failed phases: {failed} ({len(errors)} total error(s))")

        # Resolve imports when nothing *blocking* remains: either the document is valid,
        # or its only errors are non-blocking (e.g. allowed-values / invalid-type). In the
        # latter case content_state stays WELL_FORMED (resolve_imports only advances to
        # IMPORTS_RESOLVED from VALID), so is_valid stays False while import_list is still
        # populated — a not-quite-valid document's references remain followable.
        if self.content_state < ContentState.IMPORTS_RESOLVED and not self.import_blocking_errors:
            if not self.is_valid:
                logger.info(
                    "Resolving imports despite %d non-blocking validation error(s) "
                    "(types: %s).",
                    len(self.validation_errors),
                    sorted({e.get("error-type") for e in self.validation_errors}),
                )
            self.resolve_imports()

        return self.is_valid

    # -------------------------------------------------------------------------
    def validate_full(self) -> bool | None:
        """Run L3 (``fully-compliant``) validation and set :attr:`is_fully_compliant`.

        L3 covers every constraint the automatic L2 walk defers: ancestor/cross-path-scoped
        allowed-values (tagged ``fully-compliant`` in the index) and the other rule families
        captured verbatim in the index (``matches``, ``expect``, ``is-unique``, ``index``,
        ``index-has-key``, ``has-cardinality``). These targets are Metapath/XPath-3.x against
        the OSCAL **XML**, so the engine evaluates them on the XML projection of ``_dict``
        rather than re-implementing XPath over JSON.

        .. note::
           **Not yet implemented.** The L3 engine (XML projection + Metapath evaluation +
           ``has-oscal-namespace`` support + error mapping, with result caching invalidated
           on mutation) is the next step-2 build item; it is deferred pending the design
           decision on absolute vs. ``//``-prefixed targets and XML-oriented paths over
           JSON-primary data. Until then this records nothing and leaves
           :attr:`is_fully_compliant` as ``None`` (unknown) when the document is L2-valid.

        Returns:
            bool | None: :attr:`is_fully_compliant` after the pass — currently ``False`` when
            not L2-:attr:`is_valid`, otherwise ``None`` (L3 not yet evaluated).
        """
        if not self.is_valid:
            self._fully_compliant = None  # is_fully_compliant already reports False
            self.full_validation_errors = []
            return self.is_fully_compliant
        logger.info(
            "validate_full: L3 constraint engine not yet implemented; "
            "is_fully_compliant remains unknown (None)."
        )
        self._fully_compliant = None
        self.full_validation_errors = []
        return self.is_fully_compliant

    # -------------------------------------------------------------------------
    @staticmethod
    def _record_identifier(index: dict, value: Any, location: str) -> None:
        """Record one id/uuid occurrence into *index*, keyed by the identifier value.

        *index* maps each value to a list of occurrence records
        ``{"value", "key", "path"}`` — ``key`` is the JSON key of the collection that
        contains the object (derived from the last path segment, array index stripped;
        e.g. ``/component-definition/components[0]`` -> ``components``), and ``path`` is
        the JSON path to the object itself. A value with more than one record is a
        duplicate. Only non-empty string values are indexed.
        """
        if not isinstance(value, str) or not value:
            return
        last_segment = location.rsplit("/", 1)[-1]
        parent_key = re.sub(r"\[\d+\]$", "", last_segment)
        index.setdefault(value, []).append(
            {"value": value, "key": parent_key, "path": location})

    # -------------------------------------------------------------------------
    def _eval_node_matches(self, node: dict, instance: Any, location: str,
                           node_name: str | None, identifier: str | None,
                           errors: list[dict]) -> None:
        """Evaluate L2 ``matches`` (regex/datatype) declared on *node* against *instance*.

        *instance* is the node's object (a dict for elements/fields-with-flags) or the bare
        string value of a scalar field. Only constraints carrying a ``match-spec`` (promoted
        to L2 by the classifier) are checked; others stay deferred to L3.
        """
        value_key = _field_value_key(node)   # json-value-key, or the STRVALUE default
        for con in node.get("constraints", []) or []:
            if con.get("type") != "matches":
                continue
            if con.get("validation-level") == "fully-compliant":
                continue
            mspec = con.get("match-spec")
            if mspec is None:
                continue
            val = _matches_resolve_value(mspec, instance, value_key)
            if val is None:
                continue
            field = f"@{mspec['flag']}" if mspec.get("kind") == "flag" else (node_name or ".")
            err = _apply_matches(val, con.get("regex"), con.get("datatype"),
                                 location, field, identifier)
            if err:
                err["constraint-id"] = con.get("id")
                errors.append(err)

    def _eval_node_matches_l2b(self, node: dict, instance: Any, location: str,
                               identifier: str | None, errors: list[dict]) -> None:
        """Evaluate child-path (L2-B) ``matches`` datatype/regex constraints declared on an
        assembly *node* by forward-traversing *instance*'s own children.

        These are ERROR-level ``matches`` constraints whose target is a single forward child
        step ending in a flag — e.g. ``prop[has-oscal-namespace('…') and
        @name='release-date']/@value`` with ``datatype=date`` (similarly ``inherited-uuid``).
        Unlike ``allowed-values``, such constraints are NOT relocated onto the governed flag
        node in the index; they stay on the declaring assembly tagged ``fully-compliant``.
        :meth:`_eval_node_matches` only handles self/own-flag shapes, so without this pass
        these datatype/regex checks would go unevaluated at L2 and the L3 engine is not yet
        implemented — the value would never be checked (see ``validate_full``).

        Only the self-contained shape is evaluated: one child element step whose predicates
        (``@name`` equality/in-set and ``has-oscal-namespace``) are decided by the governed
        child alone. Ancestor-gated (multi-segment) and descendant-axis targets need wider
        tree context and stay deferred to L3. A prop/part with no ``@ns`` defaults to the
        OSCAL namespace (see :func:`_target_filters_met`), so an un-namespaced
        ``release-date`` is governed while a vendor-namespaced one is not.
        """
        if not isinstance(instance, dict):
            return
        for con in node.get("constraints", []) or []:
            if con.get("type") != "matches":
                continue
            if (con.get("level") or "ERROR").upper() != "ERROR":
                continue
            regex, datatype = con.get("regex"), con.get("datatype")
            if not (regex or datatype):
                continue
            target = con.get("target", ".")
            parsed = _parse_matches_target(target)
            if not parsed or parsed.get("kind") != "l2b":
                continue
            spec = parsed.get("spec") or {}
            segs = spec.get("segments") or []
            # Only a single forward child step is self-contained enough for L2; ancestor
            # gates (len > 1) and descendant axes stay L3.
            if len(segs) != 1 or segs[0].get("axis") != "child":
                continue
            seg, leaf = segs[0], spec.get("leaf")
            child_node = _find_child_index(node, seg.get("elem"))
            if child_node is None:
                continue
            json_key = child_node.get("group-as") or seg.get("elem")
            leaf_flag = _find_child_index(child_node, leaf)
            leaf_key = (leaf_flag.get("use-name") or leaf_flag.get("name")) if leaf_flag else leaf
            _, ns_cond = _extract_oscal_namespace_condition(target)
            filters = [ns_cond] if ns_cond else []
            names = seg.get("names")
            items = instance.get(json_key)
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            for i, child in enumerate(items):
                if not isinstance(child, dict):
                    continue
                if names is not None and str(child.get("name")) not in names:
                    continue
                if not _target_filters_met(filters, child):
                    continue
                val = child.get(leaf_key)
                if val is None or isinstance(val, (dict, list)):
                    continue   # absent: n/a; non-scalar: reported by the structural walk
                err = _apply_matches(val, regex, datatype,
                                     f"{location}/{json_key}[{i}]",
                                     f"@{leaf_key}", identifier)
                if err:
                    err["constraint-id"] = con.get("id")
                    errors.append(err)

    def _eval_node_cardinality(self, node: dict, instance: Any, location: str,
                               identifier: str | None, errors: list[dict]) -> None:
        """Evaluate L2 ``has-cardinality`` constraints declared on *node* against *instance*
        (count a child collection against min/max-occurs)."""
        for con in node.get("constraints", []) or []:
            if con.get("type") != "has-cardinality":
                continue
            if con.get("validation-level") == "fully-compliant":
                continue
            cspec = con.get("card-spec")
            if cspec is None:
                continue
            count = _count_cardinality_target(node, instance, cspec)
            if count is None:
                continue  # gate not met / not a dict -> constraint does not apply here
            mn, mx = con.get("min-occurs"), con.get("max-occurs")
            min_i = int(mn) if mn is not None else None
            max_i = int(mx) if (mx is not None and mx != "unbounded") else None
            if (min_i is not None and count < min_i) or (max_i is not None and count > max_i):
                errors.append({
                    "error-type":    "has-cardinality",
                    "location":      location,
                    "identifier":    identifier,
                    "field":         con.get("target"),
                    "value":         count,
                    "min":           min_i,
                    "max":           max_i,
                    "constraint-id": con.get("id"),
                })

    def _eval_node_expect(self, node: dict, instance: Any, location: str,
                          identifier: str | None, errors: list[dict]) -> None:
        """Evaluate L2 ``expect`` boolean tests declared on *node* against *instance*."""
        if not isinstance(instance, dict):
            return
        for con in node.get("constraints", []) or []:
            if con.get("type") != "expect":
                continue
            if con.get("validation-level") == "fully-compliant":
                continue
            espec = con.get("expect-spec")
            if espec is None:
                continue
            applies = espec.get("applies")
            if applies is not None and not _eval_test_bool(applies, node, instance):
                continue  # the target predicate excludes this instance
            if not _eval_test_bool(espec.get("test"), node, instance):
                errors.append({
                    "error-type":    "constraint-violation",
                    "location":      location,
                    "identifier":    identifier,
                    "field":         con.get("target"),
                    "value":         None,
                    "test":          con.get("test"),
                    "constraint-id": con.get("id"),
                })

    # -------------------------------------------------------------------------
    # Phase 3 — JSON-native referential integrity + uniqueness
    # -------------------------------------------------------------------------
    @staticmethod
    def _key_part_optional(idx: dict | None, steps: list) -> bool | None:
        """Whether a key-field path is OPTIONAL in the metaschema (any step min-occurs 0).

        ``self`` (a field's own value) is always required. Returns None when the index
        cannot answer (no index node for a step)."""
        node = idx
        optional = False
        for st in steps:
            kind = st.get("kind")
            if kind == "self":
                continue
            if not isinstance(node, dict):
                return None
            if kind == "flag":
                flag = next((c for c in node.get("children") or []
                             if isinstance(c, dict) and c.get("structure-type") == "flag"
                             and (c.get("use-name") or c.get("name")) == st.get("flag")), None)
                if flag is None:
                    return None
                optional = optional or flag.get("min-occurs") != "1"
                node = None
            else:
                child = _find_child_index(node, st.get("elem", ""))
                if child is None:
                    return None
                optional = optional or (child.get("min-occurs") or "0") == "0"
                node = child
        return optional

    @staticmethod
    def _ref_key_tuple(idx: dict, item: Any, key_steps: list,
                       rule_id: str | None = None, expand_multi: bool = False) -> tuple:
        """Resolve a referential key tuple (one component per ``<key-field>``) from *item*.

        Returns ``(status, payload)``:

        * ``("ok", key_tuple)`` — every key-field yielded exactly one usable value.
        * ``("n/a", None)`` — a SINGLE-part key whose (optional) key-field is absent: the
          item does not participate in the rule (e.g. a prop with no ``uuid`` is outside a
          uuid uniqueness rule). Not a failure, so no finding.
        * ``("multi", [key_tuple, ...])`` — only with *expand_multi* on a single-part key
          whose key-field yields several values (``index-has-key`` on ``party-uuid``: EACH
          referenced value must resolve).
        * ``("unusable", reason)`` — the item's data cannot form a key (a required part is
          missing, a part resolves to several values or to a non-scalar). The caller emits
          an ``unevaluable-key`` finding — a handled rule never skips an item silently.

        Value resolution: a ``self`` step on a FIELD in object form reads its JSON value
        key (``document-id`` → ``identifier``); a bare scalar item is its own value.

        Composite keys (more than one key-field): an absent OPTIONAL part is treated as the
        empty string, so e.g. two ``document-id`` entries with no ``scheme`` and the same
        identifier are duplicates. Non-string scalar parts are normalized with ``str()``
        and logged as an application warning (composite keys are compared as strings).
        """
        composite = len(key_steps) > 1
        parts: list[str] = []
        for steps in key_steps:
            if isinstance(item, dict):
                pairs = _resolve_path_pairs(idx, item, steps)
            elif all(st.get("kind") == "self" for st in steps):
                pairs = [(idx, item)]                       # bare-scalar field value
            else:
                pairs = []
            vals: list = []
            for nidx, v in pairs:
                if isinstance(v, dict):
                    vkey = _field_value_key(nidx) if isinstance(nidx, dict) else None
                    if vkey is None:
                        return ("unusable", "key-field resolves to an object, not a value")
                    if vkey not in v:
                        continue                            # value missing: treated as absent
                    v = v[vkey]
                vals.append(v)
            label = "/".join(st.get("flag") and f"@{st['flag']}" or st.get("elem") or "."
                             for st in steps)
            if not vals:
                optional = OSCAL._key_part_optional(idx, steps)
                if optional and composite:
                    parts.append("")
                    continue
                if optional:
                    return ("n/a", None)
                if optional is None:
                    logger.warning(f"references: cannot determine whether key-field '{label}' "
                                   f"of rule '{rule_id}' is optional; treating as required.")
                return ("unusable", f"required key-field '{label}' is missing")
            if len(vals) > 1 and not (expand_multi and not composite):
                return ("unusable", f"key-field '{label}' resolves to {len(vals)} values")
            normalized: list[str] = []
            for v in vals:
                if isinstance(v, str):
                    normalized.append(v)
                elif isinstance(v, (int, float, bool)):
                    logger.warning(f"references: rule '{rule_id}' key-field '{label}' holds "
                                   f"non-string data ({type(v).__name__} {v!r}); comparing "
                                   f"as string.")
                    normalized.append(str(v))
                else:
                    return ("unusable",
                            f"key-field '{label}' is a {type(v).__name__}, not a value")
            if len(normalized) > 1:
                return ("multi", [(v,) for v in normalized])
            parts.append(normalized[0])
        return ("ok", tuple(parts))

    def _walk_reference_specs(self, node: dict, instance: Any, location: str,
                              named_index: dict, pending: list, findings: list) -> None:
        """Walk the metaschema index *node* alongside *instance*, evaluating ``references``-tier
        specs. ``index`` specs populate *named_index*; ``index-has-key`` specs queue checks into
        *pending* (resolved after all indexes are built); ``is-unique`` specs emit
        ``duplicate-key`` findings in place (uniqueness is scoped to each definition instance)."""
        if isinstance(instance, list):
            for i, it in enumerate(instance):
                self._walk_reference_specs(node, it, f"{location}[{i}]", named_index, pending, findings)
            return
        if not isinstance(instance, dict):
            return

        for con in node.get("constraints", []) or []:
            if con.get("validation-level") != "references":
                continue
            spec = con.get("ref-spec")
            if not spec:
                continue
            family = spec.get("family")
            if family == "index":
                # Register the index even when it ends up EMPTY, so an index-has-key against
                # it reports unresolved references instead of being skipped.
                named_index.setdefault(spec.get("name"), set())
            target_pairs = _resolve_path_pairs(node, instance, spec["target"])
            local_seen: dict = {}
            for i, (tidx, titem) in enumerate(target_pairs):
                loc = f"{location}[{i}]"
                status, key = self._ref_key_tuple(tidx, titem, spec["keys"], con.get("id"),
                                                  expand_multi=(family == "index-has-key"))
                if status == "n/a":
                    continue
                if status == "multi":
                    for k in key:
                        pending.append((spec.get("name"), k, loc, con))
                    continue
                if status == "unusable":
                    findings.append({
                        "error-type":  "unevaluable-key",
                        "level":       con.get("level", "ERROR"),
                        "rule-source": "metaschema",
                        "rule-id":     con.get("id"),
                        "location":    loc,
                        "field":       con.get("target"),
                        "value":       None,
                        "identifier":  None,
                        "detail":      (f"{family} rule could not evaluate this item: {key}"),
                    })
                    continue
                if family == "index":
                    named_index.setdefault(spec.get("name"), set()).add(key)
                elif family == "index-has-key":
                    pending.append((spec.get("name"), key, loc, con))
                elif family == "is-unique":
                    if key in local_seen:
                        findings.append({
                            "error-type":    "duplicate-key",
                            "level":         con.get("level", "ERROR"),
                            "rule-source":   "metaschema",
                            "rule-id":       con.get("id"),
                            "location":      loc,
                            "field":         ",".join(("@" + f["flag"]) if f.get("flag")
                                                      else f.get("elem") or "."
                                                      for s in spec["keys"] for f in s[-1:]),
                            "value":         ",".join(key),
                            "identifier":    ",".join(key),
                            "detail":        (f"duplicate key {list(key)} (is-unique"
                                              f"{(' ' + spec['name']) if spec.get('name') else ''})"),
                        })
                    else:
                        local_seen[key] = loc

        # Recurse into element children, honouring choice groupings and JSON collection keys.
        def _descend(child: dict) -> None:
            if child.get("structure-type") == "choice":
                for member in child.get("children", []) or []:
                    _descend(member)
                return
            if child.get("structure-type") == "flag":
                return
            jkey = child.get("group-as") or child.get("use-name") or child.get("name")
            if not jkey or jkey not in instance:
                return
            self._walk_reference_specs(child, instance[jkey], f"{location}/{jkey}",
                                  named_index, pending, findings)

        for child in node.get("children", []) or []:
            _descend(child)

    def _eval_references(self, model_instance: dict, model_nodes: dict, base_location: str) -> list[dict]:
        """Run the Phase-3 referential/uniqueness pass and return normalized findings.

        Covers (1) metaschema-derived simple ``index``/``index-has-key``/``is-unique`` specs
        (tier ``references``) evaluated JSON-natively, (2) library-defined reference rules for
        references OSCAL does not machine-enforce, and (3) a library-defined global uniqueness
        check on bare ``id`` / ``uuid`` within this one document (collisions OSCAL expects but
        does not encode as a constraint). Findings carry ``level`` (ERROR/WARNING/INFORMATIONAL)
        and ``rule-source`` (``metaschema``/``library``). This dimension reports on
        ``validation_status['references']`` and never feeds :attr:`is_valid`."""
        findings: list[dict] = []
        named_index: dict = {}
        pending: list = []
        self._walk_reference_specs(model_nodes, model_instance, base_location,
                              named_index, pending, findings)
        # index-has-key: the referenced value must exist in its named index. When no simple
        # `index` defined that name (all its definitions are complex → Phase 4) the rule
        # cannot perform its function here: that is an application warning, not a finding.
        warned: set = set()
        for name, key, loc, con in pending:
            if name not in named_index:
                if name not in warned:
                    warned.add(name)
                    logger.warning(f"references: index-has-key rule '{con.get('id')}' targets "
                                   f"index '{name}', which has no evaluable definition; its "
                                   f"references are not checked.")
                continue
            if key not in named_index[name]:
                findings.append({
                    "error-type":    "unresolved-reference",
                    "level":         con.get("level", "ERROR"),
                    "rule-source":   "metaschema",
                    "rule-id":       con.get("id"),
                    "location":      loc,
                    "field":         con.get("target"),
                    "value":         ",".join(key),
                    "identifier":    ",".join(key),
                    "detail":        f"reference {list(key)} not found in index '{name}'",
                })
        # Library-defined rules (by-component → component, …).
        findings.extend(
            evaluate_library_reference_rules(self.model, model_instance, base_location))
        # Library-defined global uniqueness of bare id / uuid within this one document.
        findings.extend(
            evaluate_global_identifier_uniqueness(model_instance, base_location))
        return findings

    def _walk_instance(
        self,
        instance: dict,
        node: dict,
        errors: list[dict],
        location: str,
        identifier: str | None = None,
        ancestors: dict | None = None,
        ancestor_instances: list | None = None,
    ) -> None:
        """Recursively walk *instance* against metaschema *node*, collecting structured errors.

        Every error dict is normalized to the same core shape::

            {
              "error-type": str,      # missing-required | invalid-type | allowed-values
                                      # | cardinality | choice
              "location":   str,      # JSON path to the erroneous item (e.g. "/catalog/groups[0]")
              "identifier": str|None, # id/uuid of the nearest enclosing identifiable object
              "field":      str|list, # the offending flag/field name(s)
              "value":      Any,      # the offending value (or count / None)
              ...                     # error-type-specific details: "expected", or "min"/"max"
            }

        Error types produced:
          ``missing-required``  – a required field or flag is absent, or a field object
                                  lacks its value key (``document-id`` → ``identifier``)
          ``invalid-structure`` – wrong JSON shape: an assembly or flagged field given as a
                                  bare scalar, a flagless field given as an object, or a
                                  flag / plain-value list item given as an object or array
          ``invalid-type``      – a value fails its declared OSCAL datatype: JSON type (from
                                  the base type) or pattern. Every scalar is checked — flags,
                                  field values, each plain-value list item — including ""
          ``allowed-values``    – a value is not in its enumerated allowed-values set
          ``cardinality``       – an array has fewer items than min-occurs or more than max-occurs
          ``choice``            – a choice has more than one member present (mutually exclusive), or none where one is required

        The walk fully descends OSCAL's nested structure:

        * **choice** groupings are transparent — their members are validated and recursed
          into like ordinary children, but an *absent* choice member never raises
          ``missing-required`` (whether a required choice is satisfied is a ``choice``
          check, handled by :meth:`_check_choice`).
        * **recursive** self-references (``part/part``, ``group/group``, ``control``
          enhancements, ``task/task``) are index stubs with no children; each resolves to
          the nearest same-use-name concrete ancestor node (tracked in *ancestors*) so
          arbitrarily-deep instance nesting is validated against the real definition.
          Termination is instance-driven (the walk stops when the data stops nesting).

        All error types are collected in a single pass so that ``validate()`` can
        partition them by phase after the walk completes.

        Args:
            instance: The JSON dict being validated at the current tree level.
            node:     The metaschema index node describing the expected structure.
            errors:   Accumulator list — errors are appended in-place.
            location: JSON path to *instance* used for error reporting (e.g. "/catalog/metadata").
            identifier: id/uuid of the nearest enclosing identifiable object, inherited from
                the parent. Refined to *instance*'s own ``uuid``/``id`` when it has one, so
                every error reports the closest identifiable item.
            ancestors: Map of use-name -> concrete index node for the definitions seen on
                the path down to here, used to resolve ``recursive`` stubs.
            ancestor_instances: ``(use_name, instance)`` pairs for the elements enclosing
                *instance* (root-first), used to resolve an L2 allowed-values constraint's
                context (``(.)`` flag-gate, L2-A) or element-``@name`` ancestor gate (L2-B)
                against the instance's ancestor chain.
        """
        if not isinstance(instance, dict) or not isinstance(node, dict):
            return

        # Nearest identifiable ancestor: this object's own uuid/id if present, else inherited.
        identifier = instance.get("uuid") or instance.get("id") or identifier

        # Register this (concrete) node so deeper recursive stubs with the same use-name
        # resolve back to it. Copy-on-descend so sibling branches don't leak into each other.
        ancestors = dict(ancestors or {})
        node_name = node.get("use-name") or node.get("name")
        if node_name and node.get("children"):
            ancestors[node_name] = node

        children = node.get("children", [])

        # Node-level matches (regex/datatype), has-cardinality, and expect on this element.
        self._eval_node_matches(node, instance, location, node_name, identifier, errors)
        # Child-path (L2-B) matches declared on this assembly but governing a child's flag
        # value (e.g. prop[@name='release-date']/@value datatype=date) — not relocated onto
        # the flag node in the index, so evaluated here by forward traversal.
        self._eval_node_matches_l2b(node, instance, location, identifier, errors)
        self._eval_node_cardinality(node, instance, location, identifier, errors)
        self._eval_node_expect(node, instance, location, identifier, errors)

        # ------------------------------------------------------------------
        # Flags: structure → data-type → allowed-values
        # ------------------------------------------------------------------
        for flag_node in (c for c in children if c.get("structure-type") == "flag"):
            flag_name = flag_node.get("use-name") or flag_node.get("name")
            if not flag_name:
                continue

            if flag_node.get("min-occurs") == "1" and flag_name not in instance:
                errors.append({
                    "error-type": "missing-required",
                    "location":   location,
                    "identifier": identifier,
                    "field":      f"@{flag_name}",
                    "value":      None,
                    "expected":   {},
                })
                continue

            if flag_name not in instance:
                continue

            flag_val = instance[flag_name]

            # Identifier indexing (same pass): a flag named exactly "id"/"uuid" is this
            # object's defining identifier (compound refs like control-id/component-uuid
            # are not). Record value -> occurrence for the uniqueness check / lookups.
            if flag_name == "uuid":
                self._record_identifier(self._uuid_index, flag_val, location)
            elif flag_name == "id":
                self._record_identifier(self._id_index, flag_val, location)

            # A flag is always a scalar.
            if isinstance(flag_val, (dict, list)):
                errors.append({
                    "error-type": "invalid-structure",
                    "location":   location,
                    "identifier": identifier,
                    "field":      f"@{flag_name}",
                    "value":      _json_type_name(flag_val),
                    "expected":   {"json": "scalar"},
                })
                continue

            # Data type check (metaschema default as-type is string). The empty string is
            # checked like any other value.
            datatype = flag_node.get("datatype") or "string"
            if isinstance(flag_val, str) and datatype in ("uri", "uri-reference"):
                # Defensively repair a non-conformant URI (e.g. backslashes/spaces) in place
                # so the content becomes valid rather than merely flagged.
                fixed = normalize_uri_reference(flag_val)
                if fixed != flag_val:
                    logger.warning(f"Repaired non-conformant {datatype} @{flag_name} at {location}: {flag_val!r} -> {fixed!r}")
                    instance[flag_name] = flag_val = fixed
            err = _check_datatype(flag_val, datatype, location, f"@{flag_name}", identifier)
            if err:
                errors.append(err)

            # Allowed-values check (L2 only), UNION semantics.
            # A flag may be governed by several allowed-values constraints (a general set
            # plus context-scoped sets, e.g. a component's props accept ``vendor-name`` only
            # when the component ``@type`` is software/hardware/service). The value is valid
            # when it is in the UNION of the in-scope sets, or any in-scope set is
            # ``allow-other`` (least-restrictive). Each constraint's context-gate is resolved
            # against the nearest enclosing object that owns the gate flag (its definition
            # context). Only ``valid`` (L2) constraints participate here; ``fully-compliant``
            # (L3) scoped constraints are deferred to :meth:`validate_full` — evaluating them
            # on the JSON walk would over-report (the nested ``part/@name='item'`` and
            # context-only ``vendor-name`` false positives on published catalogs).
            av_constraints = [c for c in flag_node.get("constraints", [])
                              if c.get("type") == "allowed-values"]
            if av_constraints:
                chain = [(node_name, instance)] + list(reversed(ancestor_instances or []))
                resolved = _resolve_allowed_values_union(av_constraints, chain)
                if (resolved["governed"] and not resolved["allow_other"]
                        and flag_val not in resolved["allowed"]):
                    errors.append({
                        "error-type": "allowed-values",
                        "location":   location,
                        "identifier": identifier,
                        "field":      f"@{flag_name}",
                        "value":      flag_val,
                        "validation-level": "valid",
                        "expected": {
                            "one-of": [
                                {"enum": val, "description": resolved["entries"][val]}
                                for val in sorted(resolved["entries"])
                            ],
                        },
                    })

        # ------------------------------------------------------------------
        # A FIELD in object form: its own value lives under the JSON value key (e.g.
        # document-id → "identifier"). A metaschema field always has a value, so the key is
        # required; when present its value must satisfy the field's datatype.
        # ------------------------------------------------------------------
        if node.get("structure-type") == "field":
            self._check_field_value(node, instance, location, identifier, errors)

        # ------------------------------------------------------------------
        # Non-flag children: structure → data-type (fields) → recurse.
        # Choice groupings are flattened so their members are validated here (tagged
        # from_choice so an absent branch is not a missing-required error — that is the
        # choice's own concern, checked below). Recursive stubs resolve to their concrete
        # same-use-name ancestor so nested content is validated against the real node.
        # ------------------------------------------------------------------
        def _model_children(nodes, from_choice=False):
            for child in nodes:
                if child.get("structure-type") == "choice":
                    yield from _model_children(child.get("children", []), from_choice=True)
                else:
                    yield child, from_choice

        for child_node, from_choice in _model_children(children):
            stype = child_node.get("structure-type")
            if stype in ("flag", "any"):
                continue

            # Resolve a recursive stub to its concrete ancestor definition; keep the stub's
            # own json grouping/cardinality but validate items against the resolved node.
            effective = child_node
            if stype == "recursive":
                effective = ancestors.get(child_node.get("use-name") or child_node.get("name"))
                if effective is None:
                    continue  # unresolved self-reference (shouldn't happen in a built index)

            child_name = child_node.get("use-name") or child_node.get("name")
            if not child_name:
                continue

            json_key   = child_node.get("group-as") or child_name
            child_val  = instance.get(json_key)
            min_occurs = child_node.get("min-occurs", "0")
            max_occurs = child_node.get("max-occurs", "unbounded")
            # A direct required child must be present; a choice member's presence is governed
            # by the choice as a whole, so its absence here is never missing-required.
            required   = (min_occurs == "1") and not from_choice

            if child_val is None:
                if required:
                    errors.append({
                        "error-type": "missing-required",
                        "location":   location,
                        "identifier": identifier,
                        "field":      child_name,
                        "value":      None,
                        "expected":   {},
                    })
                continue

            child_loc = f"{location}/{json_key}"

            # A single scalar: a shape error for an assembly or a flagged field, otherwise
            # a plain field value checked against its datatype.
            if not isinstance(child_val, (list, dict)):
                shape_err = self._bare_scalar_for_flagged_field(
                    effective, child_val, location, identifier)
                if shape_err:
                    errors.append(shape_err)
                else:
                    self._check_plain_field_value(effective, instance, json_key, location,
                                                  child_loc, child_name, identifier, errors)
                continue

            # Recurse into assemblies and grouped fields
            if isinstance(child_val, list):
                # Lower bound is the choice's concern for members, so only enforce it on
                # direct children; the upper bound (max-occurs) always applies.
                min_int = 0 if from_choice else int(min_occurs)
                max_int = None if max_occurs == "unbounded" else int(max_occurs)
                actual  = len(child_val)
                if actual < min_int or (max_int is not None and actual > max_int):
                    errors.append({
                        "error-type": "cardinality",
                        "location":   location,
                        "identifier": identifier,
                        "field":      child_name,
                        "value":      actual,
                        "min":        min_int,
                        "max":        max_int,
                    })
                child_ancestors = (ancestor_instances or []) + [(node_name, instance)]
                for i, item in enumerate(child_val):
                    if isinstance(item, dict):
                        self._walk_instance(item, effective, errors, f"{child_loc}[{i}]",
                                            identifier, ancestors, child_ancestors)
                    else:
                        item_loc = f"{child_loc}[{i}]"
                        shape_err = self._bare_scalar_for_flagged_field(
                            effective, item, item_loc, identifier)
                        if shape_err:
                            errors.append(shape_err)
                        else:
                            # an item of a plain-value list (party-uuids, addr-lines, ...)
                            self._check_plain_field_value(effective, child_val, i, item_loc,
                                                          item_loc, child_name, identifier,
                                                          errors)
            elif isinstance(child_val, dict):
                self._walk_instance(child_val, effective, errors, child_loc, identifier,
                                    ancestors, (ancestor_instances or []) + [(node_name, instance)])

        # ------------------------------------------------------------------
        # Choice groups: mutually exclusive members (at most one), and a member
        # required when every member is min-occurs="1"
        # ------------------------------------------------------------------
        for choice_node in (c for c in children if c.get("structure-type") == "choice"):
            self._check_choice(instance, choice_node, errors, location, identifier)

    # -------------------------------------------------------------------------
    @staticmethod
    def _check_field_value(node: dict, instance: dict, location: str,
                           identifier: str | None, errors: list[dict]) -> None:
        """Validate the VALUE of a field given in JSON object form.

        * ``json-value-key`` (or the metaschema default ``STRVALUE``): the key must be
          present (``missing-required``, ``field`` = the key) and hold a scalar
          (``invalid-structure`` otherwise); a string value is checked against the field's
          datatype — including the empty string, which no OSCAL string type accepts.
        * ``json-value-key-flag``: the value is carried under a single key that is not a
          declared flag; exactly one such key must be present.
        * A field that declares no flags has no object form at all (``invalid-structure``).
        """
        flag_names = {c.get("use-name") or c.get("name")
                      for c in node.get("children") or []
                      if isinstance(c, dict) and c.get("structure-type") == "flag"}
        field_name = node.get("use-name") or node.get("name") or ""

        if not flag_names and not node.get("json-value-key"):
            errors.append({
                "error-type": "invalid-structure",
                "location":   location,
                "identifier": identifier,
                "field":      field_name,
                "value":      "object",
                "expected":   {"json": "scalar",
                               "detail": f"'{field_name}' declares no flags; its JSON form "
                                         f"is a plain value, not an object"},
            })
            return

        if node.get("json-value-key-flag"):
            value_keys = [k for k in instance if k not in flag_names]
            if len(value_keys) != 1:
                errors.append({
                    "error-type": "missing-required" if not value_keys else "invalid-structure",
                    "location":   location,
                    "identifier": identifier,
                    "field":      f"({node['json-value-key-flag']}-keyed value)",
                    "value":      value_keys or None,
                    "expected":   {"keys": 1},
                })
            return

        value_key = _field_value_key(node)
        if value_key not in instance:
            errors.append({
                "error-type": "missing-required",
                "location":   location,
                "identifier": identifier,
                "field":      value_key,
                "value":      None,
                "expected":   {},
            })
            return

        val = instance[value_key]
        if isinstance(val, (dict, list)):
            errors.append({
                "error-type": "invalid-structure",
                "location":   location,
                "identifier": identifier,
                "field":      value_key,
                "value":      type(val).__name__,
                "expected":   {"json": "scalar"},
            })
            return
        err = _check_datatype(val, node.get("datatype") or "string", location, value_key,
                              identifier)
        if err:
            errors.append(err)

    @staticmethod
    def _bare_scalar_for_flagged_field(child_node: dict, value: Any, location: str,
                                       identifier: str | None) -> dict | None:
        """``invalid-structure`` when an object-form item is given as a non-object.

        An ASSEMBLY, or a FIELD that declares flags, is always a JSON object (a flagged
        field is ``{<value-key>: value, ...flags}``); a bare scalar — or a nested array —
        in its place is a shape error (the old XML->JSON converter produced bare strings).
        A flagless field (a plain value) given as a nested array is also a shape error."""
        stype = child_node.get("structure-type")
        if isinstance(value, dict):
            return None
        object_form = stype == "assembly" or (stype == "field"
                                              and _field_declares_flags(child_node))
        if not object_form and not isinstance(value, list):
            return None
        name = child_node.get("use-name") or child_node.get("name") or ""
        if object_form:
            expected = {"json": "object"}
            if stype == "field":
                expected["value-key"] = (_field_value_key(child_node)
                                         or child_node.get("json-value-key-flag"))
        else:
            expected = {"json": "scalar"}
        return {
            "error-type": "invalid-structure",
            "location":   location,
            "identifier": identifier,
            "field":      name,
            "value":      value if not isinstance(value, list) else "array",
            "expected":   expected,
        }

    def _check_plain_field_value(self, node: dict, container: Any, key: Any, location: str,
                                 value_loc: str, field_name: str, identifier: str | None,
                                 errors: list[dict]) -> None:
        """Check one plain (flagless) field value held at ``container[key]``.

        Used for a single value (``version``, ``title``) and for each item of a plain-value
        list (``party-uuids``, ``addr-lines``, ``email-addresses``): the value is checked
        against the field's datatype (metaschema default ``string``) — its JSON type, and its
        pattern including for the empty string — and against node-level ``matches``. A
        non-conformant URI is repaired in place first, as for flags.
        """
        value = container[key]
        datatype = node.get("datatype") or "string"
        if isinstance(value, str) and datatype in ("uri", "uri-reference"):
            fixed = normalize_uri_reference(value)
            if fixed != value:
                logger.warning(f"Repaired non-conformant {datatype} {field_name} at {value_loc}: {value!r} -> {fixed!r}")
                container[key] = value = fixed
        err = _check_datatype(value, datatype, location, field_name, identifier)
        if err:
            errors.append(err)
        self._eval_node_matches(node, value, value_loc, field_name, identifier, errors)

    # -------------------------------------------------------------------------
    def _check_choice(self, instance: dict, choice_node: dict,
                      errors: list[dict], location: str,
                      identifier: str | None = None) -> None:
        """Enforce a metaschema ``choice``: mutually exclusive use of its members.

        Per the Metaschema specification, a ``choice`` "permits the mutually exclusive
        use of a non-empty set of named model instances." So **at most one** of its
        members (branches) may be present. This holds regardless of a member's
        ``max-occurs``: ``max-occurs`` bounds how many items may appear *within* the
        chosen branch (validated by that member's own array cardinality), not whether
        branches may be combined. Present-ness is therefore counted per distinct member
        key, not by summing array lengths.

        Whether a selection is *required* is derived from the members: when every
        member is ``min-occurs="1"`` a branch must be chosen (e.g. profile ``merge`` →
        one of flat/as-is/custom; ``timing`` → one of on-date/within-date-range/
        at-frequency), so zero branches present is an error. When some member is
        ``min-occurs="0"`` the choice is optional (e.g. a ``param`` with neither
        ``values`` nor ``select``, or an empty catalog ``group``), so zero is allowed.

        Nested choices are flattened into the same mutually-exclusive group.

        Args:
            instance (dict, required): The JSON object that owns the choice.
            choice_node (dict, required): The index node of structure-type ``"choice"``.
            errors (list, required): Accumulator for ``"choice"`` errors.
            location (str, required): JSON path to ``instance`` for error reporting.
            identifier (str | None, optional): id/uuid of the nearest enclosing
                identifiable object, attached to any error for provenance.
        """
        members: list[dict] = []

        def _collect(node: dict) -> None:
            for m in node.get("children", []):
                if m.get("structure-type") == "choice":
                    _collect(m)  # flatten nested choices into one group
                else:
                    members.append(m)

        _collect(choice_node)
        if not members:
            return

        keys = [(m.get("group-as") or m.get("use-name") or m.get("name")) for m in members]
        required = all((m.get("min-occurs") or "0") == "1" for m in members)
        present = [k for k in keys if k and k in instance]

        if required and len(present) == 0:
            errors.append({
                "error-type": "choice",
                "location":   location,
                "identifier": identifier,
                "field":      keys,
                "value":      0,
                "expected":   {"select-one-of": keys},
            })
        elif len(present) > 1:
            errors.append({
                "error-type": "choice",
                "location":   location,
                "identifier": identifier,
                "field":      present,
                "value":      len(present),
                "expected":   {"mutually-exclusive": keys},
            })

    # -------------------------------------------------------------------------
    def _build_tree(self) -> bool:
        """Build `_tree` from `_dict` using the metaschema-based JSON-to-XML converter."""
        if self._dict is None:
            logger.error("No dict available to build XML tree from.")
            return False
        converter = OSCALConverter.from_support(self.model, self.oscal_version, self._support)
        if converter is None:
            logger.error(f"No metaschema converter for {self.model} {self.oscal_version}; cannot build XML tree.")
            return False
        json_string = json.dumps(self._dict)
        xml_string = converter.json_to_xml(json_string)
        if not xml_string:
            logger.error("JSON-to-XML conversion produced no output.")
            return False
        self._tree = ElementTree.ElementTree(ElementTree.fromstring(xml_string.encode("utf-8")))
        logger.debug("XML tree built from dict.")
        return True

    # -------------------------------------------------------------------------
    @property
    def xml(self) -> str:
        """Return the content as an XML string in canonical element order.

        Rebuilds from the current dict via the metaschema converter (reflecting
        the latest edits, in schema-required element order) and retains no tree.
        """
        return self._serialize_xml()

    # -------------------------------------------------------------------------
    @property
    def json(self) -> str:
        """Return the content as a JSON string in canonical key order."""
        if self._dict is None:
            logger.error("No content available for JSON serialization.")
            return ""
        return json.dumps(self._ordered_dict(), indent=INDENT)

    # -------------------------------------------------------------------------
    @property
    def yaml(self) -> str:
        """Return the content as a YAML string in canonical key order."""
        if self._dict is None:
            logger.error("No content available for YAML serialization.")
            return ""
        return yaml.dump(self._ordered_dict(), sort_keys=False, indent=INDENT)

    # -------------------------------------------------------------------------
    def _can_mutate(self, operation: str = "") -> bool:
        """Shared precondition gate for every method that mutates the in-memory dict.

        Verifies the typical circumstances required to allow a mutation:
          - dict content is loaded (``_dict`` is not None)
          - content is not read-only
          - (future) account-specific access control permits the operation

        Mutation methods should call this at the top and abort when it returns
        False, before making any change to ``self._dict``.

        Args:
            operation: Optional name of the calling operation, used only to make
                       log messages clearer.

        Returns:
            True when mutation is permitted, False otherwise (with a logged reason).
        """
        label = f"{operation}: " if operation else ""
        if self._dict is None:
            logger.error(f"{label}no dict content available to mutate.")
            return False
        if self.is_read_only:
            logger.error(f"{label}content is read-only; mutation not permitted.")
            return False
        # Future: account-specific access control checks belong here, e.g.
        #   if not self._access_control_allows(operation):
        #       logger.error(f"{label}operation not permitted for current account.")
        #       return False
        return True

    # -------------------------------------------------------------------------
    @if_update_successful
    def set_metadata(self, content: dict = {}) -> bool:
        """
        Set simple metadata fields on the OSCAL content's ``metadata`` section.

        Complex metadata collections (revisions, roles, parties, links, props, etc.)
        are not yet supported and are skipped with a warning.

        Args:
            content (dict, optional): Mapping of metadata field name to value to set.
                Defaults to an empty dict.

        Returns:
            bool: True on success, or None when the content cannot be mutated.
        """
        if not self._can_mutate("set_metadata"):
            return None
        model_obj = self._dict.setdefault(self.model, {})
        if "metadata" not in model_obj:
            logger.warning("No metadata section found in content. Creating.")
            model_obj["metadata"] = {}
        metadata = model_obj["metadata"]
        
        for item in content:
            if item in ['revisions', 'document-ids', 'roles', 'locations', 'parties', 'links', 'props', 'responsible-parties']:
                logger.warning(f"Setting complex metadata field '{item}' is not yet implemented.")
                continue
            metadata[item] = content.get(item, "")
        # An explicit last-modified must survive the post-mutation revision stamp.
        if "last-modified" in content:
            self._identity_override["last-modified"] = metadata["last-modified"]
        success = True

        return success

    # -------------------------------------------------------------------------
    @property
    def _path_engine(self) -> OSCALPath | None:
        """Lazily build and cache the metaschema-aware path engine for this model/version."""
        if self._oscal_path is None and self.model and self.oscal_version:
            self._oscal_path = OSCALPath.from_support(
                self.model, self.oscal_version, self._support
            )
        return self._oscal_path

    def _query(self, path: str, context: dict | None = None) -> list:
        """Live-reference implementation of :meth:`query` (returns nodes inside ``self._dict``).

        Internal callers that need to mutate matched nodes in place use this directly;
        external callers use the public :meth:`query`, which returns safe copies.
        """
        engine = self._path_engine
        if engine is None:
            logger.error("query: OSCALPath engine unavailable — metaschema index may not be loaded.")
            return []
        data = context if context is not None else self._dict
        if data is None:
            logger.error("query: no JSON content available.")
            return []
        return engine.query(path, data)

    def query(self, path: str, context: dict | None = None) -> list:
        """
        Query the JSON content using XML element name syntax (via :class:`OSCALPath`).

        Steps use OSCAL XML element names (``control``, ``prop``, ``part``, …)
        and the metaschema index translates them to the correct JSON keys
        (``controls``, ``props``, ``parts``, …) including array/BY_KEY grouping.

        The returned list contains SAFE COPIES — mutating a result does not change the
        document; use the model's mutation methods for persistent edits. A single deep
        copy of the whole result set preserves internal identity between overlapping
        matches.

        Parameters
        ----------
        path : str
            Path expression using XML element names, e.g.
            ``"//control[@id='ac-2.2']"`` or ``"/*/metadata/title"``.
        context : dict, optional
            Sub-dict to query within.  Defaults to the full document dict
            (``self._dict``).

        Returns a list of matching JSON values (as copies), or ``[]`` on error / no match.
        """
        return copy.deepcopy(self._query(path, context))

    def query_one(self, path: str, context: dict | None = None, default=None):
        """Return the first result of :meth:`query` as a safe copy, or ``default``.

        Args:
            path (str, required): Path expression using OSCAL XML element names.
            context (dict | None, optional): Sub-dict to query within. Defaults to the
                full document dict.
            default (Any, optional): Value to return when there is no match. Returned
                as-is (not copied). Defaults to None.

        Returns:
            Any: A safe copy of the first matching JSON value, or ``default``.
        """
        results = self._query(path, context)
        return copy.deepcopy(results[0]) if results else default

    def _json_query(self, path: str, context: dict | None = None) -> list:
        """Live-reference implementation of :meth:`json_query` (nodes inside ``self._dict``).

        Internal callers that need to mutate matched nodes in place use this directly;
        external callers use the public :meth:`json_query`, which returns safe copies.
        """
        data = context if context is not None else self._dict
        if data is None:
            logger.error("json_query: no JSON content available.")
            return []
        return native_path.query(path, data)

    def json_query(self, path: str, context: dict | None = None) -> list:
        """
        Query the JSON content using JSON key name syntax (via :class:`NativePath`).

        Steps use the actual JSON key names (``controls``, ``props``, ``parts``, …)
        with no metaschema translation required.  Arrays are iterated
        transparently, so ``//controls[id='ac-2.2']`` navigates directly into
        any ``controls`` array at any depth.

        The returned list contains SAFE COPIES — mutating a result does not change the
        document; use the model's mutation methods for persistent edits.

        Parameters
        ----------
        path : str
            Path expression using JSON key names, e.g.
            ``"//controls[id='ac-2.2']"`` or ``"/*/metadata/title"``.
        context : dict, optional
            Sub-dict to query within.  Defaults to the full document dict
            (``self._dict``).

        Returns a list of matching JSON values (as copies), or ``[]`` on error / no match.
        """
        return copy.deepcopy(self._json_query(path, context))

    def json_query_one(self, path: str, context: dict | None = None, default=None):
        """Return the first result of :meth:`json_query` as a safe copy, or ``default``.

        Args:
            path (str, required): Path expression using JSON key names.
            context (dict | None, optional): Sub-dict to query within. Defaults to the
                full document dict.
            default (Any, optional): Value to return when there is no match. Returned
                as-is (not copied). Defaults to None.

        Returns:
            Any: A safe copy of the first matching JSON value, or ``default``.
        """
        results = self._json_query(path, context)
        return copy.deepcopy(results[0]) if results else default

    # -------------------------------------------------------------------------
    @staticmethod
    def _as_index(segment: str) -> int | None:
        """Return a non-negative int for a numeric path segment, else None.

        Args:
            segment (str, required): A single slash-path segment.

        Returns:
            int | None: The parsed non-negative index, or None when the segment is
                not a non-negative integer (i.e. it names a dict key).
        """
        try:
            idx = int(segment)
        except (ValueError, TypeError):
            return None
        return idx if idx >= 0 else None

    # -------------------------------------------------------------------------
    def _ensure_list(self, container: dict, key: str) -> list | None:
        """Return the list at ``container[key]``, creating an empty one if absent.

        Mirrors ``dict.setdefault`` but guarantees the result is a list. This is the
        shared "optional OSCAL array" guard: many OSCAL arrays (``props``, ``links``,
        ``controls`` …) are optional, so writes must create them on first use.

        Args:
            container (dict, required): The parent object to read/create the list on.
            key (str, required): The array key.

        Returns:
            list | None: The (possibly newly created) list, or None if ``key`` exists
                but is not a list.
        """
        target = container.setdefault(key, [])
        if not isinstance(target, list):
            logger.error(f"_ensure_list: '{key}' is {type(target).__name__}, expected list.")
            return None
        return target

    # -------------------------------------------------------------------------
    def _on_content_mutated(self) -> None:
        """Hook invoked after a successful content mutation.

        Stamps a new document revision (see :meth:`_stamp_revision`): any change to OSCAL
        content assigns a fresh root ``uuid`` and ``last-modified``, since the root uuid
        identifies *this instance* of the document and must change when it is revised.
        Subclasses override to react to edits — e.g.
        :class:`~oscal.oscal_controls.Profile` also invalidates a stale resolved catalog —
        and must call ``super()._on_content_mutated()``. Called by
        :func:`if_update_successful`-decorated mutators and by :meth:`put` on success.

        Inside an open :class:`Transaction` the revision stamp is *deferred*: the document
        is marked dirty and stamped once at commit, so a batch of edits yields a single new
        revision rather than one per mutation. Subclass reactions (e.g. Profile's resolved
        catalog invalidation) still run per mutation.
        """
        if self._txn is not None:
            self._txn.mark_dirty(self)
            return
        self._stamp_revision()

    # -------------------------------------------------------------------------
    @contextmanager
    def transaction(self, *, validate: bool = True, check_refs: bool = True,
                    strict_refs: bool = True, stamp: bool = True,
                    allow_unresolved_refs: bool = False):
        """Group mutations into an atomic, validated, all-or-nothing batch.

        Within the ``with`` block, mutations accumulate on the live document but their
        per-edit revision stamp is deferred. On clean exit the transaction validates and
        commits as one unit: referential integrity, then (optionally) structural
        metaschema validation, then a single coalesced revision stamp. If any check fails
        — or any exception propagates out of the block — every enrolled document is rolled
        back to its pre-transaction state and the failure is raised as a
        :class:`TransactionError` (or the original exception).

        Referential integrity treats a reference as *dangling* (always aborts) when it
        resolves nowhere in scope. An import-eligible reference — one that may legitimately
        live in an imported profile/catalog — is resolved against this document first and
        then the already-resolved import tree; it is never re-resolved here. When the
        import tree is unresolved such a reference is *unverifiable*: by default this
        aborts the commit (critical cross-import references must be gotten right), unless
        ``allow_unresolved_refs`` is set, which downgrades the unverifiable subset to
        warnings. Local-only references (e.g. an SSP ``component-uuid``) must always
        resolve in this document.

        Nesting: opening a transaction while one is already active reuses the active
        transaction bracketed by a :class:`Savepoint`, so an inner block that raises rolls
        back only its own changes while the outer transaction continues.

        Cross-document scope: only the root document participates today. The yielded
        :class:`Transaction` is a coordinator whose participant machinery already supports
        multiple documents, so import-tree (multi-document) transactions can be enabled
        later without changing this API.

        Args:
            validate (bool, optional): Run :meth:`validate` at commit. Defaults to True.
            check_refs (bool, optional): Run referential-integrity at commit. Defaults to True.
            strict_refs (bool, optional): Reserved policy flag for per-model reference
                strictness; local dangling references always abort. Defaults to True.
            stamp (bool, optional): Apply the single coalesced revision stamp at commit.
                Defaults to True.
            allow_unresolved_refs (bool, optional): Permit commit when import-eligible
                references cannot be verified because the import tree is unresolved (they
                become warnings instead of aborting). Defaults to False.

        Yields:
            Transaction: The transaction handle (savepoints, ``abort``, mutator delegation).

        Raises:
            TransactionError: On a commit-time validation/integrity failure, or when the
                content is read-only/unavailable.
        """
        # Nested transaction: reuse the active one, bracketed by a savepoint.
        if self._txn is not None:
            tx = self._txn
            sp = tx.savepoint()
            try:
                yield tx
            except _TxnAbort:
                tx.rollback_to(sp)
            except Exception:
                tx.rollback_to(sp)
                raise
            else:
                tx.release_savepoint(sp)
            return

        if not self._can_mutate("transaction"):
            raise TransactionError("content is read-only or unavailable; cannot open a transaction.")

        tx = Transaction(self, validate=validate, check_refs=check_refs,
                         strict_refs=strict_refs, stamp=stamp,
                         allow_unresolved_refs=allow_unresolved_refs)
        tx.enroll(self)
        self._txn = tx
        try:
            yield tx
        except _TxnAbort as abort:
            tx._rollback_all()
            self._txn = None
            logger.info(f"transaction aborted: {abort.reason}")
            return
        except Exception:
            tx._rollback_all()
            self._txn = None
            raise
        # Clean block exit — attempt the commit; roll back if it fails.
        try:
            tx._commit()
        except Exception:
            tx._rollback_all()
            self._txn = None
            raise
        self._txn = None

    # -------------------------------------------------------------------------
    # Keyed cross-references shared by every OSCAL model, checked at commit. Maps a JSON
    # key to (candidate kinds, local_only). Subclasses extend the walk via
    # :meth:`_collect_references` for model-specific references.
    _REFERENCE_KEYS: dict = {
        "role-id":        (("role",),     False),
        "role-ids":       (("role",),     False),
        "party-uuid":     (("party",),    False),
        "party-uuids":    (("party",),    False),
        "location-uuids": (("location",), False),
    }

    def _collect_references(self) -> list:
        """Collect cross-references in this document for commit-time integrity checking.

        Walks ``self._dict`` for the universal, stable-key references shared by every OSCAL
        model — metadata ``role-id``(s), ``party-uuid``(s), ``location-uuids``, and
        ``#``-fragment ``href`` references (back-matter resources). Subclasses override
        (calling ``super()._collect_references()``) to add model-specific references, e.g.
        an SSP's ``by-component.component-uuid`` (local-only) or implemented-requirement
        control ids (import-eligible).

        Returns:
            list[_Reference]: Every reference found, each tagged with candidate kinds, a
                local-only flag, and a human-readable location.
        """
        refs: list = []
        root = (self._dict or {}).get(self.model)
        if isinstance(root, (dict, list)):
            self._walk_references(root, f"/{self.model}", refs)
        return refs

    def _walk_references(self, node, path: str, refs: list) -> None:
        """Recursively gather :attr:`_REFERENCE_KEYS` and ``#``-fragment ``href`` references."""
        if isinstance(node, dict):
            for key, val in node.items():
                here = f"{path}/{key}"
                if key in self._REFERENCE_KEYS:
                    kinds, local_only = self._REFERENCE_KEYS[key]
                    for v in (val if isinstance(val, list) else [val]):
                        if isinstance(v, str) and v:
                            refs.append(_Reference(v, kinds, local_only, here))
                elif key == "href" and isinstance(val, str) and val.startswith("#"):
                    frag = val[1:]
                    if frag:
                        refs.append(_Reference(frag, (), False, here))
                else:
                    self._walk_references(val, here, refs)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                self._walk_references(item, f"{path}/{i}", refs)

    def _run_reference_check(self) -> list:
        """Resolve every collected reference; return unresolved/unverifiable problems.

        Local-only references must resolve in THIS document. Import-eligible references
        resolve in scope — this document first, then (only when :attr:`imports_resolved`)
        the import tree via :meth:`find_in_import_tree`; this never triggers import
        re-resolution. An import-eligible reference that resolves nowhere is a *dangle*;
        one that cannot be checked because the import tree is unresolved is *unverifiable*.

        Returns:
            list[_RefProblem]: One entry per unresolved or unverifiable reference (empty
                when every reference resolves).
        """
        problems: list = []
        for ref in self._collect_references():
            kinds = list(ref.kinds) if ref.kinds else None
            if self._find_local_element(ref.value, kinds=kinds) is not None:
                continue
            if ref.local_only:
                problems.append(_RefProblem("dangle", ref, self.uuid))
            elif self.imports_resolved:
                if self.find_in_import_tree(ref.value, kinds=kinds) is None:
                    problems.append(_RefProblem("dangle", ref, self.uuid))
            else:
                problems.append(_RefProblem("unverifiable", ref, self.uuid))
        return problems

    # -------------------------------------------------------------------------
    def _stamp_revision(self) -> None:
        """Assign a fresh root ``uuid`` and ``last-modified``, in content and on the cache.

        The OSCAL root ``uuid`` identifies a specific instance/revision of a document, so
        every mutation (and :meth:`new`) yields a new one, alongside a refreshed
        ``metadata/last-modified``. Writes ``_dict`` directly — never through :meth:`put`
        or a mutator — so it does not re-enter :meth:`_on_content_mutated`. A no-op when
        content or its model root is unavailable.
        """
        if not isinstance(self._dict, dict):
            return
        root = self._dict.get(self.model)
        if not isinstance(root, dict):
            return
        # A mutation that *explicitly* set the root uuid or last-modified wins over the
        # auto-stamp (e.g. set_metadata({"last-modified": ...}) or put("uuid", ...)); such
        # values are recorded in _identity_override by the mutating call and consumed here.
        override = getattr(self, "_identity_override", None) or {}
        self._identity_override = {}
        new_id = override.get("uuid") or new_uuid()
        stamp = override.get("last-modified") or oscal_date_time_with_timezone()
        root["uuid"] = new_id
        meta = root.get("metadata")
        if isinstance(meta, dict):
            meta["last-modified"] = stamp
        # Keep the cached identity in sync with the content.
        self.uuid = new_id
        self.last_modified = stamp
        self._identity = (new_id, stamp, self.published) if new_id else None

    # -------------------------------------------------------------------------
    def put(
        self,
        path: str,
        value,
        mode: Literal["replace", "insert"] = "replace",
        *,
        validate: bool = False,
        check_refs: bool = False,
    ) -> bool:
        """
        Write a value into the JSON content at a slash-separated path.

        This is the shared, guarded entry point for JSON mutations. It centralizes the
        defensive behavior that would otherwise be repeated at every call site:
        the read-only / content guard (:meth:`_can_mutate`), auto-creation of missing
        intermediate objects and optional OSCAL arrays, and dirty-state bookkeeping
        (``is_unsaved`` / ``last_modified``).

        Path segments are ``'/'`` separated and relative to the model root (e.g.
        ``"metadata/title"`` or ``"metadata/roles/0/title"``). A numeric segment
        indexes a list; any other segment names a dict key. Missing intermediate dict
        keys are created automatically.

        Args:
            path (str, required): Slash-separated path relative to the model root.
            value (Any, required): The JSON-compatible value to write.
            mode (str, optional): ``"replace"`` (default) sets the value at ``path``;
                ``"insert"`` treats the leaf as an optional array — creating it if
                absent — and appends ``value`` to it.
            validate (bool, optional): When True, run metaschema-driven datatype/regex
                and allowed-value checks before writing (see :meth:`_validate_write`).
                Currently a permissive extension point. Defaults to False.
            check_refs (bool, optional): When True, run referential-integrity checks
                before writing (see :meth:`_check_referential_integrity`). Currently a
                permissive extension point. Defaults to False.

        Returns:
            bool: True on success, False on any failure (guard, bad path/index,
                validation, or type mismatch). No mutation occurs on failure.
        """
        if not self._can_mutate("put"):
            return False

        if mode not in ("replace", "insert"):
            logger.error(f"put: invalid mode '{mode}'; expected 'replace' or 'insert'.")
            return False

        parts = [p for p in path.strip("/").split("/") if p != ""]
        if not parts:
            logger.error("put: empty path.")
            return False

        if validate and not self._validate_write(path, value, mode):
            return False
        if check_refs and not self._check_referential_integrity(path, value, mode):
            return False

        # Walk to the parent of the leaf, auto-creating missing intermediate dicts.
        obj = self._dict.setdefault(self.model, {})
        for depth, part in enumerate(parts[:-1]):
            if isinstance(obj, list):
                idx = self._as_index(part)
                if idx is None or idx >= len(obj):
                    logger.error(f"put: invalid list index '{part}' in path '{path}'.")
                    return False
                obj = obj[idx]
            elif isinstance(obj, dict):
                if part not in obj:
                    # Auto-vivify a dict. A following numeric segment would require a
                    # pre-existing list, which we will not fabricate by index.
                    if self._as_index(parts[depth + 1]) is not None:
                        logger.error(
                            f"put: cannot auto-create list for index '{parts[depth + 1]}' in path '{path}'."
                        )
                        return False
                    obj[part] = {}
                obj = obj[part]
            else:
                logger.error(f"put: cannot traverse into {type(obj).__name__} at '{part}' in path '{path}'.")
                return False

        leaf = parts[-1]

        if mode == "insert":
            if not isinstance(obj, dict):
                logger.error(f"put: insert requires a dict parent at '{path}', got {type(obj).__name__}.")
                return False
            if self._as_index(leaf) is not None:
                logger.error(f"put: positional insert (index leaf '{leaf}') is not supported; use an array key.")
                return False
            target = self._ensure_list(obj, leaf)
            if target is None:
                logger.error(f"put: '{leaf}' at '{path}' is not a list; cannot insert.")
                return False
            target.append(value)
        else:  # replace
            if isinstance(obj, dict):
                obj[leaf] = value
            elif isinstance(obj, list):
                idx = self._as_index(leaf)
                if idx is None or idx >= len(obj):
                    logger.error(f"put: invalid list index '{leaf}' in path '{path}'.")
                    return False
                obj[idx] = value
            else:
                logger.error(f"put: cannot set value on {type(obj).__name__} at path '{path}'.")
                return False

        # An explicit write of the root uuid or metadata/last-modified must survive the
        # post-mutation revision stamp (see _stamp_revision).
        if path == "uuid":
            self._identity_override["uuid"] = value
        elif path == "metadata/last-modified":
            self._identity_override["last-modified"] = value

        # Dirty-state bookkeeping (done inline so a False return never marks unsaved).
        self.is_unsaved = True
        self.last_modified = oscal_date_time_with_timezone()
        self._on_content_mutated()
        logger.debug(f"put[{mode}]: '{path}' = {value!r}")
        return True

    # -------------------------------------------------------------------------
    def _validate_write(self, path: str, value, mode: str) -> bool:
        """Extension point for metaschema-driven datatype/regex/allowed-value checks.

        Invoked by :meth:`put` when ``validate=True``. Currently permissive (always
        returns True). Future work: resolve the metaschema node for ``path`` and run
        :func:`_check_datatype` and allowed-value checks against ``value``.

        Args:
            path (str, required): The slash path being written.
            value (Any, required): The value being written.
            mode (str, required): The write mode ("replace" or "insert").

        Returns:
            bool: True when the write is permitted (permissive stub for now).
        """
        return True

    # -------------------------------------------------------------------------
    def _check_referential_integrity(self, path: str, value, mode: str) -> bool:
        """Extension point for referential-integrity checks on a write.

        Invoked by :meth:`put` when ``check_refs=True``. Currently permissive (always
        returns True). Future work: verify that reference values (e.g. ``control-id``,
        ``party-uuids``, resource UUIDs) resolve to existing targets.

        Args:
            path (str, required): The slash path being written.
            value (Any, required): The value being written.
            mode (str, required): The write mode ("replace" or "insert").

        Returns:
            bool: True when the write is permitted (permissive stub for now).
        """
        return True

    # -------------------------------------------------------------------------
    @if_update_successful
    def __set_field(self, path: str, field_value) -> bool:
        """
        Sets a field in the OSCAL content by JSON path.

        Path segments are separated by '/' and are relative to the model root.
        List elements are addressed by integer index.

        Args:
            path (str): Slash-separated path relative to the model root.
                        e.g. "metadata/title" or "back-matter/resources/0/title"
            field_value: Value to set at the target path (any JSON-compatible type).

        Returns:
            bool: True on success, None/False on any error.
        """
        if not self._can_mutate("__set_field"):
            return None

        parts = path.strip("/").split("/")
        obj = self._dict.get(self.model, {})

        for part in parts[:-1]:
            if isinstance(obj, list):
                try:
                    obj = obj[int(part)]
                except (ValueError, IndexError):
                    logger.error(f"__set_field: invalid list index '{part}' in path '{path}'.")
                    return False
            elif isinstance(obj, dict):
                if part not in obj:
                    logger.error(f"__set_field: key '{part}' not found in path '{path}'.")
                    return False
                obj = obj[part]
            else:
                logger.error(f"__set_field: cannot traverse into {type(obj).__name__} at '{part}' in path '{path}'.")
                return False

        leaf = parts[-1]
        if isinstance(obj, list):
            try:
                obj[int(leaf)] = field_value
            except (ValueError, IndexError):
                logger.error(f"__set_field: invalid list index '{leaf}' in path '{path}'.")
                return False
        elif isinstance(obj, dict):
            obj[leaf] = field_value
        else:
            logger.error(f"__set_field: cannot set field on {type(obj).__name__} at path '{path}'.")
            return False

        logger.debug(f"__set_field: '{path}' = {field_value!r}")
        return True

    # -------------------------------------------------------------------------
    @if_update_successful
    def append_child(self, path: str, child: dict) -> dict | None:
        """
        Appends a child dict to the list at the given JSON path.

        Path segments are '/' separated, relative to the model root.  The leaf
        segment names the list key; it is created as an empty list if absent.

        Args:
            path (str):  Slash-separated path to the target list relative to the
                         model root, e.g. "metadata/props" or "back-matter/resources".
            child (dict): Dict to append to the list.

        Returns:
            dict | None: The appended child on success, None on failure.
        """
        if not self._can_mutate("append_child"):
            return None

        parts = path.strip("/").split("/")
        obj = self._dict.get(self.model, {})

        for part in parts[:-1]:
            if isinstance(obj, list):
                try:
                    obj = obj[int(part)]
                except (ValueError, IndexError):
                    logger.error(f"append_child: invalid list index '{part}' in path '{path}'.")
                    return None
            elif isinstance(obj, dict):
                if part not in obj:
                    logger.error(f"append_child: key '{part}' not found in path '{path}'.")
                    return None
                obj = obj[part]
            else:
                logger.error(f"append_child: cannot traverse into {type(obj).__name__} at '{part}' in path '{path}'.")
                return None

        leaf = parts[-1]
        if isinstance(obj, dict):
            target = obj.setdefault(leaf, [])
            if not isinstance(target, list):
                logger.error(f"append_child: '{leaf}' at path '{path}' is {type(target).__name__}, expected list.")
                return None
        elif isinstance(obj, list):
            try:
                target = obj[int(leaf)]
            except (ValueError, IndexError):
                logger.error(f"append_child: invalid list index '{leaf}' in path '{path}'.")
                return None
            if not isinstance(target, list):
                logger.error(f"append_child: target at '{path}' is {type(target).__name__}, expected list.")
                return None
        else:
            logger.error(f"append_child: cannot resolve leaf '{leaf}' on {type(obj).__name__} at path '{path}'.")
            return None

        target.append(child)
        logger.debug(f"append_child: appended to '{path}'.")
        # Return a safe copy — the live child stays in _dict; further edits go through methods.
        return copy.deepcopy(child)

    # -------------------------------------------------------------------------
    @if_update_successful
    def append_resource(self, uuid: str = "", title: str = "", description: str = "", props: list = [], rlinks: list = [], base64: str = "", remarks: str = "") -> dict | None:
        """
        Append a resource to the document's ``back-matter`` section.

        Args:
            uuid (str, optional): Resource UUID. A new UUID is generated when empty.
            title (str, optional): Resource title.
            description (str, optional): Resource description.
            props (list, optional): Property dicts to add.
            rlinks (list, optional): Resource-link (``rlink``) dicts to add.
            base64 (str, optional): Base64-encoded inline content.
            remarks (str, optional): Remarks prose (markdown).

        Returns:
            dict | None: The newly created resource dict, or None on failure.
        """
        if not self._can_mutate("append_resource"):
            return None
        # Return a safe copy — the live resource stays in _dict; further edits go through methods.
        return copy.deepcopy(append_resource(self, uuid, title, description, props, rlinks, base64, remarks))

    # -------------------------------------------------------------------------
    @if_update_successful
    def update_resource(self, uuid: str, *, title: Optional[str] = None,
                        description: Optional[str] = None, props: Optional[list] = None,
                        rlinks: Optional[list] = None, remarks: Optional[str] = None) -> dict | None:
        """Update fields of an existing ``back-matter`` resource, selected by ``uuid``.

        Only a resource defined in THIS document's own ``back-matter`` is editable
        (imported resources are not). Each field is optional and independent:

        * ``None`` (the default) leaves that field untouched.
        * A scalar (``title``/``description``/``remarks``) replaces the current value;
          an empty string removes the field entirely.
        * An array (``props``/``rlinks``) **replaces the existing array wholesale** — the
          old list is discarded and the supplied list becomes the new one. Passing an
          empty list removes the field.

        .. warning::
            Array replacement is destructive and total, not a merge. Whatever you pass
            for ``props`` or ``rlinks`` becomes the *complete* new list; every entry not
            present in your list is permanently dropped. A resource frequently carries
            entries you did not author and may not be aware of — for example multiple
            ``rlinks`` pointing at format variants (``.xml``/``.json``) of the same file,
            ``rlinks`` bearing ``hashes`` for integrity, a ``base64`` payload, or ``props``
            added by other tools or pipelines. Supplying a partial list here silently
            deletes all of those. There is no undo.

            **Recommended pattern:** read the current resource first with
            :meth:`get_resource_by_uuid`, mutate the copy it returns (append to / edit the
            existing ``props``/``rlinks`` rather than rebuilding them from scratch), then
            pass those full arrays back to this method. That way you extend the resource
            instead of overwriting it, and nothing you did not intend to touch is lost::

                res = doc.get_resource_by_uuid(uuid)          # safe copy of the whole resource
                res["rlinks"].append({"href": "catalog.json",
                                      "media-type": "application/json"})
                doc.update_resource(uuid, rlinks=res["rlinks"])   # full list, nothing dropped

        Args:
            uuid (str, required): UUID of the local back-matter resource to update.
            title (str | None, optional): New title; ``""`` removes it. ``None`` = unchanged.
            description (str | None, optional): New description; ``""`` removes it.
            props (list | None, optional): Replacement property dicts (see
                :func:`append_props`). ``[]`` removes all props. ``None`` = unchanged.
            rlinks (list | None, optional): Replacement ``rlink`` dicts (``href`` plus
                optional ``media-type``/``hashes``). ``[]`` removes all rlinks.
            remarks (str | None, optional): New remarks (markdown); ``""`` removes them.

        Returns:
            dict | None: A safe copy of the updated resource, or None when the content is
                read-only, ``uuid`` is empty, or no local resource with that UUID exists.
        """
        if not self._can_mutate("update_resource"):
            return None
        if not uuid:
            logger.error("update_resource: 'uuid' is required.")
            return None

        resources = self._import_root().get("back-matter", {}).get("resources", [])
        resource = next(
            (r for r in resources if isinstance(r, dict) and r.get("uuid") == uuid), None
        )
        if resource is None:
            logger.warning(f"update_resource: no local back-matter resource with uuid '{uuid}'.")
            return None

        # Scalars: None = unchanged; truthy = set; "" = remove.
        for field, value in (("title", title), ("description", description), ("remarks", remarks)):
            if value is None:
                continue
            if value:
                resource[field] = value
            else:
                resource.pop(field, None)

        # Arrays: None = unchanged; otherwise replace the whole list ([] removes it).
        if props is not None:
            resource.pop("props", None)
            if props:
                append_props(resource, props)  # normalizes ns defaults per prop
        if rlinks is not None:
            if rlinks:
                resource["rlinks"] = [
                    {k: v for k, v in rl.items() if k in ("href", "media-type", "hashes")}
                    for rl in rlinks
                ]
            else:
                resource.pop("rlinks", None)

        logger.debug(f"update_resource: resource '{uuid}' updated.")
        # Return a safe copy — the live resource stays in _dict; further edits go through methods.
        return copy.deepcopy(resource)

    # -------------------------------------------------------------------------
    def walk_imports(self, visitor_fn, depth=0, _seen=None, *, scope="successful"):
        """Walk the import tree depth-first, calling ``visitor_fn(entry, depth)`` for each entry.

        Args:
            visitor_fn (Callable, required): Callable receiving ``(entry_dict, depth_int)``.
            depth (int, optional): Current recursion depth; used internally. Defaults to 0.
            _seen (set | None, optional): Object ids already visited; used internally to
                prevent cycles. Defaults to None.
            scope (str, optional): Keyword-only. Which entries to visit — "successful"
                (default) visits only READY imports and recurses into them; "failed" visits
                only INVALID/NOT_LOADED imports without recursion; "all" visits every entry,
                recursing only into READY imports.

        Returns:
            None
        """
        if _seen is None:
            _seen = set()
        for entry in self.import_list:
            status     = entry.get("status")
            is_success = status == ImportState.READY
            if scope == "successful" and not is_success:
                continue
            if scope == "failed" and is_success:
                continue
            obj = entry.get("object")
            if obj is not None:
                obj_id = id(obj)
                if obj_id in _seen:
                    continue
                _seen.add(obj_id)
            visitor_fn(entry, depth)
            if obj is not None:
                obj.walk_imports(visitor_fn, depth + 1, _seen, scope=scope)

    # -------------------------------------------------------------------------
    def get_oscal_object(self, uuid, _seen=None):
        """Return the LIVE imported OSCAL document whose root UUID matches ``uuid``.

        Searches this document and its resolved imports depth-first, de-duplicating
        objects shared across multiple import paths (the same large catalog reached
        two ways is visited once). This underpins the import mechanism's object reuse
        and is the companion to :attr:`import_tree`: the tree carries each node's
        ``object_uuid``; pass one here to obtain the corresponding live instance.

        Unlike the model getters, this returns the LIVE object (not a copy) — it is a
        document handle meant for working with that instance through its own methods.

        Args:
            uuid (str, required): The root UUID of the document to locate.
            _seen (set | None, optional): Object ids already visited; used internally
                for cycle-safety. Defaults to None.

        Returns:
            OSCAL | None: The matching live document, or None if not found.
        """
        if _seen is None:
            _seen = set()
        if id(self) in _seen:
            return None
        _seen.add(id(self))
        if self.uuid == uuid:
            return self
        for entry in self.import_list:
            obj = entry.get("object")
            if obj is None:
                continue
            result = obj.get_oscal_object(uuid, _seen)
            if result is not None:
                return result
        return None

    # -------------------------------------------------------------------------
    # Kinds of element the import-tree resolver can locate, mapped to how they are
    # identified (uuid vs id). Extensible for model-specific needs.
    _RESOLVE_KINDS = ("resource", "role", "party", "location", "responsible-party",
                      "action", "control", "group", "param", "part")

    # The flat, container-backed kinds common to every OSCAL model: each lives in a
    # named list under a fixed path from the model root and is identified by one key
    # field. This single table drives BOTH the singular by-id lookup
    # (:meth:`_find_local_element`) and the plural in-scope enumeration
    # (:meth:`_collect_in_scope`), so the two never drift. ``control``/``group``/
    # ``param``/``part`` are NOT here — they nest arbitrarily in the control tree and
    # are handled separately by :func:`_find_model_element`.
    # Ordering matters: it fixes the search/collection order (and is relied on by
    # :meth:`_find_local_element`'s first-match behavior).
    _COLLECTION_SPEC = {
        # kind:               ((path, from, root),            key field)
        "resource":          (("back-matter", "resources"),         "uuid"),
        "role":              (("metadata", "roles"),                "id"),
        "party":             (("metadata", "parties"),              "uuid"),
        "location":          (("metadata", "locations"),            "uuid"),
        "responsible-party": (("metadata", "responsible-parties"),  "role-id"),
        "action":            (("metadata", "actions"),              "uuid"),
    }

    def find_in_import_tree(self, fragment_id: str, kinds=None, _seen=None) -> Optional[dict]:
        """Resolve an id/uuid by searching this document and its import tree.

        OSCAL cross-references (``href="#..."``) can point at content that lives in an
        imported document — a back-matter ``resource`` (by uuid), a metadata ``role`` (by
        id), ``party`` (by uuid), ``location`` (by uuid), ``responsible-party`` (by
        role-id), or ``action`` (by uuid), or a ``control``/``group``/``param``/``part``
        (by id). This walks
        ``self`` first, then each imported document depth-first (de-duplicated,
        cycle-safe), and returns the first match together with the document that owns it.

        Args:
            fragment_id (str, required): The bare id/uuid to resolve (no leading ``#``).
            kinds (Iterable[str] | None, optional): Restrict the search to these element
                kinds (subset of :attr:`_RESOLVE_KINDS`); ``None`` searches all.
            _seen (set | None, optional): Internal cycle-guard.

        Returns:
            Optional[dict]: ``{"element", "kind", "id", "object_uuid", "href"}`` — a safe
                copy of the found element, its kind, the owning document's root uuid and
                resolved href — or None when not found anywhere in the tree.
        """
        if _seen is None:
            _seen = set()
        if id(self) in _seen:
            return None
        _seen.add(id(self))

        local = self._find_local_element(fragment_id, kinds)
        if local is not None:
            local["object_uuid"] = self.uuid
            local["href"] = self.href or self.href_original or ""
            return local

        for entry in self.import_list:
            obj = entry.get("object")
            if obj is None:
                continue
            found = obj.find_in_import_tree(fragment_id, kinds, _seen)
            if found is not None:
                return found
        return None

    # -------------------------------------------------------------------------
    def _lookup_in_scope(self, fragment_id: str, kind: str, with_source: bool = False,
                         local_only: bool = False):
        """Resolve one element ``kind`` by id/uuid in this doc (and, by default, its imports).

        Shared implementation for the ``get_*`` cross-reference getters. Looks in THIS
        document first; unless ``local_only`` is set it then cascades depth-first through
        the import tree (de-duplicated, cycle-safe) via :meth:`find_in_import_tree`,
        returning the first match.

        Args:
            fragment_id (str, required): The bare id/uuid to resolve (no ``#``).
            kind (str, required): The element kind to search (a member of
                :attr:`_RESOLVE_KINDS`).
            with_source (bool, optional): When False (default) return a safe copy of the
                element only; when True return the full locator
                ``{"element", "kind", "id", "object_uuid", "href"}`` — the element plus
                the owning document's root uuid and resolved href (useful for
                dereferencing an element's own relative references, e.g. rlinks).
            local_only (bool, optional): When True, search only THIS document's own
                content and do not fall back to imported documents. Defaults to False.

        Returns:
            Optional[dict]: The element (or full locator when ``with_source``), or None.
        """
        if local_only:
            found = self._find_local_element(fragment_id, kinds=[kind])
            if found is not None:
                found["object_uuid"] = self.uuid
                found["href"] = self.href or self.href_original or ""
        else:
            found = self.find_in_import_tree(fragment_id, kinds=[kind])
        if found is None:
            return None
        return found if with_source else found["element"]

    # -------------------------------------------------------------------------
    def get_parameter_by_id(self, param_id: str, with_source: bool = False) -> Optional[dict]:
        """Return a parameter defined anywhere in scope, or None.

        Searches this document and its import tree for a ``param`` with the given id —
        covering parameters defined at control, group, or catalog level (and reached
        through imported catalogs/profiles). Subclasses may override to prefer resolved
        content. See :meth:`_lookup_in_scope` for the ``with_source`` locator form.
        """
        return self._lookup_in_scope(param_id, "param", with_source)

    # -------------------------------------------------------------------------
    def get_resource_by_uuid(self, resource_uuid: str, with_source: bool = False,
                             local_only: bool = False) -> Optional[dict]:
        """Return a back-matter resource defined anywhere in scope, or None.

        Looks in THIS document's ``back-matter`` first; on a local miss the search
        cascades out through the immediately imported documents and continues depth-first
        along every branch (de-duplicated and cycle-safe) until a ``resource`` whose
        ``uuid`` matches is found or every branch is exhausted. This lets a cross-reference
        (``href="#uuid"``) resolve even when the resource is defined in an imported
        document rather than locally. Subclasses may override to prefer resolved content.

        Args:
            resource_uuid (str, required): The bare resource UUID to resolve (no ``#``).
            with_source (bool, optional): Return the full locator (element + owning
                ``object_uuid``/``href``) instead of the bare resource; useful for
                resolving the resource's relative rlink hrefs. Defaults to False.
            local_only (bool, optional): Search only THIS document, never imports.
                Defaults to False.

        Returns:
            Optional[dict]: A safe copy of the matching resource (or locator), or None.
        """
        return self._lookup_in_scope(resource_uuid, "resource", with_source, local_only)

    # -------------------------------------------------------------------------
    # Content acquisition — links and back-matter resources
    # -------------------------------------------------------------------------
    @staticmethod
    def _acquisition_result(success: bool, *, source: "str | None" = None,
                            media_type: "str | None" = None, content: "bytes | None" = None,
                            original_href: "str | None" = None, href: "str | None" = None,
                            filename: "str | None" = None,
                            integrity: str = INTEGRITY_NOT_APPLICABLE,
                            failure: "dict | None" = None) -> dict:
        """Assemble the normalized content-acquisition result dict (see :meth:`link_content`)."""
        return {
            "success": success,
            "source": source,                                 # "href" | "rlink" | "base64" | None
            "media-type": media_type,                         # effective media type, if known
            "content": content,                               # raw bytes, or None on failure
            "original-href": original_href,                   # as authored (href/rlink)
            "href": href,                                     # resolved/absolute (href/rlink)
            "filename": filename,                             # base64 filename, if present
            "integrity-verification-status": integrity,
            "failure": failure,                               # {code, message, uri} when not success
        }

    @staticmethod
    def _verify_hashes(content: bytes, hashes: "list[dict] | None") -> str:
        """Verify *content* against a resource/rlink ``hashes`` list; return an integrity status.

        Picks the FIRST hash whose ``algorithm`` the library supports (:data:`_HASH_ALGORITHMS`)
        and checks it: ``valid`` on match, ``not-valid`` on mismatch. If hashes are present but
        none use a supported algorithm → ``no-supported-algorithms``; if none are present →
        ``no-hash``. Never raises and never gates delivery — integrity is reported, not enforced.
        """
        if not hashes:
            return INTEGRITY_NO_HASH
        for h in hashes:
            algo = _HASH_ALGORITHMS.get(str(h.get("algorithm", "")).upper())
            if algo is None:
                continue
            expected = str(h.get("value", "")).strip().lower()
            actual = algo(content).hexdigest().lower()
            return INTEGRITY_VALID if actual == expected else INTEGRITY_NOT_VALID
        return INTEGRITY_NO_SUPPORTED_ALGORITHMS

    @staticmethod
    def _ordered_resource_candidates(resource: dict, prefer_embedded: bool,
                                     tokens: "list[str] | None") -> list:
        """Order a resource's content sources for the acquisition cascade.

        Builds the base64 + rlink candidates, orders them by *prefer_embedded* (base64 first
        when True, else rlinks first in document order), then stable-partitions so sources
        matching the *tokens* media-type preference come first — media type is a preference,
        not a filter, so non-matching sources remain as fallbacks. Each candidate is
        ``{"source": "base64"|"rlink", "media-type", "obj"}``.
        """
        candidates: list = []
        b64 = resource.get("base64")
        base64_cand = ([{"source": "base64", "media-type": b64.get("media-type"), "obj": b64}]
                       if isinstance(b64, dict) and b64.get("value") else [])
        rlink_cands = [{"source": "rlink", "media-type": rl.get("media-type"), "obj": rl}
                       for rl in resource.get("rlinks", []) or [] if isinstance(rl, dict)]
        candidates = base64_cand + rlink_cands if prefer_embedded else rlink_cands + base64_cand
        if tokens is None:
            return candidates
        matches = [c for c in candidates if _media_type_matches(tokens, c.get("media-type"))]
        rest = [c for c in candidates if c not in matches]
        return matches + rest

    def resource_content(self, resource_uuid: str, media_type: "str | None" = None,
                         prefer_embedded: bool = True) -> dict:
        """Acquire the binary content of a back-matter ``resource`` by uuid.

        Resolves the resource in scope (this document, then the import tree, via
        :meth:`get_resource_by_uuid`), chooses among its content sources — inline ``base64``
        and any ``rlinks`` — and returns the first that successfully yields bytes, as a
        normalized result dict (see :meth:`link_content` for the shape).

        Source selection:
          * ``prefer_embedded`` (default True) orders ``base64`` ahead of ``rlinks``; False
            reverses it (rlinks first, in document order).
          * ``media_type`` is an optional preference — a comma-separated list, case-insensitive,
            supporting ``type/*`` subtype wildcards; a total wildcard (``*``/``*/*``) means no
            preference. Sources matching any listed type are tried first; non-matching sources
            remain as fallbacks (preference, not filter).
          * Acquisition cascades: a source that fails to yield bytes is skipped and the next is
            tried; only when *every* source fails is the result a failure.

        Integrity: when the chosen source is an ``rlink`` carrying ``hashes``, the content is
        hash-verified (first supported algorithm) and the outcome recorded in
        ``integrity-verification-status`` — never gating delivery. ``base64`` content has no
        OSCAL hash, so it reports ``no-hash``.

        Args:
            resource_uuid (str, required): The bare resource UUID (no ``#``).
            media_type (str | None, optional): Preferred media type(s). Defaults to None.
            prefer_embedded (bool, optional): Prefer ``base64`` over ``rlinks``. Defaults to True.

        Returns:
            dict: The acquisition result (``success`` True/False; see :meth:`link_content`).
        """
        locator = self.get_resource_by_uuid(resource_uuid, with_source=True)
        if locator is None:
            return self._acquisition_result(
                False, failure={"code": ImportFailureCode.RESOURCE_NOT_FOUND,
                                "message": f"No back-matter resource with uuid '{resource_uuid}'.",
                                "uri": f"#{resource_uuid}"})
        resource = locator.get("element", {}) or {}
        owner_href = locator.get("href", "") or ""      # owning doc location (for relative rlinks)
        base_path = os.path.dirname(owner_href) if owner_href else ""

        tokens = _media_type_tokens(media_type)
        candidates = self._ordered_resource_candidates(resource, prefer_embedded, tokens)
        if not candidates:
            return self._acquisition_result(
                False, failure={"code": ImportFailureCode.RESOURCE_NO_VIABLE_CONTENT,
                                "message": "Resource has neither base64 content nor rlinks.",
                                "uri": f"#{resource_uuid}"})

        last_failure: "dict | None" = None
        for cand in candidates:
            if cand["source"] == "base64":
                b64 = cand["obj"]
                try:
                    content = base64.b64decode(str(b64.get("value", "")), validate=False)
                except (ValueError, TypeError) as exc:
                    last_failure = {"code": ImportFailureCode.CONTENT_INVALID,
                                    "message": f"base64 decode failed: {exc}", "uri": f"#{resource_uuid}"}
                    continue
                if not content:
                    last_failure = {"code": ImportFailureCode.CONTENT_EMPTY,
                                    "message": "base64 value decoded to empty content.",
                                    "uri": f"#{resource_uuid}"}
                    continue
                return self._acquisition_result(
                    True, source="base64", media_type=b64.get("media-type"), content=content,
                    filename=b64.get("filename"), integrity=INTEGRITY_NO_HASH)
            else:  # rlink
                rlink = cand["obj"]
                original = str(rlink.get("href", ""))
                resolved = _resolve_href(base_path, original) if base_path else original
                try:
                    content = self._fetch_href_bytes(resolved)
                except ImportLoadError as exc:
                    last_failure = {"code": exc.code, "message": str(exc), "uri": resolved}
                    continue
                return self._acquisition_result(
                    True, source="rlink", media_type=rlink.get("media-type"), content=content,
                    original_href=original, href=resolved,
                    integrity=self._verify_hashes(content, rlink.get("hashes")))

        return self._acquisition_result(False, failure=last_failure or {
            "code": ImportFailureCode.CONTENT_EMPTY,
            "message": "No resource content source could be acquired.",
            "uri": f"#{resource_uuid}"})

    def link_content(self, href: str, media_type: "str | None" = None,
                     prefer_embedded: bool = True) -> dict:
        """Acquire the content a link's ``href`` points at — the universal link resolver.

        Handles all three link content scenarios behind one call:

        1. **Full URI** (``href`` is not a fragment) — fetched directly as external content
           (``source="href"``).
        2. **Fragment → resource → rlink** (``href="#uuid"`` resolving to a back-matter
           resource with ``rlinks``) — fetched from the chosen rlink (``source="rlink"``).
        3. **Fragment → resource → base64** (resource with inline ``base64``) — decoded in
           memory (``source="base64"``).

        Fragment cases (2 and 3) delegate to :meth:`resource_content`, so ``media_type`` and
        ``prefer_embedded`` select among a resource's multiple sources exactly as described
        there. For a full-URI href those arguments do not apply (there is a single source).

        Scope note: only fragments that resolve to a ``back-matter.resource`` are supported;
        a fragment naming any other object kind — or no match at all — returns a failure
        result (it is not guessed at).

        Args:
            href (str, required): The link's ``href`` — a full URI/path or a ``#uuid`` fragment.
            media_type (str | None, optional): Preferred media type(s) for resource sources.
            prefer_embedded (bool, optional): Prefer ``base64`` over ``rlinks``. Defaults to True.

        Returns:
            dict: A normalized acquisition result with keys: ``success`` (bool), ``source``
                (``"href"``/``"rlink"``/``"base64"``/None), ``media-type`` (effective),
                ``content`` (bytes or None), ``original-href`` / ``href`` (for href/rlink
                sources; ``href`` is the resolved/absolute form), ``filename`` (base64),
                ``integrity-verification-status`` (see the module ``INTEGRITY_*`` values), and
                ``failure`` ({``code``, ``message``, ``uri``} when ``success`` is False).
        """
        if not href:
            return self._acquisition_result(
                False, failure={"code": ImportFailureCode.CONTENT_EMPTY,
                                "message": "Empty href.", "uri": ""})
        target = href.strip()
        if target.startswith("#"):
            fragment = target[1:]
            if self.get_resource_by_uuid(fragment) is None:
                # Either a dangling fragment or one naming a non-resource object (out of scope).
                return self._acquisition_result(
                    False, source=None, original_href=href,
                    failure={"code": ImportFailureCode.RESOURCE_NOT_FOUND,
                             "message": (f"Fragment '{href}' does not resolve to a back-matter "
                                         "resource (dangling or non-resource reference)."),
                             "uri": href})
            return self.resource_content(fragment, media_type=media_type,
                                         prefer_embedded=prefer_embedded)
        # Full URI / path (scenario 1): a single direct source, no resource indirection.
        resolved = self._resolve_against_self(target)
        try:
            content = self._fetch_href_bytes(resolved)
        except ImportLoadError as exc:
            return self._acquisition_result(
                False, source="href", original_href=href, href=resolved,
                failure={"code": exc.code, "message": str(exc), "uri": resolved})
        return self._acquisition_result(
            True, source="href", media_type=media_type, content=content,
            original_href=href, href=resolved, integrity=INTEGRITY_NO_HASH)

    def _resolve_against_self(self, href: str) -> str:
        """Resolve a possibly-relative *href* against this document's own location.

        Absolute URIs/paths are returned unchanged; a relative href is resolved against the
        directory of this document's href (so a link relative to the OSCAL content loads from
        the right place). Falls back to the href as-is when this document has no known location.
        """
        src = self.href or self.href_original
        if not src:
            return href
        parsed = urlparse(href)
        if parsed.scheme and len(parsed.scheme) > 1:
            return href                       # already absolute URI
        if os.path.isabs(href):
            return href
        parsed_src = urlparse(src)
        if parsed_src.scheme and len(parsed_src.scheme) > 1:
            base = src.rsplit("/", 1)[0] + "/"
        else:
            base = os.path.dirname(os.path.abspath(src))
        return _resolve_href(base, href)

    @staticmethod
    def _fetch_href_bytes(href: str) -> bytes:
        """Fetch *href* (absolute URI or local path) as raw bytes via the source layer."""
        ref = OscalRef(href=href)
        classify_source(ref)
        return load_source_bytes(ref)

    # -------------------------------------------------------------------------
    def get_role_by_id(self, role_id: str, with_source: bool = False,
                       local_only: bool = False) -> Optional[dict]:
        """Return a metadata ``role`` (by id) defined anywhere in scope, or None.

        Looks in THIS document's ``metadata.roles`` first, then (unless ``local_only``)
        cascades depth-first through the import tree until a role with the given id is
        found or every branch is exhausted — so a ``role-id`` reference resolves even when
        the role is defined in an imported document. See :meth:`_lookup_in_scope` for
        ``with_source`` and ``local_only``.
        """
        return self._lookup_in_scope(role_id, "role", with_source, local_only)

    # -------------------------------------------------------------------------
    def get_party_by_uuid(self, party_uuid: str, with_source: bool = False,
                          local_only: bool = False) -> Optional[dict]:
        """Return a metadata ``party`` (by uuid) defined anywhere in scope, or None.

        Looks in THIS document's ``metadata.parties`` first, then (unless ``local_only``)
        cascades depth-first through the import tree until a party with the given uuid is
        found or every branch is exhausted. See :meth:`_lookup_in_scope` for
        ``with_source`` and ``local_only``.
        """
        return self._lookup_in_scope(party_uuid, "party", with_source, local_only)

    # -------------------------------------------------------------------------
    def get_location_by_uuid(self, location_uuid: str, with_source: bool = False,
                             local_only: bool = False) -> Optional[dict]:
        """Return a metadata ``location`` (by uuid) defined anywhere in scope, or None.

        Looks in THIS document's ``metadata.locations`` first, then (unless ``local_only``)
        cascades depth-first through the import tree until a location with the given uuid
        is found or every branch is exhausted. See :meth:`_lookup_in_scope` for
        ``with_source`` and ``local_only``.
        """
        return self._lookup_in_scope(location_uuid, "location", with_source, local_only)

    # -------------------------------------------------------------------------
    def get_responsible_party_by_id(self, role_id: str, with_source: bool = False,
                                    local_only: bool = False) -> Optional[dict]:
        """Return a metadata ``responsible-party`` (by role-id) in scope, or None.

        A ``responsible-party`` is keyed by the ``role-id`` it fulfills. Looks in THIS
        document's ``metadata.responsible-parties`` first, then (unless ``local_only``)
        cascades depth-first through the import tree until one with the given role-id is
        found or every branch is exhausted. See :meth:`_lookup_in_scope` for
        ``with_source`` and ``local_only``.

        Note: this targets metadata-level ``responsible-parties`` only. The
        ``responsible-role`` assemblies embedded throughout implementation/assessment
        models are model-specific and handled by a separate, later cascade.
        """
        return self._lookup_in_scope(role_id, "responsible-party", with_source, local_only)

    # -------------------------------------------------------------------------
    def get_action_by_uuid(self, action_uuid: str, with_source: bool = False,
                           local_only: bool = False) -> Optional[dict]:
        """Return a metadata ``action`` (by uuid) defined anywhere in scope, or None.

        Looks in THIS document's ``metadata.actions`` first, then (unless ``local_only``)
        cascades depth-first through the import tree until an action with the given uuid is
        found or every branch is exhausted. See :meth:`_lookup_in_scope` for
        ``with_source`` and ``local_only``.
        """
        return self._lookup_in_scope(action_uuid, "action", with_source, local_only)

    # -------------------------------------------------------------------------
    # Plural in-scope collection getters
    # -------------------------------------------------------------------------
    def _collect_in_scope(self, kind: str, include_imports: bool = False,
                          _seen=None, _dedup=None, _imported: bool = False) -> list:
        """Collect every element of one ``kind`` from this document (and, optionally, imports).

        The plural companion to :meth:`_lookup_in_scope`: instead of returning the first
        match for an id, it returns ALL elements of ``kind`` in scope. ``kind`` is one of
        the flat, container-backed kinds in :attr:`_COLLECTION_SPEC` (``resource``,
        ``role``, ``party``, ``location``, ``responsible-party``, ``action``).

        Each returned element is a detached safe copy carrying an added ``source-document``
        annotation — ``{"uuid", "href", "imported"}`` naming the document it came from (its
        root uuid, resolved href, and whether it was reached through an import) — so a
        top-level vs imported element is unambiguous from the returned list alone. The
        annotation is a library-added sibling, not part of the OSCAL element's own shape.

        De-duplication is **first-wins on the key field** (uuid / id / role-id): this
        document is collected before its imports and nearer imports before farther ones, so
        an element shared across files appears once, attributed to the nearest document.
        Elements with a missing/blank key are never de-duplicated (each is kept). The walk
        is cycle-safe across the import graph.

        Args:
            kind (str, required): A member of :attr:`_COLLECTION_SPEC`.
            include_imports (bool, optional): When False (default) collect only THIS
                document; when True also cascade the import tree.
            _seen / _dedup / _imported: Internal recursion state (visited objects, seen
                key values, and whether the current document was reached via import).

        Returns:
            list[dict]: Safe copies with ``source-document`` annotations (possibly empty).
        """
        spec = self._COLLECTION_SPEC.get(kind)
        if spec is None:
            return []
        (c1, c2), key = spec
        if _seen is None:
            _seen = set()
        if _dedup is None:
            _dedup = set()
        if id(self) in _seen:
            return []
        _seen.add(id(self))

        results: list = []
        root = self._dict.get(self.model, {}) if isinstance(self._dict, dict) else {}
        container = root.get(c1, {}) if isinstance(root, dict) else {}
        items = container.get(c2, []) if isinstance(container, dict) else []
        href = self.href or self.href_original or ""
        for item in items or []:
            if not isinstance(item, dict):
                continue
            kv = item.get(key, "")
            if kv and kv in _dedup:
                continue
            if kv:
                _dedup.add(kv)
            copied = copy.deepcopy(item)
            copied["source-document"] = {"uuid": self.uuid, "href": href,
                                         "imported": _imported}
            results.append(copied)

        if include_imports:
            for entry in self.import_list:
                obj = entry.get("object")
                if obj is None:
                    continue
                results.extend(obj._collect_in_scope(
                    kind, include_imports=True, _seen=_seen, _dedup=_dedup, _imported=True))
        return results

    def resources(self, include_imports: bool = False) -> list:
        """Every back-matter ``resource`` in scope, as annotated safe copies.

        See :meth:`_collect_in_scope` for the ``include_imports`` cascade, the
        ``source-document`` origin annotation, and the first-wins de-duplication.
        """
        return self._collect_in_scope("resource", include_imports)

    def roles(self, include_imports: bool = False) -> list:
        """Every metadata ``role`` in scope, as annotated safe copies.

        See :meth:`_collect_in_scope` for ``include_imports``, the ``source-document``
        annotation, and de-duplication (first-wins by role ``id``).
        """
        return self._collect_in_scope("role", include_imports)

    def parties(self, include_imports: bool = False) -> list:
        """Every metadata ``party`` in scope, as annotated safe copies.

        See :meth:`_collect_in_scope` for ``include_imports``, the ``source-document``
        annotation, and de-duplication (first-wins by ``uuid``).
        """
        return self._collect_in_scope("party", include_imports)

    def locations(self, include_imports: bool = False) -> list:
        """Every metadata ``location`` in scope, as annotated safe copies.

        See :meth:`_collect_in_scope` for ``include_imports``, the ``source-document``
        annotation, and de-duplication (first-wins by ``uuid``).
        """
        return self._collect_in_scope("location", include_imports)

    def responsible_parties(self, include_imports: bool = False) -> list:
        """Every metadata ``responsible-party`` in scope, as annotated safe copies.

        Keyed by the ``role-id`` fulfilled. See :meth:`_collect_in_scope` for
        ``include_imports``, the ``source-document`` annotation, and de-duplication
        (first-wins by ``role-id``).
        """
        return self._collect_in_scope("responsible-party", include_imports)

    def actions(self, include_imports: bool = False) -> list:
        """Every metadata ``action`` in scope, as annotated safe copies.

        See :meth:`_collect_in_scope` for ``include_imports``, the ``source-document``
        annotation, and de-duplication (first-wins by ``uuid``).
        """
        return self._collect_in_scope("action", include_imports)

    # -------------------------------------------------------------------------
    def _document_id_entries(self) -> list:
        """Live ``metadata.document-ids`` entries (dicts only), or ``[]``. Internal."""
        root = self._dict.get(self.model, {}) if isinstance(self._dict, dict) else {}
        metadata = root.get("metadata", {}) if isinstance(root, dict) else {}
        items = metadata.get("document-ids", []) if isinstance(metadata, dict) else []
        return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []

    def document_ids(self) -> list:
        """Every ``metadata.document-ids`` entry of THIS document, as safe copies.

        Entries are returned as stored, in document order: ``{"scheme": <uri>,
        "identifier": <str>}``. ``scheme`` is optional in OSCAL, so an entry may lack it
        (an unscoped identifier). An entry missing ``identifier`` (structurally required,
        but tolerated on load) is still listed, so callers see exactly what the document
        holds. Document identifiers describe this document only, so imports are never
        consulted.

        Returns:
            list[dict]: Detached copies (possibly empty).
        """
        return copy.deepcopy(self._document_id_entries())

    def document_id(self, scheme: Optional[str] = None) -> Optional[str]:
        """Return the ``identifier`` of the ``metadata.document-ids`` entry for *scheme*.

        Matching is an exact string comparison on ``scheme``. Pass ``None`` (the default)
        to get the identifier of an entry that has NO ``scheme``. Entries without an
        ``identifier`` are ignored.

        OSCAL's uniqueness rule for ``document-id`` keys on the ``(scheme, identifier)``
        PAIR, not on ``scheme`` alone, so several identifiers may legitimately share one
        scheme. When more than one matches, the first in document order is returned and a
        warning is logged; use :meth:`document_ids` to see them all.

        Args:
            scheme (str | None, optional): The scheme URI to look up, or ``None`` for an
                unscoped identifier.

        Returns:
            Optional[str]: The identifier, or None when nothing matches or *scheme* is not
                a non-empty string / None.
        """
        if scheme is not None and (not isinstance(scheme, str) or not scheme.strip()):
            logger.error(f"document_id: 'scheme' must be a non-empty string or None, "
                         f"got {scheme!r}.")
            return None
        matches = [it["identifier"] for it in self._document_id_entries()
                   if it.get("scheme") == scheme
                   and isinstance(it.get("identifier"), str) and it["identifier"] != ""]
        if not matches:
            return None
        if len(matches) > 1:
            which = f"scheme '{scheme}'" if scheme is not None else "no scheme"
            logger.warning(f"document_id: {len(matches)} document-ids have {which}; "
                           f"returning the first ('{matches[0]}').")
        return matches[0]

    def _document_id_index_node(self) -> dict | None:
        """The metaschema index node for ``metadata/document-id`` of this model/version."""
        index = self._support.get_metaschema_index(self.oscal_version, self.model)
        root = index.get("nodes") if isinstance(index, dict) else None
        if not isinstance(root, dict):
            return None
        metadata = _find_child_index(root, "metadata")
        return _find_child_index(metadata, "document-id") if metadata else None

    @if_update_successful
    def add_document_id(self, identifier: str, scheme: Optional[str] = None) -> Optional[list]:
        """Append a ``metadata.document-ids`` entry.

        ``identifier`` is required; ``scheme`` is optional. Both are validated against
        their datatypes AS DEFINED IN THE METASCHEMA for this document's OSCAL version
        (``identifier`` → the field's datatype, e.g. ``string``: non-empty, no leading or
        trailing whitespace; ``scheme`` → the flag's datatype, e.g. ``uri``). Values are
        stored exactly as given — nothing is trimmed or repaired.

        A ``scheme`` of ``None`` or ``""`` is omitted from the entry (an unscoped
        identifier). An entry whose ``(scheme, identifier)`` pair already exists is
        rejected: OSCAL requires that pair to be unique.

        Args:
            identifier (str, required): The document identifier.
            scheme (str | None, optional): The identifier scheme URI.

        Returns:
            Optional[list]: A safe copy of the updated ``document-ids`` (see
                :meth:`document_ids`), or None when rejected (bad argument, failed datatype,
                duplicate pair, metaschema index unavailable, or content not mutable).
        """
        label = "add_document_id"
        if not isinstance(identifier, str):
            logger.error(f"{label}: 'identifier' must be a string, got {identifier!r}.")
            return None
        if scheme is not None and not isinstance(scheme, str):
            logger.error(f"{label}: 'scheme' must be a string or None, got {scheme!r}.")
            return None
        if not self._can_mutate(label):
            return None

        node = self._document_id_index_node()
        if node is None:
            logger.error(f"{label}: metaschema index for {self.model} "
                         f"{self.oscal_version} unavailable; cannot validate.")
            return None

        problems = []
        err = _check_datatype(identifier, node.get("datatype") or "string",
                              "", "identifier")
        if err:
            problems.append(err)
        if scheme:
            flag = next((c for c in node.get("children") or []
                         if isinstance(c, dict) and c.get("structure-type") == "flag"
                         and (c.get("use-name") or c.get("name")) == "scheme"), None)
            err = _check_datatype(scheme, (flag or {}).get("datatype") or "uri",
                                  "", "@scheme")
            if err:
                problems.append(err)
        if problems:
            for p in problems:
                logger.error(f"{label}: {p['field']} {p['value']!r} is not a valid "
                             f"{p['expected']['type']}.")
            return None

        entries = self._document_id_entries()
        if any(e.get("scheme", "") == (scheme or "") and e.get("identifier") == identifier
               for e in entries):
            which = f"scheme '{scheme}'" if scheme else "no scheme"
            logger.error(f"{label}: document-id '{identifier}' with {which} already exists.")
            return None

        entry = {"scheme": scheme, "identifier": identifier} if scheme else \
            {"identifier": identifier}
        metadata = self._dict.setdefault(self.model, {}).setdefault("metadata", {})
        metadata.setdefault("document-ids", []).append(entry)
        return self.document_ids()

    # -------------------------------------------------------------------------
    def reachable_ids(self, _seen=None) -> set:
        """Return every ``id``/``uuid`` value in this document and its import tree.

        Used to decide whether a cross-reference resolves somewhere in scope. The walk
        is de-duplicated and cycle-safe across the import graph.
        """
        if _seen is None:
            _seen = set()
        if id(self) in _seen:
            return set()
        _seen.add(id(self))
        ids: set[str] = set()
        _collect_ids(self._dict, ids)
        for entry in self.import_list:
            obj = entry.get("object")
            if obj is not None:
                ids |= obj.reachable_ids(_seen)
        return ids

    # -------------------------------------------------------------------------
    def _find_local_element(self, fragment_id: str, kinds=None) -> Optional[dict]:
        """Find an element identified by ``fragment_id`` in THIS document only (no imports)."""
        wanted = tuple(kinds) if kinds else self._RESOLVE_KINDS
        root = self._dict.get(self.model, {}) if isinstance(self._dict, dict) else {}
        if not isinstance(root, dict):
            return None

        # Flat container-backed kinds (resource / role / party / location /
        # responsible-party / action), driven by the shared _COLLECTION_SPEC so this
        # lookup and _collect_in_scope stay in lock-step. responsible-party is keyed by
        # the role it fulfills (role-id), not a uuid; action by uuid.
        for kind, ((c1, c2), key) in self._COLLECTION_SPEC.items():
            if kind not in wanted:
                continue
            container = root.get(c1, {})
            if not isinstance(container, dict):
                continue
            for item in container.get(c2, []) or []:
                if isinstance(item, dict) and item.get(key) == fragment_id:
                    return {"element": copy.deepcopy(item), "kind": kind, "id": fragment_id}
        if any(k in wanted for k in ("control", "group", "param", "part")):
            found = _find_model_element(root, fragment_id, wanted)
            if found is not None:
                return found
        return None


    # -------------------------------------------------------------------------
    def dumps(self, format: str = "", pretty_print: bool = False) -> str:
        """
        Serialize the current content to a string in the specified format.

        Keys/elements are emitted in canonical NIST metaschema order: XML element
        order is schema-required and always canonical; JSON/YAML key order is
        canonical on a best-effort basis (see :meth:`_ordered_dict`).

        Parameters:
        - format (str): The target format for serialization ("xml", "json", or "yaml")
            Defaults to the original format of the content if not specified.
        - pretty_print (bool): Whether to pretty-print the output. Defaults to False.

        Returns:
        - str: The serialized content as a string.
        """
        if format == "":
            format = self.original_format

        format = format.lower()
        if format not in OSCAL_FORMATS:
            logger.error(f"The requested format for serialization ({format}) is not an OSCAL format.")
            return ""

        if format == "xml":
            # XML element order is schema-significant (canonical order is required
            # for valid OSCAL XML). _serialize_xml rebuilds from the current dict
            # via the metaschema converter (canonical order + latest edits) and
            # releases the transient tree afterward.
            return self._serialize_xml(pretty_print=pretty_print)
        elif format == "json":
            if self._dict is None:
                logger.error("No content available for JSON serialization.")
                return ""
            return self._json_serializer(pretty_print=pretty_print)
        elif format in ("yaml", "yml"):
            if self._dict is None:
                logger.error("No content available for YAML serialization.")
                return ""
            return self._yaml_serializer(pretty_print=pretty_print)
        else:
            logger.error(f"Unsupported format for serialization: {format}")
            return ""

    # -------------------------------------------------------------------------
    def _serialize_xml(self, pretty_print: bool = False) -> str:
        """Serialize to XML in canonical element order, retaining no XML tree.

        The XML tree is a transient, derived view of the JSON-primary ``self._dict``
        needed only at serialization time. Normal path: (re)build it from the
        current dict via the metaschema converter (canonical element order, and
        always reflecting the latest edits), serialize, then release it so it does
        not inflate the object's footprint (e.g. when persisting save-state).

        Degraded path: when no dict is available (XML was loaded but XML→JSON
        conversion produced no dict), the retained tree is the *only*
        representation of the content, so it is serialized in place and kept.

        Args:
            pretty_print (bool): Whether to pretty-print the output.

        Returns:
            str: The serialized XML, or "" when there is no content to serialize.
        """
        if self._dict is not None:
            if not self._build_tree():
                logger.error("Failed to build XML tree for serialization.")
                return ""
            out = self._xml_serializer(pretty_print=pretty_print)
            self._tree = None  # release the transient tree; rebuilt on demand next time
            return out
        if self._tree is not None:
            # Degraded fallback: no dict, tree is the sole representation — keep it.
            return self._xml_serializer(pretty_print=pretty_print)
        logger.error("No content available for XML serialization.")
        return ""

    # -------------------------------------------------------------------------
    def _xml_serializer(self, pretty_print: bool = False) -> str:
        """
        Serializes the current XML tree to a string.
        Parameters:
        - pretty_print (bool): Whether to pretty-print the output. Defaults to False.
        Returns:
        - str: The serialized XML content as a string.
        """
        logger.debug("Serializing the XML tree for text output.")

        # Check if tree exists
        if self._tree is None:
            logger.error("No XML tree available for serialization")
            return ""

        # Handle both ElementTree and Element objects
        if isinstance(self._tree, ElementTree.ElementTree):
            root = self._tree.getroot()
        else:
            root = self._tree  # Already an Element

        # Additional safety check
        if root is None:
            logger.error("No root element available for serialization")
            return ""

        ElementTree.indent(root, space=" "* INDENT)
        out_bytes = ElementTree.tostring(root, 'utf-8')
        out_string = normalize_content(out_bytes)
        if out_string is None:
            return ""
        out_string = out_string.replace("ns0:", "")
        out_string = out_string.replace(":ns0", "")

        return out_string

    # -------------------------------------------------------------------------
    def _ordered_dict(self) -> dict | None:
        """Return a canonically key-ordered copy of ``self._dict`` for output.

        Reorders keys to the NIST metaschema canonical order (via
        :func:`~oscal.oscal_resequence.resequence_oscal`) so serialized JSON/YAML
        is emitted in canonical order. Best-effort: if resequencing is
        unavailable (e.g. no metaschema index for the model/version) or fails,
        the original ``self._dict`` is returned unchanged — key ordering in
        JSON/YAML is presentational, not semantic, so output is never blocked.
        Returns None only when there is no content.
        """
        if self._dict is None:
            return None
        try:
            return resequence_oscal(self._dict, version=self.oscal_version)
        except Exception as exc:  # never let cosmetic ordering break serialization
            logger.warning(f"Key resequencing skipped for {self.model} output: {exc}")
            return self._dict

    # -------------------------------------------------------------------------
    def _json_serializer(self, pretty_print: bool = False) -> str:
        """
        Serializes the current dict to a string, in canonical key order.
        Parameters:
        - pretty_print (bool): Whether to pretty-print the output. Defaults to False.
        Returns:
        - str: The serialized JSON content as a string.
        """
        logger.debug("Serializing dict for string output as JSON.")
        out_string = json.dumps(self._ordered_dict(), indent=INDENT if pretty_print else None, sort_keys=False)
        logger.debug("LEN: " + str(len(out_string)))

        return out_string

    # -------------------------------------------------------------------------
    def _yaml_serializer(self, pretty_print: bool = False) -> str:
        """
        Serializes the current dict to a string, in canonical key order.
        Parameters:
        - pretty_print (bool): Whether to pretty-print the output. Defaults to False.
        Returns:
        - str: The serialized YAML content as a string.
        """
        logger.debug("Serializing dict for string output as YAML.")
        out_string: str = yaml.dump(self._ordered_dict(), indent=INDENT if pretty_print else None, sort_keys=False)  # type: ignore[assignment]
        logger.debug("LEN: " + str(len(out_string)))

        return out_string

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Module-level functions that operate on an OSCAL document instance
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
def append_resource(oscal_obj: OSCAL, uuid: str = "", title: str = "", description: str = "", props: list = [], rlinks: list = [], base64: str = "", remarks: str = "") -> dict | None:
    """
    Appends a resource to the back-matter section of the OSCAL JSON content.

    Args:
        oscal_obj:   The OSCAL document to modify.
        uuid:        Resource UUID; generated if not supplied.
        title:       Optional resource title.
        description: Optional resource description.
        props:       Optional list of prop dicts (see append_prop).
        rlinks:      Optional list of rlink dicts with "href" and optional "media-type"/"hashes".
        base64:      Not yet implemented; a warning is logged if supplied.
        remarks:     Optional remarks (OSCAL markup-multiline / markdown string).

    Returns:
        dict | None: The appended resource dict, or None on error.
    """
    if oscal_obj._dict is None:
        logger.error("append_resource: no content available.")
        return None

    resource: dict = {"uuid": uuid or new_uuid()}
    if title:
        resource["title"] = title
    if description:
        resource["description"] = description
    if props:
        append_props(resource, props)
    if rlinks:
        resource["rlinks"] = [
            {k: v for k, v in rl.items() if k in ("href", "media-type", "hashes")}
            for rl in rlinks
        ]
    if base64:
        logger.warning("Base64 content in resource is not yet implemented.")
    if remarks:
        resource["remarks"] = remarks

    root_obj = oscal_obj._dict.setdefault(oscal_obj.model, {})
    root_obj.setdefault("back-matter", {}).setdefault("resources", []).append(resource)
    logger.debug(f"append_resource: resource '{resource['uuid']}' added to back-matter.")
    return resource

# -----------------------------------------------------------------------------
def create_new_oscal_content(model_name: str, title: str, version: str = "", published: str = "", format: str = "xml" ) -> Optional[OSCAL]:
    """
    Returns a validated base OSCAL instance loaded from a template.
    Currently this is based on loading a template file from package data.
    In the future, this should be generated based on the latest metaschema definition.

    The supplied ``title`` (and ``version``/``published`` when given) overwrite the
    template's placeholder metadata, so ``Catalog.new("X")`` / ``Profile.new("X")`` set
    the document title as expected.

    The returned instance is always a base OSCAL object. Callers that need a
    specific model subclass (e.g. Catalog, Profile) are responsible for
    reassigning __class__ and calling _init_common() afterward.

    Args:
        model_name (str): The OSCAL model name (e.g., "catalog", "system-security-plan").
        title (str): The title for the new OSCAL content.
        version (str): Optional content version.
        published (str): Optional publication date.
        format (str): The desired format for the new content ("xml", "json", "yaml"). Defaults to "xml".

    Returns:
        Optional[OSCAL]: A base OSCAL instance loaded from template, or None on failure.
    """
    support = get_support()

    if support.is_valid_model(model_name):
        raw = support.load_file(f"{model_name}.xml", as_bytes=False)
        if raw and isinstance(raw, str):
            oscal = OSCAL.__new__(OSCAL)
            oscal.__init_common__()
            if oscal.initial_validation(raw):
                # Apply the requested metadata onto the template (the template ships
                # with placeholder title/version, which callers expect to override).
                if isinstance(oscal._dict, dict):
                    meta = oscal._dict.get(model_name, {}).get("metadata")
                    if isinstance(meta, dict):
                        if title:
                            meta["title"] = title
                        if version:
                            meta["version"] = version
                        if published:
                            meta["published"] = published
                        # Refresh the cached summary attributes (self.title/version/…),
                        # which were populated from the template default during
                        # initial_validation and would otherwise ignore these overrides.
                        oscal._populate_summary_from_dict()
                return oscal
            logger.error(f"Template content failed validation for model: {model_name}")
            return None
        else:
            logger.error(f"Failed to load content for model: {model_name}")
            return None
    else:
        logger.error(f"Unsupported OSCAL model for new content: {model_name}")

    return None

# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
if __name__ == '__main__':
    print("OSCAL Class Module. This is not intended to be run as a stand-alone module.")


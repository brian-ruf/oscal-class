"""
Regenerate the ``overlay-chain-tailored`` fixtures (synthetic; no external or private data).

Reproduces the shape of a real-world agency overlay chain (formerly the private ``ed``
dataset) with small, fabricated content:

    combined-profile                 (as-is, use-first)
      ├── baseline-profile           (as-is, use-first)
      │     ├── tailoring-profile ──► base-catalog      (set-parameters + alters)
      │     └── overlay-catalog                         (flat; rel=parent links only)
      └── privacy-overlay-profile    (as-is, use-first)
            ├── tailoring-profile ──► base-catalog      (same shared profile: diamond)
            └── overlay-catalog

Scenarios exercised (each a property of the original dataset):
  * three-level import chain with a SHARED intermediate tailoring profile (diamond);
  * a branch that selects ONLY an enhancement (ac-3.14, pt-2.1) — implicit ancestor
    inclusion must pull ac-3 / pt-2 in and nest the enhancement under it;
  * a FLAT overlay catalog: agency controls sit directly in their family group with no
    placeholder parent controls; the tie to the base control is ONLY a ``rel=parent``
    link whose ``resource-fragment`` names the base id (plain ``ac-2``, dotted ``ac-2.2``,
    and ``sa-1`` which has no base twin), via a back-matter resource. Structural merge
    does not follow these links, so the overlay controls resolve as group-level peers;
  * tailoring ``set-parameters`` and ``alters`` (removes + adds) applied at the deepest
    level and carried up through two further profile levels.

Run:  python tests/test-data/overlay-chain-tailored/_generate.py
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
OSCAL_VERSION = "1.1.3"
LAST_MODIFIED = "2026-01-01T00:00:00Z"


def _meta(title):
    return {"title": title, "last-modified": LAST_MODIFIED, "version": "1.0.0",
            "oscal-version": OSCAL_VERSION}


def _ctl(cid, title, prose=".", params=None, parts=None, controls=None):
    c = {"id": cid, "title": title}
    if params:
        c["params"] = params
    c["parts"] = parts or [{"id": f"{cid}_smt", "name": "statement", "prose": prose}]
    if controls:
        c["controls"] = controls
    return c


# ---------------------------------------------------------------------------
# base catalog (stands in for NIST SP 800-53)
# ---------------------------------------------------------------------------
BASE = {"catalog": {
    "uuid": "5a1c0001-0000-4000-8000-000000000001",
    "metadata": _meta("Synthetic Base Control Catalog"),
    "groups": [
        {"id": "ac", "class": "family", "title": "Access Control", "controls": [
            _ctl("ac-1", "Policy and Procedures",
                 prose="Develop and disseminate to {{ insert: param, ac-1_prm_1 }} an access "
                       "control policy.",
                 params=[{"id": "ac-1_prm_1", "label": "organization-defined personnel"}]),
            _ctl("ac-2", "Account Management", controls=[
                _ctl("ac-2.1", "Automated System Account Management"),
                _ctl("ac-2.2", "Automated Temporary and Emergency Account Management"),
            ]),
            _ctl("ac-3", "Access Enforcement", controls=[
                _ctl("ac-3.14", "Individual Access"),
            ]),
        ]},
        {"id": "ca", "class": "family", "title": "Assessment, Authorization, and Monitoring",
         "controls": [
             _ctl("ca-7", "Continuous Monitoring",
                  params=[{"id": "ca-7_prm_1", "label": "organization-defined frequency"}],
                  parts=[{"id": "ca-7_smt", "name": "statement", "parts": [
                      {"id": "ca-7_smt.a", "name": "item",
                       "props": [{"name": "label", "value": "a."}],
                       "prose": "Establish system-level metrics to be monitored;"},
                      {"id": "ca-7_smt.b", "name": "item",
                       "props": [{"name": "label", "value": "b."}],
                       "prose": "Establish {{ insert: param, ca-7_prm_1 }} for monitoring;"},
                  ]}]),
         ]},
        {"id": "pt", "class": "family", "title": "PII Processing and Transparency",
         "controls": [
             _ctl("pt-1", "Policy and Procedures"),
             _ctl("pt-2", "Authority to Process PII", controls=[
                 _ctl("pt-2.1", "Data Tagging"),
             ]),
         ]},
    ],
}}

# ---------------------------------------------------------------------------
# overlay catalog — FLAT: agency controls sit directly in their family group; the
# relationship to the base control is expressed ONLY by a rel=parent link (no placeholder
# parent controls, no nesting)
# ---------------------------------------------------------------------------
_PARENT_RES = "5a1c0002-0000-4000-8000-0000000000ff"


def _ov(cid, label, parent, prose):
    return {"id": cid, "class": "agency-overlay", "title": f"Control Overlay {label}",
            "props": [{"name": "label", "value": label}],
            "parts": [{"id": f"{cid}_smt", "name": "statement", "prose": prose}],
            "links": [{"href": f"#{_PARENT_RES}", "rel": "parent",
                       "resource-fragment": parent}]}


OVERLAY = {"catalog": {
    "uuid": "5a1c0002-0000-4000-8000-000000000001",
    "metadata": _meta("Synthetic Agency Control Overlay Catalog"),
    "groups": [
        {"id": "ac", "title": "Access Control", "controls": [
            _ov("ac-2_ov-01", "AC-02 OV-01", "ac-2",
                "Uniquely identify each service accessing critical software."),
            _ov("ac-2_ov-02", "AC-02 OV-02", "ac-2",
                "Require unique identification of each administrator."),
            _ov("ac-2.2_ov-01", "AC-02(02) OV-01", "ac-2.2",
                "Disable emergency accounts within 24 hours."),
        ]},
        {"id": "sa", "title": "System and Services Acquisition", "controls": [
            _ov("sa-1_ov-01", "SA-01 OV-01", "sa-1",
                "Include privacy requirements in acquisition policy."),
        ]},
    ],
    "back-matter": {"resources": [
        {"uuid": _PARENT_RES, "title": "Synthetic Base Control Catalog",
         "rlinks": [{"href": "base-catalog.json"}]},
    ]},
}}

# ---------------------------------------------------------------------------
# profiles
# ---------------------------------------------------------------------------
_ALL_BASE_IDS = ["ac-1", "ac-2", "ac-2.1", "ac-2.2", "ac-3", "ac-3.14", "ca-7",
                 "pt-1", "pt-2", "pt-2.1"]

TAILORING = {"profile": {
    "uuid": "5a1c0003-0000-4000-8000-000000000001",
    "metadata": _meta("Synthetic Agency Control Tailoring"),
    "imports": [{"href": "base-catalog.json",
                 "include-controls": [{"with-ids": _ALL_BASE_IDS}]}],
    "merge": {"as-is": True, "combine": {"method": "use-first"}},
    "modify": {
        "set-parameters": [
            {"param-id": "ac-1_prm_1", "values": ["all agency personnel"]},
            {"param-id": "ca-7_prm_1", "values": ["monthly"]},
        ],
        "alters": [
            {"control-id": "ca-7",
             "removes": [{"by-id": "ca-7_smt.b"}],
             "adds": [{"position": "after", "by-id": "ca-7_smt.a", "parts": [
                 {"id": "ca-7_smt.b", "name": "item",
                  "props": [{"name": "label", "value": "b."}],
                  "prose": "Establish {{ insert: param, ca-7_prm_1 }} for monitoring in "
                           "conjunction with the agency continuous diagnostics program;"},
             ]}]},
        ],
    },
}}

BASELINE = {"profile": {
    "uuid": "5a1c0004-0000-4000-8000-000000000001",
    "metadata": _meta("Synthetic Agency High Baseline"),
    "imports": [
        {"href": "tailoring-profile.json",
         "include-controls": [{"with-ids": ["ac-1", "ac-2", "ac-2.1", "ac-3", "ca-7", "pt-1"]}]},
        {"href": "overlay-catalog.json",
         "include-controls": [{"with-ids": ["ac-2_ov-01", "ac-2_ov-02", "ac-2.2_ov-01"]}]},
    ],
    "merge": {"as-is": True, "combine": {"method": "use-first"}},
}}

PRIVACY = {"profile": {
    "uuid": "5a1c0005-0000-4000-8000-000000000001",
    "metadata": _meta("Synthetic Agency Privacy Overlay"),
    "imports": [
        {"href": "tailoring-profile.json",
         "include-controls": [{"with-ids": ["ac-1", "ac-3.14", "pt-2.1"]}]},
        {"href": "overlay-catalog.json",
         "include-controls": [{"with-ids": ["sa-1_ov-01"]}]},
    ],
    "merge": {"as-is": True, "combine": {"method": "use-first"}},
}}

COMBINED = {"profile": {
    "uuid": "5a1c0006-0000-4000-8000-000000000001",
    "metadata": _meta("Synthetic Agency High Baseline and Privacy Overlay"),
    "imports": [
        {"href": "baseline-profile.json", "include-all": {}},
        {"href": "privacy-overlay-profile.json", "include-all": {}},
    ],
    "merge": {"as-is": True, "combine": {"method": "use-first"}},
}}

FILES = {
    "base-catalog.json": BASE,
    "overlay-catalog.json": OVERLAY,
    "tailoring-profile.json": TAILORING,
    "baseline-profile.json": BASELINE,
    "privacy-overlay-profile.json": PRIVACY,
    "combined-profile.json": COMBINED,
}

if __name__ == "__main__":
    for name, doc in FILES.items():
        with open(os.path.join(HERE, name), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")
        print("wrote", name)

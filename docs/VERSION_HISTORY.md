# Version History

## Version 1.x

- Support Module: Acquire and manage NIST-pubished support files
    - Support files in local SQLite database
    - Support files in local Folder
    - Deploy, update, and repopulate
- OSCAL Content Class: 
    - Simple local loading and saving
    - Auto-detect OSCAL format, version and model
    - Validation using NIST schema files
    - Load any OSCAL format (XML, JSON, YAML)
    - Convert and save in any OSCAL format (XML, JSON, YAML)
        - Currently relies on SaxonC-HE and NIST XSLT 3.x Convertion files


### Version 2.0.x: Refactoring, XML/JSON Parity

- Separate class for each model
- Refactor class attributes, methods (names, organization)
- Efficiency and maintainability improvements
- Robust Loading from local file system and remote URLs

### Version 3.0.x: Import Dependency Chain

- Top level imports 
    - AR -> AP -> SSP -> Profile -> [ Profile | Catalog ]
    - POAM -> SSP -> Profile -> [ Profile | Catalog ]
    - cDef -> cDef
- Failed import handling
- Basic addressibility across imported files
- Direct python interpretation of metaschema for conversion between formats
    - No reliance on NIST-published XSLT
    - Processed against native Python dict
- Direct python interpretation of metaschema for validation
    - Syntax, cardinality, data types
    - Simple constraints

### Version 3.1.x Profile Resolution

- Control Tree Generation/Caching
- By-Control Tailoring
- Saving Resolved Profile Catalogs

### Version 3.2.x 

- Retrieval from the OSCAL Content Registry (https://registery.oscal.io)
- Cache remotely acquired files locally

## Version 4.0.0 

- Revised metaschema index
- increased coverage of metaschema validation
- established validation levels (minimally valid, valid, fully compliant)
- SSP-specific getters full coverage
- cDef-specific getters full coverage
- Additional metaschema-defined enforcement  
    - Significantly exceeds validation based on INST-published XML or JSON schema files
    - Greater than 80% of the metaschema constraints now enforced
    - Referential integrity validated
- Three validation levels defined defined:
    - Minimally Valid: 
        - well-formed, valid syntax
        - sufficient for processing
        - allows for resolving more complex validation issues via the library
        - Some library functions are blocked until validation issues are resolved
    - Valid:
        - Highest level of compliance that can be verified using Python dict/JSON and direct interpretation of the metaschema
        - All metaschema constraints handled except those that require xPath 3 to interpret
    - Fully Compliant (not yet implemented):
        - convert to XML and apply xPath 3 to interpret remaining constraints

## Version 4.1.0

- Added common getters, which enumerate across all imports by default, or can be constrained to enumerate only for the current OSCAL object: `.resources()`, `.roles()`, `.parties()`, `.locations()`, `.responsible_parties()`, `.actions()`
- Added common getter, `.action()` which fetches a specific metadata action.
- Fixed a bug in `SSP.control()` that prevented control references from being populated when they existed in an imported profile or catalog.

## Version 4.2.0

- Profile import-selection authoring API (safer, granular control over an import's `include-controls` / `exclude-controls` and the `with-child-controls` flag):
    - `set_import_with_children(href, include=, exclude=)` — toggle `with-child-controls` on the existing include/exclude selection independently, without rebuilding (or risking dropping) the rest of the selection.
    - `add_import_include(href, ids=, matching=, with_children=)` / `add_import_exclude(...)` — append one `select-control-by-id` at a time; `matching` accepts the OSCAL `{pattern, remarks}` array (or bare pattern strings); converts `include-all` to `include-controls` on first include add.
    - `remove_import_include(href, ids=, matching=)` / `remove_import_exclude(...)` — remove a selection row by its `with-ids` + `matching` identity; refuses to remove the last effective include.
    - `set_import_selection(...)` gained `include_with_children` / `exclude_with_children` booleans — `with-child-controls` is set from a Python bool (`True`→`"yes"`, `False`→`"no"`, `None`→leave), removing the string footgun.
    - `preview_import_selection(href, ...)` — dry-run that returns the control ids a (committed or hypothetical) selection resolves to, so a caller can see what a `matching` glob actually selects before committing.
- All import-selection setters remain staged, metaschema-validated, and atomic (a rejected edit rolls back and returns `None`).
- CI: pinned the Python 3.9 test/lint matrix leg to `ubuntu-22.04` (`actions/setup-python` has no 3.9 build for Ubuntu ≥24.04, now the `ubuntu-latest` image). Python 3.9 support is unchanged this release; see `docs/PLANNING/5.0.0_PLANNING.md` for the planned drop of 3.9/3.10 and addition of 3.14.

## Version 4.2.4

- additional methods for managing profile import control inclusion and exclusion directives
  - original method is still available, but only provided coarse-grain control
  - new methods allow targeted adjustments
- new release script


## Version 4.3.0

- Improved exposure of imported content's validation level via the import tree.

## Version 4.3.1

- Bug fix: Profiles explicitly importing child controls weren't implicitly importing their ancestor controls consistent with the NIST OSCAL Profile Resolution Specification.
(Release deleted due to build sequencing issue.)

## Version 4.3.2

- Updated build and release scripts with improved sequencing enforcement


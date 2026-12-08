"""
Unit tests for the API documentation generator (oscal.gendocs):
    - collect_api      (introspection model)
    - render_llm_html / render_human_html
    - generate_docs    (CLI-facing orchestration)
"""
import os
import re
from html.parser import HTMLParser

import pytest

import oscal
from oscal import gendocs


def _pkg_dir():
    return os.path.dirname(oscal.__file__)


def _assert_parses(text):
    class _P(HTMLParser):
        def error(self, message):
            raise ValueError(message)
    _P().feed(text)


@pytest.fixture(scope="module")
def api():
    return gendocs.collect_api(_pkg_dir())


# ---------------------------------------------------------------------------
class TestCollectApi:

    def test_has_expected_modules(self, api):
        names = [m["name"] for m in api["modules"]]
        assert "oscal.oscal_content" in names
        assert "oscal.oscal_support" in names

    def test_finds_class_and_members(self, api):
        found = None
        for module in api["modules"]:
            for cls in module["classes"]:
                if cls["name"] == "OSCAL":
                    found = cls
        assert found is not None, "OSCAL class not discovered"
        assert any(m["name"] == "load" for m in found["members"])

    def test_members_carry_kind_and_signature(self, api):
        for module in api["modules"]:
            for cls in module["classes"]:
                for member in cls["members"]:
                    assert member["kind"] in {"method", "classmethod", "staticmethod", "property"}
                    if member["kind"] != "property":
                        assert member["signature"].startswith("(")

    def test_generated_timestamp_is_utc(self, api):
        assert api["generated"].endswith("Z")


# ---------------------------------------------------------------------------
class TestVersionResolution:
    """The project declares ``dynamic = ["version"]``; the version must still be found."""

    def test_collect_api_reports_package_version(self, api):
        # Single source of truth is oscal/_version.py (read via setuptools attr).
        assert api["version"] == oscal.__version__

    def test_read_project_metadata_resolves_dynamic_version(self):
        name, version = gendocs.read_project_metadata(_pkg_dir())
        assert name == "oscal"
        assert version == oscal.__version__

    def _make_project(self, tmp_path, pyproject_body, version_src=None):
        (tmp_path / "pyproject.toml").write_text(pyproject_body, encoding="utf-8")
        pkg = tmp_path / "mypkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        if version_src is not None:
            (pkg / "_version.py").write_text(version_src, encoding="utf-8")
        return pkg

    def test_static_version_wins(self, tmp_path):
        pkg = self._make_project(
            tmp_path, '[project]\nname = "mypkg"\nversion = "1.2.3"\n',
            version_src='__version__ = "9.9.9"\n')
        assert gendocs.read_project_metadata(str(pkg)) == ("mypkg", "1.2.3")

    def test_dynamic_attr_target(self, tmp_path):
        body = ('[project]\nname = "mypkg"\ndynamic = ["version"]\n'
                '[tool.setuptools.dynamic]\nversion = { attr = "mypkg._version.VER" }\n')
        pkg = self._make_project(tmp_path, body, version_src='VER = "2.0.1"\n')
        assert gendocs.read_project_metadata(str(pkg))[1] == "2.0.1"

    def test_dynamic_falls_back_to_version_file(self, tmp_path):
        body = '[project]\nname = "mypkg"\ndynamic = ["version"]\n'
        pkg = self._make_project(tmp_path, body, version_src='__version__: str = "3.4.5"\n')
        assert gendocs.read_project_metadata(str(pkg))[1] == "3.4.5"

    def test_dynamic_resolved_by_fallback_parser(self, tmp_path, monkeypatch):
        # Python 3.9/3.10 without tomli use the minimal line parser (no attr lookup),
        # which must still find <package>/_version.py.
        monkeypatch.setattr(gendocs, "_toml", None)
        body = '[project]\nname = "mypkg"\ndynamic = ["version"]\n'
        pkg = self._make_project(tmp_path, body, version_src='__version__ = "5.6.7"\n')
        assert gendocs.read_project_metadata(str(pkg)) == ("mypkg", "5.6.7")

    def test_dynamic_without_literal_is_none(self, tmp_path):
        # A computed (non-literal) version cannot be read statically -> None, no crash.
        body = '[project]\nname = "mypkg"\ndynamic = ["version"]\n'
        pkg = self._make_project(tmp_path, body, version_src='__version__ = ".".join(["1", "0"])\n')
        assert gendocs.read_project_metadata(str(pkg)) == ("mypkg", None)

    def test_read_version_literal_invalid_inputs(self, tmp_path):
        missing = tmp_path / "nope.py"
        assert gendocs._read_version_literal(missing) is None
        broken = tmp_path / "broken.py"
        broken.write_text("__version__ = (\n", encoding="utf-8")
        assert gendocs._read_version_literal(broken) is None
        nonstr = tmp_path / "nonstr.py"
        nonstr.write_text("__version__ = 4\n", encoding="utf-8")
        assert gendocs._read_version_literal(nonstr) is None


# ---------------------------------------------------------------------------
class TestVersionStamp:
    """Both outputs carry the version as literal text (no JS / template injection)."""

    @pytest.mark.parametrize("render", [gendocs.render_llm_html, gendocs.render_human_html])
    def test_meta_and_visible_version(self, api, render):
        html = render(api)
        v = re.escape(oscal.__version__)
        assert re.search(rf'<meta name="package-version" content="{v}">', html)
        assert re.search(rf"[Vv]ersion {v}", html)

    @pytest.mark.parametrize("render", [gendocs.render_llm_html, gendocs.render_human_html])
    def test_no_version_omits_stamp(self, api, render):
        html = render(dict(api, version=None))
        _assert_parses(html)
        assert 'name="package-version"' not in html

    @pytest.mark.parametrize("render", [gendocs.render_llm_html, gendocs.render_human_html])
    def test_version_is_escaped(self, api, render):
        html = render(dict(api, version='1.0"><x>'))
        assert '<x>' not in html
        assert 'content="1.0&quot;&gt;&lt;x&gt;"' in html


# ---------------------------------------------------------------------------
class TestRenderLlm:

    def test_parses_and_has_markers(self, api):
        html = gendocs.render_llm_html(api)
        _assert_parses(html)
        assert html.startswith("<!DOCTYPE html>")
        assert 'content="llm"' in html
        assert "data-fqname=" in html and "data-kind=" in html
        assert '<section id="index">' in html

    def test_every_index_link_resolves(self, api):
        html = gendocs.render_llm_html(api)
        ids = set(re.findall(r'id="([^"]+)"', html))
        links = set(re.findall(r'href="#([^"]+)"', html))
        assert links, "expected in-page links"
        assert links <= ids, f"dangling anchors: {sorted(links - ids)[:5]}"

    def test_stable_fqname_anchors(self, api):
        html = gendocs.render_llm_html(api)
        assert 'id="oscal.oscal_content.OSCAL.load"' in html


# ---------------------------------------------------------------------------
class TestRenderHuman:

    def test_parses_and_has_markers(self, api):
        html = gendocs.render_human_html(api)
        _assert_parses(html)
        assert 'content="human"' in html
        assert 'class="sidebar"' in html and 'id="filter"' in html
        assert 'name="viewport"' in html
        assert "<script>" in html and "addEventListener" in html

    def test_kind_badges_present(self, api):
        html = gendocs.render_human_html(api)
        assert 'class="badge' in html


# ---------------------------------------------------------------------------
class TestGenerateDocs:

    def test_writes_llm_file_and_creates_dirs(self, tmp_path):
        out = tmp_path / "nested" / "api-llm.html"
        assert gendocs.generate_docs(_pkg_dir(), str(out), "llm") is True
        assert out.exists()
        assert out.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")

    def test_writes_human_file(self, tmp_path):
        out = tmp_path / "api-human.html"
        assert gendocs.generate_docs(_pkg_dir(), str(out), "human") is True
        assert 'class="sidebar"' in out.read_text(encoding="utf-8")

    def test_unknown_mode_returns_false(self, tmp_path):
        assert gendocs.generate_docs(_pkg_dir(), str(tmp_path / "x.html"), "bogus") is False


# ---------------------------------------------------------------------------
class TestCli:

    def test_main_generates(self, tmp_path):
        out = tmp_path / "cli.html"
        rc = gendocs.main(["--mode", "llm", "--output", str(out), "--package", _pkg_dir()])
        assert rc == 0
        assert out.exists()

    def test_main_requires_mode_and_output(self):
        with pytest.raises(SystemExit):
            gendocs.main(["--package", _pkg_dir()])

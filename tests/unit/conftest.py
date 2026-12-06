"""Shared fixtures for unit tests."""

import os

import pytest

from kcaa.utils import project_resolution
from kicad_plugin import project_resolution as plugin_project_resolution


@pytest.fixture()
def isolated_project_search(tmp_path, monkeypatch):
    """Scope project-file discovery to *tmp_path* and its descendants.

    The canonical resolver walks from a file's directory to the filesystem
    root, and a shared temp directory may legitimately contain unrelated
    KiCad projects.  Tests that assert "no project was found" use this
    fixture so ancestors outside the test's own tree are project-free.
    """
    root = os.path.abspath(str(tmp_path))

    for module in (project_resolution, plugin_project_resolution):
        real_candidates = module._project_candidates

        def scoped_candidates(directory, _real=real_candidates):
            resolved = os.path.abspath(directory)
            if resolved == root or resolved.startswith(root + os.sep):
                return _real(directory)
            return []

        monkeypatch.setattr(module, "_project_candidates", scoped_candidates)
    return tmp_path


@pytest.fixture(autouse=True)
def fake_netlist_export(request, monkeypatch):
    """Serve an empty ``kicad-cli`` netlist export unless a test opts out.

    Netlist membership now requires ``kicad-cli``, which CI does not install.
    Geometry-oriented tests only need the export to succeed, so by default
    they get an empty export (no nets). Tests that exercise the CLI path or
    assert membership mark themselves ``real_netlist_export`` (fake CLI they
    install themselves) or ``requires_kicad`` (real installation).
    """
    from kcaa.utils import netlist_parser

    netlist_parser.clear_netlist_cache()
    if request.node.get_closest_marker("real_netlist_export") or request.node.get_closest_marker(
        "requires_kicad"
    ):
        yield
        netlist_parser.clear_netlist_cache()
        return

    monkeypatch.setattr(
        netlist_parser,
        "export_kicad_netlist",
        lambda _path: {"components": [], "nets": []},
    )
    yield
    netlist_parser.clear_netlist_cache()

"""Tests for canonical cache path helpers (derived library index identity)."""

import os

from kcaa.utils.cache_paths import canonical_path, canonical_path_key


class TestCanonicalPath:
    def test_empty_returns_empty(self):
        assert canonical_path("") == ""
        assert canonical_path_key("") == ""

    def test_resolves_symlinked_file_alias(self, tmp_path):
        real = tmp_path / "real.kicad_sym"
        real.write_text("(kicad_symbol_lib)", encoding="utf-8")
        alias = tmp_path / "alias.kicad_sym"
        os.symlink(real, alias)

        assert canonical_path(str(real)) == str(real.resolve())
        assert canonical_path(str(alias)) == str(real.resolve())
        assert canonical_path_key(str(alias)) == canonical_path_key(str(real))

    def test_resolves_symlinked_directory_child(self, tmp_path):
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        child = real_dir / "parts.pretty"
        child.mkdir()
        alias_dir = tmp_path / "alias"
        os.symlink(real_dir, alias_dir)

        assert canonical_path(str(alias_dir / "parts.pretty")) == str(child.resolve())
        assert canonical_path_key(str(alias_dir / "parts.pretty")) == canonical_path_key(str(child))

    def test_expands_user_and_relative_paths(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.chdir(home)

        assert canonical_path("~/lib") == str((home / "lib").resolve())
        assert canonical_path("sub/../lib") == str((home / "lib").resolve())

    def test_missing_tail_is_preserved_under_canonical_parent(self, tmp_path):
        alias_dir = tmp_path / "alias"
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        os.symlink(real_dir, alias_dir)

        assert canonical_path(str(alias_dir / "missing.kicad_sym")) == str(
            (real_dir / "missing.kicad_sym").resolve()
        )

    def test_key_is_normcase_of_canonical_path(self, tmp_path):
        path = tmp_path / "CaseLib.kicad_sym"
        path.write_text("", encoding="utf-8")
        assert canonical_path_key(str(path)) == os.path.normcase(canonical_path(str(path)))

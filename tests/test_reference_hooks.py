"""docs.reference_hooks: the engine's own list of its hooks, read from a reference api_docs made.

It runs at every game launch, on every system, so these tests are collected everywhere (the
tests of api_docs itself are in a file the Windows job does not collect). The cache folder is a
temp one: conftest gives every unit test its own XDG_CACHE_HOME (tests/test_examples.py still
reads the real cache at collection, by its own path, to find an API list to check against).
"""
import json
import os
from pathlib import Path

import pytest

from fsoctl import docs

SHA = "0123456789ab"


def _cache(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "cache" / "fso-harness" / "docs"
    root.mkdir(parents=True)
    return root


def _reference(root: Path, folder: str, body, manifest=True, mtime=None) -> Path:
    """Write a reference folder as far as reference_hooks reads one: scripting.json and the
    manifest that records its size. `body`: the actions list, or raw bytes for the file."""
    dest = root / folder
    dest.mkdir()
    raw = body if isinstance(body, bytes) else json.dumps({"version": 2, "actions": body,
                                                          "elements": []}).encode()
    (dest / "scripting.json").write_bytes(raw)
    if manifest:
        (dest / docs.MANIFEST).write_text(json.dumps({"files": {"scripting.json": len(raw)}}),
                                          encoding="utf-8")
    if mtime is not None:
        os.utime(dest, (mtime, mtime))
    return dest


def test_the_reference_names_the_hooks_a_build_registers(tmp_path, monkeypatch):
    root = _cache(tmp_path, monkeypatch)
    assert docs.reference_hooks(SHA) is None                    # no reference for this build
    _reference(root, f"{SHA}-11111111", [{"name": "On Message Received"}, {"name": "On Frame"}])
    assert docs.reference_hooks(SHA) == {"On Message Received", "On Frame"}
    assert docs.reference_hooks("ba9876543210") is None         # another build's is not this one's


@pytest.mark.parametrize("bad", [None, "", "*", "0123456789a", "0123456789ab-1",
                                 "../0123456789ab", "0123456789AB", 42, ["0123456789ab"]])
def test_what_is_not_a_build_hash_is_never_looked_up(monkeypatch, bad):
    # it would become part of a folder name; a number comes from a damaged scan cache
    def looked():
        raise AssertionError("the cache was looked at")
    monkeypatch.setattr(docs, "_cache_root", looked)
    assert docs.reference_hooks(bad) is None


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b"{}", b'{"version": 2}', b'{"version": 2, "actions": 5}',
    b'{"version": 2, "actions": [5]}', b'{"version": 2, "actions": [{}]}',
    b'{"version": 2, "actions": [{"name": 5}]}', b'{"version": 2, "actions": [{"name": ""}]}',
    b'{"version": 2, "actions": [{"name": ["x"]}]}', b'{"version": 2, "actions": []}',
    # one action without a name: the list is not whole, and must not stand for the engine's
    b'{"version": 2, "actions": [{"name": "On Frame"}, {"name": 5}]}',
    b'{"version": 2, "actions": [{"name": "On Frame"}, {}]}',
    # another format: the reading of "actions" was checked against version 2 only
    b'{"version": 3, "actions": [{"name": "On Frame"}]}',
    b'{"actions": [{"name": "On Frame"}]}',
    # deep nesting raises RecursionError in the parser, not ValueError
    b"[" * 100_000 + b"]" * 100_000,
])
def test_a_reference_that_cannot_be_taken_whole_names_nothing(tmp_path, monkeypatch, body):
    root = _cache(tmp_path, monkeypatch)
    _reference(root, f"{SHA}-11111111", body)
    assert docs.reference_hooks(SHA) is None
    # one good reference of the build is enough: hooks belong to the engine, not the mod list
    _reference(root, f"{SHA}-22222222", [{"name": "On Ship Arrive"}])
    assert docs.reference_hooks(SHA) == {"On Ship Arrive"}


def test_a_reference_without_its_manifest_or_of_another_size_is_not_one(tmp_path, monkeypatch):
    root = _cache(tmp_path, monkeypatch)
    half = _reference(root, f"{SHA}-11111111", [{"name": "On Frame"}], manifest=False)
    assert docs.reference_hooks(SHA) is None                    # generation was cut off
    for manifest in ('{"files": {"scripting.json": 1}}', '{"files": {}}', "{}", "[]", "x",
                     "[" * 100_000):
        (half / docs.MANIFEST).write_text(manifest, encoding="utf-8")
        assert docs.reference_hooks(SHA) is None, manifest


def test_the_newest_reference_is_read_first_and_only_so_many(tmp_path, monkeypatch):
    # a build tried with many mod lists has many folders; damaged ones must not hide the one
    # api_docs has just made, and the work per launch stays bounded
    root = _cache(tmp_path, monkeypatch)
    cap = docs._REFERENCES_READ
    for i in range(cap + 3):
        _reference(root, f"{SHA}-{i:08d}", b"broken", mtime=1_000 + i)
    assert docs.reference_hooks(SHA) is None
    good = _reference(root, f"{SHA}-99999999", [{"name": "On Ship Arrive"}], mtime=5_000)
    assert docs.reference_hooks(SHA) == {"On Ship Arrive"}       # the newest, whatever its name
    # of the cache root no more entries than its own bound are looked at (the good folder is
    # still the newest here, so only the bound can make this None)
    with monkeypatch.context() as m:         # not undo(): that would drop conftest's guards too
        m.setattr(docs, "_REFERENCE_ENTRIES", 0)
        assert docs.reference_for(SHA) == (None, "cut")          # and the cut is said
    assert docs.reference_hooks(SHA) == {"On Ship Arrive"}
    os.utime(good, (10, 10))                                     # now the oldest of cap + 4
    opened = []
    real = docs._actions_of
    monkeypatch.setattr(docs, "_actions_of", lambda dest: opened.append(dest) or real(dest))
    assert docs.reference_hooks(SHA) is None
    assert len(opened) == cap                                    # no more folders than the cap


def test_a_file_named_like_a_folder_and_a_cache_that_is_not_there(tmp_path, monkeypatch):
    root = _cache(tmp_path, monkeypatch)
    (root / f"{SHA}-11111111").write_text("a file", encoding="utf-8")
    assert docs.reference_hooks(SHA) is None
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "nowhere"))
    assert docs.reference_hooks(SHA) is None


def test_a_reference_too_big_to_read_is_not_read(tmp_path, monkeypatch):
    root = _cache(tmp_path, monkeypatch)
    _reference(root, f"{SHA}-11111111", [{"name": "On Ship Arrive"}])
    assert docs.reference_hooks(SHA) == {"On Ship Arrive"}
    monkeypatch.setattr(docs, "_JSON_CAP", 10)
    assert docs.reference_hooks(SHA) is None
    monkeypatch.setattr(docs, "_JSON_CAP", 1 << 20)
    monkeypatch.setattr(docs, "_MANIFEST_CAP", 5)
    assert docs.reference_hooks(SHA) is None


@pytest.mark.symlinks
def test_links_are_not_followed(tmp_path, monkeypatch):
    # a folder that is a link to another build's reference would pass every size check
    root = _cache(tmp_path, monkeypatch)
    other = _reference(root, "ba9876543210-11111111", [{"name": "On Ship Damage"}])
    (root / f"{SHA}-11111111").symlink_to(other, target_is_directory=True)
    assert docs.reference_hooks(SHA) is None


@pytest.mark.symlinks
@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW (Windows): a file link "
                    "is followed there, as docs._read_capped says")
def test_a_file_link_inside_a_reference_is_not_followed(tmp_path, monkeypatch):
    root = _cache(tmp_path, monkeypatch)
    other = _reference(root, "ba9876543210-11111111", [{"name": "On Ship Damage"}])
    # a link in place of scripting.json, to a body of the SAME length (so the manifest's size
    # check passes and only the refusal to follow can stop it): "On Ship Arrive" is as long
    real = _reference(root, f"{SHA}-22222222", [{"name": "On Ship Arrive"}])
    (real / "scripting.json").unlink()
    (real / "scripting.json").symlink_to(other / "scripting.json")
    assert (other / "scripting.json").stat().st_size == json.loads(
        (real / docs.MANIFEST).read_text(encoding="utf-8"))["files"]["scripting.json"]
    assert docs.reference_hooks(SHA) is None


@pytest.mark.linux
def test_a_fifo_in_the_cache_does_not_hold_a_launch(tmp_path, monkeypatch):
    root = _cache(tmp_path, monkeypatch)
    dest = _reference(root, f"{SHA}-11111111", [{"name": "On Frame"}])
    (dest / docs.MANIFEST).unlink()
    os.mkfifo(dest / docs.MANIFEST)
    assert docs.reference_hooks(SHA) is None                    # returns: nothing is waited on


def test_an_empty_cache_variable_means_the_home_folder_not_this_one(tmp_path, monkeypatch):
    # XDG: empty counts as unset. Read as a path it is the current folder, which can be a
    # checkout under test.
    monkeypatch.setenv("XDG_CACHE_HOME", "")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert docs._cache_root() == tmp_path / "home" / ".cache" / "fso-harness" / "docs"
    monkeypatch.delenv("XDG_CACHE_HOME")
    assert docs._cache_root() == tmp_path / "home" / ".cache" / "fso-harness" / "docs"

    def no_home():
        raise RuntimeError("Could not determine home directory.")
    monkeypatch.setattr(Path, "home", no_home)
    assert docs.reference_hooks(SHA) is None                    # a launch goes on with the scan


def test_a_relative_cache_variable_is_not_a_folder_under_this_one(tmp_path, monkeypatch):
    # QA HW-5: XDG says a relative value is to be ignored; read as a path it is a folder under
    # the current one, which can be a checkout under test holding a made-up reference
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.chdir(tmp_path)
    planted = tmp_path / "cache" / "fso-harness" / "docs"
    planted.mkdir(parents=True)
    _reference(planted, f"{SHA}-11111111", [{"name": "On Ship Damage"}])
    monkeypatch.setenv("XDG_CACHE_HOME", "cache")
    assert docs._cache_root() == tmp_path / "home" / ".cache" / "fso-harness" / "docs"
    assert docs.reference_hooks(SHA) is None


# ---- the capped read itself (mutation survivors: only its callers were tested) -----------------
def test_the_capped_read_returns_a_whole_file_up_to_its_cap_as_bytes(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"\xff\xfe" + b"x" * 8)                  # not text: bytes come back as bytes
    assert docs._read_capped(f, 10) == b"\xff\xfe" + b"x" * 8   # exactly the cap: all of it
    assert docs._read_capped(f, 9) is None                     # one over: nothing
    assert docs._read_capped(f, 11) == f.read_bytes()
    assert docs._read_capped(tmp_path / "missing", 10) is None


@pytest.mark.linux
def test_the_capped_read_refuses_a_folder_itself_and_leaves_no_descriptor(tmp_path, monkeypatch):
    def open_files():
        return len(os.listdir("/proc/self/fd"))
    before = open_files()
    assert docs._read_capped(tmp_path, 1 << 20) is None        # no exception to its caller
    assert open_files() == before
    # a file whose state cannot be read is refused too, and closed
    f = tmp_path / "f"
    f.write_bytes(b"data")

    def no_stat(fd):
        raise OSError("no stat")
    with monkeypatch.context() as m:
        m.setattr(docs.os, "fstat", no_stat)
        assert docs._read_capped(f, 10) is None
    assert open_files() == before


@pytest.mark.linux
@pytest.mark.parametrize("name", [docs.MANIFEST, "scripting.json"])
def test_a_folder_where_a_file_should_be_does_not_fail_the_launch(tmp_path, monkeypatch, name):
    # QA HF-2: a folder opens read-only without error and then cannot be read as a file
    root = _cache(tmp_path, monkeypatch)
    dest = _reference(root, f"{SHA}-11111111", [{"name": "On Frame"}])
    (dest / name).unlink()
    (dest / name).mkdir()
    assert docs.reference_hooks(SHA) is None
    assert docs._cache_valid(dest) is False


def test_why_no_list_came_from_the_reference(tmp_path, monkeypatch):
    # QA HF-4: "none cached" and "one is cached and could not be used" need different advice
    root = _cache(tmp_path, monkeypatch)
    assert docs.reference_for(SHA) == (None, None)
    _reference(root, "ba9876543210-11111111", [{"name": "On Frame"}])
    assert docs.reference_for(SHA) == (None, None)               # another build's
    _reference(root, f"{SHA}-11111111", b'{"version": 3, "actions": [{"name": "On Frame"}]}')
    assert docs.reference_for(SHA) == (None, "unusable")
    _reference(root, f"{SHA}-22222222", [{"name": "On Frame"}])
    assert docs.reference_for(SHA) == ({"On Frame"}, None)       # one good one is enough
    for bad in (None, "", "../x", 5):
        assert docs.reference_for(bad) == (None, None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "nowhere"))
    assert docs.reference_for(SHA) == (None, None)


def test_a_folder_that_goes_away_while_the_cache_is_listed_costs_only_itself(tmp_path, monkeypatch):
    # QA HF-13: api_docs --refresh moves a folder aside while a launch lists the cache
    root = _cache(tmp_path, monkeypatch)
    _reference(root, f"{SHA}-11111111", [{"name": "On Ship Arrive"}])
    _reference(root, f"{SHA}-22222222", [{"name": "On Ship Arrive"}])
    real = os.scandir

    class Gone:
        def __init__(self, entry):
            self._e = entry
            self.name = entry.name

        def is_dir(self, follow_symlinks=True):
            return self._e.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, follow_symlinks=True):
            if self.name.endswith("22222222"):
                raise FileNotFoundError(self.name)
            return self._e.stat(follow_symlinks=follow_symlinks)

    class Listing:
        def __init__(self, path):
            self._it = real(path)

        def __enter__(self):
            return (Gone(e) for e in self._it)

        def __exit__(self, *exc):
            self._it.close()
    monkeypatch.setattr(docs.os, "scandir", Listing)
    assert docs.reference_hooks(SHA) == {"On Ship Arrive"}

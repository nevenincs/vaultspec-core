"""Corpus consumers reject redirected files at discovery and at read time."""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from vaultspec_core.config import get_config, reset_config
from vaultspec_core.core.corpus_io import (
    UnsafeDocumentError,
    corpus_read_scope,
    is_corpus_path,
)
from vaultspec_core.core.document_io import read_document_bytes, read_document_text
from vaultspec_core.crossref._corpus import _read, load_adrs
from vaultspec_core.graph import VaultGraph
from vaultspec_core.graph.cache import fingerprint_vault, hash_file, validate
from vaultspec_core.search._corpus import load_records, read_version
from vaultspec_core.vaultcore.checks._base import iter_document_texts
from vaultspec_core.vaultcore.query_listing import list_documents, scan_all
from vaultspec_core.vaultcore.scanner import list_features, scan_vault

if TYPE_CHECKING:
    from collections.abc import Generator

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _config() -> Generator[None]:
    reset_config()
    yield
    reset_config()


def _write(path: Path, feature: str = "local") -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        f"---\ntags: ['#adr', '#{feature}']\ndate: '2026-01-01'\nrelated: []\n---\n"
        f"# {feature}\n\n## Decision\n\nEvidence: café 世界.\n"
    ).encode()
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("target_kind", ["outside", "inside", "dangling"])
def test_corpus_consumers_exclude_markdown_file_links(
    tmp_path: Path, target_kind: str
) -> None:
    root = tmp_path / "project"
    safe = root / ".vault/adr/safe.md"
    safe_bytes = _write(safe)
    target = tmp_path / "victim.txt"
    if target_kind == "inside":
        target = root / ".vault/adr/target.txt"
    if target_kind != "dangling":
        _write(target, "private-secret")
    link = safe.with_name("leak.md")
    link.symlink_to(target)

    assert list(scan_vault(root)) == [safe]
    assert list_features(root) == {"local"}
    assert [doc.path for doc in scan_all(root)] == [safe]
    assert list(iter_document_texts(root)) == [(safe, safe_bytes.decode(), False)]
    assert set(VaultGraph(root).raw_texts) == {safe}
    assert set(VaultGraph(root).raw_texts) == {safe}
    assert [record.path for record in load_records(root)] == [safe]
    assert [record.stem for record in load_adrs(root)] == ["safe"]
    assert _read(link, root) is None


@pytest.mark.parametrize("link_kind", ["symlink", "junction"])
def test_corpus_consumers_prune_redirected_directories(
    tmp_path: Path, link_kind: str
) -> None:
    if link_kind == "junction" and os.name != "nt":
        pytest.skip("junctions are Windows-only")
    root = tmp_path / "project"
    safe = root / ".vault/research/safe.md"
    _write(safe)
    outside = tmp_path / "outside"
    _write(outside / "victim.md", "private-secret")
    link = root / ".vault/adr"
    if link_kind == "junction":
        subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        assert link.is_junction()
    else:
        link.symlink_to(outside, target_is_directory=True)

    assert list(scan_vault(root)) == [safe]
    assert load_adrs(root) == []
    assert not is_corpus_path(link / "victim.md", root)
    with pytest.raises(UnsafeDocumentError):
        read_document_bytes(link / "victim.md", root_dir=root)


def test_search_revalidates_a_record_replaced_after_listing(tmp_path: Path) -> None:
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    _write(path)
    (record,) = load_records(root)
    outside = tmp_path / "victim.txt"
    _write(outside, "private-secret")
    path.unlink()
    path.symlink_to(outside)

    assert read_version(record) is None


@pytest.mark.parametrize("seed_through_alias", [False, True])
def test_cached_corpus_paths_follow_the_current_workspace_alias(
    tmp_path: Path, seed_through_alias: bool
) -> None:
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    raw = _write(path)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    seed, target = (alias, root) if seed_through_alias else (root, alias)
    VaultGraph(seed)
    expected = target / ".vault/adr/safe.md"

    (record,) = load_records(target)
    assert record.path == expected
    version = read_version(record)
    assert version is not None
    assert version.blocks
    assert read_document_bytes(record.path, root_dir=target) == raw
    (doc,) = list_documents(target)
    assert doc.path == expected


@pytest.mark.parametrize("replacement", ["file", "parent"])
@pytest.mark.parametrize("scoped", [False, True])
def test_reader_rejects_replacement_between_validation_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str, scoped: bool
) -> None:
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    _write(path)
    outside = tmp_path / "outside"
    _write(outside / path.name, "private-secret")
    original_open = os.open
    intercepted = False
    descriptors: list[int] = []

    def swap_before_open(
        file: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal intercepted
        if Path(file) == path and not intercepted:
            intercepted = True
            if replacement == "file":
                path.unlink()
                path.symlink_to(outside / path.name)
            else:
                path.parent.rename(path.parent.with_name("original-adr"))
                path.parent.symlink_to(outside, target_is_directory=True)
        descriptor = original_open(file, flags, mode, dir_fd=dir_fd)
        descriptors.append(descriptor)
        return descriptor

    if scoped and os.name == "nt":
        from vaultspec_core.core import windows_paths

        native_open = windows_paths.open_file_nofollow

        def native_adapter(
            file: str | os.PathLike[str],
            _flags: int,
            _mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            assert dir_fd is None
            return native_open(Path(file))

        original_open = native_adapter

        def swap_native(file: Path) -> int:
            return swap_before_open(file, os.O_RDONLY)

        monkeypatch.setattr(
            windows_paths,
            "open_file_nofollow",
            swap_native,
        )
    else:
        monkeypatch.setattr(os, "open", swap_before_open)
    with (
        corpus_read_scope(root) if scoped else nullcontext(),
        pytest.raises(OSError),
    ):
        read_document_bytes(path, root_dir=root)
    assert intercepted
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_cache_rejects_paths_replaced_after_discovery(tmp_path: Path) -> None:
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    raw = _write(path)
    manifest = fingerprint_vault([path], root)
    assert validate(manifest, [path], root, cache_mtime_ns=None, deep=True)
    assert hash_file(path, root_dir=root)
    outside = tmp_path / "victim.txt"
    outside.write_bytes(raw)
    path.unlink()
    path.symlink_to(outside)

    assert fingerprint_vault([path], root) == {}
    assert not validate(manifest, [path], root, cache_mtime_ns=2**63)
    with pytest.raises(UnsafeDocumentError):
        hash_file(path, root_dir=root)


def test_reader_rejects_nonregular_files_and_outside_candidates(tmp_path: Path) -> None:
    root = tmp_path / "project"
    path = root / ".vault/adr/directory.md"
    path.mkdir(parents=True)
    outside = root / ".vault-other/victim.md"
    _write(outside)
    for candidate in (path, outside):
        with pytest.raises(UnsafeDocumentError):
            read_document_bytes(candidate, root_dir=root)


def test_explicit_external_docs_root_remains_usable_and_rejects_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    docs = tmp_path / "external-vault"
    safe = docs / "adr/safe.md"
    raw = _write(safe)
    outside = tmp_path / "victim.txt"
    _write(outside, "private-secret")
    safe.with_name("leak.md").symlink_to(outside)
    monkeypatch.setenv("VAULTSPEC_DOCS_DIR", str(docs))

    assert list(scan_vault(root)) == [safe]
    assert [doc.path for doc in scan_all(root)] == [safe]
    assert read_document_bytes(safe, root_dir=root) == raw
    with pytest.raises(UnsafeDocumentError):
        read_document_bytes(safe.with_name("leak.md"), root_dir=root)


def test_reader_preserves_bytes_and_newlines_with_custom_docs_and_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "project"
    path = root / "nested/docs/adr/safe.md"
    raw = _write(path).replace(b"\n", b"\r\n")
    path.write_bytes(raw)
    monkeypatch.setenv("VAULTSPEC_DOCS_DIR", "nested/docs")
    assert get_config(root=root).docs_dir == "nested/docs"
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    alias_path = alias / "nested/docs/adr/safe.md"

    assert list(scan_vault(alias)) == [alias_path]
    assert read_document_bytes(alias_path, root_dir=alias) == raw
    assert read_document_text(alias_path, root_dir=alias) == raw.decode().replace(
        "\r\n", "\n"
    )
    assert [record.path for record in load_records(alias)] == [alias_path]
    assert [record.stem for record in load_adrs(alias)] == ["safe"]


@pytest.mark.parametrize("replacement", ["file", "parent"])
@pytest.mark.parametrize("target_kind", ["inside", "outside"])
def test_read_scope_revalidates_each_access(
    tmp_path: Path, replacement: str, target_kind: str
) -> None:
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    raw = _write(path)
    outside = (
        root / ".vault/alternate" if target_kind == "inside" else tmp_path / "outside"
    )
    _write(outside / "safe.md", "secret")
    with corpus_read_scope(root):
        assert path in list(scan_vault(root))
        assert read_document_bytes(path, root_dir=root) == raw
        if replacement == "file":
            path.unlink()
            path.symlink_to(outside / "safe.md")
        else:
            path.parent.rename(path.parent.with_name("original"))
            path.parent.symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafeDocumentError):
            read_document_bytes(path, root_dir=root)


def test_read_scope_pins_workspace_alias(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    raw = _write(first / ".vault/adr/safe.md")
    _write(second / ".vault/adr/safe.md", "secret")
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)
    path = alias / ".vault/adr/safe.md"
    with corpus_read_scope(alias):
        assert read_document_bytes(path, root_dir=alias) == raw
        alias.unlink()
        alias.symlink_to(second, target_is_directory=True)
        with pytest.raises(UnsafeDocumentError, match="escapes vault"):
            read_document_bytes(path, root_dir=alias)


def test_read_scope_restores_nested_roots_and_configuration(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    a = first / ".vault/adr/a.md"
    b = second / ".vault/adr/b.md"
    raw_a, raw_b = _write(a), _write(b)
    with corpus_read_scope(first):
        with corpus_read_scope(second):
            assert read_document_bytes(b, root_dir=second) == raw_b
        assert read_document_bytes(a, root_dir=first) == raw_a
    custom = first / "documents/adr/c.md"
    raw_c = _write(custom)
    previous_docs = os.environ.get("VAULTSPEC_DOCS_DIR")
    os.environ["VAULTSPEC_DOCS_DIR"] = "documents"
    try:
        with corpus_read_scope(first):
            assert read_document_bytes(custom, root_dir=first) == raw_c
            with pytest.raises(UnsafeDocumentError):
                read_document_bytes(a, root_dir=first)
    finally:
        if previous_docs is None:
            os.environ.pop("VAULTSPEC_DOCS_DIR", None)
        else:
            os.environ["VAULTSPEC_DOCS_DIR"] = previous_docs


def test_read_scope_rejects_redirect_even_when_file_identity_matches(
    tmp_path: Path,
) -> None:
    """Removing the opened-handle path comparison lets this hard-link case pass."""
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    _write(path)
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    (alternate / path.name).hardlink_to(path)
    with corpus_read_scope(root):
        assert path in list(scan_vault(root))
        path.parent.rename(path.parent.with_name("original"))
        path.parent.symlink_to(alternate, target_is_directory=True)
        with pytest.raises(UnsafeDocumentError, match="escapes vault"):
            read_document_bytes(path, root_dir=root)


@pytest.mark.skipif(os.name != "nt", reason="Windows handle accounting")
def test_scoped_reads_release_handles_on_success_and_refusal(tmp_path: Path) -> None:
    import psutil

    assert sys.platform == "win32"
    root = tmp_path / "project"
    path = root / ".vault/adr/safe.md"
    raw = _write(path)
    process = psutil.Process()
    with corpus_read_scope(root):
        assert path in list(scan_vault(root))
        assert read_document_bytes(path, root_dir=root) == raw
        before = process.num_handles()
        for _ in range(40):
            assert path in list(scan_vault(root))
            assert read_document_bytes(path, root_dir=root) == raw
        assert process.num_handles() == before
        target = tmp_path / "target.md"
        _write(target)
        path.unlink()
        path.symlink_to(target)
        for _ in range(40):
            with pytest.raises(UnsafeDocumentError):
                read_document_bytes(path, root_dir=root)
        assert process.num_handles() == before


@pytest.mark.skipif(os.name != "nt", reason="Windows namespace and native handles")
@pytest.mark.parametrize("extended", [False, True])
def test_scoped_native_reads_preserve_long_unicode_paths(
    tmp_path: Path,
    extended: bool,
) -> None:
    from vaultspec_core.core.windows_paths import open_file_nofollow

    root = tmp_path / "project"
    relative = Path(".vault/adr")
    for i in range(8):
        relative /= f"directory-{i}-" + "a" * 55
    relative /= "café-世界.md"
    raw = _write(root / relative)
    if extended:
        root = Path("\\\\?\\" + str(root))
    path = root / relative
    with corpus_read_scope(root):
        assert path in list(scan_vault(root))
        assert read_document_bytes(path, root_dir=root) == raw
    descriptor = open_file_nofollow(path)
    try:
        assert not os.get_inheritable(descriptor)
    finally:
        os.close(descriptor)


def _pinned() -> tuple[object, object]:
    from vaultspec_core.config.read_scope import active_config
    from vaultspec_core.core.corpus_io import _CORPUS_ROOT

    return active_config.get(), _CORPUS_ROOT.get()


def test_scan_resolves_workspace_configuration_once(tmp_path: Path) -> None:
    root = tmp_path / "project"
    for index in range(12):
        _write(root / f".vault/adr/doc-{index}.md")
    # Every entry into the real ``get_config`` made while nothing is pinned is
    # one full resolution; it is observed through the interpreter's own
    # monitoring hooks, so the code under test runs unaltered.
    code = get_config.__code__
    monitoring = sys.monitoring
    tool = monitoring.PROFILER_ID
    resolutions: list[None] = []

    def on_start(started: object, _offset: int) -> object:
        if started is code and _pinned()[0] is None:
            resolutions.append(None)
        return None

    monitoring.use_tool_id(tool, "corpus-scan-resolutions")
    try:
        monitoring.register_callback(tool, monitoring.events.PY_START, on_start)
        monitoring.set_local_events(tool, code, monitoring.events.PY_START)
        assert len(list(scan_vault(root))) == 12
    finally:
        monitoring.set_local_events(tool, code, 0)
        monitoring.register_callback(tool, monitoring.events.PY_START, None)
        monitoring.free_tool_id(tool)

    assert len(resolutions) == 1


def test_scan_leaves_no_pin_in_its_consumer(tmp_path: Path) -> None:
    root = tmp_path / "project"
    for index in range(3):
        _write(root / f".vault/adr/doc-{index}.md")

    seen = [_pinned() for _ in scan_vault(root)]
    assert seen == [(None, None)] * 3

    documents = iter_document_texts(root)
    next(documents)
    assert _pinned() == (None, None)
    documents.close()
    assert _pinned() == (None, None)

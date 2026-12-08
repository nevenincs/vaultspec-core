"""Discover vault documents on disk and classify them by document type.

This module bridges the filesystem and the vault domain model by locating
markdown files, inferring their document kind, and preparing them for parsing
and downstream analysis.

Usage:
    Use `scan_vault(root_dir)` to iterate the document set and
    `get_doc_type(...)` when a caller needs type classification for an
    individual file.
"""

from __future__ import annotations

import logging
import os
import pathlib
from typing import TYPE_CHECKING, cast

from ..core.corpus_io import corpus_read_scope, is_corpus_path, verified_child_info
from ..core.document_io import read_document_text
from .exclusions import EXCLUDED_VAULT_DIR_NAMES
from .models import DocType

__all__ = [
    "doc_type_resolver",
    "get_doc_type",
    "get_doc_type_from_tree_path",
    "list_features",
    "scan_vault",
]

logger = logging.getLogger(__name__)

#: Distinguishes "not cached" from a cached ``None`` classification.
_UNRESOLVED = object()

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def scan_vault(
    root_dir: pathlib.Path,
    *,
    file_info: dict[pathlib.Path, os.stat_result] | None = None,
) -> Iterator[pathlib.Path]:
    """Yield all markdown files under the configured docs directory.

    Skips the non-corpus subtrees named by
    :data:`~vaultspec_core.vaultcore.exclusions.EXCLUDED_VAULT_DIR_NAMES` -
    editor state, archived documents, and the pre-deletion snapshots under
    ``.trash/``. Reports the corpus exactly as it is on disk: the scan never
    converges the workspace schema.

    This function used to run the migration registry before walking the
    tree, on the reasoning that every vault command should observe a
    post-migration layout. That put a workspace-wide rewrite behind the
    single call every read shares. A read-only MCP ``find`` consequently
    ran the ``exec_ledger_only`` migration and deleted 47 tracked
    documents from a clean worktree (issue #443). Convergence is a
    mutation and now belongs only to callers that asked for one:
    ``install --upgrade``, ``vaultspec-core migrations run``,
    ``vault repair``, and the two layout-sensitive authoring verbs behind
    :func:`vaultspec_core.cli._migration_hook.ensure_migrated`. The scan
    only *reports* the drift, via
    :func:`vaultspec_core.migrations.warn_if_pending`, once per workspace
    per process.

    The walk runs inside one :func:`corpus_read_scope`, so the workspace
    configuration is resolved once per scan rather than once per entry. The
    scope closes before the first path is yielded: a pin held across yields
    would leak into the consumer's code between items.

    Args:
        root_dir: Project root that contains the docs directory.
        file_info: Optional destination for the validated discovery metadata,
            allowing a consumer to check fingerprints against this same scan.

    Yields:
        Absolute paths to each ``.md`` file found.
    """
    from ..config.workspace import validate_managed_roots
    from ..migrations import warn_if_pending

    validate_managed_roots(root_dir)
    warn_if_pending(root_dir)

    with corpus_read_scope(root_dir):
        paths = _walk_corpus(root_dir, file_info)
    if paths is None:
        return

    # Sorted rather than left in walk order. Neither rglob nor os.walk
    # promises an order, and the two disagree, so the corpus is reported in a
    # single defined sequence instead of whichever one the filesystem and the
    # walker happen to produce.
    paths.sort()
    logger.info("Scanned vault: found %d markdown files", len(paths))
    yield from paths


def _walk_corpus(
    root_dir: pathlib.Path,
    file_info: dict[pathlib.Path, os.stat_result] | None,
) -> list[pathlib.Path] | None:
    """Collect every safe ``.md`` path, or ``None`` when there is no corpus."""
    from ..config import get_config
    from ..config.workspace import validate_managed_directory

    configured_docs = pathlib.Path(get_config().docs_dir)
    docs_dir = root_dir / configured_docs
    external = configured_docs.is_absolute() and not docs_dir.absolute().is_relative_to(
        root_dir.absolute()
    )
    anchor = docs_dir.parent if external else root_dir
    validate_managed_directory(anchor, docs_dir)
    if not docs_dir.exists():
        logger.debug("Docs directory does not exist: %s", docs_dir)
        return None
    if not is_corpus_path(docs_dir, root_dir, directory=True):
        return None

    # ``os.walk`` rather than ``Path.rglob``: the excluded subtrees are pruned
    # before they are descended into instead of being walked and then
    # filtered, and the walk skips pathlib's per-entry generator machinery,
    # which was 0.66 s of pure Python on a 4,739-document vault. Every graph
    # build runs this, cache hit or miss, so it is on the path of every
    # command. Measured 0.229 s -> 0.058 s for the same file set.
    # Every directory the walk enters was verified before it: the docs root
    # above, each subdirectory by the pruning below. A file is therefore
    # checked against its already-verified parent rather than resolved again.
    paths: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(docs_dir):
        # Pruned in place, which is what stops os.walk descending. Archived
        # documents alone are 504 files this never has to look at.
        dirnames[:] = [
            d
            for d in dirnames
            if d not in EXCLUDED_VAULT_DIR_NAMES
            and is_corpus_path(pathlib.Path(dirpath, d), root_dir, directory=True)
        ]
        for name in filenames:
            if name.endswith(".md"):
                path = pathlib.Path(dirpath, name)
                try:
                    info = verified_child_info(path, root_dir)
                except OSError:
                    continue
                paths.append(path)
                if file_info is not None:
                    file_info[path] = info
    return paths


def list_features(root_dir: pathlib.Path) -> set[str]:
    """Infer the set of feature names from tags across all vault documents.

    Args:
        root_dir: Project root containing the docs directory.

    Returns:
        Set of feature name strings (without the leading ``#``).
    """
    from .parser import parse_vault_metadata

    logger.debug("Extracting features from vault")
    features: set[str] = set()
    skip_count = 0
    with corpus_read_scope(root_dir):
        for path in scan_vault(root_dir):
            try:
                content = read_document_text(path, root_dir=root_dir)
                metadata, _ = parse_vault_metadata(content)
                for tag in metadata.tags:
                    if not DocType.from_tag(tag):
                        features.add(tag.lstrip("#"))
            except (OSError, UnicodeDecodeError):
                skip_count += 1
                logger.warning("Failed to read feature tags from %s", path.name)
                continue
    logger.info(
        "Feature extraction complete: found %d features, skipped %d files",
        len(features),
        skip_count,
    )
    return features


def get_doc_type(path: pathlib.Path, root_dir: pathlib.Path) -> DocType | None:
    """Determine the :class:`DocType` of a vault file from its parent directory.

    Index files are recognised in two ways. The canonical case is a file
    inside the configured index subdirectory (``docs_dir/index_dir/``).
    The legacy case is a root-level ``<feature>.index.md`` file at
    ``docs_dir/`` itself; this is preserved as a backwards-compatible
    classification path so vaults that have not yet run the migration
    still report sensibly.

    Args:
        path: Absolute path to the vault document.
        root_dir: Project root used to resolve the docs directory prefix.

    Returns:
        The :class:`DocType` inferred from the first path component
        relative to the docs directory, or ``None`` if the path does not
        match any known type.
    """
    from ..config import get_config

    cfg = get_config()
    docs_dir = root_dir / cfg.docs_dir
    return _doc_type_under(path, docs_dir)


def _doc_type_under(path: pathlib.Path, docs_dir: pathlib.Path) -> DocType | None:
    """Classify against the docs root already resolved for this operation."""
    try:
        rel_path = path.relative_to(docs_dir)
        if len(rel_path.parts) < 2:
            # Root-level legacy index files are still recognised so that
            # unmigrated vaults classify them correctly until the
            # schema migration registry relocates them (lazily on the
            # next vault command, or explicitly via
            # ``vaultspec-core migrations run``).
            if path.name.endswith(".index.md"):
                logger.debug("Legacy root-level index file detected: %s", path.name)
                return DocType.INDEX
            logger.debug("File has fewer than 2 path parts: %s", rel_path)
            return None
        # ``DocType("index")`` resolves to :attr:`DocType.INDEX`, so the
        # canonical ``index/`` subfolder is classified by the same enum
        # lookup that handles every other typed subdirectory; no special
        # case is required here.
        doc_type = DocType(rel_path.parts[0])
        logger.debug("Determined doc type %s for %s", doc_type, path.name)
        return doc_type
    except (ValueError, KeyError) as e:
        logger.debug("Failed to determine doc type for %s: %s", path.name, e)
        return None


def get_doc_type_from_tree_path(tree_path: str, docs_dir_name: str) -> DocType | None:
    """Classify a vault document from a git tree-path string.

    The ref-scoped graph build (issue #160) reads documents from the git
    object database, where each blob is known by its repo-relative POSIX
    tree path (e.g. ``.vault/adr/foo.md``) rather than a filesystem
    :class:`~pathlib.Path`. This reproduces :func:`get_doc_type`'s
    classification - the first path component after the docs directory names
    the type, with the legacy root-level ``<feature>.index.md`` case
    preserved - from that string alone, so a ref build classifies documents
    identically to a working-tree build without a checkout.

    Args:
        tree_path: Repo-relative POSIX path of the document
            (e.g. ``.vault/adr/foo.md``).
        docs_dir_name: The configured docs directory name (e.g. ``.vault``).

    Returns:
        The :class:`DocType` inferred from the first component after the docs
        directory, or ``None`` when the path does not match a known type.
    """
    from pathlib import PurePosixPath

    parts = PurePosixPath(tree_path).parts
    if docs_dir_name not in parts:
        return None
    rest = parts[parts.index(docs_dir_name) + 1 :]
    if len(rest) < 2:
        if rest and rest[-1].endswith(".index.md"):
            return DocType.INDEX
        return None
    try:
        return DocType(rest[0])
    except (ValueError, KeyError):
        return None


def doc_type_resolver(
    root_dir: pathlib.Path,
) -> Callable[[pathlib.Path], DocType | None]:
    """Return a :func:`get_doc_type` that remembers its answers per directory.

    A document's type is decided by its first path component under the docs
    directory, so every file in a given directory classifies the same way and
    the answer can be reused. The whole-corpus loops that filter a snapshot by
    type called :func:`get_doc_type` once per document instead: 4,739 calls
    per pass, each one a :meth:`pathlib.Path.relative_to` and a tuple walk,
    for an answer with at most a few dozen distinct values.

    The one case the directory does not decide is a legacy root-level
    ``<feature>.index.md`` sitting directly in the docs directory, where the
    filename is what classifies it. Files there are therefore resolved
    individually and never cached.

    The cache lives on the returned closure, not on the module, so it cannot
    outlive the pass that made it or leak across workspaces with different
    docs directories.

    Args:
        root_dir: Project root used to resolve the docs directory prefix.

    Returns:
        A callable with the same contract as :func:`get_doc_type`, bound to
        *root_dir*.
    """
    from ..config import get_config

    docs_dir = root_dir / get_config().docs_dir
    by_parent: dict[pathlib.Path, DocType | None] = {}

    def resolve(path: pathlib.Path) -> DocType | None:
        parent = path.parent
        if parent == docs_dir:
            # Classification here depends on the filename, not the directory.
            return _doc_type_under(path, docs_dir)
        cached = by_parent.get(parent, _UNRESOLVED)
        if cached is _UNRESOLVED:
            cached = _doc_type_under(path, docs_dir)
            by_parent[parent] = cached
        return cast("DocType | None", cached)

    return resolve

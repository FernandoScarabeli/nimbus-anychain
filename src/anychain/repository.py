"""Local, pinned checkouts of the contract repositories listed in the network config.

A shallow ``git fetch`` of the configured ref is cheaper and simpler than paging through the
GitHub API, works for any public repository, and gives an exact commit for every citation.
Checkouts live in a cache directory outside version control and are reused between runs.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from functools import cached_property
from pathlib import Path

from anychain.abi.solidity import SourceIndex
from anychain.config import RepositoryConfig
from anychain.errors import AnychainError

log = logging.getLogger(__name__)

DEFAULT_CACHE_DIR = Path(os.environ.get("ANYCHAIN_CACHE_DIR", "data/repos"))
GIT_TIMEOUT_SECONDS = 180
MAX_FILE_BYTES = 1_000_000  # skip generated or vendored blobs


class RepositoryError(AnychainError):
    """A repository could not be fetched or read."""


class RepoCheckout:
    def __init__(
        self,
        config: RepositoryConfig,
        cache_dir: Path = DEFAULT_CACHE_DIR,
        clone_url: str | None = None,
    ) -> None:
        self.config = config
        self._clone_url = clone_url or f"{config.url}.git"
        safe_ref = "".join(char if char.isalnum() else "-" for char in config.ref)[:40]
        self.path = cache_dir / f"{config.slug.replace('/', '__')}@{safe_ref}"

    @cached_property
    def root(self) -> Path:
        """Checkout directory, fetching the pinned ref on first use."""
        if not (self.path / ".git").exists():
            self._fetch()
        return self.path

    @cached_property
    def commit(self) -> str:
        return self._git("rev-parse", "HEAD", cwd=self.root).strip()

    def source_files(self, suffixes: tuple[str, ...] = (".sol",)) -> list[str]:
        """Repo-relative paths under the configured directories, sorted for determinism."""
        found: set[str] = set()
        for directory in self.config.paths:
            base = self.root / directory
            if not base.is_dir():
                continue
            for path in base.rglob("*"):
                is_source = path.suffix in suffixes and path.is_file()
                if is_source and path.stat().st_size <= MAX_FILE_BYTES:
                    found.add(path.relative_to(self.root).as_posix())
        return sorted(found)

    def read(self, relative_path: str) -> str:
        path = (self.root / relative_path).resolve()
        if not path.is_relative_to(self.root.resolve()) or not path.is_file():
            raise RepositoryError(f"{relative_path} is not a file in {self.config.slug}")
        return path.read_text(encoding="utf-8", errors="replace")

    def permalink(
        self, relative_path: str, start: int | None = None, end: int | None = None
    ) -> str:
        url = f"{self.config.url}/blob/{self.commit}/{relative_path}"
        if start is None:
            return url
        return f"{url}#L{start}" + (f"-L{end}" if end and end != start else "")

    def _fetch(self) -> None:
        started = time.perf_counter()
        self.path.mkdir(parents=True, exist_ok=True)
        try:
            self._git("init", "--quiet", cwd=self.path)
            # Sparse + blobless: only the configured directories are downloaded and checked out.
            self._git("sparse-checkout", "set", *self.config.paths, cwd=self.path)
            self._git(
                "fetch",
                "--quiet",
                "--depth=1",
                "--filter=blob:none",
                self._clone_url,
                self.config.ref,
                cwd=self.path,
            )
            self._git("checkout", "--quiet", "FETCH_HEAD", cwd=self.path)
        except RepositoryError:
            # Leave no half-initialized checkout behind; the next run retries from scratch.
            shutil.rmtree(self.path, ignore_errors=True)
            raise
        log.info(
            "fetched %s@%s",
            self.config.slug,
            self.config.ref,
            extra={
                "event": "repo_fetch",
                "repository": self.config.slug,
                "ref": self.config.ref,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )

    def _git(self, *args: str, cwd: Path) -> str:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=True,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except FileNotFoundError as exc:
            raise RepositoryError("git is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise RepositoryError(f"git {args[0]} timed out for {self.config.slug}") from exc
        except subprocess.CalledProcessError as exc:
            message = exc.stderr.strip().splitlines()[-1] if exc.stderr.strip() else str(exc)
            raise RepositoryError(
                f"git {args[0]} failed for {self.config.slug}: {message}"
            ) from exc
        return result.stdout


class RepositoryCatalog:
    """All repositories of a network, scanned lazily into Solidity source indexes."""

    def __init__(self, checkouts: list[RepoCheckout]) -> None:
        self.checkouts = checkouts
        self._indexes: dict[str, SourceIndex] = {}
        self.errors: dict[str, str] = {}
        # Concurrent analyses (API server) must not fetch or scan the same checkout twice.
        self._lock = threading.Lock()

    @classmethod
    def from_configs(
        cls, configs: list[RepositoryConfig], cache_dir: Path = DEFAULT_CACHE_DIR
    ) -> RepositoryCatalog:
        return cls([RepoCheckout(config, cache_dir) for config in configs])

    def index(self, checkout: RepoCheckout) -> SourceIndex | None:
        """Source index of one repository, or None if it could not be fetched."""
        with self._lock:
            return self._index(checkout)

    def _index(self, checkout: RepoCheckout) -> SourceIndex | None:
        slug = checkout.config.slug
        if slug in self._indexes:
            return self._indexes[slug]
        if slug in self.errors:
            return None
        try:
            index = SourceIndex()
            for relative_path in checkout.source_files():
                index.add_file(relative_path, checkout.read(relative_path))
        except RepositoryError as exc:
            log.warning("repository unavailable: %s", exc, extra={"event": "repo_error"})
            self.errors[slug] = str(exc)
            return None
        self._indexes[slug] = index
        return index

    def available(self) -> list[tuple[RepoCheckout, SourceIndex]]:
        pairs = []
        for checkout in self.checkouts:
            index = self.index(checkout)
            if index is not None:
                pairs.append((checkout, index))
        return pairs

    def mapped_file(self, address: str) -> tuple[RepoCheckout, str] | None:
        """Explicit address -> file mapping from the config, if any repo declares one."""
        for checkout in self.checkouts:
            path = checkout.config.contracts.get(address.lower())
            if path:
                return checkout, path
        return None

"""#207 (C01c): fail-closed isolation boundary for test execution flows.

Incident audit record (preserved from the 2026-12-16 saturation test
report, section 7; the raw log stays on the test machine and is NOT
replayed in this repo -- the "real repository" role is always played by
a dummy repo):

    A test agent's Set-Location targeted a scratch directory that did not
    exist, so the follow-up commands ran in the real repository's cwd and
    ``python -m src.main --init --force`` polluted it (the report says
    it was rolled back). Observations that were not independently
    verified are recorded as such, never as confirmed root cause
    (Issue #207 constraint).

This module turns that failure mode into a code-level boundary:
:class:`ScratchGuard` arms only after a directory switch passes triple
verification (exists + inside the disposable test root + verified
landing point after chdir). Any failed switch breaks the guard for the
lifetime of the instance; from then on, every command that
``classify_execution`` classifies as anything beyond T0 (read-only) is
refused *before* any subprocess is spawned -- the interception path
starts zero child processes and does not rely on model/prompt
discipline.

Companion disciplines: each test worker gets its own JARVIS_HOME / temp
dir via :func:`new_worker_env`; process-level shared state is declared
explicitly in :data:`WORKER_SHARED_STATE`;
:func:`take_sentinel_snapshot` + :func:`check_sentinels` prove that
writes never leak into the dummy repo or the global config.

Precedents: pytest ``tmp_path`` + platform-directory monkeypatch
isolation (visualmode/py-vmt); the ``tmp_path_cwd`` fixture discipline
of saving the old cwd and restoring it in teardown (countme PR #42).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from src.exec_tiers import TIER_T0, classify_execution

__all__ = [
    "ScratchGuard",
    "ScratchGuardError",
    "WORKER_SHARED_STATE",
    "check_sentinels",
    "new_worker_env",
    "restore_worker_env",
    "take_sentinel_snapshot",
]

_ENV_KEYS = ("JARVIS_HOME", "AGENTS_HOME")

# Process-level shared state, declared explicitly (Issue #207: shared
# state in test workers must be named). Each item: what + why/how isolated.
WORKER_SHARED_STATE: tuple[str, ...] = (
    "JARVIS_HOME (each worker overrides it to its own dir via new_worker_env, restored via restore_worker_env)",
    "AGENTS_HOME (same pattern; points at a non-existent dir on purpose to isolate missing global agent config)",
    "cwd (os.chdir is process-global; ScratchGuard as a context manager restores the original cwd in __exit__)",
    "other os.environ keys (worker env touches only _ENV_KEYS, all other keys untouched)",
)


class ScratchGuardError(RuntimeError):
    """Fail-closed refusal from ScratchGuard (machine-readable reason + actionable hint)."""

    def __init__(self, reason: str, hint: str = "") -> None:
        super().__init__(f"{reason}: {hint}" if hint else reason)
        self.reason = reason
        self.hint = hint


class ScratchGuard:
    """Directory gate for a disposable test root: verify-then-arm.

    Armed = a switch has succeeded and no broken state. After a broken
    switch (any verification failure), T0 read-only commands still pass
    (reads cannot pollute); everything else is refused before the child
    process starts. Context-manager semantics: ``__enter__`` records the
    starting cwd, ``__exit__`` restores it unconditionally (the
    tmp_path_cwd discipline, including the broken state).
    """

    def __init__(self, disposable_root: object) -> None:
        self._root = os.path.normcase(os.path.normpath(os.fspath(disposable_root)))
        self._current: str | None = None
        self._failure: ScratchGuardError | None = None
        self._start_cwd: str | None = None

    # -- state -------------------------------------------------------
    def armed(self) -> bool:
        """Armed = switched successfully at least once and not broken."""
        return self._failure is None and self._current is not None

    @property
    def failure(self) -> ScratchGuardError | None:
        """The error that broke the guard; None when never broken."""
        return self._failure

    @property
    def current(self) -> str | None:
        """Last verified landing directory; None when no successful switch."""
        return self._current

    # -- directory switch (triple verification, any failure breaks) --
    def switch_directory(self, target: object) -> str:
        """Verify and enter ``target``; returns the landed dir, breaks + raises on failure."""
        self._require_inside_root(target)
        self._require_exists(target)
        self._chdir_verified(target)
        assert self._current is not None
        return self._current

    def _require_inside_root(self, target: object) -> None:
        path = os.path.normcase(os.path.normpath(os.fspath(target)))
        root = self._root
        if path != root and not path.startswith(root + os.sep):
            self._break(
                "scratch-out-of-root",
                f"target {path} is outside the disposable test root {root}; fail-closed, refusing to switch",
            )

    def _require_exists(self, target: object) -> None:
        if not os.path.isdir(os.fspath(target)):
            self._break(
                "scratch-missing",
                f"target directory {os.fspath(target)} does not exist; fail-closed, no fallback to the current cwd",
            )

    def _chdir_verified(self, target: object) -> None:
        dest = os.path.realpath(os.fspath(target))
        try:
            os.chdir(dest)
        except OSError as exc:
            self._break("scratch-missing", f"chdir to {dest} failed: {exc}")
            return
        if os.path.realpath(os.getcwd()) != dest:
            self._break("chdir-unverified", f"post-chdir landing point {os.getcwd()} != target {dest}")
            return
        self._current = dest
        self._failure = None

    def _break(self, reason: str, hint: str) -> None:
        error = ScratchGuardError(reason, hint)
        self._failure = error
        raise error

    # -- command execution boundary ----------------------------------
    def run(
        self,
        command: str | list[str],
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess:
        """Run ``command`` under the exec_tiers gate; non-T0 without armed is blocked (zero subprocess).

        ``str`` commands run as a shell command line (``shell=True`` so
        cross-platform builtins like ``echo`` work); ``list`` commands
        run with the exact argv (``shell=False``, no shell parsing
        ambiguity).
        """
        text = command if isinstance(command, str) else " ".join(map(str, command))
        tier, _evidence = classify_execution(text)
        if tier != TIER_T0 and not self.armed():
            hint = "switch into a disposable directory first (write commands are only allowed once switch_directory succeeds)"
            if self._failure is not None:
                hint = f"currently broken ({self._failure.reason}); {hint}"
            raise ScratchGuardError("write-commands-blocked", hint)
        argv = command if isinstance(command, str) else list(command)
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=isinstance(command, str),
            cwd=self._current or None,
            env=os.environ,
        )

    # -- context manager (cwd-restore discipline) ----------------------
    def __enter__(self) -> ScratchGuard:
        self._start_cwd = os.getcwd()
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._start_cwd is not None:
            os.chdir(self._start_cwd)


# -- worker environment isolation -----------------------------------
def new_worker_env(base_dir: object, worker_id: str) -> dict:
    """Give one test worker its own JARVIS_HOME / temp dir; returns a restore handle.

    AGENTS_HOME points at a deliberately *non-existent* subdirectory
    (isolation discipline for a missing global agent config). Only the
    keys in ``_ENV_KEYS`` are touched; all other env keys are left as-is.
    """
    home = Path(base_dir) / "worker-home" / worker_id
    home.mkdir(parents=True, exist_ok=True)
    prev = {key: os.environ.get(key) for key in _ENV_KEYS}
    os.environ["JARVIS_HOME"] = str(home)
    os.environ["AGENTS_HOME"] = str(home / "agents-missing")
    return {"home": str(home), "prev": prev}


def restore_worker_env(handle: dict) -> None:
    """Undo the env keys touched by :func:`new_worker_env`.

    ``None`` in ``prev`` means the key was absent originally (pop). An
    empty string is restored as an empty string (key-value semantics,
    no falsy-to-pop).
    """
    for key, value in handle["prev"].items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# -- sentinel detector ---------------------------------------------
def _digest_file(path: str) -> tuple[str, int]:
    p = Path(path)
    if not p.is_file():
        return "", 0
    return hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns


def take_sentinel_snapshot(paths: object) -> dict[str, tuple[str, int]]:
    """Record (sha256, mtime_ns) for each path; missing file records ("", 0)."""
    snapshot: dict[str, tuple[str, int]] = {}
    for p in paths:
        key = str(p)
        snapshot[key] = _digest_file(key)
    return snapshot


def check_sentinels(snapshot: dict[str, tuple[str, int]]) -> list[str]:
    """Compare against the snapshot; returns the list of changed paths (empty = untouched)."""
    changed: list[str] = []
    for key, (digest, mtime) in snapshot.items():
        if _digest_file(key) != (digest, mtime):
            changed.append(key)
    return changed

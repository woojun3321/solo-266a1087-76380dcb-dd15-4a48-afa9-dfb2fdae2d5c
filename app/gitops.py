"""Async wrappers around the git CLI.

Only plumbing commands are used (merge-tree / commit-tree / update-ref), so
the service never touches a worktree and works against bare and non-bare
repositories alike.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field

# Promotion credentials are kept as refs inside the repository itself, so they
# survive service restarts even when queue-state persistence is disabled. The
# trailing slash matters: startup cleanup removes "refs/merge-queue/" (active
# candidate refs) and must never touch "refs/merge-queue-promoted/".
CREDENTIAL_PREFIX = "refs/merge-queue-promoted/"

_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "merge-queue",
    "GIT_AUTHOR_EMAIL": "merge-queue@localhost",
    "GIT_COMMITTER_NAME": "merge-queue",
    "GIT_COMMITTER_EMAIL": "merge-queue@localhost",
}

# Variables that would leak a foreign repository context into our commands.
_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


class GitError(RuntimeError):
    def __init__(self, argv: tuple[str, ...], returncode: int, stderr: str):
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(argv)} failed ({returncode}): {stderr.strip()}")


async def _run(repo: str, *args: str, extra_env: dict[str, str] | None = None):
    env = {**os.environ, **_IDENTITY_ENV, **(extra_env or {})}
    for key in _STRIP_ENV:
        env.pop(key, None)
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", repo, *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await proc.communicate()
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def git(repo: str, *args: str, extra_env: dict[str, str] | None = None) -> str:
    """Run a git command that must succeed; return stripped stdout."""
    code, out, err = await _run(repo, *args, extra_env=extra_env)
    if code != 0:
        raise GitError(args, code, err)
    return out.strip()


async def resolve_commit(repo: str, rev: str) -> str | None:
    """Resolve a revision to a full commit SHA, or None if it is not a commit."""
    code, out, _ = await _run(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
    return out.strip() if code == 0 else None


async def is_ancestor(repo: str, old: str, new: str) -> bool:
    code, _, err = await _run(repo, "merge-base", "--is-ancestor", old, new)
    if code == 0:
        return True
    if code == 1:
        return False
    raise GitError(("merge-base", "--is-ancestor", old, new), code, err)


async def first_parent_chain(repo: str, tip: str, stop: str | None = None) -> list[str]:
    """Commits on the first-parent chain of `tip`, newest first.

    With `stop`, traversal excludes `stop` and everything before it; `stop`
    itself must be reachable from `tip` along first parents (the caller checks
    that separately so it can reject ambiguous queries).
    """
    args = ["rev-list", "--first-parent", tip]
    if stop is not None:
        args.append(f"^{stop}")
    out = await git(repo, *args)
    return [line for line in out.splitlines() if line]


async def is_first_parent_ancestor(repo: str, old: str, new: str) -> bool:
    """True when `old` is on the first-parent chain of `new`."""
    return old in set(await first_parent_chain(repo, new))


async def read_ref(repo: str, ref: str) -> str | None:
    code, out, _ = await _run(repo, "rev-parse", "--verify", "--quiet", ref)
    return out.strip() if code == 0 else None


@dataclass
class MergeResult:
    tree: str | None
    conflicts: list[str] = field(default_factory=list)


# Conflicted-file-info lines look like: "100644 <oid> <stage>\t<path>"
_CONFLICTED_FILE_RE = re.compile(r"^\d{6} [0-9a-f]{40} \d\t(.+)$", re.MULTILINE)


async def merge_tree(repo: str, base: str, sha: str) -> MergeResult:
    """Compute the merge of `sha` into `base` without touching the worktree."""
    code, out, err = await _run(repo, "merge-tree", "--write-tree", base, sha)
    if code == 0:
        return MergeResult(tree=out.splitlines()[0].strip())
    if code == 1:
        files = sorted(set(_CONFLICTED_FILE_RE.findall(out)))
        if not files:
            # Not a content conflict (e.g. "not something we can merge" for a
            # missing commit): surface stderr as the reason instead.
            reason = err.strip().splitlines()[0] if err.strip() else "merge failed"
            files = [reason]
        return MergeResult(tree=None, conflicts=files)
    raise GitError(("merge-tree", "--write-tree", base, sha), code, err)


async def commit_tree(repo: str, tree: str, parents: list[str], message: str, date_ts: float) -> str:
    """Create a commit object. The date is pinned so rebuilding an unchanged
    queue reproduces identical candidate SHAs."""
    args = ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    args += ["-m", message]
    date = f"@{int(date_ts)} +0000"
    return await git(repo, *args, extra_env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})


async def update_ref(repo: str, ref: str, new: str, old: str | None = None) -> bool:
    """Update a ref, optionally compare-and-swapping against the expected old value."""
    args = ["update-ref", ref, new] + ([old] if old else [])
    code, _, _ = await _run(repo, *args)
    return code == 0


async def _hash_object(repo: str, content: bytes) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", repo, "hash-object", "-w", "--stdin",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={k: v for k, v in os.environ.items() if k not in _STRIP_ENV},
    )
    out, err = await proc.communicate(content)
    if proc.returncode != 0:
        raise GitError(("hash-object", "-w", "--stdin"), proc.returncode, err.decode("utf-8", "replace"))
    return out.decode().strip()


async def promote_with_credential(
    repo: str,
    main_ref: str,
    candidate: str,
    expected_main: str,
    credential_ref: str,
    credential: dict,
) -> str:
    """Advance `main_ref` to `candidate` and record a credential, atomically.

    Both ref updates go through one `git update-ref --stdin` transaction:
    either main advances *and* the credential ref is written, or neither
    happens. Returns one of:

    - ``"promoted"``: main advanced and the credential was recorded.
    - ``"main_moved"``: the compare-and-swap lost because main is no longer
      `expected_main` (an external push, possibly to the very same candidate).
      Nothing was written, so this report earns no credential.
    - ``"credential_failed"``: main still is `expected_main`, so the failure
      came from writing the credential (e.g. a broken ref file). Main was not
      advanced; CI can resend the passing result after the store recovers.
    """
    blob = await _hash_object(repo, json.dumps(credential, sort_keys=True).encode())
    script = (
        "start\n"
        f"update {main_ref} {candidate} {expected_main}\n"
        f"update {credential_ref} {blob}\n"
        "prepare\n"
        "commit\n"
    )
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", repo, "update-ref", "--stdin",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={k: v for k, v in os.environ.items() if k not in _STRIP_ENV},
    )
    await proc.communicate(script.encode())
    if proc.returncode == 0:
        return "promoted"
    current = await read_ref(repo, main_ref)
    return "main_moved" if current != expected_main else "credential_failed"


async def read_credentials(repo: str, prefix: str = CREDENTIAL_PREFIX) -> dict[str, dict]:
    """Map credential ref name -> decoded JSON payload."""
    result: dict[str, dict] = {}
    for ref in await list_refs(repo, prefix):
        code, out, _ = await _run(repo, "cat-file", "-p", ref)
        if code != 0:
            continue
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            result[ref] = payload
    return result


async def delete_ref(repo: str, ref: str) -> None:
    await _run(repo, "update-ref", "-d", ref)


async def list_refs(repo: str, prefix: str) -> list[str]:
    out = await git(repo, "for-each-ref", "--format=%(refname)", prefix)
    return [line for line in out.splitlines() if line]

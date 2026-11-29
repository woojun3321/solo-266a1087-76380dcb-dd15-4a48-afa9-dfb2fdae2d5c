"""Release audit: which commits between two releases came from the queue."""
import json
from pathlib import Path

import pytest

from conftest import commit_on_branch, enqueue, report, run_git


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def release_query(client, old_sha, new_sha):
    return client.post("/releases/commits", json={"old_sha": old_sha, "new_sha": new_sha})


def first_parent(repo, tip):
    return run_git(repo, "rev-list", "--first-parent", tip).splitlines()


def merge_side_branch(repo, branch, changes):
    """Create `branch`, commit on it, merge it into main with a merge commit;
    return (side_commit, merge_commit)."""
    run_git(repo, "checkout", "-q", "-b", branch, "main")
    for name, content in changes.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", branch)
    side = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
    return side, run_git(repo, "rev-parse", "HEAD")


def push_direct_commit(repo, changes, message="direct push"):
    """Advance main outside the queue."""
    for name, content in changes.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", message)
    return run_git(repo, "rev-parse", "HEAD")


def credential_refs(repo):
    out = run_git(repo, "for-each-ref", "--format=%(refname)", "refs/merge-queue-promoted/")
    return [line for line in out.splitlines() if line]


def credential_payload(repo, ref):
    return json.loads(run_git(repo, "cat-file", "-p", ref))


# --------------------------------------------------------------------------- #
# basic range semantics
# --------------------------------------------------------------------------- #


def test_release_range_lists_queue_promotions_oldest_first(client, repo):
    start = run_git(repo, "rev-parse", "main")
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item_a = enqueue(client, sha_a)
    report(client, item_a, True)  # candidate A lands on main

    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_b = enqueue(client, sha_b)
    report(client, item_b, True)  # candidate B, chained on top of A's candidate

    response = release_query(client, start, item_b["candidate"])
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["main"] == item_b["candidate"]
    assert body["old_sha"] == start
    assert body["new_sha"] == item_b["candidate"]
    assert [c["sha"] for c in body["commits"]] == [
        item_a["candidate"],
        item_b["candidate"],
    ]
    assert body["commits"][0]["credential"] == {"item_id": item_a["id"], "commit_sha": sha_a}
    assert body["commits"][1]["credential"] == {"item_id": item_b["id"], "commit_sha": sha_b}


def test_release_range_older_bound_is_exclusive(client, repo):
    start = run_git(repo, "rev-parse", "main")
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item_a = enqueue(client, sha_a)
    report(client, item_a, True)
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_b = enqueue(client, sha_b)
    report(client, item_b, True)

    # From A's candidate (exclusive) to B's candidate: only B.
    body = release_query(client, item_a["candidate"], item_b["candidate"]).json()
    assert [c["sha"] for c in body["commits"]] == [item_b["candidate"]]

    # An empty range is valid and returns nothing.
    body = release_query(client, item_a["candidate"], item_a["candidate"]).json()
    assert body["commits"] == []


def test_release_range_uses_first_parent_chain_only(client, repo):
    """A side-branch commit reachable from `new` but not on its first-parent
    chain must not appear; the merge commit itself does."""
    start = run_git(repo, "rev-parse", "main")
    side, merge = merge_side_branch(repo, "topic", {"topic.txt": "T\n"})

    body = release_query(client, start, merge).json()
    shas = [c["sha"] for c in body["commits"]]
    assert shas == [merge]
    assert side not in shas
    # The direct push was not queue-promoted.
    assert body["commits"][0]["credential"] is None


def test_release_range_annotates_only_queue_promotions(client, repo):
    start = run_git(repo, "rev-parse", "main")
    direct = push_direct_commit(repo, {"hotfix.txt": "H\n"})

    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item_a = enqueue(client, sha_a)  # built on the direct push
    report(client, item_a, True)

    body = release_query(client, start, item_a["candidate"]).json()
    assert [(c["sha"], c["credential"]) for c in body["commits"]] == [
        (direct, None),
        (item_a["candidate"], {"item_id": item_a["id"], "commit_sha": sha_a}),
    ]


# --------------------------------------------------------------------------- #
# range validation
# --------------------------------------------------------------------------- #


def test_release_range_rejects_shas_not_on_main(client, repo):
    start = run_git(repo, "rev-parse", "main")
    side, merge = merge_side_branch(repo, "topic", {"topic.txt": "T\n"})

    # `side` is an ancestor of main but not on its first-parent chain.
    assert release_query(client, start, side).status_code == 400

    # A commit that is not an ancestor of main at all.
    orphan = commit_on_branch(repo, "orphan", {"orphan.txt": "O\n"})
    assert release_query(client, start, orphan).status_code == 400

    # `merge` itself is on the first-parent chain, so it is accepted.
    assert release_query(client, start, merge).status_code == 200


def test_release_range_rejects_unknown_sha(client, repo):
    start = run_git(repo, "rev-parse", "main")
    assert release_query(client, start, "deadbeef" * 5).status_code == 404


def test_release_range_rejects_reversed_order(client, repo):
    start = run_git(repo, "rev-parse", "main")
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item_a = enqueue(client, sha_a)
    report(client, item_a, True)

    assert release_query(client, item_a["candidate"], start).status_code == 400


def test_release_range_anchored_to_main_at_query_start(client, repo):
    """A SHA that only appears on main *after* the query snapshot is
    irrelevant; validation uses the main read when the query begins."""
    start = run_git(repo, "rev-parse", "main")
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item_a = enqueue(client, sha_a)
    report(client, item_a, True)
    assert release_query(client, start, item_a["candidate"]).status_code == 200

    # A commit that is not on main is rejected even though it is a valid
    # commit in the repository.
    loose = commit_on_branch(repo, "loose", {"loose.txt": "L\n"})
    assert release_query(client, start, loose).status_code != 200


# --------------------------------------------------------------------------- #
# credential durability and failure semantics
# --------------------------------------------------------------------------- #


def test_credentials_survive_restart_without_state_persistence(repo):
    from fastapi.testclient import TestClient

    from app.main import create_app

    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    start = run_git(repo, "rev-parse", "main")

    # state_path="" disables JSON persistence; credentials must still survive
    # because they live in the repository's refs.
    with TestClient(create_app(repo=str(repo), state_path="", wait_seconds=0)) as c1:
        item = enqueue(c1, sha_a)
        report(c1, item, True)
        candidate = item["candidate"]

    assert credential_refs(repo) == [f"refs/merge-queue-promoted/{candidate}"]

    with TestClient(create_app(repo=str(repo), state_path="", wait_seconds=0)) as c2:
        body = release_query(c2, start, candidate).json()
        assert body["commits"][0]["sha"] == candidate
        assert body["commits"][0]["credential"] == {
            "item_id": item["id"],
            "commit_sha": sha_a,
        }


def test_old_candidate_cleanup_does_not_remove_credentials(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha_a)
    report(client, item, True)
    # active candidate refs are gone, credential refs remain
    assert run_git(repo, "for-each-ref", "--format=%(refname)", "refs/merge-queue/") == ""
    assert credential_refs(repo) == [f"refs/merge-queue-promoted/{item['candidate']}"]


def test_lost_cas_race_leaves_no_credential(client, repo, monkeypatch):
    """If the queue loses the compare-and-swap because main moved externally,
    the callback must not leave a promotion credential — even if the external
    actor moved main to the very same candidate."""
    from app import gitops

    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha_a)
    mq = client.app.state.mq

    real = gitops.promote_with_credential

    async def race(repo_, main_ref, candidate, expected_main, credential_ref, credential):
        # External actor lands the exact same candidate before our transaction.
        run_git(repo, "update-ref", main_ref, candidate, expected_main)
        return await real(repo_, main_ref, candidate, expected_main, credential_ref, credential)

    monkeypatch.setattr(gitops, "promote_with_credential", race)

    result = report(client, item, True)
    assert result["promoted"] == []
    assert run_git(repo, "rev-parse", "main") == item["candidate"]
    assert credential_refs(repo) == []

    # And the audit reports the commit as not queue-promoted.
    body = release_query(client, item["base"], item["candidate"]).json()
    assert body["commits"] == [
        {"sha": item["candidate"], "credential": None, "item_id": None, "commit_sha": None}
    ]


def test_credential_write_failure_blocks_promotion_and_retry_succeeds(client, repo, monkeypatch):
    """If the credential cannot be written, main must not advance; resending
    the passing result after the store recovers promotes the candidate."""
    from app import gitops

    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha_a)
    base = item["base"]

    real = gitops.promote_with_credential

    async def failing(repo_, main_ref, candidate, expected_main, credential_ref, credential):
        # Force the atomic transaction's credential half to fail; the real
        # implementation reports that main was left untouched.
        lock_dir = repo / ".git" / (credential_ref + ".lock")
        lock_dir.parent.mkdir(parents=True, exist_ok=True)
        lock_dir.mkdir()
        try:
            return await real(repo_, main_ref, candidate, expected_main, credential_ref, credential)
        finally:
            lock_dir.rmdir()

    monkeypatch.setattr(gitops, "promote_with_credential", failing)
    result = report(client, item, True)
    assert result["promoted"] == []
    assert run_git(repo, "rev-parse", "main") == base
    assert "promotion_error" in result
    assert credential_refs(repo) == []
    # the item remains active and reachable for a retry
    items = client.get("/queue").json()["items"]
    assert [i["id"] for i in items] == [item["id"]]

    monkeypatch.setattr(gitops, "promote_with_credential", real)
    result = report(client, item, True)
    assert result["promoted"] == [item["id"]]
    assert run_git(repo, "rev-parse", "main") == item["candidate"]
    assert credential_refs(repo) == [f"refs/merge-queue-promoted/{item['candidate']}"]


def test_credential_write_failure_is_atomic_against_main(client, repo):
    """A broken credential ref really aborts git's ref transaction: main does
    not move and no credential is written. Then repair and retry."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha_a)
    base = item["base"]

    # A directory at the credential lock path makes git unable to lock it.
    lock_path = repo / ".git" / "refs" / "merge-queue-promoted" / (item["candidate"] + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.mkdir()

    result = report(client, item, True)
    assert result["promoted"] == []
    assert run_git(repo, "rev-parse", "main") == base
    assert "promotion_error" in result
    assert credential_refs(repo) == []

    lock_path.rmdir()
    result = report(client, item, True)
    assert result["promoted"] == [item["id"]]
    assert run_git(repo, "rev-parse", "main") == item["candidate"]
    assert credential_refs(repo) == [f"refs/merge-queue-promoted/{item['candidate']}"]

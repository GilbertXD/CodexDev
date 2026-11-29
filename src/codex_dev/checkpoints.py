"""Framework-managed fine-grained checkpoint ledger and rollback tracking."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .state import atomic_write_json, read_json, utc_now


CHECKPOINTS_FILENAME = "checkpoints.json"


def load_checkpoints(task_dir: Path) -> list[dict[str, Any]]:
    raw = read_json(task_dir / CHECKPOINTS_FILENAME, default=[])
    return raw if isinstance(raw, list) else []


def save_checkpoints(task_dir: Path, checkpoints: list[dict[str, Any]]) -> None:
    atomic_write_json(task_dir / CHECKPOINTS_FILENAME, checkpoints)


def next_checkpoint_id(checkpoints: list[dict[str, Any]]) -> str:
    return f"cp-{len(checkpoints) + 1:03d}"


def append_checkpoint(
    task_dir: Path,
    *,
    commit_sha: str,
    parent_sha: str,
    stage: str,
    execution_mode: str,
    plan_version: int,
    plan_sha256: str | None,
    round_num: int,
    attempt: int,
    summary: str,
    files_changed: list[str],
    verification_status: str = "unverified",
    review_status: str = "pending",
    checkpoint_id: str | None = None,
) -> dict[str, Any]:
    """Append a checkpoint entry to checkpoints.json and return the persisted record."""
    checkpoints = load_checkpoints(task_dir)
    cp_id = checkpoint_id or next_checkpoint_id(checkpoints)
    entry: dict[str, Any] = {
        "checkpoint_id": cp_id,
        "commit_sha": commit_sha,
        "parent_sha": parent_sha,
        "stage": stage,
        "execution_mode": execution_mode,
        "plan_version": int(plan_version),
        "plan_sha256": plan_sha256,
        "round": int(round_num),
        "attempt": int(attempt),
        "summary": summary.strip(),
        "files_changed": list(files_changed),
        "verification_status": verification_status,
        "review_status": review_status,
        "status": "active",
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    checkpoints.append(entry)
    save_checkpoints(task_dir, checkpoints)
    return entry


def get_latest_active_checkpoint(
    checkpoints: list[dict[str, Any]],
    *,
    stages: set[str] | None = None,
) -> dict[str, Any] | None:
    for cp in reversed(checkpoints):
        if cp.get("status") != "active":
            continue
        if stages is not None and cp.get("stage") not in stages:
            continue
        return cp
    return None


def update_checkpoint_verification(
    task_dir: Path,
    *,
    verification_status: str,
    checkpoint_id: str | None = None,
    commit_sha: str | None = None,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Record verification outcome on the target (or latest active) checkpoint without rewriting Git history."""
    checkpoints = load_checkpoints(task_dir)
    target: dict[str, Any] | None = None
    for cp in reversed(checkpoints):
        if cp.get("status") != "active":
            continue
        if checkpoint_id and cp.get("checkpoint_id") == checkpoint_id:
            target = cp
            break
        if commit_sha and cp.get("commit_sha") == commit_sha:
            target = cp
            break
    if target is None and not checkpoint_id and not commit_sha:
        target = get_latest_active_checkpoint(checkpoints)

    if target is None:
        return None
    target["verification_status"] = verification_status
    target["verified_at"] = utc_now()
    target["updated_at"] = utc_now()
    if summary is not None:
        target["verification_meta"] = summary
    save_checkpoints(task_dir, checkpoints)
    return target


def update_checkpoint_review(
    task_dir: Path,
    *,
    review_status: str,
    checkpoint_id: str | None = None,
    commit_sha: str | None = None,
    review_summary: str | None = None,
) -> dict[str, Any] | None:
    """Record review verdict on the target (or latest active) checkpoint."""
    checkpoints = load_checkpoints(task_dir)
    target: dict[str, Any] | None = None
    for cp in reversed(checkpoints):
        if cp.get("status") != "active":
            continue
        if checkpoint_id and cp.get("checkpoint_id") == checkpoint_id:
            target = cp
            break
        if commit_sha and cp.get("commit_sha") == commit_sha:
            target = cp
            break
    if target is None and not checkpoint_id and not commit_sha:
        target = get_latest_active_checkpoint(checkpoints)

    if target is None:
        return None
    target["review_status"] = review_status
    target["reviewed_at"] = utc_now()
    target["updated_at"] = utc_now()
    if review_summary:
        target["review_summary"] = review_summary.strip()[:300]
    save_checkpoints(task_dir, checkpoints)
    return target


def resolve_checkpoint_ref(
    task_dir: Path,
    base_commit: str,
    ref: str,
) -> tuple[str, str | None]:
    """Resolve 'base', a checkpoint ID ('cp-001'), or a commit SHA to (commit_sha, checkpoint_id | None)."""
    token = ref.strip()
    if not token:
        raise ValueError("Checkpoint reference must not be empty.")
    if token.lower() == "base":
        return (base_commit, None)

    checkpoints = load_checkpoints(task_dir)
    for cp in reversed(checkpoints):
        if cp.get("checkpoint_id") == token:
            return (str(cp["commit_sha"]), str(cp["checkpoint_id"]))
    for cp in reversed(checkpoints):
        sha = str(cp.get("commit_sha") or "")
        if sha and (sha == token or sha.startswith(token)):
            return (sha, str(cp.get("checkpoint_id")))
    return (token, None)


def mark_checkpoints_rolled_back(
    task_dir: Path,
    *,
    target_sha: str,
    target_checkpoint_id: str | None,
    reason: str,
) -> list[str]:
    """Mark checkpoints created after the rollback target as rolled_back."""
    checkpoints = load_checkpoints(task_dir)
    rolled_back_ids: list[str] = []
    target_idx: int | None = None

    for idx, cp in enumerate(checkpoints):
        if target_checkpoint_id and cp.get("checkpoint_id") == target_checkpoint_id:
            target_idx = idx
        elif not target_checkpoint_id and cp.get("commit_sha") == target_sha:
            target_idx = idx

    now = utc_now()
    for idx, cp in enumerate(checkpoints):
        if cp.get("status") != "active":
            continue
        should_mark = (target_idx is None) or (idx > target_idx)
        if should_mark:
            cp["status"] = "rolled_back"
            cp["rolled_back_at"] = now
            cp["rollback_reason"] = reason.strip()[:400]
            cp["updated_at"] = now
            rolled_back_ids.append(str(cp["checkpoint_id"]))

    save_checkpoints(task_dir, checkpoints)
    return rolled_back_ids


def summarize_checkpoints(checkpoints: list[dict[str, Any]]) -> dict[str, Any]:
    """Return compact checkpoint summary suitable for embedding in state.json."""
    active = [cp for cp in checkpoints if cp.get("status") == "active"]
    rolled_back = [cp for cp in checkpoints if cp.get("status") == "rolled_back"]
    verified = [cp for cp in active if cp.get("verification_status") == "passed"]
    latest = active[-1] if active else None

    last_reviewed_sha: str | None = None
    last_reviewed_cp_id: str | None = None
    for cp in reversed(active):
        if cp.get("review_status") in {"approved", "changes_requested"}:
            last_reviewed_sha = str(cp.get("commit_sha") or "") or None
            last_reviewed_cp_id = str(cp.get("checkpoint_id") or "") or None
            break

    return {
        "total": len(checkpoints),
        "active_count": len(active),
        "rolled_back_count": len(rolled_back),
        "verified_count": len(verified),
        "latest_checkpoint_id": latest.get("checkpoint_id") if latest else None,
        "latest_commit_sha": latest.get("commit_sha") if latest else None,
        "latest_stage": latest.get("stage") if latest else None,
        "latest_plan_version": latest.get("plan_version") if latest else None,
        "latest_verification_status": latest.get("verification_status") if latest else None,
        "latest_review_status": latest.get("review_status") if latest else None,
        "last_reviewed_checkpoint_id": last_reviewed_cp_id,
        "last_reviewed_commit_sha": last_reviewed_sha,
    }

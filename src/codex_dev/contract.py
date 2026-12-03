"""Immutable PLAN.md contract management and integrity verification."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .state import atomic_write_json, atomic_write_text, read_json, utc_now


class ContractViolationError(RuntimeError):
    """Raised when the immutable PLAN.md contract has been altered or corrupted."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_target_path(raw: str) -> str:
    """Strip only relative './' prefixes and leading '/', preserving dotfiles like .gitignore."""
    tok = raw.strip()
    while tok.startswith("./"):
        tok = tok[2:]
    tok = tok.lstrip("/")
    return tok


def _normalize_scope_pattern(raw: str) -> str:
    """Normalize a scope path or glob pattern while preserving trailing '/' directory markers."""
    tok = raw.strip().strip("`'\"")
    while tok.startswith("./"):
        tok = tok[2:]
    tok = tok.lstrip("/")
    return tok


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _parse_bullet_scope_meta(meta_text: str) -> dict[str, Any]:
    """Parse `[id=core; paths=core/,test_core.py; depends_on=shared; always_run=true]` bullet metadata."""
    out: dict[str, Any] = {}
    for segment in meta_text.split(";"):
        part = segment.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if key in {"id", "name"} and val:
            out["id"] = val
        elif key == "kind" and val:
            out["kind"] = val
        elif key in {"paths", "path", "scope", "scopes"}:
            out["paths"] = [
                _normalize_scope_pattern(p)
                for p in re.split(r"[,]", val)
                if _normalize_scope_pattern(p)
            ]
        elif key in {"depends_on", "depends", "deps"}:
            out["depends_on"] = [d.strip() for d in re.split(r"[,]", val) if d.strip()]
        elif key in {"always_run", "always"}:
            out["always_run"] = _parse_bool_flag(val)
    return out


def _parse_verification_section(
    sections: dict[str, list[str]],
) -> tuple[list[str], list[dict[str, Any]], list[str], str | None]:
    """Parse `## Verification Commands` supporting plain bullets, annotated bullets, and fenced JSON specs."""
    verify_keys = ("verification", "verify", "test command", "验证命令", "测试命令")
    verify_commands: list[str] = []
    verify_specs: list[dict[str, Any]] = []
    global_paths: list[str] = []
    parse_error: str | None = None
    seen_commands: set[str] = set()
    used_ids: set[str] = set()

    def _unique_id(candidate: str | None, idx: int) -> str:
        base = (candidate or "").strip() or f"check-{idx}"
        if base not in used_ids:
            used_ids.add(base)
            return base
        n = 2
        while f"{base}-{n}" in used_ids:
            n += 1
        uid = f"{base}-{n}"
        used_ids.add(uid)
        return uid

    def _add_spec(
        cmd: str,
        *,
        spec_id: str | None = None,
        kind: str = "custom",
        paths: list[str] | None = None,
        depends_on: list[str] | None = None,
        always_run: bool = False,
        scope_declared: bool = False,
    ) -> None:
        cleaned = cmd.strip()
        if not cleaned or cleaned in seen_commands:
            return
        seen_commands.add(cleaned)
        verify_commands.append(cleaned)
        uid = _unique_id(spec_id, len(verify_specs) + 1)
        norm_paths = list(dict.fromkeys(_normalize_scope_pattern(p) for p in (paths or []) if _normalize_scope_pattern(p)))
        norm_deps = list(dict.fromkeys(str(d).strip() for d in (depends_on or []) if str(d).strip()))
        verify_specs.append(
            {
                "id": uid,
                "name": uid,
                "command": cleaned,
                "kind": (kind or "custom").strip() or "custom",
                "paths": norm_paths,
                "depends_on": norm_deps,
                "always_run": bool(always_run),
                "scope_declared": bool(scope_declared),
            }
        )

    for heading, lines in sections.items():
        if not any(k in heading for k in verify_keys):
            continue
        in_fence = False
        fence_lang = ""
        fence_buf: list[str] = []
        for raw in lines:
            s = raw.strip()
            if s.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_lang = s[3:].strip().lower()
                    fence_buf = []
                else:
                    in_fence = False
                    if fence_lang in {"json", "jsonc"}:
                        block_text = "\n".join(fence_buf).strip()
                        if block_text:
                            try:
                                parsed_block = json.loads(block_text)
                            except json.JSONDecodeError as exc:
                                parse_error = f"Invalid JSON in Verification Commands block: {exc}"
                            else:
                                raw_checks: list[Any] = []
                                if isinstance(parsed_block, dict):
                                    raw_gp = parsed_block.get("global_paths") or []
                                    if isinstance(raw_gp, list):
                                        for gp in raw_gp:
                                            if isinstance(gp, str):
                                                np = _normalize_scope_pattern(gp)
                                                if np and np not in global_paths:
                                                    global_paths.append(np)
                                    if isinstance(parsed_block.get("checks"), list):
                                        raw_checks = parsed_block["checks"]
                                    else:
                                        parse_error = "JSON Verification Commands object must include a 'checks' array."
                                elif isinstance(parsed_block, list):
                                    raw_checks = parsed_block
                                else:
                                    parse_error = "JSON Verification Commands block must be an object or array."

                                for item in raw_checks:
                                    if not isinstance(item, dict):
                                        parse_error = "Each item in JSON Verification Commands 'checks' must be an object."
                                        continue
                                    cmd_val = str(item.get("command") or "").strip()
                                    if not cmd_val:
                                        parse_error = "Verification check entry missing non-empty 'command'."
                                        continue
                                    raw_paths = item.get("paths")
                                    raw_deps = item.get("depends_on")
                                    has_paths = isinstance(raw_paths, list) and len(raw_paths) > 0
                                    has_deps = isinstance(raw_deps, list) and len(raw_deps) > 0
                                    always_flag = _parse_bool_flag(item.get("always_run", False))
                                    declared = has_paths or has_deps or always_flag
                                    _add_spec(
                                        cmd_val,
                                        spec_id=str(item.get("id") or item.get("name") or "").strip() or None,
                                        kind=str(item.get("kind") or "custom"),
                                        paths=[str(p) for p in raw_paths] if isinstance(raw_paths, list) else [],
                                        depends_on=[str(d) for d in raw_deps] if isinstance(raw_deps, list) else [],
                                        always_run=always_flag,
                                        scope_declared=declared,
                                    )
                    fence_lang = ""
                    fence_buf = []
                continue

            if in_fence:
                fence_buf.append(raw)
                continue

            bm = re.match(r"^(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?(.+)$", s)
            if not bm:
                continue
            item_text = bm.group(1).strip()
            if not item_text:
                continue

            # Optional global paths bullet: `- global_paths: `pyproject.toml`, `shared/``
            gp_match = re.match(r"^(?:global[_\s-]*paths)\s*:\s*(.+)$", item_text, re.IGNORECASE)
            if gp_match:
                gp_rest = gp_match.group(1)
                bt_gp = re.findall(r"`([^`]+)`", gp_rest)
                tokens = bt_gp if bt_gp else [t.strip() for t in gp_rest.split(",")]
                for tok in tokens:
                    np = _normalize_scope_pattern(tok)
                    if np and np not in global_paths:
                        global_paths.append(np)
                continue

            bt = re.findall(r"`([^`]+)`", item_text)
            if bt:
                cmd_str = bt[0].strip()
                # Check for trailing bracket metadata `[id=...; paths=...; depends_on=...; always_run=true]`
                after_cmd = item_text[item_text.find(f"`{bt[0]}`") + len(bt[0]) + 2 :].strip()
                meta_match = re.search(r"\[([^\]]+)\]", after_cmd)
                if meta_match:
                    meta = _parse_bullet_scope_meta(meta_match.group(1))
                    declared = bool(meta.get("paths") or meta.get("depends_on") or meta.get("always_run"))
                    _add_spec(
                        cmd_str,
                        spec_id=meta.get("id"),
                        kind=str(meta.get("kind") or "custom"),
                        paths=meta.get("paths") or [],
                        depends_on=meta.get("depends_on") or [],
                        always_run=bool(meta.get("always_run", False)),
                        scope_declared=declared,
                    )
                else:
                    _add_spec(cmd_str, scope_declared=False)
            else:
                _add_spec(item_text, scope_declared=False)

    return verify_commands, verify_specs, global_paths, parse_error


def parse_plan_markdown(plan_text: str) -> dict[str, Any]:
    """Extract structured sections (acceptance criteria, target files, verify commands) from PLAN.md."""
    sections: dict[str, list[str]] = {}
    current_heading = "overview"
    sections[current_heading] = []

    for line in plan_text.splitlines():
        m = re.match(r"^#{1,3}\s+(.+?)\s*$", line)
        if m:
            current_heading = m.group(1).strip().lower()
            sections.setdefault(current_heading, [])
        else:
            sections.setdefault(current_heading, []).append(line)

    def collect_bullets(keys: tuple[str, ...]) -> list[str]:
        items: list[str] = []
        for heading, lines in sections.items():
            if any(k in heading for k in keys):
                for raw in lines:
                    s = raw.strip()
                    bm = re.match(r"^(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?(.+)$", s)
                    if bm:
                        val = bm.group(1).strip()
                        if val:
                            items.append(val)
        return items

    acceptance_criteria = collect_bullets(
        ("acceptance", "criteria", "验收", "完成标准", "definition of done")
    )
    target_files_raw = collect_bullets(
        ("target file", "file scope", "files", "修改范围", "文件契约", "涉及文件")
    )
    # Extract backticked file paths or leading path tokens
    target_files: list[str] = []
    for item in target_files_raw:
        bt = re.findall(r"`([^`]+)`", item)
        if bt:
            for token in bt:
                tok = normalize_target_path(token)
                if tok and " " not in tok:
                    target_files.append(tok)
        else:
            tok = normalize_target_path(item.split()[0].strip("`'\""))
            if "/" in tok or "." in tok:
                target_files.append(tok)

    verify_commands, verify_specs, verify_global_paths, verify_specs_error = _parse_verification_section(sections)

    builder_checks_raw = collect_bullets(
        ("builder check", "sandbox check", "offline check", "沙箱检查", "构建检查")
    )
    builder_checks: list[str] = []
    for item in builder_checks_raw:
        bt = re.findall(r"`([^`]+)`", item)
        if bt:
            builder_checks.append(bt[0].strip())
        elif item:
            builder_checks.append(item)

    prepare_cmds_raw = collect_bullets(
        ("prepare", "dependency prep", "预处理", "依赖准备")
    )
    prepare_commands: list[str] = []
    for item in prepare_cmds_raw:
        bt = re.findall(r"`([^`]+)`", item)
        if bt:
            prepare_commands.append(bt[0].strip())
        elif item:
            prepare_commands.append(item)

    environment_requirements: list[str] = []
    for heading, lines in sections.items():
        if any(p in heading for p in ("prepare", "预处理", "依赖准备")):
            continue
        if any(k in heading for k in ("environment requirement", "environment", "环境要求", "环境与依赖")):
            for raw in lines:
                s = raw.strip()
                bm = re.match(r"^(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?(.+)$", s)
                if bm:
                    val = bm.group(1).strip()
                    if val:
                        environment_requirements.append(val)

    out_of_scope = collect_bullets(
        ("out of scope", "non-goal", "non goal", "不在范围", "排除范围", "不包含")
    )

    return {
        "acceptance_criteria": acceptance_criteria,
        "target_files": list(dict.fromkeys(target_files)),
        "verify_commands": list(dict.fromkeys(verify_commands)),
        "verify_specs": verify_specs,
        "verify_global_paths": verify_global_paths,
        "verify_specs_error": verify_specs_error,
        "builder_checks": list(dict.fromkeys(builder_checks)),
        "prepare_commands": list(dict.fromkeys(prepare_commands)),
        "environment_requirements": list(dict.fromkeys(environment_requirements)),
        "out_of_scope": list(dict.fromkeys(out_of_scope)),
    }


def save_immutable_contract(
    task_dir: Path,
    plan_text: str,
    *,
    explicit_verify_commands: list[str] | None = None,
    explicit_builder_checks: list[str] | None = None,
    explicit_prepare_commands: list[str] | None = None,
    explicit_target_files: list[str] | None = None,
    allow_replan: bool = False,
    replan_reason: str | None = None,
    retained_checkpoint_id: str | None = None,
) -> dict[str, Any]:
    """Persist versioned PLAN.md and its cryptographic contract.json digest."""
    plan_path = task_dir / "PLAN.md"
    contract_path = task_dir / "contract.json"
    existing: dict[str, Any] = {}
    if contract_path.is_file():
        existing = read_json(contract_path) or {}
        if not allow_replan and existing.get("locked", True):
            raise ContractViolationError(
                "PLAN.md contract is immutable once saved. Pass allow_replan only via explicit Architect replan."
            )

    if existing:
        prev_version = int(existing.get("plan_version") or existing.get("version") or 1)
        # Ensure previous version is archived before advancing
        prev_plan_archive = task_dir / f"PLAN.v{prev_version}.md"
        prev_contract_archive = task_dir / f"contract.v{prev_version}.json"
        if plan_path.is_file() and not prev_plan_archive.is_file():
            atomic_write_text(prev_plan_archive, plan_path.read_text(encoding="utf-8"))
        if not prev_contract_archive.is_file():
            atomic_write_json(prev_contract_archive, existing)
        plan_version = prev_version + 1
        supersedes_version: int | None = prev_version
    else:
        plan_version = 1
        supersedes_version = None

    normalized = plan_text.rstrip() + "\n"
    parsed = parse_plan_markdown(normalized)
    verify_cmds = (
        list(explicit_verify_commands)
        if explicit_verify_commands is not None
        else parsed["verify_commands"]
    )
    verify_specs = (
        []
        if explicit_verify_commands is not None
        else parsed["verify_specs"]
    )
    verify_global_paths = (
        []
        if explicit_verify_commands is not None
        else parsed["verify_global_paths"]
    )
    verify_specs_error = (
        None
        if explicit_verify_commands is not None
        else parsed["verify_specs_error"]
    )
    builder_checks = (
        list(explicit_builder_checks)
        if explicit_builder_checks is not None
        else parsed["builder_checks"]
    )
    prepare_cmds = (
        list(explicit_prepare_commands)
        if explicit_prepare_commands is not None
        else parsed["prepare_commands"]
    )
    target_files = (
        list(dict.fromkeys(normalize_target_path(p) for p in explicit_target_files if normalize_target_path(p)))
        if explicit_target_files is not None
        else parsed["target_files"]
    )

    digest = sha256_text(normalized)
    contract = {
        "version": plan_version,
        "plan_version": plan_version,
        "supersedes_version": supersedes_version,
        "replan_reason": replan_reason.strip() if isinstance(replan_reason, str) and replan_reason.strip() else None,
        "retained_checkpoint_id": retained_checkpoint_id,
        "locked": True,
        "plan_sha256": digest,
        "acceptance_criteria": parsed["acceptance_criteria"],
        "target_files": target_files,
        "verify_commands": verify_cmds,
        "verify_specs": verify_specs,
        "verify_global_paths": verify_global_paths,
        "verify_specs_error": verify_specs_error,
        "builder_checks": builder_checks,
        "prepare_commands": prepare_cmds,
        "environment_requirements": parsed["environment_requirements"],
        "out_of_scope": parsed["out_of_scope"],
        "created_at": utc_now(),
    }

    # Persist both versioned archive and canonical current contract
    atomic_write_text(task_dir / f"PLAN.v{plan_version}.md", normalized)
    atomic_write_json(task_dir / f"contract.v{plan_version}.json", contract)
    atomic_write_text(plan_path, normalized)
    atomic_write_json(contract_path, contract)
    return contract


def load_contract(task_dir: Path, version: int | None = None) -> dict[str, Any] | None:
    """Load the latest contract.json or a specific historical contract.vN.json."""
    if version is not None:
        return read_json(task_dir / f"contract.v{int(version)}.json")
    return read_json(task_dir / "contract.json")


def list_plan_versions(task_dir: Path) -> list[dict[str, Any]]:
    """Return summary metadata of all archived PLAN/contract versions in ascending order."""
    versions: list[dict[str, Any]] = []
    if not task_dir.is_dir():
        return versions
    for path in sorted(task_dir.glob("contract.v*.json")):
        doc = read_json(path)
        if isinstance(doc, dict):
            ver = int(doc.get("plan_version") or doc.get("version") or 1)
            versions.append(
                {
                    "plan_version": ver,
                    "plan_sha256": doc.get("plan_sha256"),
                    "supersedes_version": doc.get("supersedes_version"),
                    "replan_reason": doc.get("replan_reason"),
                    "retained_checkpoint_id": doc.get("retained_checkpoint_id"),
                    "created_at": doc.get("created_at"),
                }
            )
    versions.sort(key=lambda x: int(x["plan_version"]))
    return versions


def verify_contract_integrity(task_dir: Path) -> dict[str, Any]:
    """Verify that PLAN.md has not been tampered with since contract creation."""
    plan_path = task_dir / "PLAN.md"
    contract_path = task_dir / "contract.json"
    if not plan_path.is_file() or not contract_path.is_file():
        return {
            "valid": False,
            "reason": "Missing PLAN.md or contract.json",
            "expected_sha256": None,
            "actual_sha256": None,
        }

    contract = read_json(contract_path) or {}
    expected = contract.get("plan_sha256")
    actual = sha256_text(plan_path.read_text(encoding="utf-8"))
    if not expected or actual != expected:
        return {
            "valid": False,
            "reason": "PLAN.md SHA-256 mismatch: immutable contract was modified!",
            "expected_sha256": expected,
            "actual_sha256": actual,
        }

    return {
        "valid": True,
        "reason": "Immutable PLAN.md contract hash verified.",
        "expected_sha256": expected,
        "actual_sha256": actual,
        "acceptance_criteria_count": len(contract.get("acceptance_criteria") or []),
    }

#!/usr/bin/env python3
"""Persistent compact repository sessions over read-only P7.1 ask/plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

from ai_provider_gateway import DEFAULT_PROVIDER_ID, ProviderGateway, ProviderGatewayError
from ai_repository_intelligence import (
    MAX_PRIOR_CONTEXT_CHARS,
    RepositoryIntelligenceError,
    _render_result,
    run_read_only,
)
from ai_task_runner import capture_repository_baseline


SCHEMA_VERSION = 1
SESSION_PATTERN = re.compile(r"^session-[0-9a-f]{16}$")
MAX_TURNS_IN_CONTEXT = 6
MAX_REFERENCES = 20


class SessionError(ValueError):
    """Malformed, missing, or repository-mismatched session evidence."""


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: dict[str, Any], field: str = "artifact_digest") -> str:
    payload = dict(value)
    payload.pop(field, None)
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def _git(root: Path, *args: str, optional: bool = False) -> str | None:
    result = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, check=False)
    if result.returncode != 0:
        if optional:
            return None
        raise SessionError(f"Git inspection failed: {' '.join(args)}")
    return result.stdout.strip()


def repository_identity(root: Path) -> dict[str, str | None]:
    root = root.resolve()
    canonical_root = _git(root, "rev-parse", "--show-toplevel")
    if canonical_root is None or Path(canonical_root).resolve() != root:
        raise SessionError("Session commands must run from the repository root.")
    remote = _git(root, "remote", "get-url", "origin", optional=True)
    value = {"root": str(root), "origin": remote}
    return {**value, "identity_digest": hashlib.sha256(_canonical(value).encode()).hexdigest()}


def _store(root: Path) -> Path:
    return root / ".workbench" / "sessions"


def _directory(root: Path, session_id: str) -> Path:
    if SESSION_PATTERN.fullmatch(session_id) is None:
        raise SessionError("Invalid session ID.")
    return _store(root) / session_id


def _atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(_canonical(value) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SessionError(f"Unable to load {label}.") from exc
    if not isinstance(value, dict):
        raise SessionError(f"Malformed {label}.")
    return value


def _load_turns(path: Path, session_id: str) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    turns: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise SessionError("Unable to load turn history.") from exc
    parent = None
    for number, line in enumerate(lines, 1):
        try:
            turn = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SessionError("Malformed turn history.") from exc
        expected = {
            "schema_version", "record_type", "turn_id", "session_id", "turn_number",
            "mode", "user_input", "provider_used", "repository_head", "references",
            "map_digest", "context_state", "structured_result", "readable_result",
            "parent_turn_id", "execution_performed", "artifact_digest",
        }
        if (
            not isinstance(turn, dict) or set(turn) != expected
            or turn.get("schema_version") != SCHEMA_VERSION
            or turn.get("record_type") != "repository_session_turn"
            or turn.get("session_id") != session_id
            or turn.get("turn_number") != number
            or turn.get("turn_id") != f"turn-{number:06d}"
            or turn.get("parent_turn_id") != parent
            or turn.get("mode") not in {"ask", "plan"}
            or turn.get("execution_performed") is not False
            or turn.get("artifact_digest") != _digest(turn)
        ):
            raise SessionError("Malformed or tampered turn history.")
        turns.append(turn)
        parent = turn["turn_id"]
    return turns


def load_session(root: Path, session_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    directory = _directory(root, session_id)
    session = _read_json(directory / "session.json", "session artifact")
    expected = {
        "schema_version", "record_type", "session_id", "repository", "creation_head",
        "current_head", "title", "provider_preference", "creation_map_digest",
        "turn_count", "last_successful_turn", "status", "artifact_digest",
    }
    if (
        set(session) != expected or session.get("schema_version") != SCHEMA_VERSION
        or session.get("record_type") != "repository_session"
        or session.get("session_id") != session_id
        or session.get("status") != "active"
        or session.get("artifact_digest") != _digest(session)
    ):
        raise SessionError("Malformed or tampered session artifact.")
    if session["repository"] != repository_identity(root):
        raise SessionError("Session repository identity does not match the current repository.")
    turns = _load_turns(directory / "turns.jsonl", session_id)
    expected_last = turns[-1]["turn_id"] if turns else None
    if session["turn_count"] != len(turns) or session["last_successful_turn"] != expected_last:
        raise SessionError("Session state conflicts with turn history.")
    return session, turns


def create_session(
    root: Path,
    title: str,
    provider: str | None = None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    title = title.strip()
    if not title or len(title) > 500:
        raise SessionError("Session title must contain 1-500 characters.")
    root = root.resolve()
    baseline = capture_repository_baseline(root)
    from ai_repository_intelligence import build_repository_map
    repository_map = build_repository_map(root, title)
    store = _store(root)
    if session_id is not None:
        if SESSION_PATTERN.fullmatch(session_id) is None:
            raise SessionError("Invalid reserved session ID.")
        directory = store / session_id
        try:
            directory.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise SessionError("Reserved session ID already exists.") from exc
    else:
        for _ in range(32):
            session_id = "session-" + secrets.token_hex(8)
            directory = store / session_id
            try:
                directory.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                continue
        else:
            raise SessionError("Unable to allocate a unique session ID.")
    session = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "repository_session",
        "session_id": session_id,
        "repository": repository_identity(root),
        "creation_head": baseline["head"],
        "current_head": baseline["head"],
        "title": title,
        "provider_preference": provider,
        "creation_map_digest": repository_map["map_digest"],
        "turn_count": 0,
        "last_successful_turn": None,
        "status": "active",
        "artifact_digest": "",
    }
    session["artifact_digest"] = _digest(session)
    _atomic(directory / "session.json", session)
    _atomic(directory / "summary.json", _summary(session, []))
    (directory / "turns.jsonl").touch(exist_ok=False)
    return session


def _references(mode: str, result: dict[str, Any], repository_map: dict[str, Any]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    if mode == "ask":
        for item in result["evidence"]:
            refs.append({"path": item["path"], "symbol": item["symbol"]})
    else:
        for path in result["target_files"] + result["affected_tests"]:
            refs.append({"path": path, "symbol": None})
    seen = {(item["path"], item["symbol"]) for item in refs}
    for record in repository_map["files"]:
        if record["relevance_score"] <= 0:
            continue
        symbols = record["symbols"][:3] or [{"name": None}]
        for symbol in symbols:
            key = (record["path"], symbol["name"])
            if key not in seen:
                refs.append({"path": key[0], "symbol": key[1]})
                seen.add(key)
            if len(refs) >= MAX_REFERENCES:
                return refs
    return refs[:MAX_REFERENCES]


def _summary(session: dict[str, Any], turns: list[dict[str, Any]]) -> dict[str, Any]:
    recent = turns[-MAX_TURNS_IN_CONTEXT:]
    facts: list[str] = []
    conclusions: list[str] = []
    questions: list[str] = []
    steps: list[str] = []
    references: list[dict[str, Any]] = []
    for turn in recent:
        questions.append(turn["user_input"])
        references.extend(turn["references"])
        result = turn["structured_result"]
        if turn["mode"] == "ask":
            conclusions.append(result["answer"])
            facts.extend(item["explanation"] for item in result["evidence"])
        else:
            conclusions.append(result["summary"])
            steps.extend(result["steps"])
    value = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "repository_session_summary",
        "session_id": session["session_id"],
        "objective": session["title"],
        "repository_head": session["current_head"],
        "important_facts": facts[-20:],
        "relevant_references": references[-MAX_REFERENCES:],
        "prior_conclusions": conclusions[-MAX_TURNS_IN_CONTEXT:],
        "unresolved_questions": questions[-MAX_TURNS_IN_CONTEXT:],
        "planned_next_steps": steps[-20:],
        "turn_count": len(turns),
        "artifact_digest": "",
    }
    value["artifact_digest"] = _digest(value)
    return value


def _prior_context(session: dict[str, Any], turns: list[dict[str, Any]]) -> str:
    summary = _summary(session, turns)
    text = _canonical({key: value for key, value in summary.items() if key != "artifact_digest"})
    return text[-MAX_PRIOR_CONTEXT_CHARS:]


def add_turn(
    root: Path, session_id: str, mode: str, user_input: str,
    provider: str | None = None, gateway: ProviderGateway | None = None,
) -> tuple[dict[str, Any], str]:
    session, turns = load_session(root, session_id)
    live = capture_repository_baseline(root)
    context_state = "reused" if live["head"] == session["current_head"] else "refreshed"
    selected_provider = provider or session["provider_preference"] or DEFAULT_PROVIDER_ID
    effective_mode = "ask" if mode == "resume" else mode
    result, repository_map = run_read_only(
        effective_mode, user_input, root, selected_provider, gateway,
        prior_context=_prior_context(session, turns),
    )
    turn_number = len(turns) + 1
    readable = _render_result(effective_mode, selected_provider, user_input, result, repository_map)
    turn = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "repository_session_turn",
        "turn_id": f"turn-{turn_number:06d}",
        "session_id": session_id,
        "turn_number": turn_number,
        "mode": effective_mode,
        "user_input": user_input,
        "provider_used": selected_provider,
        "repository_head": live["head"],
        "references": _references(effective_mode, result, repository_map),
        "map_digest": repository_map["map_digest"],
        "context_state": context_state,
        "structured_result": result,
        "readable_result": readable,
        "parent_turn_id": turns[-1]["turn_id"] if turns else None,
        "execution_performed": False,
        "artifact_digest": "",
    }
    turn["artifact_digest"] = _digest(turn)
    directory = _directory(root, session_id)
    with (directory / "turns.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(_canonical(turn) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    turns.append(turn)
    session.update({"current_head": live["head"], "turn_count": turn_number, "last_successful_turn": turn["turn_id"]})
    session["artifact_digest"] = _digest(session)
    _atomic(directory / "session.json", session)
    _atomic(directory / "summary.json", _summary(session, turns))
    return turn, readable


def list_sessions(root: Path) -> list[dict[str, Any]]:
    store = _store(root)
    if not store.exists():
        return []
    rows = []
    for directory in sorted(path for path in store.iterdir() if path.is_dir()):
        session, turns = load_session(root, directory.name)
        last = turns[-1] if turns else None
        rows.append({
            "session_id": session["session_id"], "title": session["title"],
            "turn_count": len(turns), "last_mode": last["mode"] if last else None,
            "last_provider": last["provider_used"] if last else session["provider_preference"],
            "last_repository_head": last["repository_head"] if last else session["creation_head"],
            "status": session["status"],
        })
    return rows


def render_create(session: dict[str, Any]) -> str:
    sid = session["session_id"]
    return "\n".join(["Repository session created", f"Session ID: {sid}", f"Title: {session['title']}", f"Repository: {session['repository']['root']}", f"Baseline HEAD: {session['creation_head']}", f"Next: ./ai session ask {sid} \"<question>\""])


def render_list(rows: list[dict[str, Any]]) -> str:
    lines = ["Linux AI Workbench repository sessions"]
    lines.extend(f"- {row['session_id']} | {row['title']} | turns={row['turn_count']} | mode={row['last_mode'] or '-'} | provider={row['last_provider'] or '-'} | HEAD={row['last_repository_head']} | {row['status']}" for row in rows)
    if not rows:
        lines.append("No sessions.")
    return "\n".join(lines)


def render_show(session: dict[str, Any], turns: list[dict[str, Any]]) -> str:
    sid = session["session_id"]
    lines = ["Repository session", f"Session ID: {sid}", f"Title: {session['title']}", f"Baseline HEAD: {session['creation_head']}", f"Current observed HEAD: {session['current_head']}", f"Status: {session['status']}", "", "Turns:"]
    for turn in turns:
        lines.append(f"- {turn['turn_id']} | {turn['mode']} | {turn['provider_used']} | HEAD={turn['repository_head']} | context={turn['context_state']} | {turn['user_input']}")
    if turns:
        lines.extend(["", "Latest references:"])
        lines.extend(f"- {item['path']}" + (f":{item['symbol']}" if item["symbol"] else "") for item in turns[-1]["references"])
    lines.extend(["", f"Ask: ./ai session ask {sid} \"<question>\"", f"Plan: ./ai session plan {sid} \"<goal>\"", f"Resume: ./ai session resume {sid} \"<new turn>\""])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("create", "list", "show", "ask", "plan", "resume"))
    parser.add_argument("session_or_title", nargs="?")
    parser.add_argument("text", nargs="?")
    parser.add_argument("--provider")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_intermixed_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "create":
            if args.session_or_title is None or args.text is not None:
                raise SessionError("create requires exactly one title.")
            value = create_session(root, args.session_or_title, args.provider)
            print(_canonical(value) if args.json else render_create(value))
        elif args.command == "list":
            if args.session_or_title is not None or args.text is not None:
                raise SessionError("list accepts no positional arguments.")
            value = list_sessions(root)
            print(_canonical(value) if args.json else render_list(value))
        elif args.command == "show":
            if args.session_or_title is None or args.text is not None:
                raise SessionError("show requires one session ID.")
            session, turns = load_session(root, args.session_or_title)
            value = {"session": session, "turns": turns}
            print(_canonical(value) if args.json else render_show(session, turns))
        else:
            if args.session_or_title is None or args.text is None:
                raise SessionError(f"{args.command} requires a session ID and input.")
            text = sys.stdin.read().strip() if args.text == "-" else args.text
            turn, readable = add_turn(root, args.session_or_title, args.command, text, args.provider)
            prefix = f"Session: {turn['session_id']}\nTurn: {turn['turn_id']}\nContext: {turn['context_state']}\n"
            print(_canonical(turn) if args.json else prefix + readable)
        return 0
    except (SessionError, RepositoryIntelligenceError, ProviderGatewayError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Sync all forked GitHub repositories against their upstream parent branches."""

from __future__ import annotations

import html
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GITHUB_API = "https://api.github.com"
STATE_PATH = Path(__file__).resolve().parent.parent / "sync_state.json"
KEEPALIVE_DAYS = 25

GRAPHQL_QUERY = """
query($cursor: String) {
  viewer {
    repositories(first: 100, after: $cursor, isFork: true, ownerAffiliations: OWNER) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        nameWithOwner
        isPrivate
        isArchived
        defaultBranchRef {
          name
          target {
            oid
          }
        }
        parent {
          nameWithOwner
          defaultBranchRef {
            name
            target {
              oid
            }
          }
        }
      }
    }
  }
}
"""


def gh_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "fork-auto-sync")
    if data is not None:
        req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"message": raw[:300]}
        return exc.code, body


def fetch_all_forks(token: str) -> list[dict[str, Any]]:
    forks: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        status, body = gh_request(
            "POST",
            f"{GITHUB_API}/graphql",
            token,
            {"query": GRAPHQL_QUERY, "variables": {"cursor": cursor}},
        )
        if status != 200 or "errors" in body:
            raise RuntimeError(f"GitHub GraphQL error ({status}): {body}")
        conn = body["data"]["viewer"]["repositories"]
        forks.extend(conn["nodes"])
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
    return forks


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    else:
        data = {}
    data.setdefault("conflicts", {})
    data.setdefault("errors", {})
    data.setdefault("actions_disabled_forks", [])
    data.setdefault("last_keepalive", "")
    return data


def disable_fork_actions(token: str, full_name: str, log_name: str) -> bool:
    status, body = gh_request(
        "PUT",
        f"{GITHUB_API}/repos/{full_name}/actions/permissions",
        token,
        {"enabled": False},
    )
    if status in (200, 204):
        print(f"ACTIONS_DISABLED {log_name}")
        return True
    msg = str(body.get("message", f"HTTP {status}"))[:160]
    print(f"ACTIONS_DISABLE_ERROR {log_name}: HTTP {status} - {msg}")
    return False


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def send_telegram(bot_token: str, chat_id: str, text: str) -> None:
    if not bot_token or not chat_id:
        print("Telegram non configurato: salto invio notifica.")
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status != 200:
                print(f"Telegram HTTP {resp.status}")
    except Exception as exc:
        print(f"Errore invio Telegram: {exc}")


def format_notification(
    updated: list[dict[str, str]],
    new_conflicts: list[dict[str, str]],
    resolved_conflicts: list[str],
    new_errors: list[dict[str, str]],
) -> str:
    lines: list[str] = ["🔄 <b>Auto-Sync Fork GitHub</b>"]
    if updated:
        lines.append(f"\n✅ <b>Aggiornate ({len(updated)}):</b>")
        for item in updated:
            repo = html.escape(item["repo"])
            parent = html.escape(item["parent"])
            branch = html.escape(item["branch"])
            merge_type = html.escape(item["merge_type"])
            lines.append(
                f"• <a href=\"https://github.com/{repo}\">{repo}</a> "
                f"(<code>{branch}</code> ← <code>{parent}</code>, {merge_type})"
            )
    if new_conflicts:
        lines.append(f"\n⚠️ <b>Conflitti rilevati ({len(new_conflicts)}):</b>")
        for item in new_conflicts:
            repo = html.escape(item["repo"])
            parent = html.escape(item["parent"])
            lines.append(
                f"• <a href=\"https://github.com/{repo}\">{repo}</a> "
                f"(modifiche locali in conflitto con <code>{parent}</code> — saltata)"
            )
    if resolved_conflicts:
        lines.append(f"\n🟢 <b>Conflitti risolti ({len(resolved_conflicts)}):</b>")
        for repo in resolved_conflicts:
            safe = html.escape(repo)
            lines.append(f"• <a href=\"https://github.com/{safe}\">{safe}</a>")
    if new_errors:
        lines.append(f"\n❌ <b>Errori sync ({len(new_errors)}):</b>")
        for item in new_errors:
            repo = html.escape(item["repo"])
            msg = html.escape(item["message"])
            lines.append(f"• <code>{repo}</code>: {msg}")
    return "\n".join(lines)


def main() -> int:
    gh_token = os.environ.get("FORK_SYNC_TOKEN", "").strip()
    tg_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    tg_chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not gh_token:
        print("FORK_SYNC_TOKEN mancante", file=sys.stderr)
        return 1

    state = load_state()
    old_state_snapshot = json.dumps(state, sort_keys=True)
    self_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    known_forks: set[str] = set(state.get("actions_disabled_forks", []))
    all_non_archived_forks: set[str] = set()
    actions_disabled_now = 0

    forks = fetch_all_forks(gh_token)
    updated: list[dict[str, str]] = []
    new_conflicts: list[dict[str, str]] = []
    resolved_conflicts: list[str] = []
    new_errors: list[dict[str, str]] = []
    in_sync_count = 0
    ahead_only_count = 0
    skipped_count = 0
    active_repos: set[str] = set()

    for node in forks:
        full_name = node["nameWithOwner"]
        if self_repo and full_name == self_repo:
            continue
        is_private = bool(node.get("isPrivate"))
        log_name = "[private-fork]" if is_private else full_name
        parent = node.get("parent")
        fork_ref = node.get("defaultBranchRef")
        parent_ref = parent.get("defaultBranchRef") if parent else None

        if not node.get("isArchived"):
            all_non_archived_forks.add(full_name)
            if full_name not in known_forks:
                if disable_fork_actions(gh_token, full_name, log_name):
                    known_forks.add(full_name)
                    actions_disabled_now += 1

        if node.get("isArchived") or not parent or not fork_ref or not parent_ref:
            skipped_count += 1
            continue

        active_repos.add(full_name)
        fork_branch = fork_ref["name"]
        fork_oid = fork_ref["target"]["oid"]
        parent_name = parent["nameWithOwner"]
        parent_oid = parent_ref["target"]["oid"]

        if fork_oid == parent_oid:
            in_sync_count += 1
            if state["conflicts"].pop(full_name, None) is not None:
                resolved_conflicts.append(full_name)
            state["errors"].pop(full_name, None)
            continue

        status, body = gh_request(
            "POST",
            f"{GITHUB_API}/repos/{full_name}/merge-upstream",
            gh_token,
            {"branch": fork_branch},
        )
        if status == 200:
            merge_type = body.get("merge_type", "unknown")
            state["errors"].pop(full_name, None)
            if merge_type in ("fast-forward", "merge"):
                print(f"UPDATED {log_name} ({fork_branch} <- {parent_name}, {merge_type})")
                updated.append(
                    {
                        "repo": full_name,
                        "parent": parent_name,
                        "branch": fork_branch,
                        "merge_type": merge_type,
                    }
                )
                if state["conflicts"].pop(full_name, None) is not None:
                    resolved_conflicts.append(full_name)
            else:
                ahead_only_count += 1
                if state["conflicts"].pop(full_name, None) is not None:
                    resolved_conflicts.append(full_name)
        elif status == 409:
            print(f"CONFLICT {log_name} (upstream={parent_oid[:7]})")
            state["errors"].pop(full_name, None)
            if state["conflicts"].get(full_name) != parent_oid:
                state["conflicts"][full_name] = parent_oid
                new_conflicts.append({"repo": full_name, "parent": parent_name})
        else:
            msg = str(body.get("message", f"HTTP {status}"))[:160]
            print(f"ERROR {log_name}: HTTP {status} - {msg}")
            err_key = f"{status}:{parent_oid}"
            if state["errors"].get(full_name) != err_key:
                state["errors"][full_name] = err_key
                new_errors.append({"repo": full_name, "message": f"HTTP {status}: {msg}"})

    # Prune deleted/unforked repos from state
    for stale in list(state["conflicts"]):
        if stale not in active_repos:
            del state["conflicts"][stale]
    for stale in list(state["errors"]):
        if stale not in active_repos:
            del state["errors"][stale]
    state["actions_disabled_forks"] = sorted(known_forks & all_non_archived_forks)

    # Monthly keepalive to prevent GitHub Actions 60-day schedule auto-disable
    last_commit_epoch = int(os.environ.get("LAST_COMMIT_EPOCH", "0") or "0")
    if last_commit_epoch > 0:
        age_days = (time.time() - last_commit_epoch) / 86400
        if age_days >= KEEPALIVE_DAYS:
            state["last_keepalive"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            print(f"Keepalive aggiornato (ultimo commit {age_days:.1f} giorni fa)")

    if json.dumps(state, sort_keys=True) != old_state_snapshot:
        save_state(state)

    print(
        f"Riepilogo: totali={len(forks)}, allineate={in_sync_count}, "
        f"avanti_solo_fork={ahead_only_count}, aggiornate={len(updated)}, "
        f"conflitti_nuovi={len(new_conflicts)}, actions_disabilitate={actions_disabled_now}, "
        f"saltate={skipped_count}, errori={len(new_errors)}"
    )

    if updated or new_conflicts or resolved_conflicts or new_errors:
        msg = format_notification(updated, new_conflicts, resolved_conflicts, new_errors)
        send_telegram(tg_token, tg_chat_id, msg)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

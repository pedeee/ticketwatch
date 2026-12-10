#!/usr/bin/env python3
"""Keep batches 1–5 the same on this laptop and on GitHub.

Either side can add or remove a URL. A URL removed on one side stays removed on the other.
GitHub dropping a past show therefore drops it here, and a URL you add or delete here is
pushed up. Price data is left with whichever side last scanned it, except removed URLs are
deleted from the saved state too.

Run: python3 scripts/sync_batches.py
"""
import json
import os
import subprocess
import sys
import datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BATCHES = [f"url_batches/batch{i}.txt" for i in range(1, 6)]
BASE_PATH = ROOT / "url_batches" / ".batch-sync-base.json"
os.chdir(ROOT)

try:
    from dateutil import parser as dtparse
except ImportError:
    dtparse = None


def norm(url: str) -> str:
    return url.split("#")[0].strip().rstrip("/")


def parse_urls(text: str):
    urls = []
    for line in text.splitlines():
        raw = line.split("#")[0].strip()
        if raw.startswith("http"):
            urls.append(norm(raw))
    return urls


def is_past(entry) -> bool:
    if not entry or not dtparse:
        return False
    iso = entry.get("event_dt")
    if not iso:
        return False
    try:
        when = dtparse.parse(iso)
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return when < dt.datetime.now(dt.timezone.utc)
    except Exception:
        return False


def merge_urls(base, local, remote, local_state, remote_state):
    """Return the URL list both sides should have, in a stable order.

    base is None the first time. One-sided URLs are then kept only when the show is not
    already past, so a past show GitHub removed is not pushed back up.
    """
    local_set, remote_set = set(local), set(remote)
    if base is None:
        result = []
        seen = set()
        for url in local:
            if url in seen:
                continue
            if url in remote_set or not is_past(lookup(local_state, url)):
                result.append(url)
                seen.add(url)
        for url in remote:
            if url in seen:
                continue
            if not is_past(lookup(remote_state, url)):
                result.append(url)
                seen.add(url)
        return result

    base_set = set(base)
    removed = (base_set - local_set) | (base_set - remote_set)
    added = (local_set - base_set) | (remote_set - base_set)
    keep = (base_set - removed) | added
    result = []
    seen = set()
    for url in list(local) + list(remote):
        if url in keep and url not in seen:
            result.append(url)
            seen.add(url)
    return result


def lookup(state, url):
    if not state:
        return None
    if url in state:
        return state[url]
    for key, value in state.items():
        if norm(key) == url:
            return value
    return None


def drop_urls(state, gone):
    if not state:
        return state or {}
    gone = set(gone)
    return {key: value for key, value in state.items() if norm(key) not in gone}


def rewrite_batch(path: Path, text: str, keep, state) -> str:
    """Keep existing lines for URLs that stay, and append any newly added URLs."""
    keep_set = set(keep)
    seen = set()
    out = []
    for line in text.splitlines(keepends=True):
        raw = line.split("#")[0].strip()
        if raw.startswith("http"):
            url = norm(raw)
            if url not in keep_set or url in seen:
                continue
            seen.add(url)
        out.append(line if line.endswith("\n") else line + "\n")
    for url in keep:
        if url in seen:
            continue
        entry = lookup(state, url) or {}
        title = entry.get("title") or "Unknown Event"
        date = ""
        if entry.get("event_dt") and dtparse:
            try:
                date = " - " + dtparse.parse(entry["event_dt"]).strftime("%b %d")
            except Exception:
                pass
        out.append(f"{url}  # {title}{date}\n")
    return "".join(out)


def git_show(path: str) -> str:
    return subprocess.check_output(["git", "show", f"origin/main:{path}"], text=True)


def load_json_text(text: str):
    try:
        return json.loads(text) if text.strip() else {}
    except Exception:
        return {}


def push_files(files_and_text):
    """Commit these paths onto origin/main without touching the rest of the working tree."""
    work = Path("/tmp/tw-batch-sync")
    subprocess.run(["git", "worktree", "remove", "--force", str(work)], check=False, capture_output=True)
    if work.exists():
        subprocess.run(["rm", "-rf", str(work)], check=False)
    subprocess.check_call(["git", "worktree", "add", "-q", str(work), "origin/main"])
    try:
        for rel, text in files_and_text:
            dest = work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        subprocess.check_call(["git", "add", *[rel for rel, _ in files_and_text]], cwd=work)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=work)
        if diff.returncode == 0:
            print("GitHub already has these batch files")
            return
        subprocess.check_call(
            ["git", "-c", "user.name=pedeee", "-c", "user.email=215775537+pedeee@users.noreply.github.com",
             "commit", "-q", "-m", "sync: update batch URL lists"],
            cwd=work,
        )
        subprocess.check_call(["git", "push", "origin", "HEAD:main"], cwd=work)
        print("Pushed batch list updates to GitHub")
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(work)], check=False)
        subprocess.run(["git", "worktree", "prune"], check=False)


def main():
    fetch = subprocess.run(["git", "fetch", "origin", "main", "--quiet"])
    if fetch.returncode != 0:
        print("Could not reach GitHub. Local lists were left as they are.")
        return 1

    base_doc = {}
    if BASE_PATH.exists():
        try:
            base_doc = json.loads(BASE_PATH.read_text())
        except Exception:
            base_doc = {}

    new_base = {}
    to_push = []
    notes = []

    for rel in BATCHES:
        local_path = ROOT / rel
        local_text = local_path.read_text() if local_path.exists() else ""
        remote_text = git_show(rel)
        local_urls = parse_urls(local_text)
        remote_urls = parse_urls(remote_text)
        local_state = {}
        state_path = ROOT / f"{rel}.state.json"
        if state_path.exists():
            local_state = load_json_text(state_path.read_text())
        try:
            remote_state = load_json_text(git_show(f"{rel}.state.json"))
        except subprocess.CalledProcessError:
            remote_state = {}

        base = base_doc.get(rel)
        merged = merge_urls(base, local_urls, remote_urls, local_state, remote_state)
        new_base[rel] = merged

        local_set, remote_set, merged_set = set(local_urls), set(remote_urls), set(merged)
        if local_set != merged_set:
            removed = local_set - merged_set
            added = merged_set - local_set
            new_text = rewrite_batch(local_path, local_text, merged, {**remote_state, **local_state})
            local_path.write_text(new_text)
            if state_path.exists() and removed:
                state_path.write_text(json.dumps(drop_urls(local_state, removed), indent=2) + "\n")
            notes.append(f"{rel}: updated locally (removed {len(removed)}, added {len(added)})")
        if remote_set != merged_set:
            removed = remote_set - merged_set
            new_remote = rewrite_batch(Path(rel), remote_text, merged, {**local_state, **remote_state})
            to_push.append((rel, new_remote))
            if removed or (merged_set - remote_set):
                new_state = drop_urls(remote_state, remote_set - merged_set)
                for url in merged_set - remote_set:
                    entry = lookup(local_state, url)
                    if entry:
                        new_state[url] = entry
                to_push.append((f"{rel}.state.json", json.dumps(new_state, indent=2) + "\n"))
            notes.append(f"{rel}: will push to GitHub (removed {len(removed)}, added {len(merged_set - remote_set)})")

    BASE_PATH.write_text(json.dumps(new_base, indent=2) + "\n")
    if to_push:
        push_files(to_push)
    if notes:
        print("\n".join(notes))
    else:
        print("Batch lists already match")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"Sync failed: {e}")
        sys.exit(1)

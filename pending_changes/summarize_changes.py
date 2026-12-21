#!/usr/bin/env python3
"""Fetch upstream llama.cpp changes, build a prompt from local files and query
a local llama.cpp server to summarize them.

All of the workflow logic lives here; summarize_changes.bat is just a thin
wrapper that calls this script.

Steps:
  1. Run git fetch in the llama.cpp-latest repo and write the list of new
     upstream commits to changes_raw_commits.md (mirrors fetch_changes.bat).
  2. Non-LLM pre filtering: drop commits whose title starts with sycl/vulkan/
     vendor/docs/hip/metal and write the rest to changes_filtered_commits.md.
  3. Short-commit fast path: commits whose PR description is worth fetching
     regardless of model triage (cuda-titled with <10 body lines, or any
     surviving commit with <5 body lines) get their PR body fetched right
     away from the commit number in the list; no triage round.
  4. Triage pass (per commit): one request per remaining commit. Every LLM
     request in the whole workflow is built from ONE shared message prefix:
       user:      <shared setup context>   - byte-identical in every request
       assistant: "OK."                    - fixed ack (cache boundary)
       user:      <task instructions>      - fixed per pass (triage / recheck /
                                             summary) and identical for all
                                             requests within a pass
       assistant: "OK."                    - fixed ack (cache boundary)
       user:      <pass data>              - commit entry(ies), PR descriptions
     The llama.cpp server matches the prompt cache by longest common prefix,
     so switching between the triage / PR-recheck / final-summary passes only
     changes the LAST message and the cached prefix stays hot.
     The model answers exactly one of:
       SKIP          - not interesting for my setup
       TAKE          - include in the final summary
       NEEDS_PR      - interesting, but judge again with the PR description
                       (the PR number is taken from the commit entry itself)
     Commits that mention no PR number can only get SKIP or TAKE.
  5. PR description pass (only NEEDS_PR commits): fetch the PR markdown bodies
     from the GitHub REST API (LRU cache, pr_cache.json, max 1000 entries) and
     re-ask per commit with title + commit body + PR description. Again the
     answer is only SKIP or TAKE; benchmark notes and reasoning are left to
     the final summary pass.
  6. Final summary pass: a single request with prompt_summary.txt, the shared
     context and only the commits that ended up as TAKE (including their PR
     bodies).
  7. Write the answer to the output file with a small header.

Every LLM request result can be echoed to the console with --debug.

Prompt files (all in the working directory):
    prompt_shared.txt     setup context, prefix for every request
    prompt_triage.txt     task: per-commit triage (SKIP/TAKE/NEEDS_PR)
    prompt_pr_recheck.txt task: re-judge a commit with its PR description
    prompt_summary.txt    task: final summary of the kept commits

Usage:
    python pending_changes/summarize_changes.py [model_filter]

Arguments:
    model_filter  Optional substring (case-insensitive) matched against the
                  model ids reported by the server's /v1/models endpoint. When
                  given, the model is auto-selected instead of the default;
                  zero or multiple matches are fatal and list the options.
                  When omitted, DEFAULT_MODEL is used if present, else the
                  first available model is picked.

Options:
    --server-url   Base URL of the llama.cpp server (default: http://127.0.0.1:8000)
    --output       Path to write the summary output file
    --dir          Directory for the workflow files (default: this script's dir)
    --repo         llama.cpp repo to fetch from (default: <root>/llama.cpp-latest)
    --server-exe   llama-server.exe to call with --help (default: <root>/llama.cpp-CUDA/llama-server.exe)
    --branch       Upstream branch to compare against (default: repo's current branch)
    --fetch-only   Only do the fetch step, no LLM query
    --no-fetch     Skip the fetch step (use existing changes_raw_commits.md)
    --max-prs      Max PR bodies to fetch per run (default: 30)
    --debug        Log every LLM request and its response to the console
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent          # pending_changes\
ROOT_DIR = SCRIPT_DIR.parent                          # LocalAI root
DEFAULT_SERVER_URL = "http://127.0.0.1:8000"
DEFAULT_MODEL = "Qwen4-35B-A3B"
GITHUB_REPO = "ggml-org/llama.cpp"
PR_CACHE_PATH = SCRIPT_DIR / "pr_cache.json"
PR_CACHE_MAX = 1000          # max cached PR bodies, LRU-evicted
DEFAULT_MAX_PRS = 30         # max PR bodies to fetch per run
CUDA_LINE_LIMIT = 10         # cuda-titled commits: fetch PR body below this many body lines
BODY_LINE_LIMIT = 5          # any surviving commit: fetch PR body below this many lines
# Fixed ack answer used as the filler assistant message between the cacheable
# blocks. Identical in EVERY request of the run, so the rendered prompt keeps
# a byte-identical prefix between the triage / recheck / summary passes.
OK_REPLY = "OK."

def run_git(cwd, args):
    """Run a git command and return its stdout. Raises RuntimeError on failure."""
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def fetch_changes(repo_dir, output_path):
    """Fetch origin without merging and write the new upstream commits to
    output_path as markdown (port of fetch_changes.bat)."""
    print("Step 1/3: Fetching upstream changes...")
    # Fetch may fail (offline, etc.) - keep going, just like the bat file.
    subprocess.run(["git", "fetch", "origin"], cwd=repo_dir,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    branch = run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    ahead = int(run_git(repo_dir, ["rev-list", f"HEAD..origin/{branch}", "--count"]))
    local_hash = run_git(repo_dir, ["rev-parse", "--short", "HEAD"])
    remote_hash = run_git(repo_dir, ["rev-parse", "--short", f"origin/{branch}"])
    print(f"  Branch      : {branch}")
    print(f"  Local HEAD  : {local_hash}")
    print(f"  Remote      : {remote_hash} (origin/{branch})")
    print(f"  New commits : {ahead}")

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if ahead == 0:
        output_path.write_text(
            "# Upstream llama.cpp Changes\n\n"
            "**No new commits.** llama.cpp-latest is up to date.\n\n"
            f"Last checked: {stamp}\n",
            encoding="utf-8",
        )
        print("  No new upstream commits. llama.cpp-latest is up to date.")
        return 0

    print(f"  Running git log for the {ahead} new commit(s)...")
    log = run_git(repo_dir, [
        "log", f"HEAD..origin/{branch}",
        "--pretty=### %h - %s%n%n*%an* - %ad%n%b%n%n---",
        "--date=short",
    ])
    lines = [
        "# Upstream llama.cpp Changes",
        "",
        f"**{ahead} new commit(s)** since local HEAD.",
        "",
        f"Last checked: {stamp}",
        "",
        "---",
        "",
        log,
        "",
    ]
    output_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"  Done. Written to {output_path.name}")
    return ahead


# Commit title prefixes filtered out before the LLM ever sees the list -
# backends/features or maintenance areas the user does not use.
FILTER_TITLE_PREFIXES = ("sycl", "vulkan", "vendor", "docs", "hip", "metal",
                         "hexagon", "workflows", "ci", "ggml-hip", "ggml-cpu",
                         "ggml-zendnn", "ggml-hrx", "opencl", "tests")


def filter_changes(input_path, output_path):
    """Non-LLM pre filtering: drop commits whose title starts (case-insensitive,
    after any optional leading '[' tag') with a prefix in FILTER_TITLE_PREFIXES.

    The input is the format produced by fetch_changes: a header, then commit
    entries starting with '### <hash> - <title>' separated by '---' lines.
    Kept entries are written verbatim. Returns the number of kept commits."""
    text = input_path.read_text(encoding="utf-8")
    blocks = text.split("\n---")
    # First block is the header (title, count, date); last may be empty.
    header = blocks[0] if blocks else ""
    entries = []
    for chunk in blocks[1:]:
        chunk = chunk.strip("\n")
        if chunk.strip():
            entries.append(chunk)

    commit_re = re.compile(r"^###\s+[0-9a-fA-F]+\s+-\s+(.+)$", re.M)
    kept, dropped = [], []
    for entry in entries:
        m = commit_re.search(entry)
        if m:
            title = m.group(1)
            # strip any leading "[...]" tag before matching prefixes
            title = re.sub(r"^\[[^\]]*\]\s*", "", title).strip().lower()
            prefix = title.split(None, 1)[0].rstrip(":,").strip("()[]")
            if any(title == p or title.startswith(p + " ")
                   or title.startswith(p + ":") for p in FILTER_TITLE_PREFIXES):
                dropped.append(entry)
                continue
        kept.append(entry)

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = (
        header.rstrip() + "\n\n"
        f"**{len(kept)} of {len(kept) + len(dropped)} commit(s)** kept after "
        f"prefix filtering ({', '.join(FILTER_TITLE_PREFIXES)}).\n\n"
        f"Last filtered: {stamp}\n\n"
        "---\n\n"
        + "\n---\n\n".join(kept) + "\n"
    )
    output_path.write_text(out, encoding="utf-8")
    print(f"  Kept {len(kept)} commit(s), filtered out {len(dropped)} "
          f"({', '.join(FILTER_TITLE_PREFIXES)}). Written to {output_path.name}")
    return len(kept)


def resolve_model(server_url, wanted=None):
    """Query /v1/models and resolve the model to use.

    With *wanted*, keep only model ids containing it (case-insensitive):
    exactly one match is used, zero or several matches are fatal (the matching
    ids are listed). Without *wanted*, fall back to DEFAULT_MODEL if present,
    else use the first available model."""
    try:
        with urllib.request.urlopen(server_url + "/v1/models", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print(f"ERROR: cannot reach server at {server_url}: {e}", file=sys.stderr)
        sys.exit(1)

    ids = [m.get("id", "") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
    print(f"Server models: {', '.join(ids) if ids else '(none)'}")
    if not ids:
        print("ERROR: server returned no models", file=sys.stderr)
        sys.exit(1)

    if wanted:
        matches = [m for m in ids if wanted.lower() in m.lower()]
        if not matches:
            print(f"ERROR: no model matches '{wanted}'.", file=sys.stderr)
            print(f"Available: {', '.join(ids)}", file=sys.stderr)
            sys.exit(1)
        if len(matches) > 1:
            print(f"ERROR: '{wanted}' matches multiple models:", file=sys.stderr)
            for m in matches:
                print(f"  - {m}", file=sys.stderr)
            sys.exit(1)
        print(f"Model filter '{wanted}' -> {matches[0]}")
        return matches[0]

    if DEFAULT_MODEL in ids:
        return DEFAULT_MODEL
    print(f"NOTE: default model '{DEFAULT_MODEL}' not found, "
          f"using '{ids[0]}' instead. Pass a filter to pick another model.")
    return ids[0]


def get_server_help(server_exe):
    """Run llama-server.exe --help and return its output, or None on failure."""
    if not server_exe.exists():
        print(f"NOTE: {server_exe} not found, skipping --help section.", file=sys.stderr)
        return None
    try:
        result = subprocess.run(
            [str(server_exe), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as e:
        print(f"NOTE: could not run {server_exe} --help: {e}", file=sys.stderr)
        return None
    text = (result.stdout or "").rstrip()
    if not text:
        text = (result.stderr or "").rstrip()
    if not text:
        print(f"NOTE: {server_exe} --help produced no output.", file=sys.stderr)
        return None
    return text


CONTEXT_TOO_LONG_RE = re.compile(
    r"context|prompt.{0,40}(too long|exceeds|overflow|tokens)|n_ctx|slot context",
    re.I)


def context_is_too_long(text, data):
    """True when an HTTP 400 or an error field looks like a context-window
    overflow (server-side n_ctx / prompt too long)."""
    blob = f"{text} {json.dumps(data) if data else ''}"
    return bool(CONTEXT_TOO_LONG_RE.search(blob))


def query_server_messages(server_url, model, messages, max_tokens=32768,
                          label="", debug=False):
    """Send a chat request with an explicit message list and return the
    assistant text. This never exits on failure - the caller decides whether
    a failed request is fatal.

    With *debug*, the prompt of every request and the raw response are echoed
    to the console."""
    body = {
        "model": model,
        "stream": False,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    url = f"{server_url}/v1/chat/completions"
    if debug:
        print(f"----- DEBUG REQUEST [{label}] -----")
        for m in messages:
            print(f"--- {m['role'].upper()} ---")
            print(m["content"])
        print("----- END DEBUG REQUEST -----\n")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3600) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        if e.code == 400 and context_is_too_long(err_body, None):
            print(f"WARN: context overflow on {label or 'request'}: {err_body.strip()[:200]}",
                  file=sys.stderr)
            return None, {"too_long": True, "error": err_body}
        print(f"ERROR: request failed: HTTP {e.code}: {err_body.strip()[:500]}",
              file=sys.stderr)
        return None, None
    except Exception as e:
        print(f"ERROR: request failed: {e}", file=sys.stderr)
        return None, None
    if data.get("error"):
        print(f"ERROR: server error: {data['error']}", file=sys.stderr)
        return None, None
    if debug:
        print(f"----- DEBUG RESPONSE [{label}] -----")
        print(data["choices"][0]["message"].get("content"))
        print("----- END DEBUG RESPONSE -----\n")
    msg = data["choices"][0]["message"]
    text = (msg.get("content") or "").strip()
    if not text:
        text = (msg.get("reasoning_content") or "").strip()
    return text, data


# --- PR description fetching --------------------------------------------------

def load_pr_cache(path):
    """Load the LRU cache {number_str: entry} from disk. Returns empty dict on
    any problem - a corrupt cache is never fatal."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def cache_touch(cache, key):
    """LRU touch: move *key* to the end (most-recently-used)."""
    if key in cache:
        cache[key] = cache.pop(key)


def save_pr_cache(cache, path):
    """Persist the cache, keeping only the newest PR_CACHE_MAX entries."""
    keys = list(cache.keys())
    if len(keys) > PR_CACHE_MAX:
        # dict preserves insertion order; keys[0] are the oldest
        for k in keys[:-PR_CACHE_MAX]:
            cache.pop(k, None)
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")


COMMIT_RE = re.compile(r"^###\s+([0-9a-fA-F]+)\s+-\s+(.+)$", re.M)


def parse_commit_entry(entry):
    """Split one filtered commit entry into its parts.

    Returns a dict with keys:
      hash   short commit hash
      title  commit title (without the leading '[tag] ' if present)
      body   everything after the author line / title (may be empty)
      prs    list of PR number strings mentioned as (#NN) or #NN
    Returns None when the entry has no recognizable '### <hash> - <title>'."""
    m = COMMIT_RE.search(entry)
    if not m:
        return None
    body = COMMIT_RE.sub("", entry, count=1).strip("\n")
    return {
        "hash": m.group(1),
        "title": m.group(2).strip(),
        "body": body.strip(),
        "prs": sorted(set(re.findall(r"#(\d+)", entry)), key=int),
    }


def parse_filtered_commits(text):
    """All commit entries of a filtered commit list, in order."""
    entries = []
    for chunk in text.split("\n---"):
        entry = parse_commit_entry(chunk)
        if entry:
            entries.append(entry)
    return entries


def is_short_commit(entry):
    """Short-commit heuristic: fetch the PR description for this commit
    immediately (no triage round) when it

      * contains 'cuda' in its title and the commit body is shorter than
        CUDA_LINE_LIMIT body lines, or
      * has a commit body shorter than BODY_LINE_LIMIT lines.

    Only meaningful for commits that survived the prefix filtering."""
    body_lines = len([ln for ln in entry["body"].splitlines() if ln.strip()])
    return ("cuda" in entry["title"].lower() and body_lines < CUDA_LINE_LIMIT
            or body_lines < BODY_LINE_LIMIT)


def parse_triage_response(text):
    """Parse one triage answer.

    Returns (decision, pr_or_none, reason) where decision is one of 'SKIP',
    'TAKE', 'NEEDS_PR' or 'ERROR'; pr is the number for NEEDS_PR ('#NN' ->
    'NN') and reason is the short SKIP explanation (may be '' or None).
    'ERROR' means the reply carried no usable decision; callers must treat it
    as fatal-or-fallback (never skip silently)."""
    if not text:
        return "ERROR", None, None
    line = text.strip().splitlines()[0] if text.strip() else ""
    first = line.upper()
    if "NEEDS_PR" in first or "NEEDS PR" in first:
        # The number is optional in the answer; the caller resolves it from
        # the commit entry when missing.
        m = re.search(r"#(\d+)", first)
        return "NEEDS_PR", m.group(1) if m else None, None
    if re.search(r"\bSKIP\b", first):
        m = re.search(r"SKIP\s*[\-:]\s*(.+)", line, re.IGNORECASE)
        return "SKIP", None, m.group(1).strip() if m else ""
    if re.search(r"\bTAKE\b", first):
        return "TAKE", None, None
    # Loose fallback: bare tokens
    if first.startswith("S"):
        m = re.search(r"[\W]\s*(.+)", line)
        return "SKIP", None, m.group(1).strip() if m else ""
    if first.startswith("T"):
        return "TAKE", None, None
    return "ERROR", None, None


def pr_url(number):
    """URL of a pull request for the tracked repo."""
    return f"https://github.com/{GITHUB_REPO}/pull/{number}"


def build_skipped_section(skipped):
    """Appendix listing every skipped commit: hash + title (with '#NN'
    inline-replaced by a clickable PR link) + short reason."""
    lines = ["## Skipped commits", "",
             "Commits judged not relevant to this setup:", "",
             "| Hash | Commit | Reason for skipping |",
             "| :--- | :--- | :--- |"]
    for h, title, prs, d in skipped:
        commit = inline_pr_links(title, prs)
        reason = d['reason'] or "not stated"
        lines.append(f"| `{h}` | {commit} | {reason} |")
    return "\n".join(lines) + "\n"


def inline_pr_links(title, prs):
    """Replace '#NN' tokens in the commit title with clickable PR links.
    Only numbers known to belong to this commit (*prs*) are linked; others
    (e.g. fixes/refs in the body) stay as plain text."""
    result = title
    for n in sorted(prs, key=lambda s: -len(s)):
        result = result.replace(f"#{n}", f"[#{n}]({pr_url(n)})")
    return result


def fetch_pr_body(number, cache_path, cache, failures):
    """Fetch the markdown PR body from the GitHub REST API.

    Returns (body, entry, source) where source is 'cache', 'fetched' or None.
    Cache-first: a hit (and a hit for a number in *failures* is skipped, so we
    don't retry a number that already failed this run) returns immediately and
    bumps the LRU entry. Misses are fetched, inserted into the cache and the
    cache is marked dirty (saved once by the caller). On failure the number is
    recorded in *failures* instead."""
    key = str(number)
    if key in cache:
        cache_touch(cache, key)
        entry = cache[key]
        return entry.get("body"), entry, "cache"
    if key in failures:
        return None, None, None
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/issues/{number}"
    headers = {
        "User-Agent": "llama-changes-summarizer",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(api_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        failures[key] = str(e)
        print(f"  WARN: failed to fetch PR #{number}: {e}", file=sys.stderr)
        return None, None, None
    if data.get("message"):
        failures[key] = data["message"]
        print(f"  WARN: PR #{number}: {data['message']}", file=sys.stderr)
        return None, None, None
    entry = {
        "title": data.get("title", ""),
        "state": data.get("state", ""),
        "body": data.get("body") or "(no description provided)",
        "fetched": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    cache[key] = entry
    return entry["body"], entry, "fetched"


def build_pr_section(bodies):
    """Build the '===== PR DESCRIPTIONS =====' prompt section.

    *bodies* maps PR number string -> cache entry."""
    parts = [
        "",
        "===== PR DESCRIPTIONS =====",
        "",
        "The following pull request descriptions are available for some of the",
        "commits listed above, matched by their (#NN) number. Commits without",
        "a description listed here were judged from the commit list alone.",
    ]
    for num in sorted(bodies, key=int):
        entry = bodies[num]
        parts.append("")
        parts.append(f"===== PR #{num} =====")
        parts.append(f"Title: {entry['title']}  [{entry['state']}]")
        parts.append(entry["body"])
    parts.append("")
    parts.append("===== END OF PR DESCRIPTIONS =====")
    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(
        description="Fetch upstream llama.cpp changes and summarize them via a local LLM server"
    )
    parser.add_argument("model_filter", nargs="?", default=None,
                        help="optional substring matched against /v1/models to select the model")
    parser.add_argument("--server-url", default=DEFAULT_SERVER_URL,
                        help=f"base URL of the llama.cpp server (default: {DEFAULT_SERVER_URL})")
    parser.add_argument("--output", default=str(ROOT_DIR / "changes_summary.md"),
                        help="path to write the summary output file")
    parser.add_argument("--dir", default=str(SCRIPT_DIR),
                        help="directory for the workflow files (default: this script's directory)")
    parser.add_argument("--repo", default=str(ROOT_DIR / "llama.cpp-latest"),
                        help="llama.cpp repo to fetch changes from")
    parser.add_argument("--branch", default=None,
                        help="upstream branch to compare against (default: repo's current branch)")
    parser.add_argument("--server-exe", default=str(ROOT_DIR / "llama.cpp-CUDA" / "llama-server.exe"),
                        help="llama-server.exe used for the --help prompt section")
    parser.add_argument("--fetch-only", action="store_true",
                        help="only fetch upstream changes, do not query the LLM")
    parser.add_argument("--no-fetch", action="store_true",
                        help="skip the fetch step and use existing changes_raw_commits.md")
    parser.add_argument("--max-prs", type=int, default=DEFAULT_MAX_PRS,
                        help=f"maximum number of PR descriptions to fetch (default: {DEFAULT_MAX_PRS})")
    parser.add_argument("--debug", action="store_true",
                        help="log every LLM request and its response to the console")
    args = parser.parse_args()

    server_url = args.server_url.rstrip("/")
    work_dir = Path(args.dir)
    repo_dir = Path(args.repo)
    output_path = Path(args.output)

    print(f"Server   : {server_url}")
    print(f"Work dir : {work_dir}")
    print(f"Repo     : {repo_dir}")
    print(f"Output   : {output_path}")
    print()

    # Step 1 - fetch upstream changes (fetch_changes.bat logic)
    changes_file = work_dir / "changes_raw_commits.md"
    if args.no_fetch and changes_file.exists():
        print(f"Skipping fetch step; using existing {changes_file.name}.")
    else:
        try:
            fetch_changes(repo_dir, changes_file)
        except RuntimeError as e:
            print(f"ERROR: git step failed: {e}", file=sys.stderr)
            sys.exit(1)
    print()

    if args.fetch_only:
        print("Done (fetch only).")
        return

    # Step 2 - resolve model and build the prompt
    model = resolve_model(server_url, args.model_filter)
    print(f"Using model: {model}")

    # Files for the shared per-commit prompt context. The huge commit list
    # itself is NOT part of the shared context: each request carries its own
    # commit entry, so the identical cached prefix stays small.
    filtered_file = work_dir / "changes_filtered_commits.md"
    try:
        filter_changes(changes_file, filtered_file)
    except OSError as e:
        print(f"ERROR: filter step failed: {e}", file=sys.stderr)
        sys.exit(1)
    print()

    # NOTE: the raw commit list is deliberately NOT part of the shared
    # context here - each per-commit request carries its own commit entry,
    # so keeping the huge list out of the shared prefix keeps that prefix
    # small and the server-side prompt cache hot.
    files = [
        ROOT_DIR / "README.md",
        ROOT_DIR / "LaunchServer.bat",
        ROOT_DIR / "models.ini",
    ]

    print(f"Files to include: {' | '.join(f.name for f in files)}")

    # Validate all files exist
    for f in files:
        if not f.exists():
            print(f"ERROR: missing file {f}", file=sys.stderr)
            sys.exit(1)

    # Append the llama-server --help output as an extra prompt section
    server_help = get_server_help(Path(args.server_exe))

    def build_context(context_prompt):
        """Assemble ONE shared prompt text: setup prompt first (identical for
        every request, so the server's prompt cache gets reused), then the
        setup files and the llama-server --help section."""
        parts = [context_prompt.strip()]
        for f in files:
            parts.append("")
            parts.append(f"===== FILE: {f.name} =====")
            parts.append(f.read_text(encoding="utf-8"))
        parts.append("")
        parts.append("===== END OF FILES =====")
        if server_help:
            parts.append("")
            parts.append("===== llama-server --help =====")
            parts.append(server_help)
        return "\n".join(parts)

    def ask(task, question_block, label, max_tokens=4096):
        """Send one chat request and abort the script on failure (the
        per-commit passes rely on their answers; a half-run summary is worse
        than none).

        Message layout - the first four messages are byte-identical in EVERY
        request of the run, independent of the pass, so the server's prompt
        cache keeps hitting even when the workflow switches between the
        triage / PR-recheck / final-summary passes; only the last message
        (the pass data) differs:
          user:      <base prompt: shared setup context + files + --help>
          assistant: "OK."   <- cache boundary (fixed ack)
          user:      <task instructions of this pass>
          assistant: "OK."   <- cache boundary (fixed ack)
          user:      <pass data: commit entry(ies), PR descriptions, ...>
        """
        msgs = [
            {"role": "user", "content": base_prompt},
            {"role": "assistant", "content": OK_REPLY},
            {"role": "user", "content": task},
            {"role": "assistant", "content": OK_REPLY},
            {"role": "user", "content": question_block},
        ]
        text, data = query_server_messages(
            server_url, model, msgs, max_tokens=max_tokens,
            label=label, debug=args.debug)
        if text is not None:
            return text
        if data and data.get("too_long"):
            print(f"ERROR: {label}: context overflow on the shared prompt "
                  "alone; start the server with a larger context or remove "
                  "files from the shared context.", file=sys.stderr)
        else:
            print(f"ERROR: {label} request failed.", file=sys.stderr)
        sys.exit(1)

    def dump_summary(answer):
        header = (
            f"# llama.cpp Changes Summary\n"
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"Model: {model}\n"
            f"Source: changes_raw_commits.md\n"
            f"---\n\n"
        )
        output_path.write_text(header + answer, encoding="utf-8")
        print(f"Written to {output_path}")

    # --- Step 3: parse the filtered list -------------------------------------
    shared_prompt = (work_dir / "prompt_shared.txt").read_text(
        encoding="utf-8").strip()
    # ONE shared base prompt for the whole run (setup context + setup files +
    # --help), byte-identical in every request of every pass. The per-pass
    # task prompts are NOT glued onto it: they travel in their own message,
    # after the base prompt (see ask()), so the cached prefix survives every
    # pass switch.
    base_prompt = build_context(shared_prompt)
    print(f"Shared base prompt: {len(base_prompt)} chars, "
          f"hash {hashlib.sha1(base_prompt.encode('utf-8')).hexdigest()[:8]}")

    def task_block(prompt_file):
        """Per-pass instruction block: identical for every request of one
        pass, fixed string per pass. Sent as its own user message after the
        shared base prompt, not merged into it - the server's prompt cache
        matches by longest common prefix, so only the last message may differ
        between passes."""
        return (work_dir / prompt_file).read_text(encoding="utf-8").strip()

    triage_task = task_block("prompt_triage.txt")
    recheck_task = task_block("prompt_pr_recheck.txt")
    summary_task = task_block("prompt_summary.txt")

    raw_filtered = filtered_file.read_text(encoding="utf-8")
    entries = parse_filtered_commits(raw_filtered)
    # Verbatim entries for rendering, keyed by short hash
    raw_by_hash = {}
    for chunk in raw_filtered.split("\n---"):
        e = parse_commit_entry(chunk)
        if e:
            raw_by_hash[e["hash"]] = chunk.strip()

    # Split: short commits skip triage entirely (PR fetched immediately),
    # everything else goes through the per-commit triage request.
    fast_path = [e for e in entries if is_short_commit(e) and e["prs"]]
    triage_queue = [e for e in entries if not (is_short_commit(e) and e["prs"])]
    print(f"\nFast path (short body, PR fetched directly): {len(fast_path)} commit(s)")
    print(f"Triage queue: {len(triage_queue)} commit(s)")

    # PR body bookkeeping shared by fast path, recheck and final summary.
    cache = load_pr_cache(PR_CACHE_PATH)
    failures = {}
    bodies = {}   # num_str -> cache entry (all PR bodies available this run)

    def fetch_bodies(pr_nums, label):
        """Fetch PR bodies for *pr_nums* via GitHub (LRU cache first) and add
        the results to the run-wide *bodies* map."""
        nonlocal bodies
        n_new = 0
        for num in pr_nums:
            if num in bodies:
                continue
            _, entry, source = fetch_pr_body(num, PR_CACHE_PATH, cache, failures)
            if entry:
                bodies[num] = entry
                if source == "fetched":
                    n_new += 1
        if n_new:
            save_pr_cache(cache, PR_CACHE_PATH)
        print(f"  PR descriptions ({label}): {len(bodies)} available, "
              f"failures: {len(failures)}")

    # Fast path: fetch the PR bodies right away; the verdict request happens
    # in step 5 together with the NEEDS_PR commits (single request each).
    fetched = 0   # PR bodies fetched/found this run, capped by --max-prs
    fast_prs = [n for e in fast_path for n in e["prs"] if n not in bodies]
    # Cap the number of PR bodies fetched this run, cuda-titled first.
    def cuda_rank(n):
        return 0 if any("cuda" in e["title"].lower() and n in e["prs"]
                        for e in fast_path) else 1
    fast_prs.sort(key=lambda n: (cuda_rank(n), int(n)))
    fast_prs = fast_prs[:max(0, args.max_prs - fetched)]
    fetched += len(fast_prs)
    over_cap = []
    if fast_prs:
        print(f"Fast-path PRs: {', '.join('#' + n for n in fast_prs)}")
        fetch_bodies(fast_prs, "fast-path")

    # --- Step 4: per-commit triage (one request per commit) ------------------
    print(f"\nTriage pass: one request per commit "
          f"({len(triage_queue)} commits, SKIP / TAKE / NEEDS_PR):")
    decisions = {}   # hash -> dict(decision, pr, raw)

    for e in triage_queue:
        label = f"triage {e['hash']}"
        reply = ask(triage_task,
                    "===== COMMIT ENTRY =====\n\n" + raw_by_hash[e["hash"]]
                    + "\n\n===== END COMMIT =====", label)
        dec, pr, reason = parse_triage_response(reply)
        note = ""
        if dec == "ERROR":
            # Unparsable answer - do not lose the commit; count it as TAKE.
            dec, pr, reason = "TAKE", None, None
            note = " (unparsable -> TAKE)"
        elif dec == "NEEDS_PR":
            if not pr:
                # No number in the answer: use the single PR of this commit.
                pr = e["prs"][0] if len(e["prs"]) == 1 else None
            if not pr or pr not in e["prs"]:
                # No (usable) PR number in the commit entry at all.
                note = " (no PR -> TAKE)"
                dec, pr, reason = "TAKE", None, None
        decisions[e["hash"]] = {
            "decision": dec, "pr": pr,
            "title": e["title"],
            "raw": raw_by_hash[e["hash"]],
            "reason": reason,
        }
        suffix = f" #{pr}" if (dec == "NEEDS_PR" and pr) else ""
        shown = (reason[:60] if dec == "SKIP" and reason else "") or suffix
        if note:
            shown = (shown + note).rstrip()
        print(f"{dec}{(' ' + shown) if shown else ''}  {e['hash']} - {e['title']}")

    # --- Step 4b: prefetch PR bodies for everything still relevant ----------
    # Whatever the triage kept (NEEDS_PR + TAKE) and whatever the fast path
    # did not cover: fetch the bodies now, while the budget lasts, so the
    # verdict pass sees them and the final summary keeps them. NEEDS_PR
    # commits are fetched first (they drive the verdict pass); TAKE commits
    # only enrich the final summary's PR section.
    if args.max_prs > 0:
        budget = max(0, args.max_prs - fetched)

        # Candidate PRs: keep NEEDS_PR first (they drive the verdict pass),
        # then cuda-titled commits, then everything else.
        want = set()
        for h, d in decisions.items():
            if d["decision"] in ("NEEDS_PR", "TAKE") and d["pr"]:
                want.add(d["pr"])
        ranked = sorted(
            want,
            key=lambda n: (
                0 if any(decisions[h]["decision"] == "NEEDS_PR" and decisions[h]["pr"] == n
                         for h in decisions) else 1,
                0 if any(decisions[h]["title"].lower().startswith("cuda")
                         and decisions[h]["pr"] == n for h in decisions) else 1,
                int(n)))
        want = set(ranked[:budget])
        dropped = [n for n in ranked if n not in want]

        if want:
            print(f"\nPrefetching {len(want)} PR description(s) for triaged "
                  "commits (NEEDS_PR first, then cuda):")
            fetch_bodies(sorted(want, key=int), "post-triage prefetch")

        # NEEDS_PR commits without a fetched body fall back to plain TAKE.
        for h, d in decisions.items():
            if d["decision"] == "NEEDS_PR" and d["pr"] not in want:
                d["decision"] = "TAKE"
                d["pr"] = None
                d["reason"] = None

        # PRs that exceeded the fetch budget and were never requested.
        over_cap = dropped
    if over_cap:
        print(f"  NOTE: {len(over_cap)} PR(s) not fetched (--max-prs "
              f"{args.max_prs}): {', '.join('#' + n for n in over_cap)}")

    # --- Step 5: verdict requests for PR-backed commits ----------------------
    # One request per commit that has a fetched PR body: the fast-path commits
    # (never triaged) and the NEEDS_PR commits (re-judged with the PR body).
    # The model only answers TAKE / SKIP here; reasoning is left to the
    # final summary.
    verdict_commits = []
    for e in fast_path:
        # A PR was fetched for this commit (fast_prs may have been capped)
        if any(n in bodies for n in e["prs"]):
            verdict_commits.append((e, next(n for n in e["prs"] if n in bodies)))
    for h, d in decisions.items():
        if d["decision"] == "NEEDS_PR" and d["pr"] in bodies:
            e = next(c for c in entries if c["hash"] == h)
            verdict_commits.append((e, d["pr"]))

    if verdict_commits:
        print(f"\nRecheck pass: {len(verdict_commits)} PR-backed commit(s) "
              "(one request each, TAKE / SKIP):")
    for e, num in verdict_commits:
        label = f"recheck {e['hash']}"
        pr_entry = bodies[num]
        pr_text = (f"===== PR #{num} DESCRIPTION =====\n"
                   f"Title: {pr_entry['title']}  [{pr_entry['state']}]\n"
                   f"{pr_entry['body']}\n===== END PR DESCRIPTION =====")
        question = (f"===== COMMIT ENTRY =====\n\n{raw_by_hash[e['hash']]}\n\n"
                    "===== END COMMIT =====\n\n" + pr_text + "\n\n"
                    "Answer with exactly one line: TAKE or SKIP "
                    "(TAKE = worth including in the summary).")
        reply = ask(recheck_task, question, label)
        dec, _, reason = parse_triage_response(reply)
        note = ""
        if dec == "ERROR":
            dec, reason = "TAKE", None
            note = " (unparsable -> TAKE)"
        elif dec == "NEEDS_PR":
            # No further PR round after this one: demote to TAKE.
            dec, reason = "TAKE", None
            note = " (NEEDS_PR -> TAKE)"
        decisions[e["hash"]] = {
            "decision": dec, "pr": num,
            "title": e["title"],
            "raw": raw_by_hash[e["hash"]],
            "reason": reason,
        }
        shown = (reason[:60] if dec == "SKIP" and reason else "") or note
        print(f"{dec}{(' ' + shown) if shown else ''}  #{num}  "
              f"{e['hash']} - {e['title']}")

    # Anything still undecided (PR fetch failed, PR dropped by --max-prs or
    # triage stuck on NEEDS_PR): fall back to TAKE so commits are not lost,
    # but note that no PR body was available for them.
    for h, d in decisions.items():
        if d["decision"] not in ("SKIP", "TAKE"):
            print(f"TAKE (no PR body)  {h} - {d['title']}")
            d["decision"] = "TAKE"
            d["pr"] = None
        d.setdefault("reason", None)

    # --- Step 6: final summary (single request) ------------------------------
    taken = [d for d in decisions.values() if d["decision"] == "TAKE"]
    if not taken:
        summary_body = ("No commit was selected as relevant for my setup in "
                        "this run (all triaged as SKIP).")
    else:
        # summary_task is already the standalone task block built next to the
        # other task blocks (shared base prompt stays untouched -> cache hit).
        commit_blocks = [
            "===== COMMIT ENTRY =====\n\n" + d["raw"] + "\n===== END COMMIT ====="
            for d in taken
        ]
        pr_nums = sorted({d["pr"] for d in taken if d["pr"] and d["pr"] in bodies},
                         key=int)
        pr_section = ""
        if pr_nums:
            pr_section = build_pr_section({n: bodies[n] for n in pr_nums})
        taken_prs = {d["pr"] for d in taken if d["pr"]}
        dropped = taken_prs - set(pr_nums)
        if dropped:
            print(f"  WARN: PR bodies missing for kept commits: "
                  f"{', '.join('#' + n for n in sorted(dropped))}")
        print(f"\nFinal summary: one request with {len(taken)} commit(s) "
              f"and {len(pr_nums)} PR description(s)...")
        question = "\n\n".join(
            commit_blocks + ([pr_section] if pr_section else []))
        reply = ask(summary_task, question, "summarizer", max_tokens=32768)
        summary_body = reply

    # Appendix: every skipped commit (hash + title with inline PR links + reason).
    skipped = sorted(
        ((h, d["title"], parse_commit_entry(d["raw"])["prs"], d)
         for h, d in decisions.items() if d["decision"] == "SKIP"),
        key=lambda t: t[0])
    if skipped:
        print(f"\nSkipped commits: {len(skipped)} (listed at the bottom of "
              "the summary)")
        summary_body = summary_body.rstrip() + "\n\n" + build_skipped_section(skipped)

    dump_summary(summary_body)
    print("Done.")


if __name__ == "__main__":
    main()

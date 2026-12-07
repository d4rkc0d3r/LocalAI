#!/usr/bin/env python3
"""Fetch upstream llama.cpp changes, build a prompt from local files and query
a local llama.cpp server to summarize them.

All of the workflow logic lives here; summarize_changes.bat is just a thin
wrapper that calls this script.

Steps:
  1. Run git fetch in the llama.cpp-latest repo and write the list of new
     upstream commits to changes_raw_commits.md (mirrors fetch_changes.bat).
  2. Non-LLM prefiltering: drop commits whose title starts with sycl/vulkan/
     vendor/docs/hip/metal and write the rest to changes_filtered_commits.md;
     this is the commit list both LLM passes see.
  3. Pass 1 (PR selector): prompt_pr_select.txt + the packaged context asks the
     model which PR numbers might be interesting based on title alone. Short
     commits (cuda-titled <10 body lines, or <5 body lines for anything that
     survived filtering) are additionally marked programmatically.
  4. Fetch the markdown body of those PR numbers from the GitHub REST API,
     with an LRU cache on disk (pr_cache.json, max 1000 entries).
  5. Pass 2 (summarizer): a follow-up message in the same chain (prompt cache
     friendly) containing only prompt.txt + the PR descriptions.
  6. Write the answer to the output file with a small header.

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
    --server-url  Base URL of the llama.cpp server (default: http://127.0.0.1:8000)
    --output      Path to write the summary output file
    --dir         Directory for the workflow files (default: this script's dir)
    --repo        llama.cpp repo to fetch from (default: <root>/llama.cpp-latest)
    --server-exe  llama-server.exe to call with --help (default: <root>/llama.cpp-CUDA/llama-server.exe)
    --branch      Upstream branch to compare against (default: repo's current branch)
    --fetch-only  Only do the fetch step, no LLM query
    --no-fetch    Skip the fetch step (use existing changes_raw_commits.md)
    --max-prs     Max PR bodies to fetch per run (default: 30)
    --skip-pr-pass  After the fetch step only; skip the PR selector and
                     description passes and go straight to the summarizer
"""
import argparse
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
DEFAULT_MODEL = "Inkling-2-Mini-medium"
GITHUB_REPO = "ggml-org/llama.cpp"
PR_CACHE_PATH = SCRIPT_DIR / "pr_cache.json"
PR_CACHE_MAX = 1000          # max cached PR bodies, LRU-evicted
DEFAULT_MAX_PRS = 30         # max PR bodies to fetch per run
CUDA_LINE_LIMIT = 10         # cuda-titled commits: fetch PR body below this many body lines
BODY_LINE_LIMIT = 5          # any surviving commit: fetch PR body below this many lines


def scrub(content):
    """Replace special thinking-boundary characters so they don't confuse the
    model."""
    return content.replace("\u001c", "<START_THINKING_TOKEN>").replace("\u001d", "<END_THINKING_TOKEN>")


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
                         "hexagon")


def filter_changes(input_path, output_path):
    """Non-LLM prefiltering: drop commits whose title starts (case-insensitive,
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


def query_server_messages(server_url, model, messages, max_tokens=32768, label=""):
    """Send a chat request with an explicit message list and return the
    assistant text. This never exits on failure - the
    caller decides whether a failed pass is fatal."""
    body = {
        "model": model,
        "stream": False,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    url = f"{server_url}/v1/chat/completions"
    print(f"Sending request to {url}{(' (' + label + ')') if label else ''} (may take a few minutes)...")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3600) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"ERROR: request failed: {e}", file=sys.stderr)
        return None, None
    if data.get("error"):
        print(f"ERROR: server error: {data['error']}", file=sys.stderr)
        return None, None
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


def extract_pr_numbers(text):
    """All PR numbers mentioned as (#NN) or #NN in the commit list."""
    return sorted(set(re.findall(r"#(\d+)", text)))


def select_pr_numbers(response):
    """Parse '#NN' tokens out of the selector model's response."""
    return sorted(set(re.findall(r"#(\d+)", response)))


def auto_mark_prs(text):
    """Programmatic PR marking from the filtered commit list: a PR is marked
    for fetching when its commit either

      * contains 'cuda' in its title and the commit body is shorter than
        CUDA_LINE_LIMIT body lines, or
      * survived the prefix filtering and its commit body is shorter than
        BODY_LINE_LIMIT lines (any surviving short commit is worth a look).

    Returns an ordered list of PR number strings from the commit entries."""
    marked = []

    def add(texts):
        for n in re.findall(r"#(\d+)", " ".join(texts)):
            if n not in marked:
                marked.append(n)

    for entry in text.split("\n---"):
        m = re.search(r"^###\s+[0-9a-fA-F]+\s+-\s+(.+)$", entry, re.M)
        if not m:
            continue
        title = m.group(1)
        body = re.sub(r"^###\s+[0-9a-fA-F]+\s+-\s+.+$", "", entry,
                      count=1, flags=re.M).strip("\n").lstrip("\n")
        body_lines = len([ln for ln in body.splitlines() if ln.strip()])
        if "cuda" in title.lower() and body_lines < CUDA_LINE_LIMIT:
            add([title, body])
        elif body_lines < BODY_LINE_LIMIT:
            add([title, body])
    return marked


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


def build_pr_section(bodies, failures):
    """Build the '===== PR DESCRIPTIONS =====' prompt section."""
    parts = [
        "",
        "===== PR DESCRIPTIONS =====",
        "",
        "The following pull request descriptions are available for some of the",
        "commits in the change list above (matched by their (#NN) number).",
        "Commits without a description listed here had no usable commit",
        "message AND no fetchable PR body - judge them by the title alone",
        "as before. Include the PR link in the table for each covered commit.",
    ]
    if failures:
        skipped = ", ".join(f"#{n}" for n in sorted(failures, key=int))
        parts.append(f"NOTE: PR bodies could not be fetched for: {skipped}")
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
    parser.add_argument("--skip-pr-pass", action="store_true",
                        help="skip the PR selector/fetch pass and summarize from commit text only")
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

    prompt_path = work_dir / "prompt.txt"
    if not prompt_path.exists():
        print(f"ERROR: missing file {prompt_path}", file=sys.stderr)
        sys.exit(1)
    prompt_text = prompt_path.read_text(encoding="utf-8").strip()

    # Files to include in the prompt context. The commit list is the
    # non-LLM-filtered variant (prefix filter drops Metal/SYCL/Vulkan/etc.);
    # PR numbers in the selector come from the filtered file too.
    filtered_file = work_dir / "changes_filtered_commits.md"
    try:
        filter_changes(changes_file, filtered_file)
    except OSError as e:
        print(f"ERROR: filter step failed: {e}", file=sys.stderr)
        sys.exit(1)
    print()

    files = [
        filtered_file,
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

    def build_context(prefix_parts):
        """Assemble the shared prompt context: prefix parts + all files + help."""
        parts = list(prefix_parts)
        for f in files:
            parts.append("")
            parts.append(f"===== FILE: {f.name} =====")
            parts.append(scrub(f.read_text(encoding="utf-8")))
        parts.append("")
        parts.append("===== END OF FILES =====")
        if server_help:
            parts.append("")
            parts.append("===== llama-server --help =====")
            parts.append(server_help)
        return "\n".join(parts)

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

    # --- Pass 1 (optional): select interesting PR numbers by title alone ---
    pr_section = ""
    select_prompt = select_reply = None
    if args.skip_pr_pass:
        print("Skipping PR description pass (--skip-pr-pass).")
    else:
        select_path = work_dir / "prompt_pr_select.txt"
        if not select_path.exists():
            print(f"ERROR: missing file {select_path}", file=sys.stderr)
            sys.exit(1)
        select_prompt = build_context(
            [select_path.read_text(encoding="utf-8").strip()])
        print(f"Pass 1 prompt size: {len(select_prompt) / 1024:.1f} KB")
        select_reply, _ = query_server_messages(
            server_url, model, [{"role": "user", "content": select_prompt}],
            max_tokens=1024, label="pass 1")
        if select_reply is None:
            print("ERROR: pass 1 request failed.", file=sys.stderr)
            sys.exit(1)

        # Hallucination guard: only keep numbers the model actually saw in
        # the filtered commit list, then cap to --max-prs. On top of that,
        # short commits are marked programmatically (see auto_mark_prs).
        filtered_text = filtered_file.read_text(encoding="utf-8")
        valid = set(extract_pr_numbers(filtered_text))
        chosen = [n for n in select_pr_numbers(select_reply)
                  if n in valid][:args.max_prs]
        for n in auto_mark_prs(filtered_text):
            if n in valid and n not in chosen:
                chosen.append(n)
        chosen.sort(key=int)
        print(f"Selected PR numbers: {chosen if chosen else 'NONE'}")

        if chosen:
            # Fetch PR bodies (GitHub + on-disk LRU cache)
            cache = load_pr_cache(PR_CACHE_PATH)
            failures = {}
            dirty = False
            bodies = {}
            n_fetched = n_cached = 0
            for num in chosen:
                body, entry, source = fetch_pr_body(num, PR_CACHE_PATH, cache, failures)
                if entry:
                    bodies[num] = entry
                    if source == "fetched":
                        n_fetched += 1
                        dirty = True
                    else:
                        n_cached += 1
                if len(failures) >= 2:
                    print(f"Stopping after {len(failures)} fetch failures; "
                          "skipping remaining PRs.")
                    break
            if dirty:
                save_pr_cache(cache, PR_CACHE_PATH)
            pr_section = build_pr_section(bodies, failures)
            print(f"PR descriptions: {n_fetched} fetched, {n_cached} from "
                  f"cache, {len(failures)} failed")

    # --- Pass 2 / final summary ---
    if args.skip_pr_pass or not pr_section:
        # Single-request flow: prompt only, nothing extra appended.
        prompt_content = build_context([prompt_text])
        print(f"Prompt size: {len(prompt_content) / 1024:.1f} KB")
        text, data = query_server_messages(
            server_url, model, [{"role": "user", "content": prompt_content}],
            label="summarizer")
        if text is None:
            print("ERROR: summarizer request failed.", file=sys.stderr)
            sys.exit(1)
    else:
        # Pass 2 is a second message in the SAME chat chain so the server
        # reuses the pass-1 prompt cache. The new message only carries
        # prompt.txt + the PR descriptions.
        chain = [
            {"role": "user", "content": select_prompt},
            {"role": "assistant", "content": select_reply},
            {"role": "user", "content": "# Summary task\n\n" + pr_section.strip()
             + "\n\n" + prompt_text},
        ]
        print(f"Pass 2 request: chained ({len(chain)} messages)")
        text, data = query_server_messages(
            server_url, model, chain, label="pass 2")
        if text is None:
            print("ERROR: pass 2 request failed.", file=sys.stderr)
            sys.exit(1)

    dump_summary(text)
    usage = data.get("usage", {})
    print(f"Done. Tokens: {usage.get('prompt_tokens', '?')} prompt / "
          f"{usage.get('completion_tokens', '?')} completion")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Fetch upstream llama.cpp changes, build a prompt from local files and query
a local llama.cpp server to summarize them.

All of the workflow logic lives here; summarize_changes.bat is just a thin
wrapper that calls this script.

Steps:
  1. Run git fetch in the llama.cpp-latest repo and write the list of new
     upstream commits to changes_raw_commits.md (mirrors fetch_changes.bat).
  2. Build a prompt from prompt.txt, the raw change list and the README /
     LaunchServer.bat / models.ini context files, plus the --help output of
     llama-server.exe, and send it to the local server.
  3. Write the answer to the output file with a small header.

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
"""
import argparse
import json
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


def query_server(server_url, model, prompt_content):
    """Send the prompt to the chat completions endpoint and return the response."""
    body = {
        "model": model,
        "stream": False,
        "max_tokens": 32768,
        "messages": [{"role": "user", "content": prompt_content}],
    }
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    url = f"{server_url}/v1/chat/completions"
    print(f"Sending request to {url} (may take a few minutes)...")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3600) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as e:
        print(f"ERROR: request failed: {e}", file=sys.stderr)
        print(f"Is the server running with the {model} model loaded?", file=sys.stderr)
        sys.exit(1)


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

    # Files to include in the prompt context
    files = [
        changes_file,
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

    # Build prompt parts
    parts = [prompt_text]
    for f in files:
        content = f.read_text(encoding="utf-8")
        # Replace special thinking-boundary characters so they don't confuse the model.
        content = content.replace("<think>", "<START_THINKING_TOKEN>").replace("</think>", "<END_THINKING_TOKEN>")
        parts.append("")
        parts.append(f"===== FILE: {f.name} =====")
        parts.append(content)
    parts.append("")
    parts.append("===== END OF FILES =====")
    if server_help:
        parts.append("")
        parts.append("===== llama-server --help =====")
        parts.append(server_help)

    prompt_content = "\n".join(parts)
    print(f"Prompt size: {len(prompt_content) / 1024:.1f} KB")

    # Step 3 - query the server and write the summary
    data = query_server(server_url, model, prompt_content)
    answer = data["choices"][0]["message"]["content"]

    # Build output
    header = (
        f"# llama.cpp Changes Summary\n"
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"Model: {model}\n"
        f"Source: changes_raw_commits.md\n"
        f"---\n\n"
    )

    output_path.write_text(header + answer, encoding="utf-8")

    usage = data.get("usage", {})
    print(f"Done. Tokens: {usage.get('prompt_tokens', '?')} prompt / {usage.get('completion_tokens', '?')} completion")
    print(f"Written to {output_path}")


if __name__ == "__main__":
    main()

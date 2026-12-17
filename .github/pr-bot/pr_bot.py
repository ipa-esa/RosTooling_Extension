#!/usr/bin/env python3
"""PR bot: describes and reviews a pull request. It never pushes, approves or merges.

Runs from the BASE branch (pull_request_target) and never checks out or executes
PR code. Everything from the PR, the diff, the linked issues and the repository
files the model reads is untrusted text.

Two jobs, two commands:
  analyze  (read-only token + model token) checks out the base branch, lets the
           model look around with READ-ONLY tools (list_dir, read_file, search),
           and emits a JSON analysis. It can write nothing to GitHub.
  publish  (write token, NO model token, no repository checkout) re-validates the
           analysis and writes the PR description block, the comment and labels.
  all      both in one process (offline tests with --dry-run).

Two modes:
  review     PR from a feature branch: model-written summary + review notes,
             status:in-review on the linked issues.
  promotion  PR from the integration branch (devel) into the default branch:
             no model call; lists the merged PRs and the `Fixes #N` lines so the
             issues close when the promotion is merged.

Env: GH_TOKEN, GITHUB_REPOSITORY, GITHUB_EVENT_PATH, GITHUB_OUTPUT, PR_NUMBER, ANALYSIS,
     FHGENIE_API_TOKEN, FHGENIE_BASE_URL, FHGENIE_MODEL, FHGENIE_PR_REASONING (default max),
     FHGENIE_PR_TIMEOUT (seconds per request, default 300), FHGENIE_PR_TOOLS (0 disables tools).
Flags: --dry-run, --model-response FILE, --pr N, --repo-root DIR
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "triage"))
import triage as T  # noqa: E402  shared sanitising, model call, gh helper

BEGIN = "<!-- pr-bot:v1:begin -->"
END = "<!-- pr-bot:v1:end -->"
MARKER = "<!-- pr-bot:comment:v1 -->"
IN_REVIEW = "status:in-review"
DROP_ON_REVIEW = ("status:triaged", "status:reproduced")
MATCHES = ("yes", "partly", "no", "no_linked_issue")
MAX_DIFF = 60000
MAX_PATCH = 4000
SKIP_NAMES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "gradle.lockfile")
SKIP_DIRS = ("/generated/", "/xtend-gen/", "/src-gen/", "/node_modules/", "/out/")
SKIP_EXT = (".jar", ".png", ".jpg", ".gif", ".ico", ".svg", ".lock", ".min.js", ".zip", ".vsix")
CLOSE_RE = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+((?:[\w.-]+/[\w.-]+)?)#(\d+)")
TRIAGE_RE = re.compile(r"<!-- triage:v1\s*(\{.*?\})\s*-->", re.S)


# ---------------------------------------------------------------- pure helpers
def strip_managed(body):
    return re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), "", body or "", flags=re.S)


def replace_block(body, block):
    new = f"{BEGIN}\n{block}\n{END}"
    body = body or ""
    if BEGIN in body and END in body.split(BEGIN, 1)[1]:
        return re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), lambda _m: new, body, count=1, flags=re.S)
    return (body.rstrip() + "\n\n" if body.strip() else "") + new + "\n"


def closing_refs(text, repo, limit=5):
    """Issue numbers closed by `Fixes #N` style keywords. Same repository only."""
    out = []
    for slug, num in CLOSE_RE.findall(strip_managed(text)):
        if slug and slug.lower() != repo.lower():
            continue
        if int(num) not in out:
            out.append(int(num))
    return out[:limit]


def should_review(pr, repo):
    if pr.get("state") != "open":
        return False, "PR is not open"
    if (pr.get("head", {}).get("repo") or {}).get("full_name") != repo:
        return False, "fork PR (head repository differs)"
    if pr.get("draft"):
        return False, "draft PR"
    if (pr.get("user") or {}).get("type") == "Bot":
        return False, "PR author is a bot"
    return True, "ok"


def mode_for(pr, default_branch, integration):
    if pr["base"]["ref"] == default_branch and pr["head"]["ref"] == integration:
        return "promotion"
    return "review"


def flagged(files, patterns):
    hits = []
    for f in files:
        n = f["filename"]
        for p in patterns:
            if (p.endswith("/") and n.startswith(p)) or (not p.endswith("/") and (n == p or os.path.basename(n) == p)):
                hits.append(n)
                break
    return hits


def touches_tests(files, markers):
    return any(m in "/" + f["filename"] for f in files for m in markers)


def build_diff(files, cap=MAX_DIFF, per_file=MAX_PATCH):
    out, used, omitted = [], 0, 0
    for f in files:
        name = f["filename"]
        head = f"### {name} ({f.get('status')}, +{f.get('additions', 0)}/-{f.get('deletions', 0)})"
        patch = f.get("patch")
        if name.endswith(SKIP_EXT) or os.path.basename(name) in SKIP_NAMES or any(d in "/" + name for d in SKIP_DIRS) or not patch:
            out.append(head + " [content omitted]")
            omitted += 1
            continue
        chunk = head + "\n" + patch[:per_file] + ("\n[truncated]" if len(patch) > per_file else "")
        if used + len(chunk) > cap:
            out.append(head + " [omitted: diff size limit]")
            omitted += 1
            continue
        used += len(chunk)
        out.append(chunk)
    return "\n".join(out), omitted


def triage_hints(comments, areas):
    """Validated machine block from the Actions bot's triage comment, never from a user."""
    c = T.find_bot_comment(comments)
    m = TRIAGE_RE.search((c or {}).get("body") or "")
    if not m:
        return None
    try:
        r = T.validate(json.loads(m.group(1)), areas)
    except (ValueError, TypeError):
        return None
    return {k: r[k] for k in ("type", "area", "severity", "repo_fit", "repro_hints", "missing_info", "suspected_files")}


def build_user_message(pr, files_text, issues, n_files, omitted):
    parts = [f"Title: {T.strip_hidden(pr.get('title'))[:300]}",
             f"Author: {(pr.get('user') or {}).get('login', '')}",
             f"Base: {pr['base']['ref']}  Head: {pr['head']['ref']}",
             "Description:", T.strip_hidden(strip_managed(pr.get("body")))[:4000]]
    if not issues:
        parts.append("Linked issues: none")
    for i in issues:
        parts += [f"--- linked issue #{i['number']} ---", f"Title: {T.strip_hidden(i['title'])[:300]}",
                  T.strip_hidden(i["body"])[:3000],
                  "Validated triage hints: " + (json.dumps(i["hints"]) if i["hints"] else "none")]
    parts += [f"--- changed files: {n_files} ({omitted} with content omitted) ---", files_text]
    return "<<<UNTRUSTED_PR\n" + "\n".join(parts).replace("UNTRUSTED_PR", "UNTRUSTED") + "\nUNTRUSTED_PR>>>"


def validate(obj):
    if not isinstance(obj, dict) or "summary" not in obj:
        raise ValueError("no summary in model output")
    match = obj.get("matches_issue", "no_linked_issue")
    if match not in MATCHES:
        raise ValueError(f"bad matches_issue: {match!r}")
    return {
        "summary": T.clean(obj.get("summary"), 500),
        "changes": T._str_list(obj.get("changes"), 8, 200),
        "matches_issue": match,
        "matches_issue_reason": T.clean(obj.get("matches_issue_reason"), 250),
        "risks": T._str_list(obj.get("risks")),
        "missing_tests": T._str_list(obj.get("missing_tests"), 5),
        "breaking_change": obj.get("breaking_change") is True,
    }


def extract(raw):
    dec = json.JSONDecoder()
    for i, ch in enumerate(raw or ""):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(raw[i:])
            except ValueError:
                continue
            if isinstance(obj, dict) and "summary" in obj:
                return obj
    raise ValueError("no JSON object with a 'summary' key in model output")


def facts_lines(pr, default_branch, integration, files, cfg, omitted, truncated_list):
    lines = []
    tests = touches_tests(files, cfg["test_markers"])
    lines.append(f"- Tests touched: {'yes' if tests else '**no**'}")
    hits = flagged(files, cfg["sensitive_paths"])
    if hits:
        shown = ", ".join(f"`{T.clean(h, 100)}`" for h in hits[:10]) + (f" and {len(hits) - 10} more" if len(hits) > 10 else "")
        lines.append(f"- ⚠ Build, pipeline or agent files changed: {shown}")
    if pr["base"]["ref"] == default_branch and pr["head"]["ref"] != integration:
        lines.append(f"- ⚠ Branch policy: changes reach `{default_branch}` through `{integration}`; "
                     f"this PR comes from `{T.clean(pr['head']['ref'], 80)}`.")
    if omitted or truncated_list:
        lines.append("- ⚠ The review saw a partial diff (large, generated or too many files).")
    return lines


def render_block(res):
    lines = ["#### Summary (automated)", "", res["summary"], ""]
    if res["changes"]:
        lines += [f"- {c}" for c in res["changes"]] + [""]
    lines.append("<sub>Generated by the PR bot; edit freely outside this block.</sub>")
    return "\n".join(lines)


def render_comment(res, issues, facts, model):
    lines = ["### PR review notes", ""]
    nums = ", ".join(f"#{i['number']}" for i in issues) or "none"
    reason = f" — {res['matches_issue_reason']}" if res["matches_issue_reason"] else ""
    lines += [f"**Matches linked issue ({nums}):** {res['matches_issue'].replace('_', ' ')}{reason}", ""]
    if res["breaking_change"]:
        lines += ["**Possible breaking change.**", ""]
    if res["risks"]:
        lines += ["**Risks to check**"] + [f"- {r}" for r in res["risks"]] + [""]
    if res["missing_tests"]:
        lines += ["**Tests that look missing**"] + [f"- {t}" for t in res["missing_tests"]] + [""]
    lines += ["**Checks**"] + facts + ["",
              f"<sub>Automated review ({T.clean(model, 80)}). Hints only: this bot never approves, requests changes or merges.</sub>",
              MARKER]
    return "\n".join(lines)


def render_promotion(prs, issues, default_branch, integration, truncated, unlinked=()):
    block = ["#### Included in this promotion (automated)", ""]
    block += [f"- #{p['number']} {T.clean(p['title'], 100)}" for p in prs] or ["- nothing merged into the integration branch"]
    if truncated:
        block += ["", "_Commit list truncated; check the history for anything missing._"]
    block += [""] + [f"Fixes #{i}" for i in issues] + ["", "<sub>Generated by the PR bot from the PRs merged into "
                                                         f"`{integration}`. Merging closes the issues above.</sub>"]
    comment = ["### Promotion check", "",
               f"`{integration}` into `{default_branch}`: {len(prs)} merged PR(s), {len(issues)} open issue(s) will close on merge.", ""]
    comment += [f"- Fixes #{i}" for i in issues] or ["- no linked open issues found"]
    if unlinked:
        comment += ["", "**Merged PRs without a `Fixes #N` line (their issues will not close):** "
                    + ", ".join(f"#{p['number']}" for p in unlinked)]
    comment += ["", "Merging requires the maintainer's go-ahead that testing is complete.", MARKER]
    return "\n".join(block), "\n".join(comment)


def find_comment(comments):
    for c in comments:
        if (c.get("user") or {}).get("login") == T.BOT_LOGIN and MARKER in (c.get("body") or ""):
            return c
    return None


# ---------------------------------------------------------------- GitHub
def try_gh(args, body=None):
    try:
        return T.gh(args, body)
    except subprocess.CalledProcessError:
        return None


def load_issue(repo, n, areas):
    i = try_gh([f"repos/{repo}/issues/{n}"])
    if not i or i.get("pull_request") or i.get("state") != "open":
        return None
    comments = try_gh([f"repos/{repo}/issues/{n}/comments?per_page=100"]) or []
    return {"number": n, "title": i.get("title") or "", "body": i.get("body") or "",
            "labels": [l["name"] for l in i.get("labels", [])], "hints": triage_hints(comments, areas)}


def update_labels(repo, issue, repo_labels, dry):
    add = [IN_REVIEW] if IN_REVIEW in repo_labels and IN_REVIEW not in issue["labels"] else []
    drop = [l for l in DROP_ON_REVIEW if l in issue["labels"]]
    if dry:
        print(f"--- issue #{issue['number']}: add {add} remove {drop}")
        return
    for l in drop:
        try_gh(["-X", "DELETE", f"repos/{repo}/issues/{issue['number']}/labels/{l.replace(':', '%3A')}"])
    if add:
        try_gh([f"repos/{repo}/issues/{issue['number']}/labels"], {"labels": add})


def promotion_data(repo, base, head, integration):
    cmp_ = try_gh([f"repos/{repo}/compare/{base}...{head}"]) or {}
    commits = cmp_.get("commits", [])
    prs = {}
    for c in commits[:100]:
        for p in try_gh([f"repos/{repo}/commits/{c['sha']}/pulls"]) or []:
            if p.get("merged_at") and p["base"]["ref"] == integration:
                prs[p["number"]] = p
    return sorted(prs.values(), key=lambda p: p["number"]), len(commits) > 100


# ---------------------------------------------------------------- read-only tools
MAX_CALLS = 15
MAX_ROUNDS = 18
MAX_TOOL_CHARS = 12000
MAX_TOOL_TOTAL = 150000
MAX_LOOP_SECONDS = 480
MAX_FILE_BYTES = 1_500_000
SEARCH_SKIP_DIRS = {".git", "node_modules", "out", "src-gen", "xtend-gen", "target", "build", "bin"}
TOOLS = [
    {"type": "function", "function": {
        "name": "list_dir",
        "description": "List a directory of the repository as it is BEFORE this PR. Path is relative to the repository root; use an empty string for the root.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read lines of a text file of the repository as it is BEFORE this PR (numbered lines).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer"}, "max_lines": {"type": "integer"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "search",
        "description": "Find a literal string (not a regex) in the repository files. Optional path limits the search to a directory.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}, "path": {"type": "string"}},
                       "required": ["text"]}}},
]


class ToolError(Exception):
    pass


class ToolsUnsupported(Exception):
    pass


def safe_path(root, rel):
    """Resolve rel inside root. Rejects .., .git, NUL and symlinks that leave root."""
    rel = (rel or "").strip()
    if "\x00" in rel or len(rel) > 400:
        raise ToolError("bad path")
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts or ".git" in parts:
        raise ToolError("path not allowed")
    root_real = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root_real, *parts))
    if full != root_real and not full.startswith(root_real + os.sep):
        raise ToolError("path escapes the repository")
    return full, "/".join(parts)


def _is_text(path):
    try:
        with open(path, "rb") as f:
            return b"\0" not in f.read(4096)
    except OSError:
        return False


def tool_list_dir(root, args):
    full, rel = safe_path(root, args.get("path", ""))
    if not os.path.isdir(full):
        raise ToolError("not a directory")
    names = sorted(n for n in os.listdir(full) if n != ".git")
    out = [n + "/" if os.path.isdir(os.path.join(full, n)) else n for n in names[:200]]
    if len(names) > 200:
        out.append(f"... {len(names) - 200} more entries")
    return "\n".join(out) or "(empty)"


def tool_read_file(root, args):
    full, rel = safe_path(root, args.get("path", ""))
    if not os.path.isfile(full):
        raise ToolError("not a file")
    if os.path.getsize(full) > MAX_FILE_BYTES:
        raise ToolError("file too large; use search or read a smaller file")
    if not _is_text(full):
        raise ToolError("binary file")
    start = args.get("start_line", 1)
    count = args.get("max_lines", 200)
    if not isinstance(start, int) or not isinstance(count, int) or isinstance(start, bool) or isinstance(count, bool):
        raise ToolError("start_line and max_lines must be integers")
    start, count = max(start, 1), min(max(count, 1), 400)
    with open(full, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    chunk = lines[start - 1:start - 1 + count]
    out, used = [], 0
    for n, line in enumerate(chunk, start):
        row = f"{n}: {line[:300]}"
        if used + len(row) > MAX_TOOL_CHARS:
            out.append(f"[output cut; continue with start_line={n}]")
            break
        used += len(row) + 1
        out.append(row)
    else:
        if start - 1 + count < len(lines):
            out.append(f"[more lines follow; continue with start_line={start + count}]")
    return "\n".join(out) or "(no lines in that range)"


def tool_search(root, args):
    text = args.get("text")
    if not isinstance(text, str) or not 3 <= len(text) <= 200:
        raise ToolError("text must be a string of 3 to 200 characters")
    full, rel = safe_path(root, args.get("path", ""))
    if not os.path.isdir(full) and not os.path.isfile(full):
        raise ToolError("path not found")
    hits, scanned, t0 = [], 0, time.monotonic()
    root_real = os.path.realpath(root)
    targets = [full] if os.path.isfile(full) else None
    walker = [(os.path.dirname(full), [], [os.path.basename(full)])] if targets else os.walk(full, followlinks=False)
    for dirpath, dirs, files in walker:
        dirs[:] = sorted(d for d in dirs if d not in SEARCH_SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(files):
            p = os.path.join(dirpath, name)
            if os.path.islink(p) or name.endswith(SKIP_EXT):
                continue
            scanned += 1
            if scanned > 20000 or time.monotonic() - t0 > 10:
                hits.append("[search stopped: scan limit reached]")
                return "\n".join(hits)
            try:
                if os.path.getsize(p) > MAX_FILE_BYTES or not _is_text(p):
                    continue
                with open(p, encoding="utf-8", errors="replace") as f:
                    for n, line in enumerate(f, 1):
                        if text in line:
                            hits.append(f"{os.path.relpath(p, root_real)}:{n}: {line.strip()[:160]}")
                            if len(hits) >= 40:
                                hits.append("[more matches omitted; narrow the search]")
                                return "\n".join(hits)
            except OSError:
                continue
    return "\n".join(hits) or "no matches"


TOOL_FUNCS = {"list_dir": tool_list_dir, "read_file": tool_read_file, "search": tool_search}


class Budget:
    def __init__(self, calls=MAX_CALLS, chars=MAX_TOOL_TOTAL, seconds=MAX_LOOP_SECONDS, clock=time.monotonic):
        self.max_calls, self.max_chars, self.seconds, self.clock = calls, chars, seconds, clock
        self.calls, self.used, self.t0 = 0, 0, clock()

    def exhausted(self):
        return self.calls >= self.max_calls or self.used >= self.max_chars or self.clock() - self.t0 > self.seconds

    def run(self, root, name, args):
        if self.exhausted():
            return "error: tool budget used up; reply with the final JSON object now"
        self.calls += 1
        fn = TOOL_FUNCS.get(name)
        try:
            if fn is None:
                raise ToolError("unknown tool")
            if not isinstance(args, dict):
                raise ToolError("arguments must be an object")
            out = fn(root, args)
        except ToolError as e:
            out = f"error: {e}"
        except OSError:
            out = "error: could not read that path"
        out = out[:MAX_TOOL_CHARS]
        self.used += len(out)
        return out


def run_loop(messages, root, chat, budget=None):
    """Tool loop. `chat(messages, tools_or_None)` returns the raw assistant message dict.
    Returns (final_text, number_of_tool_calls)."""
    budget = budget or Budget()
    for _ in range(MAX_ROUNDS):
        msg = chat(messages, None if budget.exhausted() else TOOLS)
        calls = msg.get("tool_calls") or []
        if not calls:
            if msg.get("content"):
                return msg["content"], budget.calls
            raise ValueError("empty model reply")
        messages.append(msg)
        for c in calls:
            fn = c.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = None
            messages.append({"role": "tool", "tool_call_id": c.get("id"),
                             "content": budget.run(root, fn.get("name"), args)})
        if budget.exhausted():
            messages.append({"role": "user", "content": "The tool budget is used up. Reply now with the final JSON object only."})
    messages.append({"role": "user", "content": "Reply now with the final JSON object only."})
    msg = chat(messages, None)
    if not msg.get("content"):
        raise ValueError("no final answer after the tool rounds")
    return msg["content"], budget.calls


def make_chat(base, model, token, effort, timeout):
    def chat(messages, tools):
        body = {"model": model, "temperature": 0, "reasoning_effort": effort, "messages": messages}
        if tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        req = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "replace")
            if tools and e.code in (400, 422):
                raise ToolsUnsupported(f"HTTP {e.code}: {detail}")
            raise
    return chat


# ---------------------------------------------------------------- commands
def context(repo, number, cfg):
    """Fresh PR state with the guards applied. Returns a dict; ctx['skip'] is a reason or None."""
    pr = T.gh([f"repos/{repo}/pulls/{number}"])
    ok, why = should_review(pr, repo)
    ctx = {"pr": pr, "skip": None if ok else why, "number": number}
    if not ok:
        return ctx
    ctx["default_branch"] = T.gh([f"repos/{repo}"])["default_branch"]
    integration = cfg["integration_branch"]
    if pr["base"]["ref"] not in (ctx["default_branch"], integration):
        ctx["skip"] = "base branch is not the default or integration branch"
        return ctx
    ctx["mode"] = mode_for(pr, ctx["default_branch"], integration)
    return ctx


def review_inputs(repo, ctx, cfg):
    pr, number = ctx["pr"], ctx["number"]
    files = try_gh([f"repos/{repo}/pulls/{number}/files?per_page=100"]) or []
    refs = closing_refs((pr.get("title") or "") + "\n" + (pr.get("body") or ""), repo)
    issues = [i for i in (load_issue(repo, n, cfg["areas"]) for n in refs) if i]
    diff, omitted = build_diff(files)
    return files, issues, diff, omitted, pr.get("changed_files", len(files)) > len(files)


def analyze(a, repo, number, cfg):
    ctx = context(repo, number, cfg)
    print(f"PR #{number}: {'skip (' + ctx['skip'] + ')' if ctx['skip'] else ctx['mode']}")
    if ctx["skip"]:
        return {"skip": ctx["skip"]}
    out = {"pr": number, "mode": ctx["mode"], "head_sha": ctx["pr"]["head"]["sha"],
           "base": ctx["pr"]["base"]["ref"], "result": None, "tool_calls": 0}
    if ctx["mode"] == "promotion":
        return out
    token = os.environ.get("FHGENIE_API_TOKEN", "")
    if not token and not a.model_response:
        print("::notice::FHGENIE_API_TOKEN is not set; skipping PR review")
        return {"skip": "no model token"}
    files, issues, diff, omitted, _ = review_inputs(repo, ctx, cfg)
    system = (HERE / "prompt.md").read_text()
    for k, v in {"REPO": repo, "REPO_NAME": cfg["repo_name"], "REPO_DESCRIPTION": cfg["repo_description"]}.items():
        system = system.replace("{{" + k + "}}", v)
    user = build_user_message(ctx["pr"], diff, issues, len(files), omitted)
    model = os.environ.get("FHGENIE_MODEL") or "deepseek-ai/DeepSeek-V4.1-Flash"
    chat = None if a.model_response else make_chat(
        os.environ.get("FHGENIE_BASE_URL") or "https://fhgenie.fraunhofer.de/v1", model, token,
        os.environ.get("FHGENIE_PR_REASONING") or "max", int(os.environ.get("FHGENIE_PR_TIMEOUT") or 300))
    root = a.repo_root
    use_tools = bool(root) and os.path.isdir(root or "") and os.environ.get("FHGENIE_PR_TOOLS", "1") != "0"
    res, last = None, None
    for attempt, with_tools in ((1, use_tools), (2, False)):
        try:
            if a.model_response:
                raw, calls = open(a.model_response).read(), 0
            else:
                msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
                if with_tools:
                    raw, calls = run_loop(msgs, root, chat)
                else:
                    raw, calls = (chat(msgs, None).get("content") or ""), 0
            res, out["tool_calls"] = validate(extract(raw)), calls
            break
        except ToolsUnsupported as e:
            last = e
            print(f"::warning::FhGenie rejected tools ({e}); falling back to a diff-only review")
        except Exception as e:
            last = e
            print(f"::warning::attempt {attempt} failed: {type(e).__name__}: {e}")
    if res is None:
        print(f"::error::PR review failed, PR left untouched: {last}")
        raise SystemExit(1)
    out["result"] = res
    return out


def emit(analysis):
    line = json.dumps(analysis, ensure_ascii=True, separators=(",", ":"))
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"analysis={line}\n")
    print("analysis:", line[:500])


def publish(a, repo, number, cfg, analysis):
    if analysis.get("skip"):
        print(f"analysis says skip: {analysis['skip']}")
        return 0
    if not analysis.get("pr"):
        print("::error::no analysis received from the analyze job; nothing published")
        return 1
    if analysis.get("pr") != number:
        print("::warning::analysis belongs to another PR; nothing published")
        return 0
    ctx = context(repo, number, cfg)
    if ctx["skip"] or ctx["mode"] != analysis.get("mode"):
        print(f"PR changed since the analysis ({ctx['skip'] or ctx['mode']}); nothing published")
        return 0
    pr, default_branch, integration = ctx["pr"], ctx["default_branch"], cfg["integration_branch"]
    comments = try_gh([f"repos/{repo}/issues/{number}/comments?per_page=100"]) or []
    repo_labels = [l["name"] for l in (try_gh([f"repos/{repo}/labels?per_page=100"]) or [])]
    model = os.environ.get("FHGENIE_MODEL") or "deepseek-ai/DeepSeek-V4.1-Flash"
    issues_to_label = []
    if ctx["mode"] == "promotion":
        prs, truncated = promotion_data(repo, default_branch, pr["head"]["ref"], integration)
        nums = []
        for p in prs:
            for n in closing_refs(p.get("body"), repo):
                if n not in nums:
                    nums.append(n)
        open_issues = [n for n in nums if load_issue(repo, n, cfg["areas"])]
        unlinked = [p for p in prs if not closing_refs(p.get("body"), repo)]
        block, comment = render_promotion(prs, open_issues, default_branch, integration, truncated, unlinked)
    else:
        try:
            res = validate(analysis.get("result") or {})
        except ValueError as e:
            print(f"::error::analysis rejected, nothing published: {e}")
            return 1
        files, issues, diff, omitted, too_many = review_inputs(repo, ctx, cfg)
        if not issues:
            res["matches_issue"], res["matches_issue_reason"] = "no_linked_issue", ""
        issues_to_label = issues
        facts = facts_lines(pr, default_branch, integration, files, cfg, omitted, too_many)
        sha = T.clean(str(analysis.get("head_sha", ""))[:7], 7)
        calls = analysis.get("tool_calls") if isinstance(analysis.get("tool_calls"), int) else 0
        facts.append(f"- Reviewed commit `{sha}` with {calls} read-only lookup(s) in `{T.clean(pr['base']['ref'], 60)}`")
        block, comment = render_block(res), render_comment(res, issues, facts, model)
    new_body = replace_block(pr.get("body"), block)
    prior = find_comment(comments)
    if a.dry_run:
        print("--- description block ---\n" + block + "\n--- comment ---\n" + comment)
        print(f"--- would {'edit' if prior else 'create'} comment; description {'changes' if new_body != (pr.get('body') or '') else 'unchanged'}")
    else:
        if new_body != (pr.get("body") or ""):
            T.gh(["-X", "PATCH", f"repos/{repo}/pulls/{number}"], {"body": new_body})
        if prior:
            T.gh(["-X", "PATCH", f"repos/{repo}/issues/comments/{prior['id']}"], {"body": comment})
        else:
            T.gh([f"repos/{repo}/issues/{number}/comments"], {"body": comment})
    for i in issues_to_label:
        update_labels(repo, i, repo_labels, a.dry_run)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["analyze", "publish", "all"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model-response")
    ap.add_argument("--pr", type=int)
    ap.add_argument("--repo-root", help="checkout of the BASE branch the model may read (read-only tools)")
    a = ap.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    cfg = json.loads((HERE.parent / "triage" / "config.json").read_text())
    number = a.pr or int(os.environ.get("PR_NUMBER") or 0)
    if not number:
        number = json.load(open(os.environ["GITHUB_EVENT_PATH"]))["pull_request"]["number"]
    analysis = None
    if a.command in ("analyze", "all"):
        analysis = analyze(a, repo, number, cfg)
        if a.command == "analyze":
            emit(analysis)
            return 0
    if analysis is None:
        analysis = json.loads(os.environ.get("ANALYSIS") or "{}")
    return publish(a, repo, number, cfg, analysis)


if __name__ == "__main__":
    sys.exit(main())

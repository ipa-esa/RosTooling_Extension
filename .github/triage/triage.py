#!/usr/bin/env python3
"""Issue triage: one model call that returns JSON; this script does everything else.

The model has no tools. Its output is validated against a strict schema and only
allowlisted labels are applied. Issue text is untrusted input.

Env: GH_TOKEN, GITHUB_REPOSITORY, GITHUB_EVENT_NAME, GITHUB_EVENT_PATH,
     FHGENIE_API_TOKEN, FHGENIE_BASE_URL, FHGENIE_MODEL, FHGENIE_REASONING.
Flags: --dry-run (print writes instead of doing them),
       --model-response FILE (skip the model call; for offline testing).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MARKER = "<!-- triage:v1"
BOT_LOGIN = "github-actions[bot]"
MANAGED_STATUS = ("status:triaged", "status:needs-info", "status:wrong-repo")
TYPES = ("bug", "feature", "unknown")
SEVERITIES = ("low", "medium", "high")
REPO_FITS = ("this", "sibling", "unclear")
MAX_BODY = 8000
MAX_COMMENT = 2000
MAX_COMMENTS = 10
PATH_RE = re.compile(r"^[A-Za-z0-9_./+-]{1,200}$")


# ---------------------------------------------------------------- guards
def should_triage(event_name, payload, issue, comment_author=None):
    """Return (bool, reason). Pure function; no I/O."""
    if payload.get("sender", {}).get("type") == "Bot":
        return False, "sender is a bot"
    if issue.get("pull_request"):
        return False, "pull request, not an issue"
    if issue.get("state") != "open":
        return False, "issue is closed"
    if (issue.get("user") or {}).get("type") == "Bot":
        return False, "issue author is a bot"
    labels = {l["name"] for l in issue.get("labels", [])}
    if event_name == "issues":
        return True, "new issue"
    if event_name == "issue_comment":
        if "status:in-review" in labels:
            return False, "already in review"
        if "status:needs-info" not in labels:
            return False, "not waiting for info"
        if comment_author != (issue.get("user") or {}).get("login"):
            return False, "comment is not from the reporter"
        return True, "reporter replied to a needs-info issue"
    return False, f"unsupported event {event_name}"


# ---------------------------------------------------------------- sanitising
def clean(text, limit=300):
    """Make model/user text safe to embed in a bot comment."""
    s = "" if text is None else str(text)
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u2028-\u202e\u2060\ufeff]", "", s)
    s = s.replace("<", "&lt;").replace(">", "&gt;")
    s = s.replace("@", "@\u200b")
    s = re.sub(r"(?i)\b(https?)://", "\\1:\u200b//", s)
    s = s.replace("`", "'")
    return s.strip()[:limit]


def strip_hidden(text):
    """Remove HTML comments and invisible characters from untrusted input."""
    s = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    return re.sub(r"[\u200b-\u200f\u2028-\u202e\u2060\ufeff]", "", s)


# ---------------------------------------------------------------- model output
def extract_json(raw):
    dec = json.JSONDecoder()
    for i, ch in enumerate(raw or ""):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(raw[i:])
            except ValueError:
                continue
            if isinstance(obj, dict) and "type" in obj:
                return obj
    raise ValueError("no JSON object with a 'type' key in model output")


def _str_list(value, limit_items=6, limit_len=300):
    if not isinstance(value, list):
        return []
    return [clean(v, limit_len) for v in value[:limit_items] if isinstance(v, (str, int, float)) and clean(v, limit_len)]


def validate(obj, areas):
    """Return a normalised dict; raise ValueError on anything off-schema."""
    if obj.get("type") not in TYPES:
        raise ValueError(f"bad type: {obj.get('type')!r}")
    sev = obj.get("severity", "low")
    if sev not in SEVERITIES:
        raise ValueError(f"bad severity: {sev!r}")
    fit = obj.get("repo_fit", "unclear")
    if fit not in REPO_FITS:
        raise ValueError(f"bad repo_fit: {fit!r}")
    area = obj.get("area", "unknown")
    if fit == "sibling":
        area = "none"
    elif area not in areas:
        area = "unknown"
    missing = _str_list(obj.get("missing_info"))
    if obj["type"] == "unknown" and not missing:
        missing = ["Describe the problem or the feature you would like"]
    files = [f for f in (obj.get("suspected_files") or [])[:6]
             if isinstance(f, str) and PATH_RE.match(f) and ".." not in f.split("/") and not f.startswith("/")]
    return {
        "type": obj["type"], "area": area, "severity": sev, "repo_fit": fit,
        "repo_fit_reason": clean(obj.get("repo_fit_reason"), 200),
        "summary": clean(obj.get("summary"), 400),
        "expected": clean(obj.get("expected"), 300),
        "actual": clean(obj.get("actual"), 300),
        "repro_hints": _str_list(obj.get("repro_hints")),
        "missing_info": missing,
        "suspected_files": files,
    }


# ---------------------------------------------------------------- decisions
def decide_labels(res, existing, repo_labels):
    """Return (add, remove) label sets. Only bot-owned labels are ever removed."""
    existing, repo_labels = set(existing), set(repo_labels)
    add, remove = set(), set()
    if res["repo_fit"] == "sibling":
        status = "status:wrong-repo"
    elif res["missing_info"] or res["type"] == "unknown":
        status = "status:needs-info"
    else:
        status = "status:triaged"
    add.add(status)
    remove |= {s for s in MANAGED_STATUS if s != status}
    if res["type"] != "unknown" and not any(l.startswith("type:") for l in existing):
        add.add(f"type:{res['type']}")
    if res["area"] not in ("unknown", "none") and not any(l.startswith("area:") for l in existing):
        add.add(res["area"])
    add = {l for l in add if l in repo_labels and l not in existing}
    remove &= existing
    return add, remove


def render_comment(res, cfg, model):
    lines = ["### Triage summary", ""]
    if res["summary"]:
        lines += [res["summary"], ""]
    if res["repo_fit"] == "sibling":
        sib = cfg["sibling_repo"]
        lines += [f"This looks like it belongs in **{sib}** "
                  f"(https://github.com/{sib}/issues): {res['repo_fit_reason']}",
                  "A maintainer will review and transfer the issue.", ""]
    else:
        lines += [f"**Type:** {'not determined' if res['type'] == 'unknown' else res['type']} · **Area:** `{res['area']}` · **Severity:** {res['severity']}", ""]
        if res["expected"] or res["actual"]:
            lines += [f"**Expected:** {res['expected'] or 'n/a'}", f"**Actual:** {res['actual'] or 'n/a'}", ""]
        if res["repro_hints"]:
            lines += ["**Steps / hints:**"] + [f"{i}. {h}" for i, h in enumerate(res["repro_hints"], 1)] + [""]
        if res["missing_info"]:
            lines += ["**Please provide:**"] + [f"- {m}" for m in res["missing_info"]] + [""]
        if res["suspected_files"]:
            lines += ["**Possibly related files (unverified):** " + ", ".join(f"`{f}`" for f in res["suspected_files"]), ""]
    lines += [f"<sub>Automated triage ({clean(model, 80)}); hints only, a maintainer reviews every issue.</sub>", ""]
    block = {k: res[k] for k in ("type", "area", "severity", "repo_fit", "repro_hints", "missing_info", "suspected_files")}
    payload = json.dumps(block, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e")
    lines += [f"{MARKER}", payload, "-->"]
    return "\n".join(lines)


def find_bot_comment(comments):
    """Only trust a marker comment written by the Actions bot, never by a user."""
    for c in comments:
        if (c.get("user") or {}).get("login") == BOT_LOGIN and MARKER in (c.get("body") or ""):
            return c
    return None


# ---------------------------------------------------------------- prompt / model
def build_prompt(cfg, repo):
    tpl = (HERE / "prompt.md").read_text()
    areas = "\n".join(f"- `{k}`: {v}" for k, v in cfg["areas"].items())
    rules = "\n".join(f"- {r}" for r in cfg["routing_rules"])
    for k, v in {"REPO": repo, "REPO_NAME": cfg["repo_name"], "REPO_DESCRIPTION": cfg["repo_description"],
                 "SIBLING_REPO": cfg["sibling_repo"], "SIBLING_DESCRIPTION": cfg["sibling_description"],
                 "AREAS": areas, "ROUTING_RULES": rules}.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


def build_user_message(issue, comments):
    reporter = (issue.get("user") or {}).get("login", "")
    parts = [f"Title: {strip_hidden(issue.get('title'))[:300]}", f"Reporter: {reporter}",
             "Body:", strip_hidden(issue.get("body"))[:MAX_BODY]]
    for c in comments[-MAX_COMMENTS:]:
        who = (c.get("user") or {}).get("login", "?")
        if (c.get("user") or {}).get("type") == "Bot":
            continue
        role = "reporter" if who == reporter else "other"
        parts += [f"--- comment by {role} ---", strip_hidden(c.get("body"))[:MAX_COMMENT]]
    return "<<<UNTRUSTED_ISSUE\n" + "\n".join(parts).replace("UNTRUSTED_ISSUE", "UNTRUSTED") + "\nUNTRUSTED_ISSUE>>>"


def call_model(system, user, base, model, token, effort, timeout=120):
    body = {"model": model, "temperature": 0, "reasoning_effort": effort,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"]["content"]


# ---------------------------------------------------------------- GitHub
def gh(args, body=None):
    p = subprocess.run(["gh", "api", *args] + (["--input", "-"] if body is not None else []),
                       input=json.dumps(body) if body is not None else None,
                       capture_output=True, text=True, check=True)
    return json.loads(p.stdout) if p.stdout.strip() else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model-response")
    a = ap.parse_args()

    repo = os.environ["GITHUB_REPOSITORY"]
    event = os.environ["GITHUB_EVENT_NAME"]
    payload = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
    cfg = json.loads((HERE / "config.json").read_text())
    num = payload["issue"]["number"]

    issue = gh([f"repos/{repo}/issues/{num}"])
    ok, why = should_triage(event, payload, issue, (payload.get("comment") or {}).get("user", {}).get("login"))
    print(f"issue #{num}: {'triage' if ok else 'skip'} ({why})")
    if not ok:
        return 0

    token = os.environ.get("FHGENIE_API_TOKEN", "")
    if not token and not a.model_response:
        print("::notice::FHGENIE_API_TOKEN is not set; skipping triage")
        return 0
    model = os.environ.get("FHGENIE_MODEL") or "deepseek-ai/DeepSeek-V4.1-Flash"
    base = os.environ.get("FHGENIE_BASE_URL") or "https://fhgenie.fraunhofer.de/v1"
    comments = gh([f"repos/{repo}/issues/{num}/comments?per_page=100"])
    system, user = build_prompt(cfg, repo), build_user_message(issue, comments)

    res, last = None, None
    for attempt in (1, 2):
        try:
            raw = open(a.model_response).read() if a.model_response else call_model(
                system, user, base, model, token, os.environ.get("FHGENIE_REASONING") or "low")
            res = validate(extract_json(raw), cfg["areas"])
            break
        except Exception as e:  # network, parse or schema failure
            last = e
            print(f"::warning::attempt {attempt} failed: {type(e).__name__}: {e}")
    if res is None:
        print(f"::error::triage failed, issue left untouched: {last}")
        return 1

    existing = [l["name"] for l in issue.get("labels", [])]
    repo_labels = [l["name"] for l in gh([f"repos/{repo}/labels?per_page=100"])]
    add, remove = decide_labels(res, existing, repo_labels)
    body = render_comment(res, cfg, model)
    prior = find_bot_comment(comments)

    if a.dry_run:
        print("--- comment ---\n" + body + f"\n--- would {'edit' if prior else 'create'} comment")
        print("--- add labels:", sorted(add), " remove:", sorted(remove))
        return 0
    if prior:
        gh(["-X", "PATCH", f"repos/{repo}/issues/comments/{prior['id']}"], {"body": body})
    else:
        gh([f"repos/{repo}/issues/{num}/comments"], {"body": body})
    for l in sorted(remove):
        gh(["-X", "DELETE", f"repos/{repo}/issues/{num}/labels/{l.replace(':', '%3A')}"])
    if add:
        gh([f"repos/{repo}/issues/{num}/labels"], {"labels": sorted(add)})
    missing = {res.get('area'), f"type:{res['type']}"} - set(repo_labels) - {"unknown", "none"}
    if missing:
        print(f"::warning::labels missing in repo (run scripts/create-labels.sh): {sorted(missing)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

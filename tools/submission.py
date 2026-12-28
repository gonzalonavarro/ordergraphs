#!/usr/bin/env python3
"""Check a result or a lower-bound claim submitted through the GitHub issue forms, and add it
once approved. The kind of submission is recognized from the form fields.

  python3 tools/submission.py check BODY_FILE REPORT_FILE [COMMENTS_FILE]
      Parses and verifies the submission; writes a Markdown report. Exit 0 if valid.
  python3 tools/submission.py add BODY_FILE ISSUE_NUMBER GITHUB_USER [COMMENTS_FILE]
      Verifies again and writes results/NNNN-model-dD/{result.json,graph.txt}, or, for a
      lower-bound claim, claims/NNNN-model/claim.json with status "claimed".

The issue body is untrusted input: it is only parsed as text, never executed.
"""
import datetime
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from ordergraph import (GraphError, edge_list, lower_bound, missing_requirements,  # noqa: E402
                        parse_graph)

FIELDS = {"Model": "model", "Dimension d": "d", "Graph": "graph", "Contributors": "contributors",
          "Method": "method", "Reference": "reference", "Link": "url", "Comment": "comment",
          "Bounds": "bounds", "Statement": "statement", "Type": "type"}
MAXLEN = {"contributors": 300, "method": 500, "reference": 500, "url": 300, "comment": 2000,
          "bounds": 2000, "statement": 2000}


class SubmissionError(ValueError):
    pass


def parse_body(text):
    parts = re.split(r"^### +(.+?) *$", text.replace("\r", ""), flags=re.M)
    raw = {}
    for i in range(1, len(parts) - 1, 2):
        key = FIELDS.get(parts[i].strip())
        if key:
            val = parts[i + 1].strip()
            val = "" if val == "_No response_" else val
            # drop the code fences that GitHub adds around "render: text" fields, or users type
            raw[key] = re.sub(r"^```[\w-]*[ \t]*$\n?", "", val, flags=re.M).strip()
    return raw


def best_known(model, d):
    best = None
    rdir = os.path.join(ROOT, "results")
    for rid in os.listdir(rdir):
        p = os.path.join(rdir, rid, "result.json")
        if os.path.isfile(p):
            r = json.load(open(p, encoding="utf-8"))
            if r["model"] == model and r["d"] == d and (best is None or r["edges"] < best):
                best = r["edges"]
    return best


EDGE_LINE = re.compile(r"^\s*(?:[\d,]+\s+\d+|\d+\s*:\s*[\d\[\]*\s]+)\s*$")


def graph_lines(text):
    """The lines of text that look like graph lines (edge list or compact format)."""
    text = re.sub(r"^```[\w-]*[ \t]*$", "", text or "", flags=re.M)
    return [ln for ln in text.split("\n") if EDGE_LINE.match(ln)]


def validate(raw):
    model_txt = raw.get("model", "").lower()
    if model_txt.startswith("bi"):
        model = "bi"
    elif model_txt.startswith("uni"):
        model = "uni"
    else:
        raise SubmissionError("the model must be Bidirectional or Unidirectional")
    try:
        d_claimed = int(raw.get("d", "").strip())
    except ValueError:
        raise SubmissionError("the dimension d must be an integer")
    # The graph can be in the Graph field, in comments by the author of the issue (when it is too
    # large for the issue body), or split between both. We try the field, the comments, and their
    # union (without repeated lines), and keep the first one that gives a complete graph.
    field = graph_lines(raw.get("graph", ""))
    comments = graph_lines(raw.get("_comments", ""))
    union = list(dict.fromkeys(ln.strip() for ln in field + comments))
    candidates = [c for c in (field, comments, union) if c]
    if not candidates:
        raise SubmissionError("no graph found in the Graph field, nor in comments by the author of the "
                              "issue (one edge per line as 'order label', or 'start: code')")
    chosen, error = None, None
    for lines in candidates:
        try:
            d, E = parse_graph("\n".join(lines))
        except GraphError as e:
            error = e
            continue
        if d != d_claimed or not 3 <= d <= 12:
            error = GraphError(f"the graph has dimension {d}, but the form says d = {d_claimed}"
                               if d != d_claimed else "only dimensions 3 to 12 are accepted")
            continue
        missing = missing_requirements(E, d, model == "uni")
        chosen = (d, E, missing)
        if not missing:
            break
    if chosen is None:
        raise SubmissionError(f"the graph could not be read: {error}")
    d, E, missing = chosen
    if not raw.get("contributors", "").strip():
        raise SubmissionError("please give the name of the contributors")
    for k, n in MAXLEN.items():
        if len(raw.get(k, "")) > n:
            raise SubmissionError(f"the field '{k}' is too long (at most {n} characters)")
    url = raw.get("url", "").strip()
    if url and not re.match(r"^https?://\S+$", url):
        raise SubmissionError("the link must be a single http(s) URL")
    return model, d, E, missing


CLAIM_TYPES = {"lower": "lower-bound", "asymp": "asymptotic", "other": "other"}


def validate_claim(raw):
    t = raw.get("type", "").lower()
    if not t:   # submitted with the earlier form, which had no Type field
        has_bounds = re.search(r"\d", re.sub(r"_No response_", "", raw.get("bounds", "")))
        t = "lower" if has_bounds else "other"
    ctype = next((v for k, v in CLAIM_TYPES.items() if t.startswith(k)), None)
    if ctype is None:
        raise SubmissionError("the type must be Lower bound, Asymptotic or general result, or Other")
    m = raw.get("model", "").lower()
    model = "both" if m.startswith("both") else "bi" if m.startswith("bi") else \
        "uni" if m.startswith("uni") else "none" if m.startswith("not") else None
    if model is None or (model == "none" and ctype == "lower-bound"):
        raise SubmissionError("the model must be Bidirectional, Unidirectional, or Both")
    bounds = {}
    text = re.sub(r"^```\w*\s*$", "", raw.get("bounds", ""), flags=re.M)
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        mm = re.fullmatch(r"(?:d\s*=\s*)?(\d+)\s*[:,\s]\s*(?:>=|≥)?\s*(\d+)", line)
        if not mm:
            raise SubmissionError(f"cannot read the bound line {line[:60]!r}; write 'd value', e.g. '7 72'")
        d, v = int(mm.group(1)), int(mm.group(2))
        if not 3 <= d <= 30:
            raise SubmissionError(f"d = {d} is out of range (3 to 30)")
        bounds[d] = v
    if ctype == "lower-bound" and not bounds:
        raise SubmissionError("please list at least one bound, as 'd value' per line")
    if ctype != "lower-bound" and not (raw.get("statement", "").strip() or raw.get("comment", "").strip()):
        raise SubmissionError("please state the result in the Statement field")
    if not raw.get("contributors", "").strip():
        raise SubmissionError("please give the name of the contributors")
    if not (raw.get("reference", "").strip() or raw.get("url", "").strip()):
        raise SubmissionError("please give a proof, a reference, or a link to one")
    for k, n in MAXLEN.items():
        if len(raw.get(k, "")) > n:
            raise SubmissionError(f"the field '{k}' is too long (at most {n} characters)")
    url = raw.get("url", "").strip()
    if url and not re.match(r"^https?://\S+$", url):
        raise SubmissionError("the link must be a single http(s) URL")
    notes = []
    models = ["bi", "uni"] if model == "both" else [] if model == "none" else [model]
    for mo in models:
        name = "unidirectional" if mo == "uni" else "bidirectional"
        for d, v in sorted(bounds.items()):
            best = best_known(mo, d)
            if best is not None and v > best:
                raise SubmissionError(f"the claimed bound {v} for d = {d} ({name}) exceeds the size of a "
                                      f"verified complete order graph, {best}, so it cannot be a lower bound")
            lb = lower_bound(mo, d)
            if v <= lb:
                notes.append(f"d = {d} ({name}): {v} does not improve the proven bound {lb}.")
            else:
                notes.append(f"d = {d} ({name}): {v} improves the proven bound {lb}"
                             + (f"; best known graph {best}." if best else "."))
    return ctype, model, bounds, notes


def check_claim(raw, report_file):
    lines, ok = [], False
    try:
        ctype, model, bounds, notes = validate_claim(raw)
        ok = True
        lines.append("✅ The claim is well formed" + (" and consistent with the verified graphs" if bounds else "")
                     + ". Proofs cannot be checked automatically; once approved, it will be listed as an "
                     "**unverified claim**.")
        if notes:
            lines += [""] + [f"* {n}" for n in notes]
    except SubmissionError as e:
        lines.append(f"❌ The claim could not be accepted: {e}.")
        lines.append("\nYou can edit the issue to fix it; it will be checked again.")
    open(report_file, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if ok else 1


def entry_number(base, fname, issue):
    """Number for a new entry; if an entry from the same issue exists, it is removed and its
    number is reused, so approving an issue again updates its entry instead of duplicating it."""
    os.makedirs(base, exist_ok=True)
    for x in sorted(os.listdir(base)):
        p = os.path.join(base, x, fname)
        if x[:4].isdigit() and os.path.isfile(p):
            sub = json.load(open(p, encoding="utf-8")).get("submission") or {}
            if sub.get("issue") == int(issue):
                shutil.rmtree(os.path.join(base, x))
                return int(x[:4])
    return 1 + max([int(x[:4]) for x in os.listdir(base) if x[:4].isdigit()] or [0])


def add_claim(raw, issue, user):
    ctype, model, bounds, _ = validate_claim(raw)
    cdir = os.path.join(ROOT, "claims")
    os.makedirs(cdir, exist_ok=True)
    n = entry_number(cdir, "claim.json", issue)
    cid = f"{n:04d}-{model}"
    os.makedirs(os.path.join(cdir, cid))
    ref_text = raw.get("reference", "").strip()
    url = raw.get("url", "").strip()
    rec = {"type": ctype, "model": model, "bounds": {str(d): v for d, v in sorted(bounds.items())},
           "statement": raw.get("statement", "").strip(),
           "contributors": raw["contributors"].strip(),
           "reference": {"text": ref_text or url, "url": url},
           "comment": raw.get("comment", "").strip(),
           "date": datetime.date.today().isoformat(),
           "status": "claimed",
           "submission": {"issue": int(issue), "user": user}}
    json.dump(rec, open(os.path.join(cdir, cid, "claim.json"), "w", encoding="utf-8"),
              indent=2, ensure_ascii=False)
    print(cid)
    return cid


def read_submission(body_file, comments_file=None):
    raw = parse_body(open(body_file, encoding="utf-8").read())
    if comments_file and os.path.isfile(comments_file):
        raw["_comments"] = open(comments_file, encoding="utf-8").read()
    return raw


def check(body_file, report_file, comments_file=None):
    raw = read_submission(body_file, comments_file)
    if "bounds" in raw:
        return check_claim(raw, report_file)
    lines = []
    ok = False
    try:
        model, d, E, missing = validate(raw)
        name = "unidirectional" if model == "uni" else "bidirectional"
        if missing:
            S, x = missing[0]
            lines.append(f"❌ The graph has {len(E)} edges but is **not complete** in the {name} model: "
                         f"{len(missing)} requirements are not served, for example S = "
                         f"{{{', '.join(map(str, sorted(S)))}}}, x = {x}.")
            lines.append("\nYou can edit the issue to fix it; it will be checked again.")
        else:
            ok = True
            best = best_known(model, d)
            lb = lower_bound(model, d)
            lines.append(f"✅ Verified: a complete order graph with **{len(E)} edges** for d = {d}, "
                         f"{name} model (lower bound {lb}).")
            if best is None:
                lines.append("There is no previous result for this case.")
            elif len(E) < best:
                lines.append(f"It **improves** the best known size, {best}.")
            elif len(E) == best:
                lines.append(f"It matches the best known size, {best}.")
            else:
                lines.append(f"It does not improve the best known size, {best}.")
            lines.append("\nThe maintainer will review the submission. Once it is approved (label "
                         "`approved`), it is added to the page automatically.")
    except SubmissionError as e:
        lines.append(f"❌ The submission could not be accepted: {e}.")
        lines.append("\nYou can edit the issue to fix it; it will be checked again.")
    open(report_file, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if ok else 1


def add(body_file, issue, user, comments_file=None):
    raw = read_submission(body_file, comments_file)
    if "bounds" in raw:
        return add_claim(raw, issue, user)
    model, d, E, missing = validate(raw)
    if missing:
        raise SubmissionError("the graph is not complete")
    rdir = os.path.join(ROOT, "results")
    n = entry_number(rdir, "result.json", issue)
    rid = f"{n:04d}-{model}-d{d}"
    os.makedirs(os.path.join(rdir, rid))
    ref_text = raw.get("reference", "").strip()
    url = raw.get("url", "").strip()
    rec = {"model": model, "d": d, "edges": len(E),
           "date": datetime.date.today().isoformat(),
           "contributors": raw["contributors"].strip(),
           "method": raw.get("method", "").strip(),
           "reference": {"text": ref_text or url, "url": url} if (ref_text or url) else None,
           "comment": raw.get("comment", "").strip(),
           "graph": "graph.txt",
           "submission": {"issue": int(issue), "user": user}}
    open(os.path.join(rdir, rid, "graph.txt"), "w").write(edge_list(E, d, model))
    json.dump(rec, open(os.path.join(rdir, rid, "result.json"), "w", encoding="utf-8"),
              indent=2, ensure_ascii=False)
    print(rid)
    return rid


if __name__ == "__main__":
    if len(sys.argv) in (4, 5) and sys.argv[1] == "check":
        sys.exit(check(*sys.argv[2:]))
    elif len(sys.argv) in (5, 6) and sys.argv[1] == "add":
        try:
            add(*sys.argv[2:])
        except SubmissionError as e:
            sys.exit(f"cannot add: {e}")
    else:
        print(__doc__)
        sys.exit(2)

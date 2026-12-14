#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""viz_qa.py - independent audit of a FigureSmith output directory.

Reads result.json, checks every referenced figure/caption/code/statistics file
exists and has a valid signature, verifies the output_contract fields and the
reported QA status, and prints a PASS/FAIL table.

Example:
    python viz_qa.py --output-dir /app/output
    python viz_qa.py --output-dir /app/output --json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import viz_engine as ve  # noqa: E402

VERSION = ve.VERSION


def _png_info(path):
    return ve._png_info(path)


def audit_output(output_dir):
    root = Path(output_dir)
    checks = []

    def add(name, status, detail=""):
        checks.append({"check": name, "status": status, "detail": str(detail)})

    if not root.is_dir():
        add("output_dir", "fail", f"not a directory: {root}")
        return {"ok": False, "checks": checks, "summary": {"fail": 1, "warn": 0, "pass": 0}}
    res_path = root / "result.json"
    if not res_path.is_file():
        add("result.json", "fail", "missing")
        return {"ok": False, "checks": checks, "summary": {"fail": 1, "warn": 0, "pass": 0}}
    try:
        res = json.loads(res_path.read_text(encoding="utf-8"))
        add("result.json", "pass", "valid JSON")
    except Exception as exc:
        add("result.json", "fail", f"invalid JSON: {exc}")
        res = {}
    add("case_id", "pass" if res.get("case_id") else "fail",
        f"case_id = {res.get('case_id')!r}")
    status = res.get("status")
    add("status_value", "pass" if status in ("complete", "partial", "failed") else "fail",
        f"status = {status!r}")
    # contract fields
    contract = res.get("contract_received")
    fields = res.get("contract_fields")
    if fields is None:
        fields = ve.contract_field_names(contract) if contract else []
    missing_fields = [f for f in (fields or []) if f not in res]
    add("contract_fields_present",
        "pass" if not missing_fields else "fail",
        f"{len(fields or [])} field(s); missing: {missing_fields}" if missing_fields
        else f"{len(fields or [])} field(s) present at top level")
    if res.get("contract_fill"):
        fallback = [k for k, v in res["contract_fill"].items() if v == "fallback"]
        add("contract_field_mapping", "pass" if not fallback else "warn",
            f"{len(res['contract_fill'])} field(s) mapped; generic fallback: {fallback}")
    else:
        add("contract_field_mapping", "warn", "no contract received/mapped")
    # figures
    figs = res.get("figures") or []
    if not figs:
        add("figures", "warn" if status == "failed" else "fail",
            "no rendered figure records")
    total_files = 0
    for rec in figs:
        fid = rec.get("id", "?")
        files = rec.get("files") or {}
        if not files:
            add(f"figure[{fid}]", "fail", "no files recorded")
            continue
        for fmt, rel in files.items():
            p = root / rel
            if not p.is_file():
                add(f"figure[{fid}].{fmt}", "fail", f"missing file: {rel}")
                continue
            total_files += 1
            size = p.stat().st_size
            if size < 100:
                add(f"figure[{fid}].{fmt}", "fail", f"file too small: {rel} ({size} bytes)")
                continue
            head = p.read_bytes()[:4096]
            if fmt == "svg":
                try:
                    ET.fromstring(p.read_text(encoding="utf-8"))
                    add(f"figure[{fid}].svg", "pass", f"{rel} parses as XML ({size} bytes)")
                except Exception as exc:
                    add(f"figure[{fid}].svg", "fail", f"invalid SVG: {exc}")
            elif fmt == "png":
                info = _png_info(p)
                ok = head.startswith(b"\x89PNG") and info.get("width") and info.get("height")
                add(f"figure[{fid}].png", "pass" if ok else "fail",
                    f"{rel} {info.get('width')}x{info.get('height')} px, "
                    f"{info.get('dpi')} dpi")
            elif fmt == "pdf":
                tail = p.read_bytes()[-2048:]
                ok = head.startswith(b"%PDF-") and b"%%EOF" in tail
                add(f"figure[{fid}].pdf", "pass" if ok else "fail",
                    f"{rel} ({size} bytes)")
            else:
                add(f"figure[{fid}].{fmt}", "pass", f"{rel} ({size} bytes)")
        cap = rec.get("caption") or ""
        add(f"figure[{fid}].caption", "pass" if len(cap) > 40 else "fail",
            f"{len(cap)} chars")
        stats = rec.get("stats") or {}
        add(f"figure[{fid}].stats", "pass" if stats.get("chart") else "fail",
            f"chart={stats.get('chart')}, n_used={stats.get('n_used')}")
        failed = [c for c in (rec.get("checks") or []) if c.get("status") == "fail"]
        add(f"figure[{fid}].internal_checks",
            "pass" if not failed else "fail",
            "no failed check" if not failed else f"failed: {[c['check'] for c in failed]}")
        for mf in rec.get("missing_formats") or []:
            add(f"figure[{fid}].missing_format", "warn",
                f"requested format not produced: {mf} (renderer={rec.get('renderer')})")
    # top-level figure_paths
    for rel in res.get("figure_paths") or []:
        p = root / rel
        if not p.is_file():
            add("figure_paths", "fail", f"missing: {rel}")
    if res.get("figure_paths") and all((root / r).is_file() for r in res["figure_paths"]):
        add("figure_paths", "pass", f"{len(res['figure_paths'])} file(s) exist")
    # captions
    for rel in res.get("caption_paths") or []:
        p = root / rel
        if not p.is_file() or p.stat().st_size < 40:
            add("caption_paths", "fail", f"missing/too small: {rel}")
    if res.get("caption_paths") and all((root / r).is_file() for r in res["caption_paths"]):
        add("caption_paths", "pass", f"{len(res['caption_paths'])} file(s) exist")
    # code
    for rel in res.get("code_paths") or []:
        p = root / rel
        if not p.is_file() or p.stat().st_size < 100:
            add("code_paths", "fail", f"missing/too small: {rel}")
    if res.get("code_paths") and all((root / r).is_file() for r in res["code_paths"]):
        add("code_paths", "pass", f"{len(res['code_paths'])} replay script(s) exist")
    for rel in ("code/viz_engine.py", "code/spec.json"):
        p = root / rel
        add(rel, "pass" if p.is_file() and p.stat().st_size > 50 else "fail",
            f"{p.stat().st_size} bytes" if p.is_file() else "missing")
    # supporting artifacts
    for rel in ("data/profile.json", "data/summary.json", "stats/summary.json",
                "qa/qa_report.json", "log.json", "captions.md"):
        p = root / rel
        add(rel, "pass" if p.is_file() and p.stat().st_size > 20 else "fail",
            f"{p.stat().st_size} bytes" if p.is_file() else "missing")
    # QA totals vs status
    qa_path = root / "qa" / "qa_report.json"
    if qa_path.is_file():
        try:
            qa = json.loads(qa_path.read_text(encoding="utf-8"))
            totals = qa.get("totals") or {}
            add("qa_totals", "pass" if totals.get("fail", 0) == 0 or status != "complete"
                else "fail",
                f"pass={totals.get('pass')} warn={totals.get('warn')} fail={totals.get('fail')}")
            if status == "complete" and qa.get("qa_status") not in ("pass", None):
                add("status_vs_qa", "fail",
                    f"status is complete but qa_status={qa.get('qa_status')}")
            elif status == "complete" and not (res.get("figure_paths") or []):
                add("status_vs_artifacts", "fail", "status is complete but no figure path exists")
            else:
                add("status_vs_qa", "pass",
                    f"status={status}, qa_status={qa.get('qa_status')}")
        except Exception as exc:
            add("qa_report", "fail", f"invalid JSON: {exc}")
    # honesty: no fabricated pass when failed
    if status == "failed":
        add("failed_case_honesty", "pass",
            "status is failed; no figure is claimed" if not figs
            else "status is failed but figure records exist (check fallback logs)")
    summary = {
        "pass": len([c for c in checks if c["status"] == "pass"]),
        "warn": len([c for c in checks if c["status"] == "warn"]),
        "fail": len([c for c in checks if c["status"] == "fail"]),
        "figures_checked": len(figs),
        "figure_files_checked": total_files,
    }
    return {"ok": summary["fail"] == 0, "checks": checks, "summary": summary,
            "case_id": res.get("case_id"), "status": status}


def self_test():
    tmp = Path(tempfile.mkdtemp(prefix="viz_qa_selftest_"))
    try:
        inp = tmp / "input"
        out = tmp / "output"
        inp.mkdir()
        (inp / "case.json").write_text(json.dumps({
            "case_id": "qa-selftest",
            "task": "Show the distribution of value with a histogram.",
            "output_contract": {"figure_paths": {"type": "array"},
                                "caption": {"type": "string"},
                                "status": {"type": "string"},
                                "uncertainty": {"type": "array"}},
        }), encoding="utf-8")
        (inp / "task.md").write_text("Show the distribution of value with a histogram.\n",
                                     encoding="utf-8")
        (inp / "d.csv").write_text("value,group\n1.0,A\n2.0,A\n2.5,A\n3.0,B\n3.5,B\n4.0,B\n",
                                   encoding="utf-8")
        import viz_pipeline as vp
        rc = vp.run_pipeline(inp, out, auto=True, renderer="svg", verbose=False)
        assert rc in (0, 2), f"pipeline failed: {rc}"
        rep = audit_output(out)
        assert rep["ok"], [c for c in rep["checks"] if c["status"] == "fail"]
        # tarnish: remove one figure file -> audit must fail
        svg = next((out / "figures").glob("*.svg"))
        backup = tmp / "backup.svg"
        backup.write_bytes(svg.read_bytes())
        svg.unlink()
        rep2 = audit_output(out)
        assert not rep2["ok"], "audit did not notice a missing figure file"
        svg.write_bytes(backup.read_bytes())
        print("SELF-TEST OK viz_qa", VERSION)
        print("  temp dir:", tmp)
        return 0
    except Exception:
        traceback.print_exc()
        print("SELF-TEST FAILED viz_qa")
        return 1


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="viz_qa.py",
        description="Independent audit of a FigureSmith output directory against "
                    "its result.json, output contract and file signatures.",
    )
    ap.add_argument("--output-dir", default="/app/output",
                    help="output directory produced by viz_pipeline.py (default: /app/output)")
    ap.add_argument("--json", action="store_true", help="print the audit as JSON")
    ap.add_argument("--self-test", action="store_true", help="run the built-in self-test")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args(argv)
    if args.version:
        print(f"viz_qa {VERSION}")
        return 0
    if args.self_test:
        return self_test()
    rep = audit_output(args.output_dir)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"QA audit: {Path(args.output_dir).resolve()}")
        print("=" * 78)
        for c in rep["checks"]:
            mark = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}.get(c["status"], "?")
            print(f"[{mark}] {c['check']:<34} {c['detail']}")
        print("=" * 78)
        s = rep["summary"]
        print(f"result: {s['pass']} pass, {s['warn']} warn, {s['fail']} fail; "
              f"status={rep.get('status')}; ok={rep['ok']}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())

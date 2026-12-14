#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""viz_inspect.py - inspect inputs and recommend chart types (step 1-3).

Reads case.json / task.md / data, profiles every table and prints a compact
human-readable report (or JSON with --json). With --out it also writes the full
inspection record, including a runnable auto-generated spec, so the agent can
copy and refine it before calling viz_pipeline.py.

Example:
    python viz_inspect.py --input-dir /input --out /app/work/inspect.json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import viz_engine as ve  # noqa: E402

VERSION = ve.VERSION


def build_inspection(input_dir, case_file=None, task_file=None):
    env = ve.probe_environment()
    case = ve.load_case(input_dir, case_file=case_file, task_file=task_file)
    info = ve.discover_inputs(input_dir)
    datasets = info["datasets"]
    briefs = []
    profiles = {}
    recommendations = {}
    for ds in datasets:
        prof = ve.profile_dataset(ds)
        profiles[ds.label] = prof
        briefs.append(ve.dataset_brief(ds))
        recommendations[ds.label] = ve.recommend_charts(
            ds, case.get("task_text", ""), case.get("descriptions") or {})
    auto_spec = None
    auto_error = None
    auto_info = None
    if datasets:
        try:
            auto_spec, auto_rec = ve.build_auto_spec(
                datasets, case.get("task_text", ""), case)
            auto_info = auto_spec.get("_auto")
            auto_spec = {k: v for k, v in auto_spec.items() if not k.startswith("_")}
        except Exception as exc:
            auto_error = f"{type(exc).__name__}: {exc}"
    return {
        "inspected_at": ve.now_iso(),
        "engine_version": VERSION,
        "environment": env,
        "case": {
            "case_id": case.get("case_id"),
            "case_file": case.get("case_file"),
            "task_file": case.get("task_file"),
            "task_text": case.get("task_text", ""),
            "contract": case.get("contract"),
            "contract_source": case.get("contract_source"),
            "contract_fields": case.get("contract_fields", []),
            "units": case.get("units", {}),
            "descriptions": case.get("descriptions", {}),
            "materials": case.get("materials", []),
        },
        "files": {
            "data_files": info["data_files"],
            "doc_files": info["doc_files"],
            "other_files": info["other_files"],
            "load_errors": info["load_errors"],
        },
        "datasets": briefs,
        "profiles": profiles,
        "recommendations": recommendations,
        "auto_spec": auto_spec,
        "auto_info": auto_info,
        "auto_error": auto_error,
    }


def _column_line(c):
    bits = [f"{c['name']}", f"[{c['dtype']}/{c['role']}]"]
    if c.get("missing"):
        bits.append(f"missing={c['missing']}")
    bits.append(f"unique={c.get('unique')}")
    return " ".join(bits)


def print_report(ins):
    case = ins["case"]
    env = ins["environment"]
    print("=" * 78)
    print(f"case_id: {case['case_id']}")
    print(f"case_file: {case['case_file']}  task_file: {case['task_file']}")
    task = (case.get("task_text") or "").strip()
    print("task excerpt:", " ".join(task.split())[:400] if task else "(no task.md text found)")
    if case.get("contract_fields"):
        print("output_contract fields:", ", ".join(case["contract_fields"]))
    print("environment:")
    print(f"  python {env['python']} | matplotlib={env['modules'].get('matplotlib')} "
          f"| numpy={env['modules'].get('numpy')} | pandas={env['modules'].get('pandas')}")
    print(f"  CJK fonts (matplotlib): {env['cjk_fonts'].get('matplotlib')}")
    print(f"  recommended renderer: {env['recommended_renderer']}")
    print(f"data files: {ins['files']['data_files']}")
    if ins["files"]["load_errors"]:
        print("load errors:", ins["files"]["load_errors"])
    print("=" * 78)
    for brief in ins["datasets"]:
        prof = ins["profiles"][brief["label"]]
        print(f"TABLE {brief['label']}: {brief['n_rows']} rows x "
              f"{len(brief['columns'])} columns ({brief['kind']})")
        for c in brief["columns"]:
            print("  - " + _column_line(c))
        if prof.get("groups"):
            for g in prof["groups"]:
                sizes = ", ".join(f"{x['value']}={x['n']}" for x in g["levels"])
                print(f"  groups[{g['column']}]: {sizes}")
        if prof.get("correlation_pairs"):
            top = prof["correlation_pairs"][:5]
            print("  top |r| pairs: " +
                  "; ".join(f"{p['a']}~{p['b']} r={p['r']} (n={p['n']})" for p in top))
        for w in prof.get("warnings", []):
            print(f"  ! {w}")
        rec = ins["recommendations"].get(brief["label"])
        if rec:
            print(f"  mentioned columns: "
                  f"{[m['column'] for m in rec['mentioned_columns']]}")
            print(f"  intents: {[k for k, v in rec['intents'].items() if v]}")
            for r in rec["recommendations"][:3]:
                who = ""
                if r.get("x"):
                    who += f" x={r['x']}"
                if r.get("y"):
                    who += f" y={r['y']}"
                if r.get("columns"):
                    who += f" columns={r['columns']}"
                print(f"  => recommend {r['chart']}{who}")
                print(f"     why: {r['reason']}")
                if r.get("alternatives"):
                    print(f"     alternatives: {r['alternatives']}")
                if r.get("avoid"):
                    print(f"     avoid: {r['avoid']}")
            for rej in rec.get("rejected", []):
                print(f"  !! reject {rej['chart']}: {rej['reason']} -> {rej['substitute']}")
        print("-" * 78)
    if ins.get("auto_spec"):
        figs = ins["auto_spec"].get("figures", [])
        desc = []
        for f in figs:
            desc.append(f"{f.get('id')}:{f.get('chart')}"
                        + (f" x={f.get('x')}" if f.get("x") else "")
                        + (f" y={f.get('y')}" if f.get("y") else "")
                        + (f" panels={len(f.get('panels', []))}" if f.get("chart") == "composite" else ""))
        print("suggested auto spec:", "; ".join(desc))
    if ins.get("auto_error"):
        print("auto spec error:", ins["auto_error"])
    print("=" * 78)


def self_test():
    tmp = Path(tempfile.mkdtemp(prefix="viz_inspect_selftest_"))
    try:
        (tmp / "case.json").write_text(json.dumps({
            "case_id": "inspect-selftest",
            "task": "Compare response between treatment and control groups with boxplots.",
        }), encoding="utf-8")
        (tmp / "task.md").write_text(
            "Compare response between treatment and control groups with boxplots.\n",
            encoding="utf-8")
        (tmp / "d.csv").write_text(
            "treatment,response\nA,1.2\nA,1.4\nA,1.1\nB,2.3\nB,2.5\nB,2.2\nB,2.7\n",
            encoding="utf-8")
        ins = build_inspection(tmp)
        assert ins["case"]["case_id"] == "inspect-selftest"
        assert ins["datasets"] and ins["datasets"][0]["n_rows"] == 7
        rec = ins["recommendations"]["d.csv"]
        assert rec["recommendations"], "no recommendation produced"
        assert rec["recommendations"][0]["chart"] in ("box", "violin", "strip", "bar")
        assert ins["auto_spec"] and ins["auto_spec"]["figures"]
        out = tmp / "inspect.json"
        out.write_text(json.dumps(ins, ensure_ascii=False, indent=2), encoding="utf-8")
        again = json.loads(out.read_text(encoding="utf-8"))
        assert again["auto_spec"]["figures"][0]["chart"] == "box"
        print("SELF-TEST OK viz_inspect", VERSION)
        print("  temp dir:", tmp)
        return 0
    except Exception:
        traceback.print_exc()
        print("SELF-TEST FAILED viz_inspect")
        return 1


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="viz_inspect.py",
        description="FigureSmith step 1-3: inspect case/task/data, profile columns, "
                    "recommend chart types and print a suggested auto spec.",
    )
    ap.add_argument("--input-dir", default="/input",
                    help="directory containing case.json, task.md and materials (default: /input)")
    ap.add_argument("--case-file", default=None, help="override case.json path")
    ap.add_argument("--task-file", default=None, help="override task.md path")
    ap.add_argument("--out", default=None,
                    help="write the full inspection JSON (including suggested spec) to this path")
    ap.add_argument("--json", action="store_true", help="print the inspection as JSON")
    ap.add_argument("--self-test", action="store_true",
                    help="run the built-in self-test")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args(argv)
    if args.version:
        print(f"viz_inspect {VERSION}")
        return 0
    if args.self_test:
        return self_test()
    try:
        ins = build_inspection(args.input_dir, case_file=args.case_file,
                               task_file=args.task_file)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(ins, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(ins, ensure_ascii=False, indent=2))
    else:
        print_report(ins)
        if args.out:
            print(f"inspection written to: {args.out}")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())

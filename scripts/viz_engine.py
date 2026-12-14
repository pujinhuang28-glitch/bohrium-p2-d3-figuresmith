#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""viz_engine.py - core engine for the FigureSmith scientific-figure skill.

Responsibilities
----------------
* data loading (csv, tsv, txt, json, xlsx, sqlite) with type inference;
* profiling (types, missingness, outliers, groups, correlations);
* statistics (descriptive, Welch t, Mann-Whitney U, ANOVA, Kruskal-Wallis,
  Holm correction, Pearson/Spearman, OLS with CI band);
* figure-spec normalization and automatic chart selection;
* rendering through matplotlib when available, otherwise a pure-stdlib SVG
  renderer (same prepared data, same labels, same annotations);
* caption generation (English + Chinese), code emission, QA checks.

Only the Python standard library is required.  matplotlib, numpy, pandas and
scipy are detected at runtime and used when present; nothing crashes when they
are missing (except that PNG/PDF cannot be produced by the SVG fallback, which
is recorded in the output metadata instead of being hidden).

Run ``python viz_engine.py --self-test`` for a self-contained check.
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import io
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "1.0.0"

# Okabe-Ito colour-blind-safe palette (first colour dark enough for white-text
# contrast only in annotations; fills use redundant hatch/marker encoding).
PALETTE = [
    "#0072B2", "#D55E00", "#009E73", "#CC79A7",
    "#E69F00", "#56B4E9", "#000000", "#F0E442",
]
MARKERS = ["o", "s", "^", "D", "v", "P", "X", "*"]
LINE_STYLES = ["-", "--", "-.", ":"]
HATCHES = ["", "///", "\\\\", "...", "xx", "//", "\\\\\\", ".."]
FORMATS_ALLOWED = ["svg", "png", "pdf"]
CHART_TYPES = [
    "box", "violin", "strip", "bar", "hist", "scatter", "line",
    "corr", "heatmap", "composite", "pie",
]
AGG_CHOICES = ["mean", "median", "sum", "count"]
ERR_CHOICES = ["sd", "sem", "ci95", "none"]
WIDTH_INCHES = {"single": 3.5, "double": 7.2}
DEFAULT_HEIGHT = {"single": 2.75, "double": 3.1}

MISSING_TOKENS = {
    "", "na", "n/a", "nan", "null", "none", "missing", "?", "-", "--",
    "缺失", "无", "空", "未测", "未检测",
}

SIG_LEVELS = [(0.001, "***"), (0.01, "**"), (0.05, "*")]

# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_slug(text: str, fallback: str = "item") -> str:
    s = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff.-]+", "_", str(text)).strip("._-")
    return s[:60] or fallback


def norm_key(text: str) -> str:
    """Normalise a column/field name for fuzzy matching (keep CJK)."""
    return re.sub(r"[\s_\-./()\[\]]+", "", str(text).lower())


def normalize_field_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


def round_sig(x, sig=6):
    if x is None:
        return None
    if isinstance(x, (int, bool)):
        return x
    if isinstance(x, float):
        if math.isnan(x) or math.isinf(x):
            return None
        if x == 0:
            return 0.0
        return float(f"{x:.{sig}g}")
    return x


def fmt_num(x, sig=4) -> str:
    if x is None:
        return "NA"
    if isinstance(x, int):
        return str(x)
    if isinstance(x, float):
        if math.isnan(x) or math.isinf(x):
            return "NA"
        ax = abs(x)
        if ax != 0 and (ax >= 1e5 or ax < 1e-3):
            return f"{x:.{sig - 1}e}"
        return f"{x:.{sig}g}"
    return str(x)


def read_text_auto(path) -> str:
    data = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def is_cjk_char(ch: str) -> bool:
    o = ord(ch)
    return (
        0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or
        0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF
    )


def contains_cjk(text: str) -> bool:
    return any(is_cjk_char(c) for c in str(text))


def text_width_pt(s: str, size: float) -> float:
    """Approximate rendered width of a string in points."""
    w = 0.0
    for ch in str(s):
        if is_cjk_char(ch):
            w += size * 1.0
        elif ch in "il.,:;|'!":
            w += size * 0.32
        elif ch in "MW@":
            w += size * 0.85
        elif ch.isupper():
            w += size * 0.66
        else:
            w += size * 0.56
    return w


def xml_escape(s: str) -> str:
    return (
        str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# ---------------------------------------------------------------------------
# statistics (pure stdlib)
# ---------------------------------------------------------------------------


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (Lentz method)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-12:
            break
    return h


def betainc_reg(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_bt = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log(1.0 - x)
    )
    bt = math.exp(ln_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_sf_two_sided(t: float, df: float) -> float:
    """Two-sided p-value of Student's t with df degrees of freedom."""
    if df <= 0 or math.isnan(t):
        return 1.0
    if math.isinf(t):
        return 0.0
    x = df / (df + t * t)
    return max(0.0, min(1.0, betainc_reg(df / 2.0, 0.5, x)))


def t_critical(df: float, conf: float = 0.95) -> float:
    """Two-sided critical value of Student's t."""
    if df <= 0:
        return float("nan")
    target = 1.0 - conf
    lo, hi = 0.0, 1.0
    while t_sf_two_sided(hi, df) > target and hi < 1e6:
        hi *= 2.0
    for _ in range(100):
        mid = (lo + hi) / 2.0
        if t_sf_two_sided(mid, df) > target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def f_sf(f: float, d1: float, d2: float) -> float:
    if f <= 0 or d1 <= 0 or d2 <= 0:
        return 1.0
    x = d2 / (d2 + d1 * f)
    return max(0.0, min(1.0, betainc_reg(d2 / 2.0, d1 / 2.0, x)))


def _gamma_series(a: float, x: float) -> float:
    ap = a
    s = 1.0 / a
    delta = s
    for _ in range(500):
        ap += 1.0
        delta *= x / ap
        s += delta
        if abs(delta) < abs(s) * 1e-14:
            break
    return s * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_cf(a: float, x: float) -> float:
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 500):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def gammainc_upper_reg(a: float, x: float) -> float:
    """Regularised upper incomplete gamma Q(a, x)."""
    if x <= 0:
        return 1.0
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_series(a, x)))
    return max(0.0, min(1.0, _gamma_cf(a, x)))


def chi2_sf(x: float, df: float) -> float:
    if x <= 0:
        return 1.0
    return gammainc_upper_reg(df / 2.0, x / 2.0)


def normal_sf_two(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2.0))


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def sd_sample(xs):
    xs = [x for x in xs if x is not None]
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def quantile(xs, q: float):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(xs[lo])
    return float(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo))


def skewness(xs):
    xs = [x for x in xs if x is not None]
    n = len(xs)
    if n < 3:
        return None
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / n
    if var <= 0:
        return 0.0
    m3 = sum((x - m) ** 3 for x in xs) / n
    return m3 / (var ** 1.5)


def pearson(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    n = len(pairs)
    if n < 3:
        return None, 1.0, n
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((p[0] - mx) ** 2 for p in pairs)
    syy = sum((p[1] - my) ** 2 for p in pairs)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pairs)
    if sxx <= 0 or syy <= 0:
        return None, 1.0, n
    r = sxy / math.sqrt(sxx * syy)
    r = max(-1.0, min(1.0, r))
    if abs(r) >= 1.0:
        p = 0.0
    else:
        t = r * math.sqrt((n - 2) / (1.0 - r * r))
        p = t_sf_two_sided(t, n - 2)
    return r, p, n


def _rank_average(vals):
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    n = len(pairs)
    if n < 3:
        return None, 1.0, n
    rx = _rank_average([p[0] for p in pairs])
    ry = _rank_average([p[1] for p in pairs])
    r, p, _ = pearson(rx, ry)
    return r, p, n


def _mann_whitney_exact(u, n1, n2, total):
    """Exact two-sided p for the U statistic (n1+n2 <= 20, no ties)."""
    N = n1 + n2
    # counts[j][s] = ways to choose j ranks from 1..i with rank sum s
    max_sum = n1 * (2 * N - n1 + 1) // 2
    dp = [[0] * (max_sum + 1) for _ in range(n1 + 1)]
    dp[0][0] = 1
    for i in range(1, N + 1):
        jmax = min(i, n1)
        for j in range(jmax, 0, -1):
            row = dp[j]
            prev = dp[j - 1]
            for s in range(max_sum, i - 1, -1):
                if prev[s - i]:
                    row[s] += prev[s - i]
    min_u = n1 * (n1 + 1) // 2
    counts = [0] * (n1 * n2 + 1)
    for s in range(min_u, max_sum + 1):
        uu = s - min_u
        if 0 <= uu <= n1 * n2:
            counts[uu] = dp[n1][s]
    total_ways = sum(counts)
    if total_ways == 0:
        return 1.0
    u = int(round(u))
    u = max(0, min(n1 * n2, u))
    cdf = sum(counts[: u + 1]) / total_ways
    sf = sum(counts[u:]) / total_ways
    p = 2.0 * min(cdf, sf)
    return max(0.0, min(1.0, p))


def mann_whitney(xs, ys):
    xs = [x for x in xs if x is not None]
    ys = [y for y in ys if y is not None]
    n1, n2 = len(xs), len(ys)
    if n1 == 0 or n2 == 0:
        return {"U": None, "p": 1.0, "method": "mann_whitney", "exact": False}
    combined = list(xs) + list(ys)
    ranks = _rank_average(combined)
    r1 = sum(ranks[:n1])
    u1 = r1 - n1 * (n1 + 1) / 2.0
    tie_groups = {}
    for v in combined:
        tie_groups[v] = tie_groups.get(v, 0) + 1
    has_ties = any(c > 1 for c in tie_groups.values())
    if not has_ties and n1 + n2 <= 20:
        p = _mann_whitney_exact(u1, n1, n2, n1 + n2)
        return {"U": u1, "p": p, "method": "mann_whitney", "exact": True}
    N = n1 + n2
    mu = n1 * n2 / 2.0
    tie_term = sum(c ** 3 - c for c in tie_groups.values())
    var = n1 * n2 / 12.0 * ((N + 1) - tie_term / (N * (N - 1)) if N > 1 else (N + 1))
    if var <= 0:
        return {"U": u1, "p": 1.0, "method": "mann_whitney", "exact": False}
    # continuity correction towards the mean
    diff = u1 - mu
    if diff > 0:
        diff -= 0.5
    elif diff < 0:
        diff += 0.5
    z = diff / math.sqrt(var)
    return {
        "U": u1, "p": normal_sf_two(z), "method": "mann_whitney",
        "exact": False, "z": z,
    }


def welch_t(xs, ys):
    xs = [x for x in xs if x is not None]
    ys = [y for y in ys if y is not None]
    n1, n2 = len(xs), len(ys)
    if n1 < 2 or n2 < 2:
        return {"t": None, "df": None, "p": 1.0, "method": "welch_t"}
    m1, m2 = mean(xs), mean(ys)
    v1, v2 = sd_sample(xs) ** 2, sd_sample(ys) ** 2
    a, b = v1 / n1, v2 / n2
    se = math.sqrt(a + b)
    if se == 0:
        p = 1.0 if m1 == m2 else 0.0
        return {"t": 0.0 if m1 == m2 else float("inf"), "df": n1 + n2 - 2, "p": p,
                "method": "welch_t"}
    t = (m1 - m2) / se
    df = (a + b) ** 2 / ((a ** 2) / (n1 - 1) + (b ** 2) / (n2 - 1))
    return {"t": t, "df": df, "p": t_sf_two_sided(t, df), "method": "welch_t"}


def anova_oneway(groups):
    groups = [[x for x in g if x is not None] for g in groups]
    groups = [g for g in groups if g]
    k = len(groups)
    N = sum(len(g) for g in groups)
    if k < 2 or N <= k:
        return {"F": None, "p": 1.0, "df1": k - 1, "df2": N - k, "method": "anova"}
    grand = sum(sum(g) for g in groups) / N
    ss_between = sum(len(g) * (mean(g) - grand) ** 2 for g in groups)
    ss_within = sum(sum((x - mean(g)) ** 2 for x in g) for g in groups)
    if ss_within <= 0:
        f = float("inf") if ss_between > 0 else 0.0
        return {"F": f, "p": 0.0 if ss_between > 0 else 1.0,
                "df1": k - 1, "df2": N - k, "method": "anova"}
    f = (ss_between / (k - 1)) / (ss_within / (N - k))
    return {"F": f, "p": f_sf(f, k - 1, N - k), "df1": k - 1, "df2": N - k,
            "method": "anova"}


def kruskal_wallis(groups):
    groups = [[x for x in g if x is not None] for g in groups]
    groups = [g for g in groups if g]
    k = len(groups)
    allv = [x for g in groups for x in g]
    N = len(allv)
    if k < 2 or N <= k:
        return {"H": None, "p": 1.0, "df": k - 1, "method": "kruskal_wallis"}
    ranks = _rank_average(allv)
    pos = 0
    rsum = []
    for g in groups:
        rsum.append(sum(ranks[pos:pos + len(g)]))
        pos += len(g)
    H = 12.0 / (N * (N + 1)) * sum(r ** 2 / len(g) for r, g in zip(rsum, groups)) - 3 * (N + 1)
    counts = {}
    for v in allv:
        counts[v] = counts.get(v, 0) + 1
    tie_term = sum(c ** 3 - c for c in counts.values())
    if tie_term:
        H /= 1.0 - tie_term / (N ** 3 - N)
    return {"H": H, "p": chi2_sf(H, k - 1), "df": k - 1, "method": "kruskal_wallis"}


def holm_adjust(pvals):
    m = len(pvals)
    order = sorted(range(m), key=lambda i: pvals[i])
    adjusted = [1.0] * m
    running = 0.0
    for rank, idx in enumerate(order):
        val = min(1.0, pvals[idx] * (m - rank))
        running = max(running, val)
        adjusted[idx] = running
    return adjusted


def sig_stars(p):
    if p is None:
        return ""
    if p < 0.001:
        return "***"
    if p < 0.01:
        return "**"
    if p < 0.05:
        return "*"
    return "ns"


def linear_regression(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys)
             if x is not None and y is not None and isinstance(x, (int, float))
             and isinstance(y, (int, float))]
    n = len(pairs)
    if n < 3:
        return None
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((p[0] - mx) ** 2 for p in pairs)
    syy = sum((p[1] - my) ** 2 for p in pairs)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pairs)
    if sxx <= 0:
        return None
    slope = sxy / sxx
    intercept = my - slope * mx
    r = 0.0 if syy <= 0 else sxy / math.sqrt(sxx * syy)
    r = max(-1.0, min(1.0, r))
    if abs(r) >= 1.0 or n <= 2:
        p = 0.0 if abs(r) >= 1.0 else 1.0
    else:
        t = r * math.sqrt((n - 2) / (1.0 - r * r))
        p = t_sf_two_sided(t, n - 2)
    residuals = [p[1] - (intercept + slope * p[0]) for p in pairs]
    sse = sum(e * e for e in residuals)
    s_err = math.sqrt(sse / (n - 2)) if n > 2 else 0.0
    tc = t_critical(n - 2) if n > 2 else float("nan")
    return {
        "n": n, "slope": slope, "intercept": intercept, "r": r, "r2": r * r,
        "p": p, "s_err": s_err, "x_mean": mx, "sxx": sxx,
        "se_line": lambda x: s_err * math.sqrt(1.0 / n + (x - mx) ** 2 / sxx),
        "t_crit": tc,
        "y_hat": lambda x: intercept + slope * x,
    }


def describe(xs):
    xs = [float(x) for x in xs if x is not None]
    n = len(xs)
    if n == 0:
        return {"n": 0}
    m = mean(xs)
    s = sd_sample(xs)
    q1, med, q3 = quantile(xs, 0.25), quantile(xs, 0.5), quantile(xs, 0.75)
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    outliers = [x for x in xs if x < lo or x > hi]
    return {
        "n": n, "mean": round_sig(m), "sd": round_sig(s),
        "sem": round_sig(s / math.sqrt(n)) if s is not None and n > 0 else None,
        "min": round_sig(min(xs)), "q1": round_sig(q1), "median": round_sig(med),
        "q3": round_sig(q3), "max": round_sig(max(xs)),
        "iqr": round_sig(iqr), "skew": round_sig(skewness(xs)),
        "outliers_iqr": len(outliers),
        "outlier_values": [round_sig(v) for v in outliers[:20]],
    }


# ---------------------------------------------------------------------------
# data loading
# ---------------------------------------------------------------------------


class DataError(Exception):
    pass


class SpecError(Exception):
    pass


MISSING = MISSING_TOKENS


def coerce_value(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v
    s = str(v).strip()
    if s.lower() in MISSING:
        return None
    s2 = s
    if re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?", s):
        s2 = s.replace(",", "")
    if re.fullmatch(r"[+-]?\d+", s2):
        try:
            return int(s2)
        except ValueError:
            pass
    if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s2):
        try:
            return float(s2)
        except ValueError:
            pass
    return s


def _unique_headers(headers):
    out, seen = [], {}
    for i, h in enumerate(headers):
        name = str(h).strip().strip("\ufeff") if h is not None else ""
        if not name:
            name = f"column_{i + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        out.append(name)
    return out


def _detect_delimiter(sample: str) -> str:
    line = sample.splitlines()[0] if sample.splitlines() else ""
    counts = {d: line.count(d) for d in [",", "\t", ";", "|"]}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _read_csv_table(text: str, delimiter=None, max_rows=None):
    text = text.lstrip("\ufeff")
    if delimiter is None:
        delimiter = _detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = list(reader)
    if not rows:
        raise DataError("empty table")
    header = _unique_headers(rows[0])
    records = []
    for raw in rows[1:]:
        if max_rows is not None and len(records) >= max_rows:
            break
        if not raw or all(str(c).strip() == "" for c in raw):
            continue
        rec = {}
        for i, h in enumerate(header):
            rec[h] = coerce_value(raw[i]) if i < len(raw) else None
        records.append(rec)
    return header, records


def _read_json_table(text: str):
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DataError(f"invalid JSON: {exc}")
    records = None
    if isinstance(obj, list):
        records = obj
    elif isinstance(obj, dict):
        for key in ("data", "rows", "records", "items", "values"):
            val = obj.get(key)
            if isinstance(val, list) and (not val or isinstance(val[0], dict)):
                records = val
                break
            if isinstance(val, list) and all(isinstance(r, list) for r in val) and val:
                cols = obj.get("columns") or obj.get("fields")
                if isinstance(cols, list):
                    header = _unique_headers(cols)
                    records = [dict(zip(header, r)) for r in val]
                    break
        if records is None:
            list_like = [(k, v) for k, v in obj.items()
                         if isinstance(v, list) and len(v) > 0]
            if list_like and all(len(v) == len(list_like[0][1]) for _, v in list_like):
                cols = [k for k, _ in list_like]
                n = len(list_like[0][1])
                records = [{c: list_like[j][1][i] for j, c in enumerate(cols)}
                           for i in range(n)]
        if records is None:
            # single record
            records = [obj]
    else:
        raise DataError("unsupported JSON shape (expected list of records or dict of columns)")
    if not records:
        raise DataError("JSON contains no records")
    header = []
    for rec in records:
        if not isinstance(rec, dict):
            raise DataError("JSON records must be objects")
        for k in rec:
            if k not in header:
                header.append(str(k))
    rows = []
    for rec in records:
        rows.append({str(k): coerce_value(rec.get(k)) for k in header})
    return _unique_headers(header), rows


def _col_index_from_ref(ref: str) -> int:
    m = re.match(r"([A-Za-z]+)", ref or "")
    if not m:
        return 0
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def _read_xlsx_table(path, sheet_name=None, max_rows=200000):
    """Minimal xlsx reader using zipfile + ElementTree (no openpyxl required)."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise DataError("not a valid xlsx zip archive")
    with zf:
        names = set(zf.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                parts = [t.text or "" for t in si.iter(
                    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")]
                shared.append("".join(parts))
        sheet_target = None
        try:
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rels = {}
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target")
                if rid and target:
                    rels[rid] = target
            sheets = []
            for sh in wb.find("m:sheets", ns) or []:
                rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
                sheets.append((sh.attrib.get("name"), rels.get(rid)))
            if sheet_name:
                for nm, tgt in sheets:
                    if nm == sheet_name:
                        sheet_target = tgt
                        break
                if sheet_target is None:
                    raise DataError(f"sheet not found: {sheet_name}; available: {[s[0] for s in sheets]}")
            elif sheets:
                sheet_target = sheets[0][1]
        except KeyError:
            pass
        if not sheet_target:
            cands = sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml"))
            if not cands:
                raise DataError("no worksheet found in xlsx")
            sheet_target = cands[0]
        sheet_target = str(sheet_target).lstrip("/")
        if sheet_target.startswith("../"):
            sheet_target = sheet_target[3:]
        if not sheet_target.startswith("xl/"):
            sheet_target = "xl/" + sheet_target
        if sheet_target not in names:
            raise DataError(f"worksheet part missing: {sheet_target}")
        root = ET.fromstring(zf.read(sheet_target))
        raw_rows = []
        for row in root.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row"):
            cells = {}
            for c in row.findall("m:c", ns):
                ref = c.attrib.get("r", "")
                cidx = _col_index_from_ref(ref)
                ctype = c.attrib.get("t", "n")
                v = c.find("m:v", ns)
                if ctype == "s":
                    val = shared[int(v.text)] if v is not None and v.text is not None else None
                elif ctype == "inlineStr":
                    parts = [t.text or "" for t in c.iter(
                        "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")]
                    val = "".join(parts)
                elif ctype in ("str", "e"):
                    val = v.text if v is not None else None
                elif ctype == "b":
                    val = (v.text == "1") if v is not None else None
                else:
                    val = v.text if v is not None else None
                cells[cidx] = val
            if cells:
                width = max(cells) + 1
                raw_rows.append([cells.get(i) for i in range(width)])
            if max_rows is not None and len(raw_rows) > max_rows:
                break
        if not raw_rows:
            raise DataError("xlsx worksheet is empty")
        header = _unique_headers(raw_rows[0])
        records = []
        for raw in raw_rows[1:]:
            if not raw or all(c is None or str(c).strip() == "" for c in raw):
                continue
            rec = {}
            for i, h in enumerate(header):
                rec[h] = coerce_value(raw[i]) if i < len(raw) else None
            records.append(rec)
        return header, records


def list_sqlite_tables(path):
    try:
        conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        conn = sqlite3.connect(str(path))
    try:
        cur = conn.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [(r[0], r[1]) for r in cur.fetchall()]
    finally:
        conn.close()


def _read_sqlite_table(path, table=None, sql=None, max_rows=200000):
    conn = sqlite3.connect(str(path))
    try:
        if sql:
            stmt = sql.strip().rstrip(";")
            low = stmt.lower()
            if ";" in stmt:
                raise DataError("SQL must be a single SELECT statement")
            if not (low.startswith("select") or low.startswith("with")):
                raise DataError("SQL must start with SELECT or WITH")
            cur = conn.execute(stmt)
            cols = [d[0] for d in cur.description]
            raw = cur.fetchmany(max_rows + 1)
        else:
            tables = [t[0] for t in list_sqlite_tables(path)]
            if not tables:
                raise DataError("sqlite database has no tables")
            if table is None:
                table = tables[0]
            if table not in tables:
                raise DataError(f"table not found: {table}; available: {tables}")
            quote = '"' + table.replace('"', '""') + '"'
            cur = conn.execute(f"SELECT * FROM {quote}")
            cols = [d[0] for d in cur.description]
            raw = cur.fetchmany(max_rows + 1)
        if len(raw) > max_rows:
            raw = raw[:max_rows]
        header = _unique_headers(cols)
        rows = []
        for r in raw:
            rows.append({h: coerce_value(r[i]) for i, h in enumerate(header)})
        return header, rows
    except sqlite3.Error as exc:
        raise DataError(f"sqlite error: {exc}")
    finally:
        conn.close()


class Dataset:
    def __init__(self, name, path, table, columns, rows, kind="table",
                 sql=None, notes=None, sheet=None):
        self.name = name
        self.path = str(path)
        self.table = table
        self.columns = list(columns)
        self.rows = rows
        self.kind = kind
        self.sql = sql
        self.notes = list(notes or [])
        self.sheet = sheet
        self.label = name
        self.types = {}
        self.infer()

    @property
    def n(self):
        return len(self.rows)

    def values(self, col):
        return [r.get(col) for r in self.rows]

    def get(self, col):
        return self.values(col)

    def infer(self):
        n = self.n
        types = {}
        for col in self.columns:
            vals = [r.get(col) for r in self.rows]
            nonmiss = [v for v in vals if v is not None]
            rec = {"n": n, "non_missing": len(nonmiss), "missing": n - len(nonmiss),
                   "missing_rate": round((n - len(nonmiss)) / n, 4) if n else 0.0,
                   "unique": len({str(v) for v in nonmiss})}
            if not nonmiss:
                rec.update({"dtype": "empty", "role": "empty"})
                types[col] = rec
                continue
            numeric = [v for v in nonmiss if isinstance(v, (int, float)) and not isinstance(v, bool)]
            numeric_rate = len(numeric) / len(nonmiss)
            if numeric_rate >= 0.9:
                int_like = all(float(v).is_integer() for v in numeric)
                uniq = rec["unique"]
                name_low = col.lower()
                name_hint = norm_key(col) in {
                    "id", "index", "unnamed0", "no", "序号", "编号", "rowid",
                }
                cat_hint = any(k in name_low for k in (
                    "group", "class", "category", "type", "level", "treatment",
                    "control", "sex", "gender", "species", "cultivar", "label",
                    "code", "status", "cluster", "品种", "组", "类别", "类型", "性别",
                    "处理", "等级", "分组"))
                num_hint = any(k in name_low for k in (
                    "time", "age", "day", "dose", "year", "month", "week", "score",
                    "value", "length", "width", "height", "weight", "depth",
                    "concentration", "rate", "strength", "temperature", "temp",
                    "时间", "年龄", "剂量", "年份", "得分", "浓度", "长度", "宽度",
                    "高度", "数值", "值"))
                role = "measure"
                dtype = "numeric"
                if rec["unique"] == len(nonmiss) and int_like and (name_hint or rec["unique"] > 10):
                    role = "id"
                elif (int_like and uniq <= 10 and uniq <= max(3, 0.5 * len(nonmiss))
                      and not num_hint and (cat_hint or uniq <= 6)):
                    dtype = "categorical"
                    role = "group"
                if name_hint:
                    role = "id"
                rec.update({"dtype": dtype, "role": role})
            else:
                date_like = 0
                for v in nonmiss:
                    if isinstance(v, str) and parse_datetime(v) is not None:
                        date_like += 1
                if date_like / len(nonmiss) >= 0.8:
                    rec.update({"dtype": "datetime", "role": "time"})
                else:
                    role = "group"
                    if rec["unique"] == len(nonmiss) and len(nonmiss) > 10:
                        role = "identifier"
                    rec.update({"dtype": "categorical", "role": role})
            types[col] = rec
        self.types = types

    def numeric_columns(self, include_ids=False):
        return [c for c in self.columns
                if self.types[c]["dtype"] == "numeric"
                and (include_ids or self.types[c]["role"] != "id")]

    def categorical_columns(self):
        return [c for c in self.columns if self.types[c]["dtype"] == "categorical"]

    def datetime_columns(self):
        return [c for c in self.columns if self.types[c]["dtype"] == "datetime"]


def parse_datetime(v):
    if isinstance(v, _dt.datetime):
        return v
    if isinstance(v, _dt.date):
        return _dt.datetime(v.year, v.month, v.day)
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%Y/%m/%d", "%Y/%m/%d %H:%M:%S",
                "%Y-%m", "%Y%m%d"):
        try:
            return _dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def datetime_to_days(v):
    if isinstance(v, str):
        d = parse_datetime(v)
    elif isinstance(v, _dt.datetime):
        d = v
    elif isinstance(v, _dt.date):
        d = _dt.datetime(v.year, v.month, v.day)
    else:
        d = None
    if d is None:
        return None
    return (d - _dt.datetime(1970, 1, 1)).total_seconds() / 86400.0


def days_to_label(x):
    try:
        d = _dt.datetime(1970, 1, 1) + _dt.timedelta(days=float(x))
    except (OverflowError, ValueError):
        return fmt_num(x)
    if abs(x - round(x)) < 1e-6:
        return d.strftime("%Y-%m-%d")
    return d.strftime("%Y-%m-%d %H:%M")


def load_dataset(path, table=None, sheet=None, sql=None) -> Dataset:
    p = Path(path)
    if not p.exists():
        raise DataError(f"file not found: {p}")
    ext = p.suffix.lower()
    name = p.name if not table else f"{p.name}::{table}"
    if ext in (".csv", ".tsv", ".txt", ".tab"):
        text = read_text_auto(p)
        delim = "\t" if ext in (".tsv", ".tab") else None
        cols, rows = _read_csv_table(text, delimiter=delim)
        return Dataset(name, p, table, cols, rows, kind="csv")
    if ext == ".json":
        cols, rows = _read_json_table(read_text_auto(p))
        return Dataset(name, p, table, cols, rows, kind="json")
    if ext in (".xlsx", ".xlsm"):
        cols, rows = _read_xlsx_table(p, sheet_name=sheet)
        return Dataset(name, p, table or sheet, cols, rows, kind="xlsx", sheet=sheet)
    if ext == ".xls":
        raise DataError("legacy .xls binary is not supported; save it as .xlsx or .csv")
    if ext in (".sqlite", ".sqlite3", ".db"):
        tables = list_sqlite_tables(p)
        tbl = table
        if tbl is None and not sql:
            if not tables:
                raise DataError("sqlite database has no tables")
            tbl = tables[0][0]
        cols, rows = _read_sqlite_table(p, table=tbl, sql=sql)
        return Dataset(name, p, tbl, cols, rows, kind="sqlite", sql=sql)
    # unknown extension: try CSV then JSON
    text = read_text_auto(p)
    try:
        cols, rows = _read_csv_table(text)
        return Dataset(name, p, table, cols, rows, kind="csv")
    except DataError:
        cols, rows = _read_json_table(text)
        return Dataset(name, p, table, cols, rows, kind="json")


DATA_EXTENSIONS = {".csv", ".tsv", ".txt", ".tab", ".json", ".xlsx", ".xlsm",
                   ".xls", ".sqlite", ".sqlite3", ".db"}


def discover_inputs(input_dir):
    """Return a dict describing input files and loaded datasets."""
    root = Path(input_dir)
    info = {
        "input_dir": str(root),
        "case_file": None,
        "task_file": None,
        "data_files": [],
        "doc_files": [],
        "other_files": [],
        "datasets": [],
        "load_errors": [],
    }
    if not root.exists():
        raise DataError(f"input directory not found: {root}")
    files = sorted(p for p in root.rglob("*") if p.is_file())
    for p in files:
        rel = str(p.relative_to(root)).replace("\\", "/")
        low = p.name.lower()
        ext = p.suffix.lower()
        if low in ("case.json", "case.jsonc") and info["case_file"] is None:
            info["case_file"] = rel
            continue
        if low in ("task.md", "task.txt", "task.markdown") and info["task_file"] is None:
            info["task_file"] = rel
            continue
        if ext in DATA_EXTENSIONS and _is_data_candidate(p):
            info["data_files"].append(rel)
            try:
                if ext in (".sqlite", ".sqlite3", ".db"):
                    tables = list_sqlite_tables(p)
                    if not tables:
                        info["load_errors"].append({"file": rel, "error": "no tables"})
                    for tname, ttype in tables:
                        if tname.startswith("sqlite_"):
                            continue
                        ds = load_dataset(p, table=tname)
                        ds.label = rel + (f" :: {tname}" if ds.table else "")
                        info["datasets"].append(ds)
                elif ext in (".xlsx", ".xlsm"):
                    try:
                        ds = load_dataset(p)
                        ds.label = rel
                        info["datasets"].append(ds)
                    except DataError as exc:
                        info["load_errors"].append({"file": rel, "error": str(exc)})
                else:
                    ds = load_dataset(p)
                    ds.label = rel
                    info["datasets"].append(ds)
            except DataError as exc:
                info["load_errors"].append({"file": rel, "error": str(exc)})
            except Exception as exc:  # defensive: malformed material must not crash
                info["load_errors"].append({"file": rel, "error": f"{type(exc).__name__}: {exc}"})
        elif ext in (".md", ".markdown", ".yaml", ".yml", ".toml", ".sql"):
            info["doc_files"].append(rel)
        elif ext in (".pdf", ".docx", ".pptx", ".png", ".jpg", ".jpeg", ".tif", ".tiff"):
            info["other_files"].append(rel)
        else:
            info["other_files"].append(rel)
    return info


def _is_data_candidate(p: Path) -> bool:
    """Avoid treating metadata/config JSON (case.json, spec.json, manifests) as a table."""
    low = p.name.lower()
    ext = p.suffix.lower()
    if low in ("case.json", "environment.json", "manifest.json", "package.json",
               "sources.json", "metadata.json", "resources.json", "spec.json",
               "config.json", "contract.json", "output_contract.json",
               "task.json", "input.json", "inputs.json"):
        return False
    if ext == ".json":
        if low.startswith(("case", "spec", "task", "config", "contract", "meta",
                           "manifest", "environment", "resource", "source", "input")):
            return False
        try:
            obj = json.loads(read_text_auto(p))
        except Exception:
            return False
        if isinstance(obj, list):
            return bool(obj) and all(isinstance(x, dict) for x in obj[:5])
        if isinstance(obj, dict):
            keys = {str(k).lower() for k in obj}
            if keys & {"figures", "output_contract", "case_id", "task", "tasks",
                       "stages", "contract", "schema", "output_schema"}:
                return False
            list_vals = [v for v in obj.values() if isinstance(v, list) and v]
            return bool(list_vals)
        return False
    if ext == ".txt":
        # Only treat .txt as data when it looks delimited (at least one delimiter
        # in the first line and at least two lines).
        try:
            head = read_text_auto(p).splitlines()[:5]
        except OSError:
            return False
        if len(head) < 2:
            return False
        delim = _detect_delimiter("\n".join(head))
        return head[0].count(delim) >= 1
    return True


# ---------------------------------------------------------------------------
# case.json / task.md / output contract
# ---------------------------------------------------------------------------


def _walk_find_keys(obj, keys, depth=0, path=""):
    found = []
    if depth > 6:
        return found
    if isinstance(obj, dict):
        for k, v in obj.items():
            kp = f"{path}.{k}" if path else str(k)
            if str(k).lower() in keys:
                found.append((kp, v))
            found.extend(_walk_find_keys(v, keys, depth + 1, kp))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            found.extend(_walk_find_keys(v, keys, depth + 1, f"{path}[{i}]"))
    return found


def load_case(input_dir, case_file=None, task_file=None):
    root = Path(input_dir)
    case = {
        "case_id": None,
        "case_file": None,
        "case_obj": None,
        "task_text": "",
        "task_file": None,
        "task_sources": [],
        "contract": None,
        "contract_source": None,
        "contract_fields": [],
        "units": {},
        "descriptions": {},
        "materials": [],
    }
    cpath = None
    if case_file:
        cpath = Path(case_file)
    else:
        for cand in ("case.json", "case.jsonc"):
            p = root / cand
            if p.is_file():
                cpath = p
                break
        if cpath is None:
            cands = sorted(root.rglob("case.json"))
            if cands:
                cpath = cands[0]
    if cpath is not None and cpath.is_file():
        case["case_file"] = str(cpath)
        try:
            obj = json.loads(read_text_auto(cpath))
        except Exception as exc:
            raise DataError(f"case.json is not valid JSON: {exc}")
        if isinstance(obj, dict) and isinstance(obj.get("case"), dict):
            inner = obj["case"]
            merged = dict(obj)
            merged.update(inner)
            obj = merged
        case["case_obj"] = obj
        for key in ("case_id", "caseId", "id", "caseID"):
            if isinstance(obj, dict) and isinstance(obj.get(key), (str, int)):
                case["case_id"] = str(obj[key])
                break
        if case["case_id"] is None:
            for key in ("case",):
                sub = obj.get(key) if isinstance(obj, dict) else None
                if isinstance(sub, dict) and isinstance(sub.get("id"), (str, int)):
                    case["case_id"] = str(sub["id"])
        # task text fragments inside case.json
        if isinstance(obj, dict):
            for key in ("task", "task_text", "task_description", "prompt",
                        "instruction", "instructions", "question", "problem",
                        "description"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    case["task_sources"].append({"key": key, "text": val[:30000]})
                elif isinstance(val, dict):
                    for k2, v2 in val.items():
                        if isinstance(v2, str) and len(v2) > 10:
                            case["task_sources"].append(
                                {"key": f"{key}.{k2}", "text": v2[:30000]})
            for key in ("materials", "inputs", "files", "attachments", "resources",
                        "data_files"):
                val = obj.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            case["materials"].append(item)
                        elif isinstance(item, dict):
                            for k2 in ("path", "name", "file", "filename"):
                                if isinstance(item.get(k2), str):
                                    case["materials"].append(item[k2])
            # explicit units mapping
            for kp, val in _walk_find_keys(obj, {"units", "unit_map", "column_units"}):
                if isinstance(val, dict) and val and all(
                        isinstance(k, str) and isinstance(v, (str, int, float))
                        for k, v in val.items()):
                    for k, v in val.items():
                        case["units"][str(k)] = str(v)
            for kp, val in _walk_find_keys(
                    obj, {"output_contract", "outputcontract", "output_schema",
                          "required_outputs", "required_fields"}):
                if isinstance(val, (dict, list)) and val:
                    case["contract"] = val
                    case["contract_source"] = f"case.json:{kp}"
                    break
    # task.md / task.txt overrides task text
    tpath = None
    if task_file:
        tpath = Path(task_file)
    else:
        for cand in ("task.md", "task.txt", "task.markdown"):
            p = root / cand
            if p.is_file():
                tpath = p
                break
        if tpath is None:
            cands = sorted(root.rglob("task.md"))
            if cands:
                tpath = cands[0]
    if tpath is not None and tpath.is_file():
        case["task_file"] = str(tpath)
        text = read_text_auto(tpath)
        case["task_sources"].append({"key": "task.md", "text": text[:40000]})
    case["task_text"] = "\n\n".join(
        s["text"] for s in case["task_sources"] if s.get("text"))

    # contract fallback: parse a markdown section from task.md / docs
    if case["contract"] is None and case["task_text"]:
        fields = parse_contract_fields_from_text(case["task_text"])
        if fields:
            case["contract"] = fields
            case["contract_source"] = "task.md:section-parse"
    if case["contract"] is not None:
        case["contract_fields"] = contract_field_names(case["contract"])

    # data dictionary: units and descriptions from docs
    units, descs = {}, {}
    if isinstance(case.get("case_obj"), dict):
        for kp, val in _walk_find_keys(
                case["case_obj"], {"data_dictionary", "columns", "fields"}):
            if isinstance(val, dict):
                for cname, meta in val.items():
                    if isinstance(meta, dict):
                        if isinstance(meta.get("unit"), str):
                            units[str(cname)] = meta["unit"]
                        if isinstance(meta.get("description"), str):
                            descs[str(cname)] = meta["description"]
                    elif isinstance(meta, str):
                        descs[str(cname)] = meta
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".md", ".txt", ".yaml", ".yml", ".json"):
            continue
        if p.name.lower() in ("case.json",) or p.suffix.lower() == ".json":
            continue
        try:
            u2, d2 = parse_data_dictionary(read_text_auto(p))
        except OSError:
            continue
        for k, v in u2.items():
            units.setdefault(k, v)
        for k, v in d2.items():
            descs.setdefault(k, v)
    for k, v in case["units"].items():
        units[k] = v
    case["units"] = units
    case["descriptions"] = descs
    if not case["task_text"]:
        case["task_text"] = ""
    if not case["case_id"]:
        case["case_id"] = None
    return case


def contract_field_names(contract):
    names = []

    def add(x):
        if isinstance(x, str) and x.strip():
            names.append(x.strip())

    if isinstance(contract, str):
        s = contract.strip()
        try:
            return contract_field_names(json.loads(s))
        except Exception:
            pass
        found = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", s)
        if not found:
            found = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+)\b", s)
        found += re.findall(r"\b(case_id|status|caption|figure|figures|code|uncertainty|"
                            r"limitations|statistics|summary|method|provenance)\b", s)
        out = []
        for n in found:
            if n not in out:
                out.append(n)
        return out
    if isinstance(contract, list):
        for item in contract:
            if isinstance(item, str):
                add(item)
            elif isinstance(item, dict):
                for k in ("name", "field", "key", "id"):
                    if isinstance(item.get(k), str):
                        add(item[k])
    elif isinstance(contract, dict):
        for key in ("fields", "required", "required_fields", "properties", "schema"):
            val = contract.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        add(item)
                    elif isinstance(item, dict):
                        for k in ("name", "field", "key", "id"):
                            if isinstance(item.get(k), str):
                                add(item[k])
            elif isinstance(val, dict):
                for k in val.keys():
                    add(k)
        if not names:
            for k in contract.keys():
                if k not in ("description", "type", "version"):
                    add(k)
    # de-duplicate preserving order
    out, seen = [], set()
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def parse_contract_fields_from_text(text):
    """Extract field names from a markdown 'Output contract' style section."""
    lines = text.splitlines()
    fields = []
    in_section = False
    for raw in lines:
        line = raw.strip()
        if re.match(r"^#{1,6}\s+", line):
            head = line.lower()
            if any(k in head for k in ("output contract", "outputs", "输出约定", "输出要求",
                                       "输出契约", "交付字段", "result.json", "输出格式")):
                in_section = True
            elif in_section:
                break
            continue
        if not in_section:
            continue
        m = re.match(r"^[-*+]\s+`?([A-Za-z_][A-Za-z0-9_]*)`?\s*[:：\-–]", line)
        if m:
            fields.append(m.group(1))
            continue
        m = re.match(r"^[-*+]\s+`?([A-Za-z_][A-Za-z0-9_]*)`?\s*$", line)
        if m:
            fields.append(m.group(1))
    return fields or None


_UNIT_RE = re.compile(
    r"(MPa|kPa|GPa|Pa|kg/m3|kg/m³|g/cm3|g/cm³|g/mL|g/ml|mg/mL|mg/ml|"
    r"µg/mL|ug/mL|mg/L|g/L|mol/L|mmol/L|µmol/L|umol/L|%|‰|°C|℃|K|"
    r"mm|cm|m|µm|μm|nm|km|mL|ml|L|µL|uL|g|kg|mg|µg|μg|mg/kg|"
    r"min|s|ms|h|hours?|days?|weeks?|years?|Hz|kHz|MHz|V|mV|W|kW|J|kJ|"
    r"N/mm2|N/mm²|rpm|ppm|ppb|dB|"
    r"兆帕|千帕|帕|千克/立方米|克/立方厘米|克/升|毫克/升|摩尔/升|摄氏度|毫米|厘米|微米|纳米|"
    r"毫升|升|克|千克|毫克|小时|分钟|秒|天|周|年|百分比)")


def parse_data_dictionary(text):
    """Best-effort parse of 'column: description (unit)' lines."""
    units, descs = {}, {}
    if not text:
        return units, descs
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("|") and set(line) <= set("|-: "):
            continue
        # markdown table rows: | column | description (unit) |
        cells = [c.strip() for c in line.strip("|").split("|")] if line.startswith("|") else None
        if cells and len(cells) >= 2:
            cname = cells[0].strip("`* ")
            body = " ".join(cells[1:])
        else:
            m = re.match(r"^[-*+]?\s*`?([A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff .\-/]*?)`?\s*[:：]\s*(.+)$",
                         line)
            if not m:
                continue
            cname, body = m.group(1).strip(), m.group(2).strip()
        if not cname or len(cname) > 60:
            continue
        um = re.search(r"[\(（\[]([^\)）\]]{1,20})[\)）\]]", body)
        if um:
            cand = um.group(1).strip()
            if _UNIT_RE.fullmatch(cand) or re.search(r"(MPa|kg/m|mg|mL|°C|℃|%|mm|cm|g/L|mmol|mol)", cand):
                units[cname] = cand
        descs[cname] = body[:500]
    return units, descs


def infer_units_from_text(text, columns, descriptions=None):
    units = {}
    if not text:
        return units
    for col in columns:
        variants = {col, col.replace("_", " "), col.replace("_", "-")}
        for desc in (descriptions or {}).values():
            pass
        best = None
        for v in variants:
            if len(v) < 2:
                continue
            for m in re.finditer(re.escape(v), text, flags=re.IGNORECASE):
                window = text[m.end(): m.end() + 60]
                window_pre = text[max(0, m.start() - 40): m.start()]
                um = re.match(r"\s*[\(（\[]([^\)）\]]{1,20})[\)）\]]", window)
                if um and _UNIT_RE.fullmatch(um.group(1).strip()):
                    best = um.group(1).strip()
                    break
                um = re.search(r"\b(?:in|unit[s]?[:=]?)\s+(" + _UNIT_RE.pattern + r")\b",
                               window, flags=re.IGNORECASE)
                if um:
                    best = um.group(1)
                    break
                um = re.search(r"单位\s*[:：为]?\s*(" + _UNIT_RE.pattern + r")", window)
                if um:
                    best = um.group(1)
                    break
            if best:
                break
        if best:
            units[col] = best
    return units


# ---------------------------------------------------------------------------
# profiling
# ---------------------------------------------------------------------------


def profile_dataset(ds: Dataset, max_corr_cols=20):
    prof = {
        "dataset": ds.label,
        "file": ds.path,
        "table": ds.table,
        "kind": ds.kind,
        "n_rows": ds.n,
        "n_columns": len(ds.columns),
        "columns": {},
        "duplicate_rows": 0,
        "groups": [],
        "correlations": {},
        "correlation_pairs": [],
        "warnings": [],
    }
    n = ds.n
    if n == 0:
        prof["warnings"].append("table is empty")
        return prof
    # duplicate rows
    seen = {}
    for r in ds.rows:
        key = tuple("" if r.get(c) is None else str(r.get(c)) for c in ds.columns)
        seen[key] = seen.get(key, 0) + 1
    prof["duplicate_rows"] = sum(v - 1 for v in seen.values() if v > 1)
    if prof["duplicate_rows"]:
        prof["warnings"].append(
            f"{prof['duplicate_rows']} duplicate rows detected (kept, not silently dropped)")
    cat_cols = ds.categorical_columns()
    num_cols = ds.numeric_columns()
    for col in ds.columns:
        t = ds.types[col]
        info = {
            "dtype": t["dtype"], "role": t["role"], "n": n,
            "non_missing": t["non_missing"], "missing": t["missing"],
            "missing_rate": t["missing_rate"], "unique": t["unique"],
        }
        vals = [r.get(col) for r in ds.rows if r.get(col) is not None]
        if t["dtype"] == "numeric":
            nums = [float(v) for v in vals]
            d = describe(nums)
            if d.get("n"):
                info.update({k: d[k] for k in (
                    "mean", "sd", "sem", "min", "q1", "median", "q3", "max",
                    "iqr", "skew", "outliers_iqr")})
                info["outlier_values"] = d["outlier_values"]
            if t["role"] == "id":
                info["note"] = "identifier-like column; excluded from automatic charts"
        elif t["dtype"] == "categorical":
            counts = {}
            for v in vals:
                counts[str(v)] = counts.get(str(v), 0) + 1
            items = sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))
            info["top"] = [{"value": k, "count": c} for k, c in items[:15]]
            info["missing_rate"] = round((n - len(vals)) / n, 4)
            if 2 <= len(counts) <= 12:
                prof["groups"].append({
                    "column": col, "levels": [
                        {"value": k, "n": c} for k, c in
                        sorted(counts.items(), key=lambda kv: str(kv[0]))],
                })
        elif t["dtype"] == "datetime":
            parsed = [parse_datetime(v) for v in vals]
            parsed = [p for p in parsed if p is not None]
            if parsed:
                info["min"] = min(parsed).isoformat()
                info["max"] = max(parsed).isoformat()
        prof["columns"][col] = info
        if info["missing_rate"] >= 0.2 and n >= 5:
            prof["warnings"].append(
                f"column '{col}' has {info['missing_rate'] * 100:.0f}% missing values")
        if t["dtype"] == "numeric" and t["role"] != "id" and info.get("sd") == 0:
            prof["warnings"].append(f"column '{col}' is constant (sd = 0)")
        if t["dtype"] == "categorical" and t["unique"] > 12 and t.get("role") != "identifier":
            prof["warnings"].append(
                f"categorical column '{col}' has {t['unique']} levels (> 12)")
    # correlations
    corr_cols = num_cols[:max_corr_cols]
    matrix = {}
    pairs = []
    for i, a in enumerate(corr_cols):
        va = [r.get(a) for r in ds.rows]
        matrix[a] = {}
        for j, b in enumerate(corr_cols):
            if j < i:
                matrix[a][b] = matrix[b][a]
                continue
            vb = [r.get(b) for r in ds.rows]
            r, p, nn = pearson(va, vb)
            matrix[a][b] = round_sig(r)
            if j > i and r is not None:
                pairs.append({"a": a, "b": b, "r": round_sig(r, 4), "p": round_sig(p, 4),
                              "n": nn})
    pairs.sort(key=lambda d: -abs(d["r"]) if d["r"] is not None else 0)
    prof["correlations"] = matrix
    prof["correlation_pairs"] = pairs[:20]
    if len(num_cols) > max_corr_cols:
        prof["warnings"].append(
            f"{len(num_cols)} numeric columns; profile correlations limited to first {max_corr_cols}")
    if n < 30:
        prof["warnings"].append(f"small sample (n = {n}); prefer showing individual points")
    return prof


def dataset_brief(ds: Dataset):
    return {
        "label": ds.label,
        "file": ds.path,
        "table": ds.table,
        "kind": ds.kind,
        "n_rows": ds.n,
        "columns": [
            {"name": c, "dtype": ds.types[c]["dtype"], "role": ds.types[c]["role"],
             "missing": ds.types[c]["missing"], "unique": ds.types[c]["unique"]}
            for c in ds.columns
        ],
    }


# ---------------------------------------------------------------------------
# task parsing and chart selection
# ---------------------------------------------------------------------------

INTENT_PATTERNS = {
    "distribution": ["distribut", "histogram", "density", "直方图", "分布", "频数", "频率",
                     "hist"],
    "comparison": ["compare", "comparison", "difference", "differ", "significant",
                   "significance", "group", "across", "between", "by ", "boxplot",
                   "box plot", "box-and-whisker", "violin", "比较", "差异", "显著",
                   "组间", "分组", "不同", "箱线", "小提琴", "按"],
    "relationship": ["scatter", "relationship", "correlat", "against", "versus",
                     " vs ", "regression", "trend with", "散点", "关系", "回归",
                     "相关", "随", "变化"],
    "trend": ["trend", "over time", "time series", "line plot", "line chart",
              "trajectory", "趋势", "折线", "随时间", "时间序列", "变化趋势"],
    "correlation": ["correlation", "correlat", "heatmap", "heat map", "matrix",
                    "相关", "相关矩阵", "热图", "热力图", "色标"],
    "composition": ["pie", "composition", "proportion", "share", "fraction",
                    "percentage", "占比", "构成", "比例", "份额", "饼图"],
    "bar": ["bar chart", "bar plot", "bar graph", "column chart", "柱状图", "柱形图",
            "条形图", "柱状"],
}
CHART_PATTERNS = {
    "box": ["boxplot", "box plot", "box-and-whisker", "box and whisker", "箱线图", "箱线"],
    "violin": ["violin", "小提琴"],
    "scatter": ["scatter", "散点"],
    "hist": ["histogram", "直方图", "hist"],
    "bar": ["bar chart", "bar plot", "bar graph", "column chart", "柱状图", "柱形图", "条形图"],
    "line": ["line plot", "line chart", "line graph", "折线图", "折线"],
    "corr": ["heatmap", "heat map", "correlation matrix", "correlation heatmap",
             "相关矩阵", "相关性热图", "热力图", "热图"],
    "pie": ["pie chart", "pie plot", "pie graph", "饼图", "饼状图"],
    "strip": ["strip plot", "stripplot", "dot plot", "jitter", "蜂群图"],
    "composite": ["multi-panel", "multipanel", "multiple panels", "panel figure",
                  "combined figure", "subplots", "多面板", "组合图", "拼图", "子图"],
}


def detect_task_intents(task_text):
    low = " " + task_text.lower() + " "
    intents = {}
    for intent, pats in INTENT_PATTERNS.items():
        hits = [p for p in pats if p in low]
        intents[intent] = bool(hits)
    charts = {}
    for chart, pats in CHART_PATTERNS.items():
        hits = [p for p in pats if p in low]
        if hits:
            charts[chart] = hits
    # avoid "hist" substring false positive inside other words
    if "hist" in charts:
        if not re.search(r"\bhist(ogram)?\b", low):
            charts.pop("hist")
    return {"intents": intents, "explicit_charts": list(charts.keys()),
            "chart_hits": charts}


def match_columns(task_text, ds: Dataset, descriptions=None):
    """Return columns mentioned in the task text, in order of first mention."""
    low = task_text.lower()
    positions = []
    for col in ds.columns:
        variants = {col, col.replace("_", " "), col.replace("_", "-"),
                    col.replace("_", "")}
        for desc in (descriptions or {}):
            pass
        best = None
        for v in variants:
            vlow = v.lower().strip()
            if len(vlow) < 2:
                continue
            if contains_cjk(vlow):
                idx = low.find(vlow)
            else:
                m = re.search(r"(?<![A-Za-z0-9])" + re.escape(vlow) + r"(?![A-Za-z0-9])", low)
                idx = m.start() if m else -1
            if idx >= 0 and (best is None or idx < best):
                best = idx
        if best is not None:
            positions.append((best, col))
    positions.sort()
    return [c for _, c in positions]


def _describe_mentions(task_text, ds, descriptions=None):
    out = []
    for col in match_columns(task_text, ds, descriptions):
        out.append({
            "column": col,
            "dtype": ds.types[col]["dtype"],
            "role": ds.types[col]["role"],
            "unique": ds.types[col]["unique"],
        })
    return out


def _group_hint(ds, task_text, mentioned):
    """Pick a column likely used for grouping."""
    low = task_text.lower()
    for col in mentioned:
        t = ds.types[col]
        if t["dtype"] == "categorical":
            return col
    for col in mentioned:
        t = ds.types[col]
        if t["dtype"] == "numeric" and t["role"] != "id" and t["unique"] <= 16:
            variants = {col.lower(), col.lower().replace("_", " ")}
            for v in variants:
                for m in re.finditer(re.escape(v), low):
                    pre = low[max(0, m.start() - 30): m.start()]
                    post = low[m.end(): m.end() + 30]
                    if re.search(r"(by|across|per|among|for each|at each|vs\.?|versus|按|按照|不同|各|随)$|\b(by|across|per)\s*$", pre.strip()) or \
                       re.search(r"^\s*(组|group|level|category|class)", post):
                        return col
    for col in ds.categorical_columns():
        if 2 <= ds.types[col]["unique"] <= 10:
            return col
    return None


def _ordered_numeric_targets(ds, mentioned):
    nums = []
    for c in mentioned:
        if ds.types[c]["dtype"] == "numeric" and ds.types[c]["role"] != "id":
            nums.append(c)
    if nums:
        return nums
    # prefer likely response columns by name
    hints = ("strength", "score", "response", "yield", "length", "width", "depth",
             "height", "weight", "mass", "concentration", "rate", "value", "result",
             "强度", "得分", "长度", "宽度", "高度", "浓度", "含量", "值", "响应")
    cands = ds.numeric_columns()
    for c in cands:
        if any(h in c.lower() for h in hints):
            return [c]
    return cands[:1]


def recommend_charts(ds: Dataset, task_text, descriptions=None):
    """Return a structured recommendation record for one dataset."""
    det = detect_task_intents(task_text)
    intents = det["intents"]
    explicit = det["explicit_charts"]
    mentioned = match_columns(task_text, ds, descriptions)
    rec = {
        "mentioned_columns": _describe_mentions(task_text, ds, descriptions),
        "intents": intents,
        "explicit_charts": explicit,
        "recommendations": [],
        "rejected": [],
        "task_parse": {"chart_hits": det["chart_hits"]},
    }
    numeric = ds.numeric_columns()
    cats = ds.categorical_columns()
    dts = ds.datetime_columns()
    if not numeric and not cats:
        rec["recommendations"].append({
            "chart": "none", "reason": "no usable numeric or categorical columns",
            "alternatives": [], "avoid": []})
        return rec
    group = _group_hint(ds, task_text, mentioned)
    targets = _ordered_numeric_targets(ds, mentioned)
    if "pie" in explicit:
        rec["rejected"].append({
            "chart": "pie", "reason":
                "angle judgements are ~3x less accurate than length; many journals reject "
                "3D pies and >5 slices become indistinguishable",
            "substitute": "bar (horizontal, sorted) or stacked bar",
        })
    if intents.get("correlation") or ("corr" in explicit and len(numeric) >= 3):
        rec["recommendations"].append({
            "chart": "corr", "x": None, "y": None,
            "columns": numeric[:16],
            "reason": "multiple continuous variables -> pairwise correlation heatmap with "
                      "a signed, diverging colour scale and a fixed [-1, 1] colorbar",
            "alternatives": ["scatter matrix (pairplot) when 2-8 variables",
                             "scatter with regression for one target pair"],
            "avoid": ["rainbow/jet colormaps", "3D surface for a correlation matrix"],
        })
    if intents.get("relationship") or "scatter" in explicit:
        x = None
        y = None
        num_mentioned = [c for c in mentioned if c in numeric]
        pair = _scatter_pair_from_task(task_text, num_mentioned)
        if pair:
            x, y = pair
        elif len(num_mentioned) >= 2:
            x, y = num_mentioned[0], num_mentioned[1]
        elif len(num_mentioned) == 1:
            y = num_mentioned[0]
            others = [c for c in numeric if c != y]
            if others:
                best, best_r = others[0], -1.0
                va = ds.values(y)
                for c in others:
                    r, _, _ = pearson(va, ds.values(c))
                    if r is not None and abs(r) > best_r:
                        best, best_r = c, abs(r)
                x = best
        elif len(numeric) >= 2:
            x, y = numeric[0], numeric[1]
        if x and y:
            rec["recommendations"].append({
                "chart": "scatter", "x": x, "y": y, "hue": group,
                "reason": f"two continuous variables ({x} vs {y}) -> scatter with OLS "
                          "regression line and 95% CI band; group as colour + marker",
                "alternatives": ["hexbin/2D density for very large n", "corr heatmap for many variables"],
                "avoid": ["connecting points that have no ordered x", "dual y axes"],
            })
    if intents.get("distribution") or "hist" in explicit:
        ys = targets[:1] if targets else numeric[:1]
        if ys:
            rec["recommendations"].append({
                "chart": "hist", "x": ys[0], "hue": group if len(cats) and len(targets) <= 1 else None,
                "reason": f"distribution of a continuous variable ({ys[0]}) -> histogram with "
                          "explicit bin width and n; overlay groups only when they share bins",
                "alternatives": ["box/violin for quartiles", "strip/dot plot for n < 30"],
                "avoid": ["pie chart", "line plot for unordered data"],
            })
    if intents.get("comparison") or "bar" in explicit or "box" in explicit or "violin" in explicit or "strip" in explicit:
        if targets:
            y = targets[0]
            chart = "box"
            if "violin" in explicit:
                chart = "violin"
            elif "strip" in explicit:
                chart = "strip"
            elif "bar" in explicit or intents.get("bar"):
                chart = "bar"
            if group:
                n_by = {}
                for r in ds.rows:
                    k = r.get(group)
                    if k is None or r.get(y) is None:
                        continue
                    n_by[str(k)] = n_by.get(str(k), 0) + 1
                min_n = min(n_by.values()) if n_by else 0
                if min_n < 3:
                    chart = "strip"
                    reason = (f"group '{group}' has a level with n < 3 -> show every point "
                              "instead of quartile boxes")
                elif min_n < 10:
                    reason = (f"min group n = {min_n} (< 10) -> box/strip with individual "
                              "points overlaid; avoid a bare mean bar")
                else:
                    reason = (f"group comparison of '{y}' across '{group}' (min n = {min_n}) -> "
                              "box with individual points; mean bars only with error type + n")
                rec["recommendations"].append({
                    "chart": chart, "x": group, "y": y,
                    "reason": reason,
                    "alternatives": ["violin + strip", "bar with SD/SEM error and n (n>=30)"],
                    "avoid": ["bare mean bars hiding the distribution",
                              "pie chart for group shares", "3D bars"],
                })
            else:
                rec["recommendations"].append({
                    "chart": "box" if chart != "bar" else "bar", "x": None, "y": y,
                    "reason": "continuous variable without a grouping column -> single distribution; "
                              "add a grouping column for comparison",
                    "alternatives": ["histogram", "strip plot"],
                    "avoid": ["pie chart"],
                })
    if intents.get("trend") or "line" in explicit:
        x = None
        if dts:
            x = dts[0]
        else:
            for c in (mentioned + numeric):
                if ds.types[c]["dtype"] == "numeric" and re.search(
                        r"(time|date|day|age|dose|year|month|week|时间|日期|年龄|剂量|年份)", c.lower()):
                    x = c
                    break
        if x is None:
            x = numeric[0] if numeric else None
        y = None
        for c in targets:
            if c != x:
                y = c
                break
        if y is None:
            others = [c for c in numeric if c != x]
            y = others[0] if others else None
        if x and y:
            rec["recommendations"].append({
                "chart": "line", "x": x, "y": y, "hue": group,
                "reason": f"ordered x ({x}) with continuous response ({y}) -> line of means "
                          "with error band (define SD/SEM/CI95 and n)",
                "alternatives": ["scatter + regression if x is not ordered",
                                 "bar with error bars for a few discrete conditions"],
                "avoid": ["line connecting unordered categories", "dual y axes"],
            })
    if intents.get("composition") or intents.get("bar") or "bar" in explicit:
        if cats and targets:
            rec["recommendations"].append({
                "chart": "bar", "x": cats[0], "y": targets[0], "agg": "mean",
                "reason": "categorical comparison -> bars sorted by value; axis starts at 0; "
                          "add error type and n",
                "alternatives": ["dot plot", "box/strip when n per category is small"],
                "avoid": ["pie chart", "3D bars", "truncated y axis"],
            })
    if not rec["recommendations"]:
        if cats and numeric:
            rec["recommendations"].append({
                "chart": "box", "x": _group_hint(ds, task_text, []) or cats[0],
                "y": numeric[0],
                "reason": "no explicit chart requested; categorical + continuous -> box with "
                          "points (safe default)",
                "alternatives": ["violin", "histogram of y", "scatter if x is continuous"],
                "avoid": ["pie chart", "bare mean bar"],
            })
        elif len(numeric) >= 3:
            rec["recommendations"].append({
                "chart": "corr", "x": None, "y": None, "columns": numeric[:16],
                "reason": "only continuous variables and no explicit request -> correlation "
                          "heatmap is the safest multivariate overview",
                "alternatives": ["scatter matrix", "histogram of the target variable"],
                "avoid": ["rainbow colormaps"],
            })
        elif len(numeric) == 2:
            rec["recommendations"].append({
                "chart": "scatter", "x": numeric[0], "y": numeric[1],
                "reason": "two continuous variables -> scatter with regression",
                "alternatives": ["correlation heatmap (2x2)", "hexbin"],
                "avoid": ["line plot without ordered x"],
            })
        elif numeric:
            rec["recommendations"].append({
                "chart": "hist", "x": numeric[0],
                "reason": "single continuous variable -> histogram",
                "alternatives": ["box plot", "strip plot"],
                "avoid": ["pie chart"],
            })
    return rec


# ---------------------------------------------------------------------------
# automatic figure-spec builder
# ---------------------------------------------------------------------------


def _pick_dataset(datasets, task_text, preferred=None):
    if not datasets:
        raise DataError("no readable data tables found in the input directory")
    if preferred:
        pref = str(preferred)
        for ds in datasets:
            if pref in (ds.label, ds.name, ds.table, Path(ds.path).name):
                return ds
        for ds in datasets:
            if pref.lower() in ds.label.lower():
                return ds
        raise DataError(f"dataset not found: {preferred}")
    # table name mentioned in task?
    low = task_text.lower()
    best, best_score = None, -1
    for ds in datasets:
        score = 0
        for token in (Path(ds.path).stem, ds.table or ""):
            token = str(token).lower()
            if len(token) >= 3 and token in low:
                score += 10
        # prefer informative tables with numeric columns
        score += min(len(ds.numeric_columns()), 10)
        score += 1 if 20 <= ds.n <= 100000 else 0
        if score > best_score:
            best, best_score = ds, score
    return best


def _unit_for(units, col):
    if not units:
        return None
    if col in units:
        return units[col]
    for k, v in units.items():
        if norm_key(k) == norm_key(col):
            return v
    return None


def _column_occurrences(text, col):
    variants = {col, col.replace("_", " "), col.replace("_", "-")}
    occ = []
    for v in variants:
        if len(v) < 2:
            continue
        for m in re.finditer(re.escape(v), text, flags=re.IGNORECASE):
            occ.append(m.start())
    return sorted(set(occ))


def _excluded_columns(task_text, columns):
    """Columns the task explicitly tells us not to plot."""
    low = task_text.lower()
    neg_words = ("not be plotted", "should not be plotted", "do not plot", "not plot",
                 "exclude", "excluded", "ignore", "not used", "only for",
                 "不需要作图", "不作图", "不参与", "忽略", "不要画", "不要用",
                 "不用于", "仅用于", "无需作图", "不要展示")
    out = set()
    for col in columns:
        for pos in _column_occurrences(task_text, col)[:6]:
            # stay inside the sentence that mentions the column
            end = len(low)
            for sep in (". ", ".\n", "。", "；", ";", "\n", "! ", "? ", "！", "？"):
                idx = low.find(sep, pos)
                if idx != -1:
                    end = min(end, idx)
            window = low[pos:end]
            pre = low[max(0, pos - 50): pos]
            if any(w in window for w in neg_words) or any(
                    w in pre for w in ("ignore", "exclude", "忽略", "排除")):
                out.add(col)
                break
    return out


def _chart_keyword_positions(task_text):
    low = task_text.lower()
    patterns = {
        "box": ["boxplot", "box plot", "box-and-whisker", "箱线", "小提琴", "violin",
                "strip", "散点条带"],
        "hist": ["histogram", "直方图", "distribution", "分布"],
        "bar": ["bar chart", "bar plot", "bar graph", "柱状", "条形", "mean ", "均值",
                "平均"],
        "scatter": ["scatter", "散点", "regression", "回归", "relationship", "关系",
                    "versus", " vs ", " against "],
        "line": ["line plot", "line chart", "折线", "趋势", "over time", "随时间",
                 "time series"],
        "corr": ["correlation", "相关", "heatmap", "热图", "热力"],
    }
    out = {}
    for chart, pats in patterns.items():
        pos = []
        for pat in pats:
            pos.extend(m.start() for m in re.finditer(re.escape(pat), low))
        out[chart] = sorted(pos)
    return out


def _assign_targets_to_charts(task_text, columns):
    """Assign each mentioned numeric column to the chart keyword nearest to it."""
    kpos = _chart_keyword_positions(task_text)
    assign = {k: [] for k in kpos}
    for col in columns:
        occ = _column_occurrences(task_text, col)
        if not occ:
            continue
        pos = occ[0]
        best = None
        for chart, plist in kpos.items():
            for p in plist:
                dist = abs(p - pos)
                if best is None or dist < best[0]:
                    best = (dist, chart)
        if best and best[0] <= 170:
            assign[best[1]].append(col)
    order = {c: i for i, c in enumerate(columns)}
    for chart in assign:
        assign[chart].sort(key=lambda c: order.get(c, 0))
    return assign


def _scatter_pair_from_task(task_text, candidates):
    """Find an explicit 'Y versus X' / 'X 与 Y 的散点图' pair; returns (x, y)."""
    if len(candidates) < 2:
        return None
    low = task_text.lower()
    best = None
    for a in candidates:
        for b in candidates:
            if a == b:
                continue
            al, bl = a.lower(), b.lower()
            patterns = [
                (f"between {al} and {bl}", (a, b)),
                (f"{al} versus {bl}", (b, a)),   # English convention: Y versus X
                (f"{al} vs. {bl}", (b, a)),
                (f"{al} vs {bl}", (b, a)),
                (f"{al} against {bl}", (b, a)),
                (f"{al} compared with {bl}", (b, a)),
                (f"{al}与{bl}", (a, b)),
                (f"{al}和{bl}", (a, b)),
                (f"{al}对{bl}", (a, b)),
            ]
            for pat, pair in patterns:
                idx = low.find(pat)
                if idx < 0:
                    continue
                context = low[max(0, idx - 80): idx + len(pat) + 80]
                score = 2 if any(k in context for k in (
                    "scatter", "散点", "relationship", "关系", "regression", "回归")) else 0
                if best is None or score > best[0]:
                    best = (score, pair)
    return best[1] if best else None


def build_auto_spec(datasets, task_text, case=None, preferred_table=None):
    """Derive a runnable spec from the task text and the data profile."""
    ds = _pick_dataset(datasets, task_text, preferred_table)
    case = case or {}
    descriptions = case.get("descriptions") or {}
    det = detect_task_intents(task_text)
    intents = det["intents"]
    explicit = det["explicit_charts"]
    mentioned = match_columns(task_text, ds, descriptions)
    rec = recommend_charts(ds, task_text, descriptions)
    numeric = ds.numeric_columns()
    cats = ds.categorical_columns()
    group = _group_hint(ds, task_text, mentioned)
    targets = _ordered_numeric_targets(ds, mentioned)
    excluded_cols = _excluded_columns(task_text, ds.columns)
    mentioned = [c for c in mentioned if c not in excluded_cols]
    targets = [c for c in targets if c not in excluded_cols]
    numeric = [c for c in numeric if c not in excluded_cols]
    if group in excluded_cols:
        group = None
    language = "zh" if contains_cjk(task_text) and len(re.findall(r"[\u4e00-\u9fff]", task_text)) >= 8 else "en"
    width = "single"
    low = task_text.lower()
    width_explicit = False
    if any(k in low for k in ("double-column", "double column", "two-column", "双栏", "7.2")):
        width = "double"
        width_explicit = True
    elif any(k in low for k in ("single-column", "single column", "单栏", "3.5")):
        width = "single"
        width_explicit = True
    units = {}
    units.update(infer_units_from_text(task_text, ds.columns, descriptions))
    for c in ds.columns:
        u = _unit_for(case.get("units") or {}, c)
        if u:
            units[c] = u
    for c in ds.columns:
        if c in units:
            continue
        for k, v in (case.get("units") or {}).items():
            if norm_key(k) == norm_key(c):
                units[c] = v
    base = {
        "case_id": case.get("case_id"),
        "language": language,
        "width": width,
        "formats": ["svg", "png", "pdf"],
        "dpi": 300,
        "units": units,
        "figures": [],
    }
    if not task_text.strip():
        intents = {}

    def fig_common():
        return {
            "data": {"source": ds.label},
            "show_points": "auto",
            "significance": "pairwise" if re.search(
                r"(significan|差异显著|显著性|检验|statistical test|p\s*[<<=]|star)", low) else "none",
        }

    figs = []
    requested = [c for c in explicit if c != "composite"]
    panel_requested = "composite" in explicit
    if not requested:
        if intents.get("correlation"):
            requested = ["corr"]
        elif intents.get("trend"):
            requested = ["line"]
        elif intents.get("relationship"):
            requested = ["scatter"]
        elif intents.get("comparison"):
            requested = ["box"] if group or cats else ["hist"]
        elif intents.get("distribution"):
            requested = ["hist"]
        elif intents.get("composition"):
            requested = ["pie"]
        else:
            requested = []
    if "pie" in requested:
        # reject pie, draw sorted bars
        requested = ["bar" if "bar" not in requested else "bar"]
        requested = list(dict.fromkeys(requested))
    if not requested:
        # shape-based default
        if cats and numeric:
            requested = ["box"]
        elif len(numeric) >= 3:
            requested = ["corr"]
        elif len(numeric) == 2:
            requested = ["scatter"]
        elif numeric:
            requested = ["hist"]
        else:
            requested = ["bar"]

    mentioned_numeric = [c for c in mentioned if c in numeric]
    assign = _assign_targets_to_charts(task_text, mentioned_numeric)
    scatter_pair = _scatter_pair_from_task(task_text, mentioned_numeric)

    def panel_for(chart, ycol):
        spec = {"chart": chart, **fig_common()}
        if chart in ("box", "violin", "strip"):
            spec.update({"x": group, "y": ycol, "hue": None})
        elif chart == "bar":
            spec.update({"x": group or (cats[0] if cats else None), "y": ycol,
                         "agg": "mean", "error": "sd"})
        elif chart == "hist":
            spec.update({"x": ycol, "hue": group if (group and group != ycol and
                                                     len(cats)) else None})
        return spec

    def scatter_panel():
        x, y = None, None
        if scatter_pair:
            x, y = scatter_pair
        elif len(mentioned_numeric) >= 2:
            x, y = mentioned_numeric[0], mentioned_numeric[1]
        elif len(mentioned_numeric) == 1:
            y = mentioned_numeric[0]
            others = [c for c in numeric if c != y]
            if others:
                best, best_r = others[0], -1.0
                for c in others:
                    r, _, _ = pearson(ds.values(y), ds.values(c))
                    if r is not None and abs(r) > best_r:
                        best, best_r = c, abs(r)
                x = best
        elif len(numeric) >= 2:
            x, y = numeric[0], numeric[1]
        hue = group if (group in cats and group not in (x, y)) else None
        return {"chart": "scatter", **fig_common(), "x": x, "y": y,
                "hue": hue, "regression": True}

    def line_panel():
        x = None
        for c in ds.datetime_columns() + [c for c in (mentioned + numeric)
                                          if ds.types[c]["dtype"] == "numeric"]:
            if ds.types[c]["dtype"] == "datetime" or re.search(
                    r"(time|date|day|age|dose|year|month|week|时间|日期|年龄|剂量|年份)",
                    c.lower()):
                x = c
                break
        if x is None:
            x = numeric[0] if numeric else None
        line_targets = assign.get("line") or targets
        y = next((c for c in line_targets if c != x), None)
        if y is None:
            others = [c for c in numeric if c != x]
            y = others[0] if others else None
        return {"chart": "line", **fig_common(), "x": x, "y": y, "hue": group,
                "error": "sem"}

    panels = []
    if requested == ["pie"]:
        requested = ["bar"]
    for chart in requested:
        if chart == "corr":
            panels.append({"chart": "corr", **fig_common(), "columns": numeric[:16],
                           "method": "pearson"})
        elif chart == "scatter":
            panels.append(scatter_panel())
        elif chart == "line":
            panels.append(line_panel())
        elif chart == "bar":
            ys = assign.get("bar") or targets[:1]
            for ycol in ys[:2]:
                panels.append(panel_for("bar", ycol))
        elif chart in ("box", "violin", "strip"):
            ys = assign.get(chart) or assign.get("box") or targets[:1]
            for ycol in ys[:4]:
                panels.append(panel_for(chart, ycol))
        elif chart == "hist":
            ys = assign.get("hist") or targets[:1]
            for ycol in ys[:4]:
                panels.append(panel_for("hist", ycol))
        else:
            ycol = targets[0] if targets else (numeric[0] if numeric else None)
            panels.append(panel_for("box", ycol))
    # dedupe panels with identical signature
    uniq, seen = [], set()
    for p in panels:
        key = json.dumps(p, sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    panels = uniq[:6]
    if len(panels) >= 3 and not width_explicit:
        # a 3-4 panel composite is easier to read across two columns
        width = "double"
        base["width"] = width
    if len(panels) == 1:
        f = panels[0]
        f["id"] = "fig1"
        figs.append(f)
    elif panels:
        fig = {"id": "fig1", "chart": "composite", **fig_common(),
               "panels": [], "layout": None}
        chart_names = {"box": "Box plot", "violin": "Violin plot", "strip": "Strip plot",
                       "bar": "Bar chart", "hist": "Histogram", "scatter": "Scatter plot",
                       "line": "Line plot", "corr": "Correlation heatmap"}
        for p in panels:
            p = dict(p)
            p.pop("data", None)
            p["panel_title"] = _panel_title(p, ds, language, chart_names)
            fig["panels"].append(p)
        has_wide_corr = any(p.get("chart") == "corr" and len(p.get("columns") or []) > 6
                            for p in panels)
        if len(panels) > 1 and has_wide_corr:
            # a correlation matrix with many long variable names needs full width
            fig["layout"] = [len(panels), 1]
        else:
            fig["layout"] = _auto_layout(len(panels), width)
        figs.append(fig)
    spec = dict(base)
    spec["figures"] = figs
    spec["_auto"] = {
        "dataset": ds.label,
        "mentioned_columns": mentioned,
        "intents": intents,
        "explicit_charts": explicit,
        "recommendations": rec,
        "rejected": rec.get("rejected", []),
        "note": "generated by viz_engine.build_auto_spec from task text + profile",
    }
    return spec, rec


def _auto_layout(n, width="single"):
    if n <= 1:
        return [1, 1]
    if width != "double":
        return [n, 1]
    if n == 2:
        return [1, 2]
    if n == 3:
        return [1, 3]
    if n == 4:
        return [2, 2]
    cols = 3
    rows = int(math.ceil(n / cols))
    return [rows, cols]


def _panel_title(panel, ds, language, chart_names):
    chart = panel.get("chart")
    y = panel.get("y") or panel.get("x")
    label = chart_names.get(chart, chart)
    if language == "zh":
        zh = {"box": "箱线图", "violin": "小提琴图", "strip": "散点条带图",
              "bar": "柱状图", "hist": "直方图", "scatter": "散点图", "line": "折线图",
              "corr": "相关性热图"}
        label = zh.get(chart, chart)
        return f"{label}：{y}" if y and chart != "corr" else label
    return f"{label} of {y}" if y and chart != "corr" else label


# ---------------------------------------------------------------------------
# figure-spec normalization
# ---------------------------------------------------------------------------


def resolve_column(ds, name):
    if name is None:
        return None
    name = str(name)
    if name in ds.columns:
        return name
    low = name.lower()
    for c in ds.columns:
        if c.lower() == low:
            return c
    nk = norm_key(name)
    for c in ds.columns:
        if norm_key(c) == nk:
            return c
    raise SpecError(
        f"column '{name}' not found in {ds.label}; available columns: {ds.columns}")


def _resolve_dataset(fig, datasets, default_ds):
    data = fig.get("data")
    source = None
    table = None
    sql = None
    if isinstance(data, str):
        source = data
    elif isinstance(data, dict):
        source = data.get("source")
        table = data.get("table")
        sql = data.get("sql")
        sheet = data.get("sheet")
    else:
        sheet = None
    if table is None:
        table = fig.get("table")
    if sql is None:
        sql = fig.get("sql")
    if source in (None, "", "auto", "default"):
        if table:
            for ds in datasets:
                if ds.table == table:
                    return ds
        return default_ds
    source = str(source)
    # explicit SQL / sheet needs a fresh load rather than reusing a discovered table
    if sql or sheet:
        cand_path = Path(source)
        if not cand_path.exists():
            for ds in datasets:
                if source in (Path(ds.path).name, str(Path(ds.path).resolve()),
                              ds.name, ds.label):
                    cand_path = Path(ds.path)
                    break
        if cand_path.exists():
            try:
                return load_dataset(cand_path, table=table, sheet=sheet, sql=sql)
            except DataError as exc:
                raise SpecError(f"could not load '{source}' with the requested "
                                f"SQL/sheet: {exc}")
    for ds in datasets:
        if source in (ds.label, ds.name, ds.table, Path(ds.path).name,
                      str(Path(ds.path).resolve())):
            if table and ds.table and table != ds.table:
                continue
            return ds
    for ds in datasets:
        if source.lower() in ds.label.lower() or source.lower() in ds.name.lower():
            if table and ds.table and table != ds.table:
                continue
            return ds
    if sql and Path(source).exists():
        try:
            return load_dataset(source, sheet=sheet, sql=sql)
        except DataError as exc:
            raise SpecError(f"could not run SQL on '{source}': {exc}")
    raise SpecError(
        f"data source '{source}' not found; available: {[d.label for d in datasets]}")


def _normalize_one(raw, idx, datasets, default_ds, ctx, parent=None, is_panel=False):
    if not isinstance(raw, dict):
        raise SpecError(f"figure #{idx + 1} must be an object")
    fig = dict(raw)
    if parent:
        for k in ("width", "language", "formats", "dpi", "units"):
            if k not in fig and k in parent:
                fig[k] = parent[k]
    chart = str(fig.get("chart", "")).strip().lower()
    aliases = {"bar_err": "bar", "errorbar": "bar", "mean_bar": "bar",
               "boxplot": "box", "box_plot": "box", "violinplot": "violin",
               "scatterplot": "scatter", "scatter_plot": "scatter",
               "histogram": "hist", "heat_map": "corr", "correlation": "corr",
               "correlation_matrix": "corr", "strip_plot": "strip"}
    chart = aliases.get(chart, chart)
    if not chart:
        raise SpecError(f"figure #{idx + 1} is missing 'chart'")
    if chart not in CHART_TYPES:
        raise SpecError(
            f"figure #{idx + 1}: unknown chart '{chart}'; allowed: {CHART_TYPES}")
    requested = None
    if chart == "pie":
        requested = "pie"
        chart = "bar"
        fig["_requested_chart"] = "pie"
        fig["_rejection"] = (
            "pie chart requested but replaced by a sorted bar chart: angle judgements "
            "are about three times less accurate than length judgements and slices are "
            "hard to distinguish in greyscale")
    fig["chart"] = chart
    if is_panel:
        fig.setdefault("id", chr(97 + idx) if idx < 26 else f"p{idx + 1}")
    else:
        fig.setdefault("id", f"fig{idx + 1}")
        fig["id"] = safe_slug(fig["id"], f"fig{idx + 1}")
    fig.setdefault("width", ctx.get("width", "single"))
    if fig["width"] not in WIDTH_INCHES:
        raise SpecError(f"figure '{fig['id']}': width must be 'single' or 'double'")
    fig.setdefault("language", ctx.get("language", "en"))
    fig.setdefault("dpi", int(ctx.get("dpi", 300)))
    fmt = fig.get("formats", ctx.get("formats", FORMATS_ALLOWED))
    if isinstance(fmt, str):
        fmt = [f.strip().lower() for f in fmt.split(",") if f.strip()]
    fmt = [f for f in FORMATS_ALLOWED if f in fmt]
    if not fmt:
        raise SpecError(f"figure '{fig['id']}': no valid formats (allowed: {FORMATS_ALLOWED})")
    fig["formats"] = fmt
    units = {}
    for src in (ctx.get("units") or {}, parent.get("units") if parent else None,
                fig.get("units")):
        if isinstance(src, dict):
            units.update(src)
    fig["units"] = units
    # alias handling
    if chart in ("box", "violin", "strip", "bar"):
        if fig.get("x") is None and fig.get("group") is not None:
            fig["x"] = fig["group"]
        if fig.get("hue") is None and fig.get("color") is not None:
            fig["hue"] = fig["color"]
    if chart in ("box", "violin", "strip", "bar", "hist", "scatter", "line", "heatmap"):
        fig["_ds"] = _resolve_dataset(fig, datasets, default_ds)
    else:
        fig["_ds"] = _resolve_dataset(fig, datasets, default_ds)

    def col(name, required=False, label="column"):
        c = resolve_column(fig["_ds"], name)
        if required and c is None:
            raise SpecError(f"figure '{fig['id']}': '{label}' is required for chart '{chart}'")
        return c

    def check_numeric(name, label):
        if name is None:
            return
        nonmissing = [r.get(name) for r in fig["_ds"].rows if r.get(name) is not None]
        bad = [v for v in nonmissing if _as_float(v) is None]
        if bad:
            raise SpecError(
                f"figure '{fig['id']}': {label} '{name}' must be numeric; "
                f"found non-numeric value {bad[0]!r}")
        if not nonmissing:
            raise SpecError(f"figure '{fig['id']}': {label} '{name}' has no non-missing values")

    if chart in ("box", "violin", "strip"):
        fig["y"] = col(fig.get("y"), required=True, label="y")
        fig["x"] = col(fig.get("x"))
        fig["hue"] = col(fig.get("hue"))
        check_numeric(fig["y"], "y")
        if fig["x"] == fig["y"]:
            raise SpecError(f"figure '{fig['id']}': x and y must differ")
    elif chart == "bar":
        fig["y"] = col(fig.get("y"))
        agg = str(fig.get("agg", "mean")).lower()
        if agg not in AGG_CHOICES:
            raise SpecError(f"figure '{fig['id']}': agg must be one of {AGG_CHOICES}")
        fig["agg"] = agg
        if fig["y"] is None and agg != "count":
            raise SpecError(f"figure '{fig['id']}': 'y' is required for bar (agg='{agg}')")
        if fig["y"] is not None:
            check_numeric(fig["y"], "y")
        fig["x"] = col(fig.get("x"), required=True, label="x")
        fig["hue"] = col(fig.get("hue"))
        if fig["x"] == fig["y"]:
            raise SpecError(f"figure '{fig['id']}': x and y must differ")
    elif chart == "hist":
        fig["x"] = col(fig.get("x", fig.get("y")), required=True, label="x")
        fig["hue"] = col(fig.get("hue"))
        check_numeric(fig["x"], "x")
    elif chart == "scatter":
        fig["x"] = col(fig.get("x"), required=True, label="x")
        fig["y"] = col(fig.get("y"), required=True, label="y")
        fig["hue"] = col(fig.get("hue"))
        check_numeric(fig["x"], "x")
        check_numeric(fig["y"], "y")
        if fig["x"] == fig["y"]:
            raise SpecError(f"figure '{fig['id']}': x and y must differ")
        if fig.get("hue") is not None and fig["hue"] in (fig["x"], fig["y"]):
            fig["_hue_ignored"] = fig["hue"]
            fig["hue"] = None
        fig.setdefault("regression", True)
    elif chart == "line":
        fig["x"] = col(fig.get("x"), required=True, label="x")
        fig["y"] = col(fig.get("y"), required=True, label="y")
        fig["hue"] = col(fig.get("hue"))
        check_numeric(fig["y"], "y")
        xdt = fig["_ds"].types[fig["x"]]["dtype"]
        if xdt == "categorical":
            raise SpecError(
                f"figure '{fig['id']}': line chart x '{fig['x']}' is categorical; "
                "use chart 'bar'/'box' or provide a numeric/time x column")
        if xdt not in ("numeric", "datetime"):
            raise SpecError(f"figure '{fig['id']}': x '{fig['x']}' must be numeric or datetime")
        if xdt == "numeric":
            check_numeric(fig["x"], "x")
        if fig["x"] == fig["y"]:
            raise SpecError(f"figure '{fig['id']}': x and y must differ")
    elif chart == "corr":
        cols = fig.get("columns")
        if cols is None:
            fig["columns"] = [c for c in fig["_ds"].numeric_columns()][:16]
        else:
            fig["columns"] = [col(c, required=True, label="columns entry") for c in cols]
        fig["columns"] = list(dict.fromkeys(fig["columns"]))
        if len(fig["columns"]) < 2:
            raise SpecError(f"figure '{fig['id']}': corr needs at least 2 numeric columns")
        for c in fig["columns"]:
            check_numeric(c, "corr column")
        method = str(fig.get("method", fig.get("corr_method", "pearson"))).lower()
        if method not in ("pearson", "spearman"):
            raise SpecError(f"figure '{fig['id']}': method must be pearson or spearman")
        fig["method"] = method
    elif chart == "heatmap":
        fig["x"] = col(fig.get("x"), required=True, label="x")
        fig["y"] = col(fig.get("y"), required=True, label="y")
        fig["z"] = col(fig.get("z", fig.get("value")), required=True, label="z")
        check_numeric(fig["z"], "z")
        agg = str(fig.get("agg", "mean")).lower()
        if agg not in AGG_CHOICES:
            raise SpecError(f"figure '{fig['id']}': agg must be one of {AGG_CHOICES}")
        fig["agg"] = agg
    elif chart == "composite":
        panels = fig.get("panels")
        if not isinstance(panels, list) or not panels:
            raise SpecError(f"figure '{fig['id']}': composite needs a non-empty 'panels' list")
        if len(panels) > 12:
            raise SpecError(f"figure '{fig['id']}': at most 12 panels are supported")
        norm_panels = []
        for j, p in enumerate(panels):
            if isinstance(p, dict):
                p2 = dict(p)
                p2.setdefault("data", fig.get("data"))
                p2.setdefault("width", fig["width"])
                p2.setdefault("language", fig["language"])
                p2.setdefault("formats", fig["formats"])
                p2.setdefault("dpi", fig["dpi"])
                np_ = _normalize_one(p2, j, datasets, fig["_ds"], ctx, parent=fig,
                                     is_panel=True)
                if np_["chart"] == "composite":
                    raise SpecError("nested composites are not supported")
                np_["id"] = str(np_.get("id") or chr(97 + j))
                np_.setdefault("panel_title", p.get("panel_title"))
                norm_panels.append(np_)
            else:
                raise SpecError(f"figure '{fig['id']}': panel #{j + 1} must be an object")
        fig["panels"] = norm_panels
        layout = fig.get("layout")
        if layout is None:
            layout = _auto_layout(len(norm_panels), fig["width"])
        if isinstance(layout, str) and "x" in layout.lower():
            try:
                r, c = layout.lower().split("x")
                layout = [int(r), int(c)]
            except ValueError:
                raise SpecError(f"figure '{fig['id']}': layout must be [rows, cols] or 'RxC'")
        if not (isinstance(layout, (list, tuple)) and len(layout) == 2):
            raise SpecError(f"figure '{fig['id']}': layout must be [rows, cols]")
        rows, cols = int(layout[0]), int(layout[1])
        if rows < 1 or cols < 1 or rows * cols < len(norm_panels):
            raise SpecError(
                f"figure '{fig['id']}': layout {rows}x{cols} cannot hold {len(norm_panels)} panels")
        fig["layout"] = [rows, cols]
    # common option normalization
    for key in ("xlabel", "ylabel", "title", "caption", "caption_zh"):
        if fig.get(key) is not None:
            fig[key] = str(fig[key])
    if "error" in fig and fig["error"] is not None:
        e = str(fig["error"]).lower()
        if e not in ERR_CHOICES:
            raise SpecError(f"figure '{fig['id']}': error must be one of {ERR_CHOICES}")
        fig["error"] = e
    if "significance" in fig and fig["significance"] is not None:
        s = fig["significance"]
        if isinstance(s, bool):
            fig["significance"] = "pairwise" if s else "none"
        elif isinstance(s, str):
            sl = s.lower()
            if sl in ("true", "yes", "on"):
                fig["significance"] = "pairwise"
            elif sl in ("false", "no", "off"):
                fig["significance"] = "none"
            elif sl not in ("auto", "none", "pairwise"):
                raise SpecError(
                    f"figure '{fig['id']}': significance must be auto/none/pairwise")
            else:
                fig["significance"] = sl
    for key in ("log_x", "log_y", "regression", "density", "annotate_values",
                "hue_continuous"):
        if key in fig and fig[key] is not None:
            fig[key] = bool(fig[key])
    fig["_ds_obj"] = fig["_ds"]
    fig.pop("_ds", None)
    return fig


def normalize_spec(raw, datasets, case=None, ctx=None):
    """Validate and enrich a figure spec; raise SpecError on unrecoverable input."""
    if not isinstance(raw, dict):
        raise SpecError("spec must be a JSON object")
    case = case or {}
    ctx = dict(ctx or {})
    ctx.setdefault("language", "zh" if contains_cjk(case.get("task_text", "")) and
                   len(re.findall(r"[\u4e00-\u9fff]", case.get("task_text", ""))) >= 8 else "en")
    ctx.setdefault("units", case.get("units") or {})
    default_ds = _pick_dataset(datasets, case.get("task_text", ""),
                               ctx.get("default_table") or raw.get("table"))
    spec = dict(raw)
    spec.setdefault("language", ctx["language"])
    spec.setdefault("width", "single")
    spec.setdefault("dpi", 300)
    spec.setdefault("formats", FORMATS_ALLOWED)
    if isinstance(spec["formats"], str):
        spec["formats"] = [f.strip().lower() for f in spec["formats"].split(",") if f.strip()]
    spec["formats"] = [f for f in FORMATS_ALLOWED if f in spec["formats"]]
    units = dict(ctx.get("units") or {})
    if isinstance(spec.get("units"), dict):
        units.update(spec["units"])
    spec["units"] = units
    ctx["units"] = units
    ctx["width"] = spec["width"]
    ctx["dpi"] = spec["dpi"]
    ctx["formats"] = spec["formats"]
    ctx["language"] = spec["language"]
    figs = spec.get("figures")
    if not isinstance(figs, list) or not figs:
        raise SpecError("spec.figures must be a non-empty list")
    if len(figs) > 12:
        raise SpecError("at most 12 figures per spec are supported")
    norm = []
    for i, f in enumerate(figs):
        nf = _normalize_one(f, i, datasets, default_ds, ctx)
        nf["_ds_obj"] = _resolve_dataset(f, datasets, default_ds)
        norm.append(nf)
    ids = [f["id"] for f in norm]
    if len(set(ids)) != len(ids):
        raise SpecError(f"figure ids must be unique; got {ids}")
    spec["figures"] = norm
    spec["units"] = units
    return spec, ctx


# ---------------------------------------------------------------------------
# figure preparation (data -> renderer-neutral structures)
# ---------------------------------------------------------------------------


def _as_float(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if s.lower() in MISSING_TOKENS:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _cat_label(v):
    if v is None:
        return None
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return fmt_num(v, 6)
    return str(v)


def _box_stats(vals):
    vals = [float(v) for v in vals]
    n = len(vals)
    if n == 0:
        return None
    q1 = quantile(vals, 0.25)
    med = quantile(vals, 0.5)
    q3 = quantile(vals, 0.75)
    iqr = q3 - q1
    lo_f, hi_f = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    inliers = [v for v in vals if lo_f <= v <= hi_f]
    whislo = min(inliers) if inliers else min(vals)
    whishi = max(inliers) if inliers else max(vals)
    outliers = [v for v in vals if v < lo_f or v > hi_f]
    return {
        "n": n, "mean": mean(vals), "sd": sd_sample(vals), "median": med,
        "q1": q1, "q3": q3, "iqr": iqr, "whislo": whislo, "whishi": whishi,
        "outliers": outliers, "min": min(vals), "max": max(vals),
    }


def _axis_label(fig, ctx, col, axis):
    custom = fig.get(f"{axis}label")
    if custom:
        return custom
    if col is None:
        return ""
    unit = _unit_for(fig.get("units") or ctx.get("units") or {}, col)
    if unit and not re.search(r"[\(\[（].*[\)\]）]\s*$", str(col)):
        return f"{col} ({unit})"
    return str(col)


def _loc(lang, en, zh):
    return zh if lang == "zh" else en


def _ordered_categories(rows, col, ds, spec_order=None):
    vals = [r.get(col) for r in rows]
    labels = []
    seen = set()
    for v in vals:
        lab = _cat_label(v)
        if lab is None:
            continue
        if lab not in seen:
            seen.add(lab)
            labels.append(lab)
    if spec_order:
        wanted = [str(o) for o in spec_order]
        ordered = [w for w in wanted if w in seen]
        ordered += [l for l in labels if l not in ordered]
        return ordered
    if ds.types[col]["dtype"] == "numeric" and ds.types[col]["unique"] <= 30:
        # numeric grouping values: sort numerically when labels parse as numbers
        try:
            return sorted(labels, key=lambda s: float(s))
        except ValueError:
            return labels
    return labels


def _collect_complete(ds, cols):
    cols = [c for c in cols if c]
    rows = []
    for r in ds.rows:
        if all(r.get(c) is not None for c in cols):
            rows.append(r)
    dropped = {}
    for c in cols:
        miss = sum(1 for r in ds.rows if r.get(c) is None)
        if miss:
            dropped[c] = miss
    return rows, dropped


def _base_prep(ds, fig, ctx, chart, required_cols):
    rows, dropped = _collect_complete(ds, required_cols)
    return {
        "chart": chart,
        "dataset_label": ds.label,
        "source_file": ds.path,
        "table": ds.table,
        "n_total": ds.n,
        "n_used": len(rows),
        "n_excluded": ds.n - len(rows),
        "missing_by_column": dropped,
        "duplicates": None,
        "language": fig.get("language", ctx.get("language", "en")),
        "width": fig.get("width", "single"),
    }


def _compute_significance(fig, categories, values_by_cat, lang="en"):
    req = fig.get("significance", "none")
    if req in (None, "none", False):
        return None
    if len(categories) < 2:
        return None
    if len(categories) > 8:
        return {"requested": req, "skipped": "more than 8 groups; pairwise annotations would be unreadable",
                "pairs": [], "overall": None}
    test = str(fig.get("test", "auto")).lower()
    if test not in ("auto", "welch_t", "mann_whitney", "anova", "kruskal_wallis"):
        raise SpecError(f"figure '{fig['id']}': test must be auto/welch_t/mann_whitney/anova/kruskal_wallis")
    pairs = []
    valid_idx = []
    for i in range(len(categories)):
        for j in range(i + 1, len(categories)):
            a, b = categories[i], categories[j]
            xa = values_by_cat.get(a, [])
            xb = values_by_cat.get(b, [])
            if len(xa) < 2 or len(xb) < 2:
                pairs.append({"a": a, "b": b, "p": None, "p_adj": None,
                              "n_a": len(xa), "n_b": len(xb), "method": None,
                              "stars": "", "note": "n < 2 in at least one group"})
                continue
            if test == "auto":
                sa = abs(skewness(xa) or 0.0)
                sb = abs(skewness(xb) or 0.0)
                method = "welch_t" if (len(xa) >= 30 and len(xb) >= 30 and
                                       sa <= 1.0 and sb <= 1.0) else "mann_whitney"
            elif test in ("welch_t", "anova"):
                method = "welch_t"
            else:
                method = "mann_whitney"
            if method == "welch_t":
                res = welch_t(xa, xb)
                p = res["p"]
            else:
                res = mann_whitney(xa, xb)
                p = res["p"]
            pairs.append({"a": a, "b": b, "p": p, "p_adj": None,
                          "n_a": len(xa), "n_b": len(xb), "method": method,
                          "stat": res.get("t", res.get("U")), "stars": ""})
            valid_idx.append(len(pairs) - 1)
    ps = [pairs[i]["p"] for i in valid_idx]
    if ps:
        adj = holm_adjust(ps)
        for i, a in zip(valid_idx, adj):
            pairs[i]["p_adj"] = a
            pairs[i]["stars"] = sig_stars(a)
    # overall test
    groups = [values_by_cat.get(c, []) for c in categories]
    if test == "auto":
        use_anova = all(len(g) >= 30 and abs(skewness(g) or 0.0) <= 1.0 for g in groups)
        overall = anova_oneway(groups) if use_anova else kruskal_wallis(groups)
    elif test in ("welch_t", "anova"):
        overall = anova_oneway(groups)
    else:
        overall = kruskal_wallis(groups)
    if overall.get("p") is not None:
        overall["p"] = float(overall["p"])
    drawn = [p for p in pairs if p.get("p_adj") is not None and p["p_adj"] < 0.05]
    drawn.sort(key=lambda p: p["p_adj"])
    skipped_pairs = [p for p in pairs if p.get("p") is None]
    return {
        "requested": req,
        "pairwise_method": "mixed (auto: Welch t if n>=30 and |skew|<=1, else Mann-Whitney U)"
        if test == "auto" else ("welch_t" if test in ("welch_t", "anova") else "mann_whitney"),
        "correction": "holm",
        "pairs": pairs,
        "drawn": drawn[:12],
        "n_significant": len(drawn),
        "skipped_pairs": len(skipped_pairs),
        "overall": {k: v for k, v in overall.items() if k != "method"},
        "overall_test": overall.get("method"),
        "note": None if not skipped_pairs else
        f"{len(skipped_pairs)} pair(s) skipped because a group had fewer than 2 observations",
    }


def _prepare_boxlike(ds, fig, chart, ctx):
    ycol, xcol, huecol = fig["y"], fig.get("x"), fig.get("hue")
    req = [ycol] + ([xcol] if xcol else []) + ([huecol] if huecol else [])
    prep = _base_prep(ds, fig, ctx, chart, req)
    rows = [r for r in ds.rows if all(r.get(c) is not None for c in req)]
    # log_y pre-filter
    log_y = bool(fig.get("log_y"))
    if log_y:
        keep = []
        dropped_np = 0
        for r in rows:
            v = _as_float(r.get(ycol))
            if v is None:
                continue
            if v <= 0:
                dropped_np += 1
                continue
            keep.append(r)
        if dropped_np:
            prep["dropped_nonpositive"] = dropped_np
            prep["n_excluded"] += dropped_np
        rows = keep
    if not rows:
        raise SpecError(f"figure '{fig['id']}': no complete observations for the requested columns")
    yvals = [_as_float(r.get(ycol)) for r in rows]
    if any(v is None for v in yvals):
        raise SpecError(f"figure '{fig['id']}': y '{ycol}' contains non-numeric values")
    if xcol is None:
        categories = [""]
    else:
        categories = _ordered_categories(rows, xcol, ds, fig.get("order"))
        if len(categories) > 30:
            raise SpecError(
                f"figure '{fig['id']}': x '{xcol}' has {len(categories)} levels; "
                "use hist/scatter or choose a coarser grouping column")
    # hue
    hue_is_cat = False
    hue_levels = []
    if huecol:
        hraw = [r.get(huecol) for r in rows]
        all_numeric = all(_as_float(v) is not None for v in hraw)
        if all_numeric and ds.types[huecol]["dtype"] == "numeric" and ds.types[huecol]["unique"] > 12:
            raise SpecError(
                f"figure '{fig['id']}': hue '{huecol}' has too many levels for a categorical "
                "colour encoding; use scatter with continuous hue or histogram")
        hue_is_cat = True
        hue_levels = _ordered_categories(rows, huecol, ds, fig.get("hue_order"))
        if len(hue_levels) > 8:
            raise SpecError(
                f"figure '{fig['id']}': hue '{huecol}' has {len(hue_levels)} levels (> 8); "
                "split the figure or coarsen the grouping")
    data = {}  # (cat,hue) -> list of (x_pos, y)
    all_y = []
    for r, yv in zip(rows, yvals):
        cat = _cat_label(r.get(xcol)) if xcol else ""
        hv = _cat_label(r.get(huecol)) if huecol else None
        data.setdefault((cat, hv), []).append(yv)
        all_y.append(yv)
    series = []
    for ci, cat in enumerate(categories):
        for hi, hv in enumerate(hue_levels if huecol else [None]):
            vals = data.get((cat, hv), [])
            if not vals:
                continue
            st = _box_stats(vals)
            series.append({
                "x": cat, "hue": hv, "x_index": ci, "hue_index": hi,
                "n": st["n"], "values": vals, "box": st,
                "mean": st["mean"], "sd": st["sd"],
            })
    if not series:
        raise SpecError(f"figure '{fig['id']}': no series with data")
    per_cat = {}
    for r, yv in zip(rows, yvals):
        cat = _cat_label(r.get(xcol)) if xcol else ""
        per_cat.setdefault(cat, []).append(yv)
    # min n warning
    min_n = min(len(v) for v in per_cat.values())
    if min_n < 3:
        prep["small_n_warning"] = (
            f"at least one group has n = {min_n}; quartile-based box statistics are "
            "unreliable and individual points are shown")
    show_points = fig.get("show_points", "auto")
    if show_points == "auto" or show_points is None:
        show_points = (len(rows) <= 400) or (chart == "strip") or (min_n < 10)
    show_points = bool(show_points)
    if chart == "strip":
        show_points = True
    sig = _compute_significance(fig, categories if xcol else [],
                                per_cat, prep["language"]) if (xcol and not huecol) else None
    if sig is None and fig.get("significance") not in (None, "none", False):
        # no hue, but maybe x None
        if not xcol:
            sig = {"requested": fig.get("significance"), "skipped": "no grouping column (x)",
                   "pairs": [], "overall": None}
    prep.update({
        "x_name": xcol, "y_name": ycol, "hue_name": huecol,
        "x_label": _axis_label(fig, ctx, xcol, "x") if xcol else "",
        "y_label": _axis_label(fig, ctx, ycol, "y"),
        "categories": categories,
        "hue_levels": hue_levels,
        "series": series,
        "show_points": show_points,
        "log_y": log_y,
        "significance": sig,
        "y_min": min(all_y), "y_max": max(all_y),
        "min_group_n": min_n,
        "jitter": float(fig.get("jitter", 0.12)),
    })
    return prep


def _prepare_bar(ds, fig, ctx):
    ycol, xcol, huecol = fig.get("y"), fig["x"], fig.get("hue")
    agg = fig.get("agg", "mean")
    req = [xcol] + ([ycol] if ycol else []) + ([huecol] if huecol else [])
    prep = _base_prep(ds, fig, ctx, "bar", req)
    rows = [r for r in ds.rows if all(r.get(c) is not None for c in req)]
    log_y = bool(fig.get("log_y"))
    if log_y and ycol:
        keep, dropped_np = [], 0
        for r in rows:
            v = _as_float(r.get(ycol))
            if v is None:
                continue
            if v <= 0:
                dropped_np += 1
                continue
            keep.append(r)
        if dropped_np:
            prep["dropped_nonpositive"] = dropped_np
            prep["n_excluded"] += dropped_np
        rows = keep
    if not rows:
        raise SpecError(f"figure '{fig['id']}': no complete observations for the requested columns")
    categories = _ordered_categories(rows, xcol, ds, fig.get("order"))
    if len(categories) > 40:
        raise SpecError(f"figure '{fig['id']}': x '{xcol}' has {len(categories)} levels (> 40)")
    hue_levels = []
    if huecol:
        hue_levels = _ordered_categories(rows, huecol, ds, fig.get("hue_order"))
        if len(hue_levels) > 8:
            raise SpecError(f"figure '{fig['id']}': hue '{huecol}' has > 8 levels; split the figure")
    data = {}
    for r in rows:
        cat = _cat_label(r.get(xcol))
        hv = _cat_label(r.get(huecol)) if huecol else None
        v = _as_float(r.get(ycol)) if ycol else 1.0
        if ycol and v is None:
            raise SpecError(f"figure '{fig['id']}': y '{ycol}' contains non-numeric values")
        data.setdefault((cat, hv), []).append(v)
    error = fig.get("error", "sd")
    if agg in ("sum", "count") and error not in (None, "none"):
        error = "none"
        prep["error_note"] = f"error bars are not defined for agg='{agg}'"
    if error is None:
        error = "none"
    series = []
    for ci, cat in enumerate(categories):
        for hi, hv in enumerate(hue_levels if huecol else [None]):
            vals = data.get((cat, hv), [])
            if not vals:
                continue
            n = len(vals)
            if agg == "mean":
                est = mean(vals)
            elif agg == "median":
                est = quantile(vals, 0.5)
            elif agg == "sum":
                est = sum(vals)
            else:
                est = float(n)
            err = None
            if error != "none" and agg == "mean" and n >= 2:
                s = sd_sample(vals)
                if error == "sd":
                    err = s
                elif error == "sem":
                    err = s / math.sqrt(n)
                elif error == "ci95":
                    err = t_critical(n - 1) * s / math.sqrt(n)
            series.append({
                "x": cat, "hue": hv, "x_index": ci, "hue_index": hi,
                "n": n, "estimate": est, "err": err, "error_type": error,
                "values": vals, "mean": mean(vals), "sd": sd_sample(vals),
            })
    if not series:
        raise SpecError(f"figure '{fig['id']}': no bars to draw")
    per_cat = {}
    for r in rows:
        per_cat.setdefault(_cat_label(r.get(xcol)), []).append(
            _as_float(r.get(ycol)) if ycol else 1.0)
    max_group_n = max(len(v) for v in per_cat.values())
    show_points = fig.get("show_points", "auto")
    if show_points in ("auto", None):
        show_points = max_group_n <= 30
    show_points = bool(show_points)
    if (not show_points) and max_group_n < 30:
        prep["point_note"] = (
            f"the largest group has n = {max_group_n}; showing individual points is "
            "recommended for n < 30")
    sig = _compute_significance(fig, categories if not huecol else [], per_cat,
                                prep["language"])
    annotate = fig.get("annotate_values")
    if annotate is None:
        annotate = len(series) <= 16
    agg_word = _loc(prep["language"], {"mean": "Mean", "median": "Median",
                                       "sum": "Sum", "count": "Count"}[agg],
                    {"mean": "均值", "median": "中位数", "sum": "合计",
                     "count": "计数"}[agg])
    if ycol:
        y_label = fig.get("ylabel") or (
            f"{agg_word} {_axis_label(fig, ctx, ycol, 'y')}" if prep["language"] != "zh"
            else f"{_axis_label(fig, ctx, ycol, 'y')}（{agg_word}）")
    else:
        y_label = fig.get("ylabel") or _loc(prep["language"], "Count", "计数")
    prep.update({
        "x_name": xcol, "y_name": ycol, "hue_name": huecol,
        "x_label": _axis_label(fig, ctx, xcol, "x"),
        "y_label": y_label,
        "categories": categories, "hue_levels": hue_levels, "series": series,
        "agg": agg, "error_type": error, "show_points": show_points,
        "log_y": log_y, "significance": sig, "annotate_values": bool(annotate),
        "y_label_value": _axis_label(fig, ctx, ycol, "y") if ycol else None,
    })
    vals_pos = [s["estimate"] for s in series if s["estimate"] is not None]
    prep["estimate_min"] = min(vals_pos) if vals_pos else 0.0
    prep["estimate_max"] = max(vals_pos) if vals_pos else 1.0
    return prep


def _auto_bins(vals):
    vals = [float(v) for v in vals]
    n = len(vals)
    if n <= 1:
        return 1
    lo, hi = min(vals), max(vals)
    if hi == lo:
        return 1
    iqr = quantile(vals, 0.75) - quantile(vals, 0.25)
    h = 2.0 * iqr / (n ** (1.0 / 3.0)) if iqr > 0 else 0.0
    if h <= 0:
        bins = int(math.ceil(math.sqrt(n)))
    else:
        bins = int(math.ceil((hi - lo) / h))
    return max(5, min(60, bins))


def _prepare_hist(ds, fig, ctx):
    xcol, huecol = fig["x"], fig.get("hue")
    req = [xcol] + ([huecol] if huecol else [])
    prep = _base_prep(ds, fig, ctx, "hist", req)
    rows = [r for r in ds.rows if all(r.get(c) is not None for c in req)]
    if not rows:
        raise SpecError(f"figure '{fig['id']}': no complete observations for the requested columns")
    xvals = [_as_float(r.get(xcol)) for r in rows]
    if any(v is None for v in xvals):
        raise SpecError(f"figure '{fig['id']}': x '{xcol}' contains non-numeric values")
    if fig.get("log_x"):
        prep["log_x_ignored"] = "log_x is only supported for scatter/line; histogram used linear bins"
    hue_levels = []
    if huecol:
        hue_levels = _ordered_categories(rows, huecol, ds, fig.get("hue_order"))
        if len(hue_levels) > 8:
            raise SpecError(f"figure '{fig['id']}': hue '{huecol}' has > 8 levels; split the figure")
    bins = fig.get("bins", "auto")
    if isinstance(bins, str) and bins != "auto":
        raise SpecError(f"figure '{fig['id']}': bins must be an integer or 'auto'")
    if bins == "auto" or bins is None:
        bins = _auto_bins(xvals)
    bins = int(bins)
    if bins < 1 or bins > 200:
        raise SpecError(f"figure '{fig['id']}': bins must be between 1 and 200")
    lo, hi = min(xvals), max(xvals)
    if hi == lo:
        pad = abs(lo) * 0.05 if lo != 0 else 0.5
        lo, hi = lo - pad, hi + pad
    width = (hi - lo) / bins
    edges = [lo + i * width for i in range(bins + 1)]
    series = []
    hue_groups = [(None, rows)] if not huecol else [
        (hv, [r for r in rows if _cat_label(r.get(huecol)) == hv]) for hv in hue_levels]
    log_y = bool(fig.get("log_y"))
    density = bool(fig.get("density")) or bool(huecol)
    for hv, grp in hue_groups:
        vals = [_as_float(r.get(xcol)) for r in grp]
        vals = [v for v in vals if v is not None]
        if not vals:
            continue
        if log_y:
            # hist y is a count/density; log_y applies to the count axis
            pass
        counts = [0] * bins
        for v in vals:
            idx = int((v - lo) / width) if width > 0 else 0
            idx = min(max(idx, 0), bins - 1)
            counts[idx] += 1
        n = len(vals)
        if density:
            heights = [c / (n * width) if width > 0 else 0.0 for c in counts]
        else:
            heights = [float(c) for c in counts]
        series.append({
            "hue": hv, "n": n, "values": vals, "counts": counts, "heights": heights,
            "median": quantile(vals, 0.5), "mean": mean(vals),
        })
    if not series:
        raise SpecError(f"figure '{fig['id']}': no finite values to bin")
    prep.update({
        "x_name": xcol, "x_label": _axis_label(fig, ctx, xcol, "x"),
        "y_label": fig.get("ylabel") or _loc(
            prep["language"], "Density" if density else "Frequency",
            "密度" if density else "频数"),
        "edges": edges, "bins": bins, "bin_width": width,
        "density": density, "series": series, "hue_name": huecol,
        "hue_levels": hue_levels, "log_y": log_y,
        "median_lines": True,
    })
    return prep


def _prepare_scatter(ds, fig, ctx):
    xcol, ycol, huecol = fig["x"], fig["y"], fig.get("hue")
    req = [xcol, ycol] + ([huecol] if huecol else [])
    prep = _base_prep(ds, fig, ctx, "scatter", req)
    rows = [r for r in ds.rows if all(r.get(c) is not None for c in req)]
    # log pre-filter
    for axis in ("x", "y"):
        if fig.get(f"log_{axis}"):
            colname = fig[axis]
            keep, dropped_np = [], 0
            for r in rows:
                v = _as_float(r.get(colname))
                if v is not None and v <= 0:
                    dropped_np += 1
                    continue
                keep.append(r)
            if dropped_np:
                prep[f"dropped_nonpositive_{axis}"] = dropped_np
                prep["n_excluded"] += dropped_np
            rows = keep
    if not rows:
        raise SpecError(f"figure '{fig['id']}': no complete observations for the requested columns")
    hue_kind = None
    hue_levels = []
    if huecol:
        hnon = [r.get(huecol) for r in rows if r.get(huecol) is not None]
        hnums = [_as_float(v) for v in hnon]
        numeric_hue = all(v is not None for v in hnums)
        forced = fig.get("hue_continuous")
        if numeric_hue and (forced is True or (forced is None and ds.types[huecol]["dtype"] == "numeric"
                                               and ds.types[huecol]["unique"] > 8)):
            hue_kind = "continuous"
        else:
            hue_kind = "categorical"
            hue_levels = _ordered_categories(rows, huecol, ds, fig.get("hue_order"))
            if len(hue_levels) > 8:
                raise SpecError(
                    f"figure '{fig['id']}': hue '{huecol}' has {len(hue_levels)} levels (> 8); "
                    "use a coarser grouping or a continuous colour column")
    points = []
    for r in rows:
        xv = _as_float(r.get(xcol))
        yv = _as_float(r.get(ycol))
        if xv is None or yv is None:
            continue
        hv = None
        if huecol:
            hv = _as_float(r.get(huecol)) if hue_kind == "continuous" else _cat_label(r.get(huecol))
        points.append({"x": xv, "y": yv, "hue": hv,
                       "cat": _cat_label(r.get(huecol)) if huecol else None})
    if not points:
        raise SpecError(f"figure '{fig['id']}': no numeric points")
    xs = [p["x"] for p in points]
    ys = [p["y"] for p in points]
    reg = None
    if fig.get("regression", True):
        reg_full = linear_regression(xs, ys)
        if reg_full:
            reg = {
                "n": reg_full["n"], "slope": reg_full["slope"],
                "intercept": reg_full["intercept"], "r": reg_full["r"],
                "r2": reg_full["r2"], "p": reg_full["p"], "s_err": reg_full["s_err"],
                "x_mean": reg_full["x_mean"], "sxx": reg_full["sxx"],
                "t_crit": reg_full["t_crit"], "x_min": min(xs), "x_max": max(xs),
                "_se_line": reg_full["se_line"], "_y_hat": reg_full["y_hat"],
            }
    group_stats = []
    if hue_kind == "categorical":
        for hv in hue_levels:
            gx = [p["x"] for p in points if p["cat"] == hv]
            gy = [p["y"] for p in points if p["cat"] == hv]
            r, p, nn = pearson(gx, gy)
            group_stats.append({"group": hv, "n": nn, "r": r, "p": p})
    n = len(points)
    alpha = fig.get("alpha")
    if alpha is None:
        alpha = 0.25 if n > 800 else 0.4 if n > 300 else 0.55 if n > 100 else 0.75
    prep.update({
        "x_name": xcol, "y_name": ycol, "hue_name": huecol,
        "x_label": _axis_label(fig, ctx, xcol, "x"),
        "y_label": _axis_label(fig, ctx, ycol, "y"),
        "points": points, "n_points": n, "hue_kind": hue_kind,
        "hue_levels": hue_levels, "regression": reg, "group_stats": group_stats,
        "log_x": bool(fig.get("log_x")), "log_y": bool(fig.get("log_y")),
        "alpha": float(alpha), "annotate_r": bool(fig.get("annotate_r", True)),
        "x_min": min(xs), "x_max": max(xs), "y_min": min(ys), "y_max": max(ys),
        "show_points": True,
    })
    return prep


def _prepare_line(ds, fig, ctx):
    xcol, ycol, huecol = fig["x"], fig["y"], fig.get("hue")
    req = [xcol, ycol] + ([huecol] if huecol else [])
    prep = _base_prep(ds, fig, ctx, "line", req)
    rows = [r for r in ds.rows if all(r.get(c) is not None for c in req)]
    x_is_time = ds.types[xcol]["dtype"] == "datetime"
    for axis in ("x", "y"):
        if fig.get(f"log_{axis}"):
            colname = fig[axis]
            keep, dropped_np = [], 0
            for r in rows:
                v = _as_float(r.get(colname))
                if v is not None and v <= 0:
                    dropped_np += 1
                    continue
                keep.append(r)
            if dropped_np:
                prep[f"dropped_nonpositive_{axis}"] = dropped_np
                prep["n_excluded"] += dropped_np
            rows = keep
    if not rows:
        raise SpecError(f"figure '{fig['id']}': no complete observations for the requested columns")
    if x_is_time and fig.get("log_x"):
        raise SpecError(f"figure '{fig['id']}': log_x cannot be applied to a datetime axis")
    hue_levels = []
    if huecol:
        hue_levels = _ordered_categories(rows, huecol, ds, fig.get("hue_order"))
        if len(hue_levels) > 6:
            raise SpecError(f"figure '{fig['id']}': hue '{huecol}' has > 6 levels; split the figure")
    error = fig.get("error", "sem")
    if error is None:
        error = "none"
    groups = [(None, rows)] if not huecol else [
        (hv, [r for r in rows if _cat_label(r.get(huecol)) == hv]) for hv in hue_levels]
    series = []
    replicates = False
    for hv, grp in groups:
        buckets = {}
        for r in grp:
            rawx = r.get(xcol)
            xv = datetime_to_days(rawx) if x_is_time else _as_float(rawx)
            yv = _as_float(r.get(ycol))
            if xv is None or yv is None:
                continue
            buckets.setdefault(xv, []).append(yv)
        if not buckets:
            continue
        pts = []
        for xv in sorted(buckets):
            vals = buckets[xv]
            n = len(vals)
            if n > 1:
                replicates = True
            m = mean(vals)
            err = None
            if error != "none" and n >= 2:
                s = sd_sample(vals)
                if error == "sd":
                    err = s
                elif error == "sem":
                    err = s / math.sqrt(n)
                elif error == "ci95":
                    err = t_critical(n - 1) * s / math.sqrt(n)
            pts.append({"x": xv, "mean": m, "n": n, "err": err,
                        "sd": sd_sample(vals)})
        series.append({"hue": hv, "points": pts, "n": len(pts)})
    if not series:
        raise SpecError(f"figure '{fig['id']}': no values to plot")
    prep.update({
        "x_name": xcol, "y_name": ycol, "hue_name": huecol,
        "x_label": _axis_label(fig, ctx, xcol, "x"),
        "y_label": fig.get("ylabel") or (
            f"{_loc(prep['language'], 'Mean', '均值')} {_axis_label(fig, ctx, ycol, 'y')}"
            if replicates and prep["language"] != "zh"
            else (_axis_label(fig, ctx, ycol, "y") + "（均值）" if replicates
                  else _axis_label(fig, ctx, ycol, "y"))),
        "series": series, "hue_levels": hue_levels, "error_type": error,
        "x_is_time": x_is_time, "log_x": bool(fig.get("log_x")),
        "log_y": bool(fig.get("log_y")), "replicates": replicates,
        "x_min": min(p["x"] for s in series for p in s["points"]),
        "x_max": max(p["x"] for s in series for p in s["points"]),
        "show_points": True,
    })
    return prep


def _prepare_corr(ds, fig, ctx):
    cols = fig["columns"]
    prep = _base_prep(ds, fig, ctx, "corr", cols)
    k = len(cols)
    matrix = [[None] * k for _ in range(k)]
    pmat = [[None] * k for _ in range(k)]
    nmat = [[None] * k for _ in range(k)]
    pairs = []
    method = fig.get("method", "pearson")
    for i in range(k):
        vi = [r.get(cols[i]) for r in ds.rows]
        matrix[i][i] = 1.0
        nmat[i][i] = sum(1 for v in vi if v is not None)
        pmat[i][i] = 0.0
        for j in range(i + 1, k):
            vj = [r.get(cols[j]) for r in ds.rows]
            if method == "spearman":
                r, p, nn = spearman(vi, vj)
            else:
                r, p, nn = pearson(vi, vj)
            matrix[i][j] = matrix[j][i] = r
            pmat[i][j] = pmat[j][i] = p
            nmat[i][j] = nmat[j][i] = nn
            pairs.append({"a": cols[i], "b": cols[j], "r": r, "p": p, "n": nn})
    annotate = fig.get("annotate_values")
    if annotate is None:
        annotate = k <= 12
    if annotate and k > 12:
        annotate = False
    nvals = [nmat[i][j] for i in range(k) for j in range(i + 1, k) if nmat[i][j]]
    prep.update({
        "columns": cols, "matrix": matrix, "pmatrix": pmat, "nmatrix": nmat,
        "method": method, "annotate": bool(annotate), "pairs": pairs,
        "n_min": min(nvals) if nvals else 0, "n_max": max(nvals) if nvals else 0,
        "n_x": k, "n_y": k,
    })
    return prep


def _prepare_heatmap(ds, fig, ctx):
    xcol, ycol, zcol = fig["x"], fig["y"], fig["z"]
    req = [xcol, ycol, zcol]
    prep = _base_prep(ds, fig, ctx, "heatmap", req)
    rows = [r for r in ds.rows if all(r.get(c) is not None for c in req)]
    if not rows:
        raise SpecError(f"figure '{fig['id']}': no complete observations for the requested columns")
    xcats = _ordered_categories(rows, xcol, ds, fig.get("order"))
    ycats = _ordered_categories(rows, ycol, ds, fig.get("y_order"))
    if len(xcats) > 40 or len(ycats) > 40:
        raise SpecError(f"figure '{fig['id']}': heatmap axes support at most 40 levels")
    agg = fig.get("agg", "mean")
    buckets = {}
    for r in rows:
        z = _as_float(r.get(zcol))
        if z is None:
            raise SpecError(f"figure '{fig['id']}': z '{zcol}' contains non-numeric values")
        buckets.setdefault((_cat_label(r.get(xcol)), _cat_label(r.get(ycol))), []).append(z)
    matrix = []
    for yc in ycats:
        row = []
        for xc in xcats:
            vals = buckets.get((xc, yc), [])
            if not vals:
                row.append(None)
            elif agg == "mean":
                row.append(mean(vals))
            elif agg == "median":
                row.append(quantile(vals, 0.5))
            elif agg == "sum":
                row.append(sum(vals))
            else:
                row.append(float(len(vals)))
        matrix.append(row)
    flat = [v for row in matrix for v in row if v is not None]
    if not flat:
        raise SpecError(f"figure '{fig['id']}': heatmap has no cells")
    annotate = fig.get("annotate_values")
    if annotate is None:
        annotate = len(xcats) * len(ycats) <= 144
    import operator
    agg_word = {"mean": _loc(prep["language"], "mean", "均值"),
                "median": _loc(prep["language"], "median", "中位数"),
                "sum": _loc(prep["language"], "sum", "合计"),
                "count": _loc(prep["language"], "count", "计数")}[agg]
    prep.update({
        "x_name": xcol, "y_name": ycol, "z_name": zcol,
        "x_label": _axis_label(fig, ctx, xcol, "x"),
        "y_label": _axis_label(fig, ctx, ycol, "y"),
        "z_label": f"{agg_word} {_axis_label(fig, ctx, zcol, 'y')}"
        if prep["language"] != "zh" else
        f"{_axis_label(fig, ctx, zcol, 'y')}（{agg_word}）",
        "x_categories": xcats, "y_categories": ycats, "matrix": matrix,
        "agg": agg, "annotate": bool(annotate),
        "vmin": min(flat), "vmax": max(flat),
        "n_empty": sum(1 for row in matrix for v in row if v is None),
    })
    return prep


def prepare_figure(ds, fig, ctx):
    """Convert raw data + normalized figure spec into renderer-neutral structures."""
    chart = fig["chart"]
    if chart in ("box", "violin", "strip"):
        prep = _prepare_boxlike(ds, fig, chart, ctx)
    elif chart == "bar":
        prep = _prepare_bar(ds, fig, ctx)
    elif chart == "hist":
        prep = _prepare_hist(ds, fig, ctx)
    elif chart == "scatter":
        prep = _prepare_scatter(ds, fig, ctx)
    elif chart == "line":
        prep = _prepare_line(ds, fig, ctx)
    elif chart == "corr":
        prep = _prepare_corr(ds, fig, ctx)
    elif chart == "heatmap":
        prep = _prepare_heatmap(ds, fig, ctx)
    elif chart == "composite":
        panels = []
        for p in fig["panels"]:
            pds = p["_ds_obj"]
            pprep = prepare_figure(pds, p, ctx)
            panels.append({"id": p["id"], "fig": p, "prep": pprep,
                           "title": p.get("panel_title")})
        prep = {
            "chart": "composite",
            "panels": panels,
            "n_total": ds.n,
            "n_used": max((p["prep"]["n_used"] for p in panels), default=0),
            "n_excluded": ds.n - max((p["prep"]["n_used"] for p in panels), default=0),
            "dataset_label": panels[0]["prep"]["dataset_label"] if panels else ds.label,
            "source_file": ds.path, "table": ds.table,
            "missing_by_column": {},
            "duplicates": None,
            "language": fig.get("language", ctx.get("language", "en")),
            "width": fig.get("width", "single"),
        }
    else:
        raise SpecError(f"unsupported chart type: {chart}")
    prep["fig_id"] = fig.get("id")
    prep["caption_override"] = fig.get("caption")
    prep["caption_zh_override"] = fig.get("caption_zh")
    # clean internal datasets from prep (keep JSON serializable)
    prep.pop("_ds", None)
    return prep


# ---------------------------------------------------------------------------
# stats serialisation and captions
# ---------------------------------------------------------------------------


def _clean_for_json(obj):
    if isinstance(obj, dict):
        return {k: _clean_for_json(v) for k, v in obj.items()
                if not str(k).startswith("_") and not callable(v)}
    if isinstance(obj, (list, tuple)):
        return [_clean_for_json(v) for v in obj]
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return round_sig(obj)
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    return str(obj)


def figure_stats(fig, prep):
    """Compact, JSON-safe statistics for one figure."""
    chart = prep["chart"]
    base = {"chart": chart, "n_used": prep.get("n_used"), "n_total": prep.get("n_total"),
            "n_excluded": prep.get("n_excluded")}
    if chart in ("box", "violin", "strip"):
        base["series"] = [{
            "x": s["x"], "hue": s["hue"], "n": s["n"],
            "mean": s["box"]["mean"], "sd": s["box"]["sd"],
            "median": s["box"]["median"], "q1": s["box"]["q1"], "q3": s["box"]["q3"],
            "iqr": s["box"]["iqr"], "whislo": s["box"]["whislo"],
            "whishi": s["box"]["whishi"], "outliers": s["box"]["outliers"],
            "min": s["box"]["min"], "max": s["box"]["max"],
        } for s in prep["series"]]
        if prep.get("significance"):
            base["significance"] = prep["significance"]
    elif chart == "bar":
        base["agg"] = prep["agg"]
        base["error_type"] = prep["error_type"]
        base["series"] = [{k: v for k, v in s.items() if k != "values"}
                          for s in prep["series"]]
        if prep.get("significance"):
            base["significance"] = prep["significance"]
    elif chart == "hist":
        base["bins"] = prep["bins"]
        base["bin_edges"] = prep["edges"]
        base["density"] = prep["density"]
        base["series"] = [{k: v for k, v in s.items() if k != "values"}
                          for s in prep["series"]]
    elif chart == "scatter":
        reg = prep.get("regression")
        if reg:
            reg = {k: v for k, v in reg.items() if not k.startswith("_")}
        base["n_points"] = prep["n_points"]
        base["hue_kind"] = prep["hue_kind"]
        base["regression"] = _clean_for_json(reg) if reg else None
        base["group_stats"] = prep["group_stats"]
        base["x_range"] = [prep["x_min"], prep["x_max"]]
        base["y_range"] = [prep["y_min"], prep["y_max"]]
    elif chart == "line":
        base["error_type"] = prep["error_type"]
        base["replicates"] = prep["replicates"]
        base["series"] = prep["series"]
    elif chart == "corr":
        base["method"] = prep["method"]
        base["columns"] = prep["columns"]
        base["matrix"] = prep["matrix"]
        base["p_matrix"] = prep["pmatrix"]
        base["n_matrix"] = prep["nmatrix"]
        base["pairs"] = prep["pairs"]
        base["n_range"] = [prep["n_min"], prep["n_max"]]
    elif chart == "heatmap":
        base["x_categories"] = prep["x_categories"]
        base["y_categories"] = prep["y_categories"]
        base["matrix"] = prep["matrix"]
        base["agg"] = prep["agg"]
        base["vmin"] = prep["vmin"]
        base["vmax"] = prep["vmax"]
        base["n_empty"] = prep["n_empty"]
    elif chart == "composite":
        base["panels"] = [{"id": p["id"], "title": p.get("title"),
                           "stats": figure_stats(p["fig"], p["prep"])}
                          for p in prep["panels"]]
    return _clean_for_json(base)


def _fmt_p(p):
    if p is None:
        return "NA"
    if p < 0.001:
        return "< 0.001"
    return f"{p:.3g}"


def _p_phrase(p):
    if p is None:
        return "p = NA"
    if p < 0.001:
        return "p < 0.001"
    return f"p = {p:.3g}"


def _fmt_r(r):
    if r is None:
        return "NA"
    return f"{r:.2f}"


def _test_name(method, lang):
    en = {"welch_t": "Welch's t-test", "mann_whitney": "Mann-Whitney U test",
          "anova": "one-way ANOVA", "kruskal_wallis": "Kruskal-Wallis test",
          "mixed": "Welch's t-test or Mann-Whitney U test (selected per pair)"}
    zh = {"welch_t": "Welch t 检验", "mann_whitney": "Mann-Whitney U 检验",
          "anova": "单因素方差分析", "kruskal_wallis": "Kruskal-Wallis 检验",
          "mixed": "Welch t 检验或 Mann-Whitney U 检验（逐对自动选择）"}
    return (zh if lang == "zh" else en).get(method, method)


def _error_name(err, lang):
    en = {"sd": "±1 SD (standard deviation)", "sem": "±1 SEM (standard error of the mean)",
          "ci95": "95% confidence interval (CI)"}
    zh = {"sd": "±1 标准差（SD）", "sem": "±1 标准误（SEM）",
          "ci95": "95% 置信区间（CI）"}
    return (zh if lang == "zh" else en).get(err, "")


def _sig_sentence(sig, lang):
    if not sig:
        return ""
    if sig.get("skipped"):
        if lang == "zh":
            return f"未绘制显著性标注：{sig['skipped']}。"
        return f"Significance annotations were not drawn: {sig['skipped']}."
    if not sig.get("pairs"):
        return ""
    overall = sig.get("overall") or {}
    pm = str(sig.get("pairwise_method", ""))
    pkey = ("mixed" if pm.startswith("mixed")
            else "welch_t" if "welch" in pm else "mann_whitney")
    if lang == "zh":
        txt = (f"组间两两比较使用{_test_name(pkey, 'zh')}（双侧），"
               f"多重比较采用 Holm 校正。")
        if overall.get("p") is not None:
            txt += (f"整体检验（{_test_name(sig.get('overall_test', ''), 'zh')}）"
                    f"{_p_phrase(overall.get('p'))}。")
        txt += ("显著性标注：* p < 0.05，** p < 0.01，*** p < 0.001；"
                f"图中只标注校正后 p < 0.05 的比较（共 {sig.get('n_significant', 0)} 对）。")
        return txt
    txt = (f"Pairwise group comparisons used two-sided {_test_name(pkey, 'en')} "
           "with Holm correction for multiple comparisons. ")
    if overall.get("p") is not None:
        txt += (f"The omnibus test ({_test_name(sig.get('overall_test', ''), 'en')}) "
                f"gave {_p_phrase(overall.get('p'))}. ")
    txt += ("Significance: * p < 0.05, ** p < 0.01, *** p < 0.001; only comparisons with "
            f"adjusted p < 0.05 are annotated ({sig.get('n_significant', 0)} pair(s)).")
    return txt


def _shared_sentences(prep, lang):
    out = []
    n_used = prep.get("n_used")
    n_total = prep.get("n_total")
    n_excl = prep.get("n_excluded") or 0
    if lang == "zh":
        s = f"样本量 n = {n_used}（源表共 {n_total} 行）"
        if n_excl:
            cols = [c for c in (prep.get("missing_by_column") or {})] + [
                k.replace("dropped_nonpositive_", "非正值（") + "）" for k in prep
                if k.startswith("dropped_nonpositive_")]
            if cols:
                s += f"，因缺失或非正值排除 {n_excl} 行（涉及：{', '.join(cols)}）"
            else:
                s += f"，排除 {n_excl} 行（缺失值）"
        s += "。"
        out.append(s)
    else:
        s = f"n = {n_used} observations were used from {n_total} source rows"
        if n_excl:
            cols = [c for c in (prep.get("missing_by_column") or {})] + [
                k.replace("dropped_nonpositive_", "non-positive values in ") for k in prep
                if k.startswith("dropped_nonpositive_")]
            if cols:
                s += (f"; {n_excl} rows were excluded because of missing values or "
                      f"non-positive values ({', '.join(cols)})")
            else:
                s += f"; {n_excl} rows were excluded for missing values"
        s += "."
        out.append(s)
        if prep.get("duplicates"):
            dcount = prep["duplicates"]
            out.append(f"The source table contains {dcount} duplicate "
                       f"{'row' if dcount == 1 else 'rows'}, which were retained "
                       "(no silent de-duplication).")
    return out


def _caption_body(prep, fig, lang):
    """Chart-specific caption body (no figure number, no shared n/source sentence)."""
    chart = prep["chart"]
    zh = lang == "zh"
    parts = []
    if chart == "box":
        x = prep["x_name"]
        y = prep["y_name"]
        groups = [s["x"] for s in prep["series"] if s["hue"] is None] if not prep["hue_name"] else []
        if zh:
            s = f"{prep['y_label']} 按 {x} 分组的分布"
            if prep["hue_name"]:
                s += f"（按 {prep['hue_name']} 分组着色）"
            s += "。箱体表示中位数与四分位距（IQR），须线延伸至 1.5×IQR 以内的最远观测值"
            s += "，散点叠加显示个体观测（水平方向加了抖动以避免遮挡）。" if prep["show_points"] \
                else "，未叠加个体观测。"
        else:
            s = f"Distribution of {prep['y_label']} by {x}"
            if prep["hue_name"]:
                s += f" (grouped by {prep['hue_name']})"
            s += (". Boxes show the median and interquartile range (IQR); whiskers extend to "
                  "the most extreme observations within 1.5 × IQR")
            s += ("; individual observations are overlaid with horizontal jitter."
                  if prep["show_points"] else "; individual observations are not shown.")
        if prep.get("small_n_warning"):
            if zh:
                s += f"注意：{prep['small_n_warning']}（图上直接显示各点）。"
            else:
                s += f" Note: {prep['small_n_warning']}."
        if groups:
            sizes = []
            for st in prep["series"]:
                if st["hue"] is None:
                    sizes.append(f"{st['x']}: n = {st['n']}")
            if zh:
                s += "各组样本量：" + "；".join(sizes) + "。"
            else:
                s += " Group sizes: " + "; ".join(sizes) + "."
        parts.append(s)
    elif chart == "violin":
        x, y = prep["x_name"], prep["y_name"]
        if zh:
            s = (f"{prep['y_label']} 在 {x} 各组间的小提琴图（核密度估计）"
                 + (f"（按 {prep['hue_name']} 分组）" if prep["hue_name"] else "")
                 + "；箱体/须线含义同箱线图")
            s += "，叠加个体观测点。" if prep["show_points"] else "。"
        else:
            s = (f"Violin plots of {prep['y_label']} across {x} groups"
                 + (f" (grouped by {prep['hue_name']})" if prep["hue_name"] else "")
                 + "; violin width shows the kernel density estimate, with a thin box "
                   "summary drawn inside")
            s += " and individual observations overlaid." if prep["show_points"] else "."
        if prep.get("small_n_warning"):
            s += f" Note: {prep['small_n_warning']}."
        parts.append(s)
    elif chart == "strip":
        x, y = prep["x_name"], prep["y_name"]
        if zh:
            s = (f"{prep['y_label']} 在 {x} 各组的个体观测值（条带图，水平抖动仅为显示）"
                 + (f"，按 {prep['hue_name']} 着色" if prep["hue_name"] else "") + "。")
        else:
            s = (f"Individual observations of {prep['y_label']} for each {x} group "
                 "(strip plot; horizontal jitter is visual only"
                 + (f", coloured by {prep['hue_name']}" if prep["hue_name"] else "") + ").")
        parts.append(s)
    elif chart == "bar":
        x, y, agg = prep["x_name"], prep["y_name"], prep["agg"]
        agg_en = {"mean": "mean", "median": "median", "sum": "sum", "count": "count"}[agg]
        agg_zh = {"mean": "均值", "median": "中位数", "sum": "合计", "count": "计数"}[agg]
        if zh:
            s = (f"按 {x} 分组的 {y} {agg_zh}（柱高）" if y else
                 f"按 {x} 分组的计数（柱高）")
            if prep["hue_name"]:
                s += f"，按 {prep['hue_name']} 分组"
            if prep["error_type"] != "none" and any(st["err"] is not None for st in prep["series"]):
                s += f"；误差线为 {_error_name(prep['error_type'], 'zh')}"
            s += "；"
            s += "柱上叠加个体观测点。" if prep["show_points"] else "未叠加个体观测点。"
            if not prep["log_y"]:
                s += "纵轴从 0 起。"
            if prep.get("error_note"):
                s += f"说明：{prep['error_note']}。"
        else:
            s = (f"Bars show the {agg_en} of "
                 f"{prep.get('y_label_value') or prep['y_label']} by {x}"
                 if y else f"Bars show counts by {x}")
            if prep["hue_name"]:
                s += f", grouped by {prep['hue_name']}"
            if prep["error_type"] != "none" and any(st["err"] is not None for st in prep["series"]):
                s += f"; error bars show {_error_name(prep['error_type'], 'en')}"
            s += "."
            if prep["show_points"]:
                s += " Individual observations are overlaid on the bars."
            if not prep["log_y"]:
                s += " The y axis starts at zero."
            else:
                s += " The y axis is on a log10 scale."
            if prep.get("error_note"):
                s += f" Note: {prep['error_note']}."
            if prep.get("point_note"):
                s += f" Note: {prep['point_note']}."
        parts.append(s)
    elif chart == "hist":
        x = prep["x_name"]
        if zh:
            s = (f"{prep['x_label']} 的直方图（{prep['bins']} 个分箱，箱宽 = "
                 f"{fmt_num(prep['bin_width'], 3)}）")
            if prep["hue_name"]:
                s += f"，按 {prep['hue_name']} 分组并以密度归一化（组间可比较形状）"
            s += "；虚线为各组中位数。纵轴为" + ("密度。" if prep["density"] else "频数。")
        else:
            s = (f"Histogram of {prep['x_label']} ({prep['bins']} bins, bin width = "
                 f"{fmt_num(prep['bin_width'], 3)})")
            if prep["hue_name"]:
                s += (f"; distributions are shown as density-normalised step histograms by "
                      f"{prep['hue_name']}")
            s += ". Dashed vertical lines mark group medians. The y axis shows "
            s += "density." if prep["density"] else "frequency."
        if prep.get("log_x_ignored"):
            s += f" Note: {prep['log_x_ignored']}."
        parts.append(s)
    elif chart == "scatter":
        x, y = prep["x_label"], prep["y_label"]
        if zh:
            s = f"{y} 与 {x} 的散点图（共 {prep['n_points']} 个点）"
            if prep["hue_name"]:
                if prep["hue_kind"] == "continuous":
                    s += f"，颜色编码 {prep['hue_name']} 的连续数值"
                else:
                    s += f"，颜色与标记形状同时编码 {prep['hue_name']}"
            s += "。"
            reg = prep.get("regression")
            if reg:
                s += (f"实线为普通最小二乘回归线，阴影为均值响应的 95% 置信带"
                      f"（Pearson r = {_fmt_r(reg['r'])}，{_p_phrase(reg['p'])}，n = {reg['n']}）；"
                      "回归线仅表示线性关联，不代表因果关系。")
            else:
                s += "未绘制回归线（数据点不足或已关闭）。"
        else:
            s = f"Scatter plot of {y} against {x} ({prep['n_points']} points)"
            if prep["hue_name"]:
                if prep["hue_kind"] == "continuous":
                    s += f"; colour encodes {prep['hue_name']} on a continuous scale"
                else:
                    s += f"; colour and marker shape both encode {prep['hue_name']}"
            s += "."
            reg = prep.get("regression")
            if reg:
                s += (f" The solid line is the ordinary least-squares fit and the shaded band "
                      f"is the 95% confidence interval of the mean response "
                      f"(Pearson r = {_fmt_r(reg['r'])}, {_p_phrase(reg['p'])}, "
                      f"n = {reg['n']}); the line describes linear association, not causation.")
            else:
                s += " No regression line is shown."
            if prep.get("group_stats"):
                gs = [f"{g['group']} r = {_fmt_r(g['r'])}" for g in prep["group_stats"]]
                s += " Per-group Pearson r: " + "; ".join(gs) + "."
            if prep.get("log_x"):
                s += " The x axis is on a log10 scale."
            if prep.get("log_y"):
                s += " The y axis is on a log10 scale."
        parts.append(s)
    elif chart == "line":
        x, y = prep["x_label"], prep["y_label"]
        reps = prep.get("replicates")
        if zh:
            s = f"{y} 随 {x} 的变化"
            if prep["hue_name"]:
                s += f"（按 {prep['hue_name']} 分系列）"
            if reps:
                s += "；折线连接各 x 处的均值"
                if prep["error_type"] != "none":
                    s += f"，阴影带为 {_error_name(prep['error_type'], 'zh')}"
                s += "（每个 x 的重复观测数 n 见统计结果）。"
            else:
                s += "；每个 x 只有一个观测值，折线直接连接观测值（未计算误差带）。"
            if prep.get("log_x"):
                s += "横轴为 log10 刻度。"
            if prep.get("log_y"):
                s += "纵轴为 log10 刻度。"
        else:
            s = f"{y} as a function of {x}"
            if prep["hue_name"]:
                s += f" (series split by {prep['hue_name']})"
            if reps:
                s += "; lines connect the mean at each x"
                if prep["error_type"] != "none":
                    s += f" and shaded bands show {_error_name(prep['error_type'], 'en')}"
                s += " (replicates per x are reported in stats/summary.json)."
            else:
                s += ("; each x has a single observation, so observations are connected "
                      "directly without an error band.")
            if prep.get("log_x"):
                s += " The x axis is on a log10 scale."
            if prep.get("log_y"):
                s += " The y axis is on a log10 scale."
        parts.append(s)
    elif chart == "corr":
        cols = prep["columns"]
        if zh:
            s = (f"{len(cols)} 个变量的 {prep['method']} 相关系数热图；每对变量使用成对完整观测"
                 f"（n = {prep['n_min']}–{prep['n_max']}）。色标固定为 -1 到 1（发散色图），"
                 "单元格内标注 r 值" + ("。" if prep["annotate"] else
                                       "；变量数 > 12，单元格数值见 stats/summary.json。"))
        else:
            s = (f"{prep['method'].capitalize()} correlation matrix for {len(cols)} variables; "
                 f"pairwise complete observations were used (n = {prep['n_min']}–{prep['n_max']}). "
                 "The colour scale spans -1 to 1 (diverging) and cells "
                 + ("show r values." if prep["annotate"] else
                    "do not show numbers because the matrix has more than 12 variables; "
                    "all coefficients are listed in stats/summary.json."))
        parts.append(s)
    elif chart == "heatmap":
        if zh:
            s = (f"{prep['x_label']} × {prep['y_label']} 的 {prep['z_label']} 热图"
                 f"；色标范围为 {fmt_num(prep['vmin'], 4)} 到 {fmt_num(prep['vmax'], 4)}"
                 + ("；单元格内标注数值。" if prep["annotate"] else "。"))
            if prep["n_empty"]:
                s += f" 有 {prep['n_empty']} 个单元格无观测值。"
        else:
            s = (f"Heatmap of {prep['z_label']} across {prep['x_label']} × {prep['y_label']}; "
                 f"the colour scale spans {fmt_num(prep['vmin'], 4)} to "
                 f"{fmt_num(prep['vmax'], 4)}"
                 + ("; values are printed in cells." if prep["annotate"] else "."))
            if prep["n_empty"]:
                s += f" {prep['n_empty']} cell(s) had no observations."
        parts.append(s)
    elif chart == "composite":
        subs = []
        for p in prep["panels"]:
            body = _caption_body(p["prep"], p["fig"], lang)
            label = p["id"] if len(p["id"]) <= 3 else p["id"][0]
            subs.append(f"({label}) {body}")
        parts.append(" ".join(subs))
    override = (prep.get("caption_zh_override") if lang == "zh"
                and prep.get("caption_zh_override") else prep.get("caption_override"))
    if override:
        parts = [override]
    if fig.get("_requested_chart") == "pie":
        if zh:
            parts.append("原任务要求饼图；本图改用排序后的柱状图，因为人眼对角度差的判断"
                         "比长度差粗糙约 3 倍，且多分类饼图在灰度/色觉障碍下难以区分。")
        else:
            parts.append("A pie chart was requested but replaced with a sorted bar chart: "
                         "angle judgements are about three times less accurate than length "
                         "judgements, and multi-slice pies are hard to distinguish in "
                         "greyscale or with colour-vision deficiency.")
    sig = prep.get("significance")
    if sig:
        parts.append(_sig_sentence(sig, lang))
    return " ".join(p for p in parts if p)


def build_captions(fig, prep, ctx):
    number = ctx.get("figure_number", 1)
    shared_en = _shared_sentences(prep, "en")
    shared_zh = _shared_sentences(prep, "zh")
    for k in ("duplicates",):
        if prep.get(k) is None and ctx.get(k) is not None:
            prep[k] = ctx[k]
            shared_en = _shared_sentences(prep, "en")
            shared_zh = _shared_sentences(prep, "zh")
    en_body = _caption_body(prep, fig, "en")
    zh_body = _caption_body(prep, fig, "zh")
    en = f"Figure {number}. {en_body}"
    if shared_en:
        en += " " + " ".join(shared_en)
    en += f" Data source: {prep.get('dataset_label', '')}."
    zh = f"图 {number}。{zh_body}"
    if shared_zh:
        zh += " " + "".join(shared_zh)
    zh += f" 数据来源：{prep.get('dataset_label', '')}。"
    return {"en": en, "zh": zh}


# ---------------------------------------------------------------------------
# rendering helpers shared by both backends
# ---------------------------------------------------------------------------

CJK_FONT_CANDIDATES = [
    "Noto Sans CJK SC", "Source Han Sans SC", "Source Han Sans CN", "Microsoft YaHei",
    "SimHei", "PingFang SC", "Heiti SC", "WenQuanYi Zen Hei", "Arial Unicode MS",
    "Noto Sans SC", "SimSun", "Noto Serif CJK SC",
]


def _jitter_offsets(n, amplitude, seed=0):
    return [((i * 0.6180339887498949 + seed * 0.137) % 1.0 - 0.5) * 2.0 * amplitude
            for i in range(n)]


def _hex_to_rgb(color):
    c = color.lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return tuple(int(c[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def _rgb_to_hex(rgb):
    return "#" + "".join(f"{max(0, min(255, int(round(v * 255)))):02X}" for v in rgb)


def _luminance(color):
    r, g, b = _hex_to_rgb(color)
    lin = []
    for v in (r, g, b):
        lin.append(v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _sequential_color(t, palette="viridis"):
    """Interpolate a perception-uniform sequential palette; t in [0, 1]."""
    stops = {
        "viridis": [(0.0, "#440154"), (0.25, "#3B528B"), (0.5, "#21918C"),
                    (0.75, "#5EC962"), (1.0, "#FDE725")],
        "blues": [(0.0, "#F7FBFF"), (0.5, "#6BAED6"), (1.0, "#08306B")],
        "greys": [(0.0, "#FFFFFF"), (1.0, "#000000")],
        "rdbu": [(0.0, "#2166AC"), (0.25, "#67A9CF"), (0.5, "#F7F7F7"),
                 (0.75, "#EF8A62"), (1.0, "#B2182B")],
        "rdbu_r": [(0.0, "#B2182B"), (0.25, "#EF8A62"), (0.5, "#F7F7F7"),
                   (0.75, "#67A9CF"), (1.0, "#2166AC")],
    }[palette]
    t = 0.0 if t is None else max(0.0, min(1.0, float(t)))
    for i in range(len(stops) - 1):
        t0, c0 = stops[i]
        t1, c1 = stops[i + 1]
        if t <= t1:
            u = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
            a = _hex_to_rgb(c0)
            b = _hex_to_rgb(c1)
            return _rgb_to_hex(tuple(a[j] + (b[j] - a[j]) * u for j in range(3)))
    return stops[-1][1]


def _encoding_summary(prep):
    """Summarise categorical colour encoding and greyscale distinguishability."""
    chart = prep.get("chart")
    out = {"categorical": False, "colors": [], "redundant": "none",
           "min_gray_delta": None, "status": "not_applicable", "detail": ""}
    hue = prep.get("hue_name")
    levels = prep.get("hue_levels") or []
    if chart in ("box", "violin", "strip", "bar") and hue:
        # boxlike stores levels; bar also
        levels = prep.get("hue_levels") or [s.get("hue") for s in prep.get("series", [])]
        colors = [PALETTE[i % len(PALETTE)] for i in range(len(levels))]
        out.update({"categorical": True, "colors": colors, "redundant": "hatch + legend",
                    "levels": len(levels)})
    elif chart == "scatter" and hue and prep.get("hue_kind") == "categorical":
        levels = prep.get("hue_levels") or []
        colors = [PALETTE[i % len(PALETTE)] for i in range(len(levels))]
        out.update({"categorical": True, "colors": colors,
                    "redundant": "marker shape + legend", "levels": len(levels)})
    elif chart == "scatter" and hue and prep.get("hue_kind") == "continuous":
        out.update({"categorical": False, "redundant": "colourbar + luminance-ordered scale",
                    "status": "pass",
                    "detail": "continuous sequential colour scale with a labelled colorbar"})
        return out
    elif chart == "line" and hue:
        levels = prep.get("hue_levels") or []
        colors = [PALETTE[i % len(PALETTE)] for i in range(len(levels))]
        out.update({"categorical": True, "colors": colors,
                    "redundant": "line style + marker + legend", "levels": len(levels)})
    elif chart == "hist" and hue:
        levels = prep.get("hue_levels") or []
        colors = [PALETTE[i % len(PALETTE)] for i in range(len(levels))]
        out.update({"categorical": True, "colors": colors,
                    "redundant": "line style + legend", "levels": len(levels)})
    elif chart == "corr":
        out.update({"categorical": False, "redundant": "numeric annotations",
                    "status": "pass",
                    "detail": "diverging colour scale fixed to [-1, 1]; sign also readable "
                              "from the numbers in cells when <= 12 variables"})
        return out
    elif chart == "heatmap":
        out.update({"categorical": False, "redundant": "colorbar + annotations",
                    "status": "pass",
                    "detail": "perceptually uniform sequential colour scale with labeled colorbar"})
        return out
    else:
        return out
    colors = out["colors"]
    if len(colors) >= 2:
        deltas = []
        for i in range(len(colors)):
            for j in range(i + 1, len(colors)):
                deltas.append(abs(_luminance(colors[i]) - _luminance(colors[j])))
        out["min_gray_delta"] = round(min(deltas), 3)
        if min(deltas) >= 0.10:
            out["status"] = "pass"
            out["detail"] = (f"minimum greyscale luminance difference = {min(deltas):.3f} "
                             "plus redundant encoding")
        elif out["redundant"] != "none":
            out["status"] = "pass"
            out["detail"] = (f"colour-only greyscale difference is small "
                             f"({min(deltas):.3f}) but {out['redundant']} keeps groups "
                             "distinguishable")
        else:
            out["status"] = "warn"
            out["detail"] = f"colour-only greyscale difference is small ({min(deltas):.3f})"
    elif len(colors) == 1:
        out["status"] = "pass"
        out["detail"] = "single colour; categories are distinguished by position"
    return out


def _compute_brackets(prep):
    sig = prep.get("significance") or {}
    drawn = sig.get("drawn") or []
    cats = prep.get("categories") or []
    idx = {c: i for i, c in enumerate(cats)}
    items = []
    for p in drawn:
        if p.get("a") in idx and p.get("b") in idx:
            items.append({"i": idx[p["a"]], "j": idx[p["b"]],
                          "stars": p.get("stars", "*"), "p_adj": p.get("p_adj")})
    items.sort(key=lambda d: (d["j"] - d["i"], d["i"]))
    placed = []
    for it in items:
        level = 0
        for pl in placed:
            if not (it["j"] < pl["i"] or it["i"] > pl["j"]):
                level = max(level, pl["level"] + 1)
        it["level"] = level
        placed.append(it)
    return placed


def _compute_y_axis(prep):
    chart = prep["chart"]
    log = bool(prep.get("log_y"))
    brackets = _compute_brackets(prep) if chart in ("box", "violin", "strip", "bar") else []
    levels = max([b["level"] for b in brackets], default=-1) + 1
    baseline = 0.0
    if chart in ("box", "violin", "strip"):
        vals = [v for s in prep["series"] for v in s["values"]]
        data_lo, data_hi = min(vals), max(vals)
    elif chart == "bar":
        lows, highs = [], []
        for s in prep["series"]:
            e = s["err"] or 0.0
            lows.append(s["estimate"] - e)
            highs.append(s["estimate"] + e)
        data_lo, data_hi = min(lows), max(highs)
        if not log:
            data_lo = min(0.0, data_lo)
            data_hi = max(0.0, data_hi)
    elif chart == "hist":
        hs = [h for s in prep["series"] for h in s["heights"] if h is not None]
        data_lo, data_hi = 0.0, max(hs) if hs else 1.0
    elif chart == "scatter":
        data_lo, data_hi = prep["y_min"], prep["y_max"]
    elif chart == "line":
        pts = [p for s in prep["series"] for p in s["points"]]
        lows = [p["mean"] - (p["err"] or 0.0) for p in pts]
        highs = [p["mean"] + (p["err"] or 0.0) for p in pts]
        if log:
            lows = [max(v, p["mean"] / 2.0) for v, p in zip(lows, pts)]
        data_lo, data_hi = min(lows), max(highs)
    else:
        data_lo, data_hi = 0.0, 1.0
    if log:
        tiny = 1e-300
        if data_lo <= 0:
            positive = []
            if chart in ("box", "violin", "strip"):
                positive = [v for s in prep["series"] for v in s["values"] if v > 0]
            elif chart == "bar":
                positive = [s["estimate"] for s in prep["series"] if s["estimate"] > 0]
            elif chart == "hist":
                positive = [h for s in prep["series"] for h in s["heights"] if h > 0]
            elif chart == "scatter":
                positive = [p["y"] for p in prep["points"] if p["y"] > 0]
            elif chart == "line":
                positive = [p["mean"] for s in prep["series"] for p in s["points"]
                            if p["mean"] > 0]
            data_lo = min(positive) if positive else 1.0
        data_lo = max(data_lo, tiny)
        data_hi = max(data_hi, data_lo * 1.1)
        lo = data_lo / 1.15
        baseline = lo
        ymap = None
        for b in brackets:
            b["y"] = data_hi * (1.15 ** (0.9 + 0.6 * b["level"]))
        if levels:
            hi = max(data_hi * 1.12,
                     data_hi * (1.15 ** (0.9 + 0.6 * (levels - 1) + 1.0)))
        else:
            hi = data_hi * 1.12
        hi = max(hi, max([b["y"] for b in brackets], default=hi) * 1.05)
    else:
        span = data_hi - data_lo
        if span <= 0:
            span = abs(data_hi) * 0.2 if data_hi != 0 else 1.0
        lo = data_lo - 0.05 * span
        hi = data_hi + 0.05 * span
        for b in brackets:
            b["y"] = data_hi + span * (0.04 + 0.09 * b["level"])
        if levels:
            hi = max(hi, data_hi + span * (0.04 + 0.09 * (levels - 1) + 0.09))
        baseline = 0.0 if (lo <= 0 <= hi) else lo
    return {"lo": lo, "hi": hi, "log": log, "baseline": baseline,
            "brackets": brackets, "levels": levels,
            "data_lo": data_lo, "data_hi": data_hi}


def _compute_x_axis(prep):
    chart = prep["chart"]
    log = bool(prep.get("log_x")) and chart in ("scatter", "line")
    if chart == "scatter":
        lo, hi = prep["x_min"], prep["x_max"]
    elif chart == "line":
        lo, hi = prep["x_min"], prep["x_max"]
    else:
        return {"lo": None, "hi": None, "log": False}
    if log:
        positive = []
        if chart == "scatter":
            positive = [p["x"] for p in prep["points"] if p["x"] > 0]
        else:
            positive = [p["x"] for s in prep["series"] for p in s["points"] if p["x"] > 0]
        lo = min(positive) if positive else 1.0
        hi = max(positive) if positive else lo * 10
        lo = max(lo, 1e-300) / 1.15
        hi = max(hi, lo * 1.1) * 1.15
    else:
        span = hi - lo
        if span <= 0:
            span = abs(hi) * 0.2 if hi != 0 else 1.0
        lo -= 0.05 * span
        hi += 0.05 * span
    return {"lo": lo, "hi": hi, "log": log}


def _truncate_display(name, max_chars):
    s = str(name)
    if len(s) <= max_chars:
        return s
    return s[:max_chars - 1] + "…"


def _display_label(name, max_chars=14):
    """Wrap a long variable name at underscores/spaces for tick labels."""
    s = str(name)
    if len(s) <= max_chars:
        return s
    parts = [p for p in re.split(r"[_\s]+", s) if p]
    if len(parts) > 1:
        lines, cur = [], ""
        for p in parts:
            cand = (cur + "_" + p) if cur else p
            if cur and len(cand) > max_chars:
                lines.append(cur)
                cur = p
            else:
                cur = cand
        if cur:
            lines.append(cur)
        if len(lines) <= 4 and all(len(l) <= max_chars + 4 for l in lines):
            return "\n".join(lines)
    if len(s) <= max_chars + 3:
        return s
    return s[:max_chars - 1] + "…"


def _label_metrics(labels, font_size):
    maxw, maxlines = 0.0, 1
    for lab in labels:
        lines = str(lab).split("\n")
        maxlines = max(maxlines, len(lines))
        for ln in lines:
            maxw = max(maxw, text_width_pt(ln, font_size))
    return maxw, maxlines


def _calc_x_rotation(labels, plot_width_pt, font_size):
    labels = [str(l) for l in labels if str(l)]
    if not labels:
        return 0
    W, nlines = _label_metrics(labels, font_size)
    H = nlines * font_size * 1.3
    slot = plot_width_pt / max(1, len(labels))
    for rot in (0, 30, 45, 60, 90):
        rad = math.radians(rot)
        ext = W * math.cos(rad) + H * math.sin(rad)
        if ext <= slot * 0.98:
            return rot
    return 90


def _x_rotation(categories, plot_width_pt, font_size):
    return _calc_x_rotation(categories, plot_width_pt, font_size)


def _style_for(width):
    single = width != "double"
    return {
        "width": width,
        "tick": 7.0 if single else 8.0,
        "label": 8.0 if single else 9.0,
        "title": 9.0 if single else 10.0,
        "annot": 6.5 if single else 7.5,
        "legend": 7.0 if single else 8.0,
        "spine": 0.6 if single else 0.7,
        "point": 10.0 if single else 12.0,
        "figsize": (WIDTH_INCHES["single"] if single else WIDTH_INCHES["double"],
                    DEFAULT_HEIGHT["single"] if single else DEFAULT_HEIGHT["double"]),
    }


def _prep_has_cjk(obj):
    if isinstance(obj, str):
        return contains_cjk(obj)
    if isinstance(obj, dict):
        return any(_prep_has_cjk(v) for k, v in obj.items()
                   if not str(k).startswith("_") and k not in ("source_file",))
    if isinstance(obj, (list, tuple)):
        return any(_prep_has_cjk(v) for v in obj)
    return False


# ---------------------------------------------------------------------------
# environment probing
# ---------------------------------------------------------------------------


def probe_environment():
    env = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "executable": sys.executable,
        "modules": {},
        "tools": {},
        "cjk_fonts": {"matplotlib": [], "fc_list": []},
        "recommended_renderer": "svg",
    }
    for mod in ("matplotlib", "numpy", "pandas", "scipy", "PIL", "openpyxl"):
        try:
            m = __import__(mod)
            env["modules"][mod] = getattr(m, "__version__", "present")
        except Exception:
            env["modules"][mod] = None
    for tool in ("fc-list", "pdftoppm", "libreoffice", "soffice"):
        env["tools"][tool] = shutil.which(tool)
    if env["modules"].get("matplotlib"):
        try:
            from matplotlib import font_manager
            names = {f.name for f in font_manager.fontManager.ttflist}
            env["cjk_fonts"]["matplotlib"] = [c for c in CJK_FONT_CANDIDATES if c in names]
        except Exception as exc:
            env["cjk_fonts"]["matplotlib_error"] = str(exc)
    if env["tools"].get("fc-list"):
        try:
            out = subprocess.run(["fc-list", ":lang=zh", "family"],
                                 capture_output=True, text=True, timeout=10,
                                 encoding="utf-8", errors="replace")
            fams = []
            for line in (out.stdout or "").splitlines():
                for part in line.split(","):
                    part = part.strip()
                    if part and part not in fams:
                        fams.append(part)
            env["cjk_fonts"]["fc_list"] = fams[:20]
        except Exception:
            pass
    if env["modules"].get("matplotlib") and env["cjk_fonts"]["matplotlib"]:
        env["recommended_renderer"] = "matplotlib"
    elif env["modules"].get("matplotlib"):
        env["recommended_renderer"] = "matplotlib (SVG fallback will be used for CJK labels)"
    else:
        env["recommended_renderer"] = "svg"
    return env


def _choose_cjk_font(env=None):
    env = env or probe_environment()
    fonts = env["cjk_fonts"].get("matplotlib") or []
    return fonts[0] if fonts else None


# ---------------------------------------------------------------------------
# matplotlib renderer
# ---------------------------------------------------------------------------


def _import_matplotlib():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.patches import Patch, Rectangle
    from matplotlib.lines import Line2D
    import matplotlib.dates as mdates
    return {"matplotlib": matplotlib, "plt": plt, "font_manager": font_manager,
            "Patch": Patch, "Rectangle": Rectangle, "Line2D": Line2D,
            "mdates": mdates}


def _mpl_configure(plt, style, font_name, env):
    rc = plt.rcParams
    rc["font.family"] = "sans-serif"
    fams = []
    if font_name:
        fams.append(font_name)
    fams += ["Arial", "Helvetica", "DejaVu Sans"]
    rc["font.sans-serif"] = fams
    rc["font.size"] = style["tick"]
    rc["axes.labelsize"] = style["label"]
    rc["axes.titlesize"] = style["title"]
    rc["xtick.labelsize"] = style["tick"]
    rc["ytick.labelsize"] = style["tick"]
    rc["legend.fontsize"] = style["legend"]
    rc["axes.linewidth"] = style["spine"]
    rc["xtick.major.width"] = style["spine"]
    rc["ytick.major.width"] = style["spine"]
    rc["xtick.major.size"] = 2.5
    rc["ytick.major.size"] = 2.5
    rc["xtick.minor.size"] = 1.5
    rc["ytick.minor.size"] = 1.5
    rc["lines.linewidth"] = 1.0
    rc["lines.markersize"] = 3.2
    rc["axes.unicode_minus"] = False
    rc["pdf.fonttype"] = 42
    rc["ps.fonttype"] = 42
    rc["svg.fonttype"] = "none"
    rc["figure.dpi"] = 150
    rc["savefig.dpi"] = 300
    rc["axes.spines.top"] = False
    rc["axes.spines.right"] = False
    rc["axes.edgecolor"] = "#333333"
    rc["axes.labelcolor"] = "#111111"
    rc["text.color"] = "#111111"
    rc["xtick.color"] = "#111111"
    rc["ytick.color"] = "#111111"


def _mpl_set_cat_axis(ax, prep, style, rotation):
    cats = prep["categories"]
    if prep.get("x_name") is None or (len(cats) == 1 and cats[0] == ""):
        ax.set_xticks([0])
        ax.set_xticklabels([""])
        ax.set_xlabel("")
        return
    ax.set_xticks(list(range(len(cats))))
    ax.set_xticklabels([str(c) for c in cats])
    ax.set_xlabel(prep["x_label"], fontsize=style["label"])
    if rotation:
        for t in ax.get_xticklabels():
            t.set_rotation(rotation)
            t.set_ha("right")
            t.set_rotation_mode("anchor")
    ax.set_xlim(-0.6, len(cats) - 0.4)


def _mpl_legend_above(ax, handles, style, title, has_title):
    if not handles:
        if title:
            ax.set_title(title, fontsize=style["title"], pad=4)
        return
    ncol = min(len(handles), 4 if style["width"] != "double" else 6)
    leg = ax.legend(handles=handles, loc="lower center",
                    bbox_to_anchor=(0.5, 1.0), ncol=ncol, frameon=False,
                    fontsize=style["legend"], handlelength=1.5,
                    columnspacing=1.1, borderaxespad=0.1)
    rows = int(math.ceil(len(handles) / float(ncol)))
    if title:
        ax.set_title(title, fontsize=style["title"],
                     pad=4 + rows * (style["legend"] * 1.5) + 2)
    return leg


def _mpl_draw_panel(mfig, ax, prep, fig_spec, style, title=None, env=None,
                    panel_frac=1.0):
    """Draw one panel on ax. Returns dict with meta (rotation, legend entries)."""
    chart = prep["chart"]
    handles = []
    rotation = 0
    width_in = style["figsize"][0]
    plot_width_pt = (width_in * panel_frac * 72.0 *
                     (0.72 if style["width"] != "double" else 0.82))
    # scipy-free helpers for Matplotlib objects
    from matplotlib.patches import Patch, Rectangle
    from matplotlib.lines import Line2D
    palette = PALETTE
    meta = {"rotation": 0, "legend_entries": 0, "xscale": "linear", "yscale": "linear"}

    if chart in ("box", "violin", "strip"):
        cats = prep["categories"]
        C = len(cats)
        hue_levels = prep["hue_levels"]
        H = len(hue_levels) if prep["hue_name"] else 1
        w_each = 0.8 / H
        rotation = _x_rotation(cats, plot_width_pt, style["tick"])
        for s in prep["series"]:
            hi = s["hue_index"]
            pos = s["x_index"] + ((hi - (H - 1) / 2.0) * w_each if H > 1 else 0.0)
            color = palette[hi % len(palette)] if prep["hue_name"] else palette[0]
            hatch = HATCHES[hi % len(HATCHES)] if prep["hue_name"] else ""
            if chart == "box":
                ax.boxplot(s["values"], positions=[pos], widths=w_each * 0.88,
                           patch_artist=True, showfliers=not prep["show_points"],
                           manage_ticks=False, zorder=2,
                           medianprops=dict(color="#111111", linewidth=0.9),
                           whiskerprops=dict(color="#333333", linewidth=0.7),
                           capprops=dict(color="#333333", linewidth=0.7),
                           boxprops=dict(facecolor=color, edgecolor="#222222",
                                         linewidth=0.7, hatch=hatch, alpha=0.85),
                           flierprops=dict(marker="o", markersize=2.2,
                                           markerfacecolor="none",
                                           markeredgecolor="#555555", alpha=0.6))
            elif chart == "violin":
                vp = ax.violinplot(s["values"], positions=[pos],
                                   widths=w_each * 0.85, showmeans=False,
                                   showmedians=False, showextrema=False, points=80)
                for body in vp["bodies"]:
                    body.set_facecolor(color)
                    body.set_edgecolor("#222222")
                    body.set_alpha(0.55)
                    body.set_linewidth(0.6)
                st = s["box"]
                ax.plot([pos, pos], [st["whislo"], st["whishi"]], color="#333333",
                        linewidth=0.6, zorder=3)
                ax.add_patch(Rectangle((pos - w_each * 0.07, st["q1"]),
                                       w_each * 0.14, max(st["q3"] - st["q1"], 1e-12),
                                       facecolor="white", edgecolor="#222222",
                                       linewidth=0.6, zorder=4))
                ax.plot([pos - w_each * 0.07, pos + w_each * 0.07],
                        [st["median"], st["median"]], color="#111111",
                        linewidth=0.9, zorder=5)
            if prep["show_points"]:
                amp = prep["jitter"] if H == 1 else w_each * 0.32
                offs = _jitter_offsets(len(s["values"]), amp,
                                       seed=hi * 31 + s["x_index"] * 17)
                ax.scatter([pos + o for o in offs], s["values"],
                           s=style["point"] * (0.75 if chart == "box" else 1.0),
                           marker=MARKERS[hi % len(MARKERS)] if prep["hue_name"] else "o",
                           color=color,
                           alpha=0.75 if chart == "strip" else 0.42,
                           linewidths=0, zorder=1 if chart == "box" else 5)
        _mpl_set_cat_axis(ax, prep, style, rotation)
        ax.set_ylabel(prep["y_label"], fontsize=style["label"])
        y = _compute_y_axis(prep)
        if y["log"]:
            ax.set_yscale("log")
            meta["yscale"] = "log10"
        ax.set_ylim(y["lo"], y["hi"])
        if prep["hue_name"]:
            for hi, hv in enumerate(prep["hue_levels"]):
                handles.append(Patch(facecolor=palette[hi % len(palette)],
                                     edgecolor="#222222",
                                     hatch=HATCHES[hi % len(HATCHES)], label=str(hv)))
        for b in y["brackets"]:
            x1, x2 = b["i"], b["j"]
            yy = b["y"]
            span = (y["hi"] - y["lo"]) if not y["log"] else (y["hi"])
            off = span * 0.015
            ax.plot([x1, x1, x2, x2], [yy - off, yy, yy, yy - off],
                    color="#222222", linewidth=0.6, zorder=6)
            ax.text((x1 + x2) / 2.0, yy, b["stars"], ha="center", va="bottom",
                    fontsize=style["annot"], zorder=6)
    elif chart == "bar":
        cats = prep["categories"]
        C = len(cats)
        hue_levels = prep["hue_levels"]
        H = len(hue_levels) if prep["hue_name"] else 1
        w_each = 0.8 / H
        rotation = _x_rotation(cats, plot_width_pt, style["tick"])
        y = _compute_y_axis(prep)
        baseline = y["baseline"] if y["log"] else 0.0
        if y["log"]:
            ax.set_yscale("log")
            meta["yscale"] = "log10"
        for s in prep["series"]:
            hi = s["hue_index"]
            pos = s["x_index"] + ((hi - (H - 1) / 2.0) * w_each if H > 1 else 0.0)
            color = palette[hi % len(palette)] if prep["hue_name"] else palette[0]
            hatch = HATCHES[hi % len(HATCHES)] if prep["hue_name"] else ""
            est = s["estimate"]
            height = est - baseline if y["log"] else est
            ax.bar(pos, height, bottom=baseline if y["log"] else 0.0,
                   width=w_each * 0.86, color=color, edgecolor="#222222",
                   linewidth=0.6, hatch=hatch, alpha=0.85, zorder=2)
            if s["err"] is not None and s["err"] > 0:
                err = s["err"]
                lower = err
                if y["log"]:
                    lower = max(0.0, min(err, est - y["lo"] * 0.999))
                ax.errorbar(pos, est, yerr=[[lower], [err]], fmt="none",
                            ecolor="#333333", elinewidth=0.7, capsize=2.0, zorder=3)
            if prep.get("annotate_values"):
                if y["log"]:
                    txt_y = (est + (s["err"] or 0.0)) * 1.08
                    va = "bottom"
                elif est < 0:
                    txt_y = est - (s["err"] or 0.0) - (y["hi"] - y["lo"]) * 0.012
                    va = "top"
                else:
                    txt_y = est + (s["err"] or 0.0) + (y["hi"] - y["lo"]) * 0.012
                    va = "bottom"
                ax.text(pos, txt_y, fmt_num(est, 3), ha="center", va=va,
                        fontsize=style["annot"], zorder=6)
            if prep["show_points"]:
                amp = (w_each * 0.32) if H > 1 else 0.22
                offs = _jitter_offsets(len(s["values"]), amp,
                                       seed=hi * 31 + s["x_index"] * 17)
                ax.scatter([pos + o for o in offs], s["values"],
                           s=style["point"] * 0.8,
                           marker=MARKERS[hi % len(MARKERS)] if prep["hue_name"] else "o",
                           color="#333333" if not prep["hue_name"] else color,
                           alpha=0.55, linewidths=0, zorder=5)
        _mpl_set_cat_axis(ax, prep, style, rotation)
        ax.set_ylabel(prep["y_label"], fontsize=style["label"])
        ax.set_ylim(y["lo"], y["hi"])
        if prep["hue_name"]:
            for hi, hv in enumerate(prep["hue_levels"]):
                handles.append(Patch(facecolor=palette[hi % len(palette)],
                                     edgecolor="#222222",
                                     hatch=HATCHES[hi % len(HATCHES)], label=str(hv)))
        for b in y["brackets"]:
            x1, x2 = b["i"], b["j"]
            yy = b["y"]
            span = y["hi"] - y["lo"]
            off = span * 0.015
            ax.plot([x1, x1, x2, x2], [yy - off, yy, yy, yy - off],
                    color="#222222", linewidth=0.6, zorder=6)
            ax.text((x1 + x2) / 2.0, yy, b["stars"], ha="center", va="bottom",
                    fontsize=style["annot"], zorder=6)
    elif chart == "hist":
        edges = prep["edges"]
        y = _compute_y_axis(prep)
        if y["log"]:
            ax.set_yscale("log")
            meta["yscale"] = "log10"
        H = len(prep["series"])
        for idx, s in enumerate(prep["series"]):
            color = palette[idx % len(palette)] if prep["hue_name"] else palette[0]
            if prep["hue_name"]:
                ls = LINE_STYLES[idx % len(LINE_STYLES)]
                ax.stairs(s["heights"], edges, color=color, linewidth=1.15,
                          linestyle=ls, label=str(s["hue"]), zorder=3)
                handles.append(Line2D([0], [0], color=color, linestyle=ls,
                                      linewidth=1.15, label=str(s["hue"])))
                ax.axvline(s["median"], color=color, linestyle=":",
                           linewidth=0.7, alpha=0.8, zorder=2)
            else:
                counts = s["heights"]
                widths = [edges[i + 1] - edges[i] for i in range(len(edges) - 1)]
                if y["log"]:
                    heights = [max(h - y["baseline"], 0.0) if h > 0 else 0.0
                               for h in counts]
                    ax.bar([edges[i] for i in range(len(edges) - 1)], heights,
                           width=widths, align="edge", color=color, edgecolor="white",
                           linewidth=0.4, alpha=0.85, zorder=2,
                           bottom=y["baseline"])
                else:
                    ax.bar([edges[i] for i in range(len(edges) - 1)], counts,
                           width=widths, align="edge", color=color, edgecolor="white",
                           linewidth=0.4, alpha=0.85, zorder=2)
                ax.axvline(s["median"], color="#222222", linestyle=":",
                           linewidth=0.8, zorder=4)
        ax.set_xlim(edges[0], edges[-1])
        ax.set_ylim(y["lo"], y["hi"])
        ax.set_xlabel(prep["x_label"], fontsize=style["label"])
        ax.set_ylabel(prep["y_label"], fontsize=style["label"])
    elif chart == "scatter":
        xa = _compute_x_axis(prep)
        ya = _compute_y_axis(prep)
        if xa["log"]:
            ax.set_xscale("log")
            meta["xscale"] = "log10"
        if ya["log"]:
            ax.set_yscale("log")
            meta["yscale"] = "log10"
        pts = prep["points"]
        if prep["hue_name"] and prep["hue_kind"] == "categorical":
            for hi, hv in enumerate(prep["hue_levels"]):
                sub = [p for p in pts if p.get("cat") == hv]
                if not sub:
                    continue
                color = palette[hi % len(palette)]
                marker = MARKERS[hi % len(MARKERS)]
                ax.scatter([p["x"] for p in sub], [p["y"] for p in sub],
                           s=style["point"], color=color, marker=marker,
                           alpha=prep["alpha"], linewidths=0, label=str(hv), zorder=3)
                handles.append(Line2D([0], [0], marker=marker, linestyle="",
                                      markerfacecolor=color, markeredgecolor=color,
                                      markersize=4.2, label=str(hv)))
        elif prep["hue_name"] and prep["hue_kind"] == "continuous":
            hv = [p["hue"] for p in pts]
            vmin, vmax = min(hv), max(hv)
            sc = ax.scatter([p["x"] for p in pts], [p["y"] for p in pts],
                            c=hv, cmap="viridis", vmin=vmin,
                            vmax=vmax if vmax > vmin else vmin + 1,
                            s=style["point"], alpha=prep["alpha"],
                            linewidths=0, zorder=3)
            cb = mfig.colorbar(sc, ax=ax, fraction=0.046, pad=0.04)
            unit = _unit_for(fig_spec.get("units") or {}, prep["hue_name"]) or ""
            cb.set_label(f"{prep['hue_name']}" + (f" ({unit})" if unit else ""),
                         fontsize=style["label"])
            cb.ax.tick_params(labelsize=style["tick"], width=style["spine"], length=2)
        else:
            ax.scatter([p["x"] for p in pts], [p["y"] for p in pts],
                       s=style["point"], color=palette[0], alpha=prep["alpha"],
                       linewidths=0, zorder=3)
        reg = prep.get("regression")
        if reg and reg["n"] >= 3:
            nline = 80
            x0, x1 = reg["x_min"], reg["x_max"]
            if xa["log"]:
                x0 = max(x0, xa["lo"])
                x1 = max(x1, x0 * 1.0001)
            xs = [x0 + (x1 - x0) * i / (nline - 1) for i in range(nline)]
            ys = [reg["_y_hat"](x) for x in xs]
            ax.plot(xs, ys, color="#222222", linewidth=1.1, zorder=4)
            if reg["t_crit"] is not None and not math.isnan(reg["t_crit"]):
                lo_band, hi_band = [], []
                for x in xs:
                    se = reg["_se_line"](x)
                    lo_band.append(reg["_y_hat"](x) - reg["t_crit"] * se)
                    hi_band.append(reg["_y_hat"](x) + reg["t_crit"] * se)
                if ya["log"]:
                    floor = max(ya["lo"], 1e-300)
                    lo_band = [max(v, floor) for v in lo_band]
                ax.fill_between(xs, lo_band, hi_band, color="#555555", alpha=0.16,
                                linewidth=0, zorder=2)
        if prep.get("annotate_r") and reg:
            ax.text(0.03, 0.96,
                    f"r = {_fmt_r(reg['r'])}, {_p_phrase(reg['p'])}, n = {reg['n']}",
                    transform=ax.transAxes, ha="left", va="top",
                    fontsize=style["annot"], zorder=7,
                    bbox=dict(facecolor="white", edgecolor="none", alpha=0.75, pad=1.0))
        ax.set_xlim(xa["lo"], xa["hi"])
        ax.set_ylim(ya["lo"], ya["hi"])
        ax.set_xlabel(prep["x_label"], fontsize=style["label"])
        ax.set_ylabel(prep["y_label"], fontsize=style["label"])
    elif chart == "line":
        xa = _compute_x_axis(prep)
        ya = _compute_y_axis(prep)
        if xa["log"]:
            ax.set_xscale("log")
            meta["xscale"] = "log10"
        if ya["log"]:
            ax.set_yscale("log")
            meta["yscale"] = "log10"
        for idx, s in enumerate(prep["series"]):
            color = palette[idx % len(palette)] if prep["hue_name"] else palette[0]
            ls = LINE_STYLES[idx % len(LINE_STYLES)] if prep["hue_name"] else "-"
            marker = MARKERS[idx % len(MARKERS)] if prep["hue_name"] else "o"
            if prep.get("x_is_time"):
                xs = [_dt.datetime(1970, 1, 1) + _dt.timedelta(days=float(p["x"]))
                      for p in s["points"]]
            else:
                xs = [p["x"] for p in s["points"]]
            ys = [p["mean"] for p in s["points"]]
            ax.plot(xs, ys, color=color, linestyle=ls, marker=marker,
                    markersize=3.2, linewidth=1.1, label=str(s["hue"]) if prep["hue_name"] else None,
                    zorder=3)
            if prep["hue_name"]:
                handles.append(Line2D([0], [0], color=color, linestyle=ls,
                                      marker=marker, markersize=4, linewidth=1.1,
                                      label=str(s["hue"])))
            if prep["error_type"] != "none" and any(p["err"] is not None for p in s["points"]):
                lo_band, hi_band = [], []
                for p in s["points"]:
                    e = p["err"] or 0.0
                    lo_v, hi_v = p["mean"] - e, p["mean"] + e
                    if ya["log"]:
                        lo_v = max(lo_v, p["mean"] / 2.0)
                    lo_band.append(lo_v)
                    hi_band.append(hi_v)
                ax.fill_between(xs, lo_band, hi_band, color=color, alpha=0.17,
                                linewidth=0, zorder=2)
        if prep.get("x_is_time"):
            try:
                loc = mdates.AutoDateLocator(minticks=3, maxticks=5)
                ax.xaxis.set_major_locator(loc)
                ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d"))
                for t in ax.get_xticklabels():
                    t.set_rotation(30)
                    t.set_ha("right")
                    t.set_rotation_mode("anchor")
                ax.tick_params(axis="x", labelrotation=30)
            except Exception:
                pass
        ax.set_xlim(xa["lo"], xa["hi"])
        ax.set_ylim(ya["lo"], ya["hi"])
        ax.set_xlabel(prep["x_label"], fontsize=style["label"])
        ax.set_ylabel(prep["y_label"], fontsize=style["label"])
    elif chart == "corr":
        cols = prep["columns"]
        matrix = [[float("nan") if v is None else v for v in row]
                  for row in prep["matrix"]]
        im = ax.imshow(matrix, cmap="RdBu_r", vmin=-1, vmax=1, aspect="auto",
                       interpolation="nearest")
        k = len(cols)
        annotate = prep["annotate"] and k <= 12
        if annotate:
            for i in range(k):
                for j in range(k):
                    v = prep["matrix"][i][j]
                    if v is None:
                        continue
                    ax.text(j, i, f"{v:.2f}", ha="center", va="center",
                            fontsize=style["annot"] if k <= 8 else style["annot"] * 0.9,
                            color="white" if abs(v) > 0.55 else "#111111")
        ax.set_xticks(list(range(k)))
        ax.set_yticks(list(range(k)))
        display_cols = [_display_label(c, 22) for c in cols]
        ax.set_xticklabels(display_cols)
        ax.set_yticklabels(cols)
        rot = _calc_x_rotation(display_cols, plot_width_pt, style["tick"])
        if rot:
            for t in ax.get_xticklabels():
                t.set_rotation(rot)
                t.set_ha("right")
                t.set_rotation_mode("anchor")
        ax.tick_params(length=0)
        cb = mfig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
        cb.set_label("Pearson r" if prep["method"] == "pearson" else "Spearman rho",
                     fontsize=style["label"])
        cb.ax.tick_params(labelsize=style["tick"], width=style["spine"], length=2)
        ax.set_xlabel("")
        ax.set_ylabel("")
        if prep["method"] != "pearson":
            meta["method"] = prep["method"]
    elif chart == "heatmap":
        matrix = [[float("nan") if v is None else v for v in row]
                  for row in prep["matrix"]]
        from matplotlib import colormaps
        cmap = colormaps["viridis"].copy()
        cmap.set_bad("#E6E6E6")
        vmin, vmax = prep["vmin"], prep["vmax"]
        if vmin == vmax:
            vmax = vmin + 1e-9
        im = ax.imshow(matrix, cmap=cmap, vmin=vmin, vmax=vmax, aspect="auto",
                       interpolation="nearest")
        nx, ny = len(prep["x_categories"]), len(prep["y_categories"])
        if prep["annotate"]:
            for i in range(ny):
                for j in range(nx):
                    v = prep["matrix"][i][j]
                    if v is None:
                        continue
                    frac = (v - vmin) / (vmax - vmin) if vmax > vmin else 0.5
                    ax.text(j, i, fmt_num(v, 3), ha="center", va="center",
                            fontsize=style["annot"],
                            color="white" if frac > 0.6 else "#111111")
        ax.set_xticks(list(range(nx)))
        ax.set_yticks(list(range(ny)))
        display_x = [_display_label(c, 22) for c in prep["x_categories"]]
        ax.set_xticklabels(display_x)
        ax.set_yticklabels(prep["y_categories"])
        rot = _calc_x_rotation(display_x, plot_width_pt, style["tick"])
        if rot:
            for t in ax.get_xticklabels():
                t.set_rotation(rot)
                t.set_ha("right")
                t.set_rotation_mode("anchor")
        ax.tick_params(length=0)
        cb = mfig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
        cb.set_label(prep["z_label"], fontsize=style["label"])
        cb.ax.tick_params(labelsize=style["tick"], width=style["spine"], length=2)
        ax.set_xlabel(prep["x_label"], fontsize=style["label"])
        ax.set_ylabel(prep["y_label"], fontsize=style["label"])
    else:
        raise SpecError(f"matplotlib renderer cannot draw chart '{chart}'")

    if chart not in ("corr", "heatmap"):
        ax.grid(axis="y", color="#DDDDDD", linewidth=0.4, zorder=0)
        ax.set_axisbelow(True)
    if chart not in ("corr", "heatmap", "box", "violin", "strip", "bar"):
        try:
            ax.locator_params(axis="y", nbins=5)
            if not (chart == "line" and prep.get("x_is_time")):
                ax.locator_params(axis="x", nbins=5)
        except Exception:
            pass
    elif chart in ("box", "violin", "strip", "bar"):
        try:
            ax.locator_params(axis="y", nbins=5)
        except Exception:
            pass
    if chart == "line" and prep.get("x_is_time"):
        ax.tick_params(axis="x", labelrotation=30)
        for t in ax.get_xticklabels():
            t.set_rotation(30)
            t.set_ha("right")
            t.set_rotation_mode("anchor")
    ax.tick_params(labelsize=style["tick"], width=style["spine"], length=2.5,
                   color="#333333")
    _mpl_legend_above(ax, handles, style, title, bool(title))
    meta["rotation"] = rotation
    meta["legend_entries"] = len(handles)
    return meta


def _mpl_tick_labels_in_view(ax, axis):
    if axis == "x":
        locs = list(ax.get_xticks())
        labels = list(ax.get_xticklabels())
        lim = sorted(ax.get_xlim())
    else:
        locs = list(ax.get_yticks())
        labels = list(ax.get_yticklabels())
        lim = sorted(ax.get_ylim())
    out = []
    for loc, t in zip(locs, labels):
        try:
            in_view = lim[0] - 1e-9 <= float(loc) <= lim[1] + 1e-9
        except (TypeError, ValueError):
            in_view = True
        if t.get_visible() and t.get_text().strip() and in_view:
            out.append(t)
    return out


def _mpl_texts(ax):
    texts = []
    for t in [ax.title, ax.xaxis.label, ax.yaxis.label]:
        if t is not None and t.get_visible() and t.get_text().strip():
            texts.append(t)
    for t in _mpl_tick_labels_in_view(ax, "x") + _mpl_tick_labels_in_view(ax, "y"):
        texts.append(t)
    leg = ax.get_legend()
    if leg is not None:
        for t in leg.get_texts():
            texts.append(t)
    return texts


def _wrap_title(title, max_chars):
    if not title:
        return title
    title = str(title)
    if len(title) <= max_chars or max_chars < 8:
        return title
    if " " in title:
        words = title.split(" ")
        lines, cur = [], ""
        for w in words:
            if cur and len(cur) + 1 + len(w) > max_chars:
                lines.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        if cur:
            lines.append(cur)
        return "\n".join(lines[:3])
    return "\n".join(title[i:i + max_chars] for i in range(0, len(title), max_chars))


def _title_max_chars(width_in, cols, title_size):
    usable = width_in / max(cols, 1) * 72.0 * 0.88
    return max(8, int(usable / max(title_size * 0.58, 1.0)))


def _mpl_qa(mfig, axes, prep_list, style):
    checks = []
    fig_w, fig_h = mfig.get_size_inches()[0] * mfig.dpi, mfig.get_size_inches()[1] * mfig.dpi
    renderer = mfig.canvas.get_renderer()
    overlaps = 0
    clipped = 0
    clipped_examples = []
    rotated_skipped = 0
    for ax in axes:
        # x tick label overlap (axis-aligned boxes are only meaningful for
        # unrotated or vertical labels; oblique labels are placed by the
        # rotation chosen in _calc_x_rotation and are counted separately)
        labels = []
        for t in _mpl_tick_labels_in_view(ax, "x"):
            try:
                rot = abs(float(t.get_rotation())) % 180.0
            except Exception:
                rot = 0.0
            if abs(rot) < 1.0 or abs(rot - 90.0) < 1.0:
                labels.append(t)
            else:
                rotated_skipped += 1
        boxes = []
        for t in labels:
            try:
                bb = t.get_window_extent(renderer)
                boxes.append(bb)
            except Exception:
                continue
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                x_overlap = min(a.x1, b.x1) - max(a.x0, b.x0)
                y_overlap = min(a.y1, b.y1) - max(a.y0, b.y0)
                if x_overlap > 1.5 and y_overlap > 1.5:
                    overlaps += 1
        ylabels = _mpl_tick_labels_in_view(ax, "y")
        yboxes = []
        for t in ylabels:
            try:
                yboxes.append(t.get_window_extent(renderer))
            except Exception:
                continue
        for i in range(len(yboxes)):
            for j in range(i + 1, len(yboxes)):
                a, b = yboxes[i], yboxes[j]
                if min(a.y1, b.y1) - max(a.y0, b.y0) > 1.5 and \
                        min(a.x1, b.x1) - max(a.x0, b.x0) > 1.5:
                    overlaps += 1
        for t in _mpl_texts(ax) + ([ax.get_legend()] if ax.get_legend() is not None else []):
            try:
                if hasattr(t, "get_window_extent"):
                    bb = t.get_window_extent(renderer)
                else:
                    bb = t.get_window_extent(renderer)
            except Exception:
                continue
            if bb.x0 < -1.0 or bb.y0 < -1.0 or bb.x1 > fig_w + 1.0 or bb.y1 > fig_h + 1.0:
                clipped += 1
                if len(clipped_examples) < 3:
                    try:
                        clipped_examples.append(t.get_text() or "legend")
                    except Exception:
                        clipped_examples.append("text")
    checks.append({"check": "tick_label_overlap", "status": "pass" if overlaps == 0 else "fail",
                   "detail": f"{overlaps} overlapping tick-label pair(s) detected"
                             + (f"; {rotated_skipped} oblique label(s) placed by rotation"
                                if rotated_skipped else "")})
    checks.append({"check": "text_clipped_by_canvas",
                   "status": "pass" if clipped == 0 else "fail",
                   "detail": f"{clipped} text/legend box(es) outside the canvas"
                             + (f": {clipped_examples}" if clipped_examples else "")})
    return checks


def _mpl_render(prep, fig_spec, out_base, formats, dpi, env, use_cjk=False):
    mods = _import_matplotlib()
    matplotlib = mods["matplotlib"]
    plt = mods["plt"]
    from matplotlib.patches import Patch
    from matplotlib.lines import Line2D
    style = _style_for(fig_spec.get("width", "single"))
    font_name = _choose_cjk_font(env) if use_cjk else None
    _mpl_configure(plt, style, font_name, env)
    warnings = []
    checks = []
    chart = prep["chart"]
    if chart == "composite":
        rows, cols = fig_spec["layout"]
        panel_h = 2.3 if style["width"] != "double" else 2.65
        h_in = rows * panel_h + 0.25
        mfig = plt.figure(figsize=(style["figsize"][0], h_in), constrained_layout=True)
        axes_grid = mfig.subplots(rows, cols, squeeze=False)
        axes_used = []
        max_chars = _title_max_chars(style["figsize"][0], cols, style["title"])
        for idx, p in enumerate(prep["panels"]):
            r, c = divmod(idx, cols)
            ax = axes_grid[r][c]
            ptitle = p["id"]
            if p.get("title"):
                ptitle = f"{p['id']}  {p['title']}"
            ptitle = _wrap_title(ptitle, max_chars)
            _mpl_draw_panel(mfig, ax, p["prep"], p["fig"], style, title=ptitle,
                            env=env, panel_frac=1.0 / cols)
            axes_used.append(ax)
        for idx in range(len(prep["panels"]), rows * cols):
            r, c = divmod(idx, cols)
            axes_grid[r][c].axis("off")
        if fig_spec.get("title"):
            mfig.suptitle(fig_spec["title"], fontsize=style["title"] + 0.5)
    else:
        mfig = plt.figure(figsize=style["figsize"], constrained_layout=True)
        ax = mfig.add_subplot(111)
        title = fig_spec.get("title")
        if title:
            title = _wrap_title(title, _title_max_chars(style["figsize"][0], 1,
                                                        style["title"]))
        _mpl_draw_panel(mfig, ax, prep, fig_spec, style, title=title, env=env)
        axes_used = [ax]
    # draw and capture warnings (missing glyphs etc.)
    import warnings as _warnings
    import logging
    log_msgs = []

    class _H(logging.Handler):
        def emit(self, record):
            log_msgs.append(record.getMessage())

    logger = logging.getLogger("matplotlib")
    handler = _H()
    prev_level = logger.level
    logger.addHandler(handler)
    if prev_level == logging.NOTSET or prev_level < logging.WARNING:
        logger.setLevel(logging.WARNING)
    try:
        with _warnings.catch_warnings(record=True) as caught:
            _warnings.simplefilter("always")
            mfig.canvas.draw()
            checks.extend(_mpl_qa(mfig, axes_used, [prep], style))
            saved = {}
            for fmt in formats:
                path = Path(str(out_base) + "." + fmt)
                mfig.savefig(str(path), format=fmt, dpi=dpi)
                saved[fmt] = str(path)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(prev_level)
    all_msgs = " ".join(log_msgs + [str(w.message) for w in caught])
    missing_glyph = any(k in all_msgs.lower() for k in (
        "missing from", "does not have a glyph", "glyph"))
    if missing_glyph:
        warnings.append("matplotlib reported font/glyph warnings: " +
                        all_msgs[:400])
    checks.append({"check": "font_glyphs", "status": "pass" if not missing_glyph else "warn",
                   "detail": "no missing-glyph warnings" if not missing_glyph
                   else "font/glyph warnings captured (see warnings)"})
    checks.append({"check": "files_written", "status": "pass" if saved else "fail",
                   "detail": ", ".join(sorted(saved))})
    meta = {
        "renderer": "matplotlib",
        "matplotlib_version": env["modules"].get("matplotlib"),
        "figure_size_inches": [style["figsize"][0], mfig.get_size_inches()[1]],
        "dpi": dpi,
        "font": {"cjk": font_name, "sans_serif": list(plt.rcParams["font.sans-serif"]),
                 "axes_unicode_minus": bool(plt.rcParams["axes.unicode_minus"])},
        "files": saved,
        "language": prep.get("language"),
        "width": fig_spec.get("width"),
    }
    plt.close(mfig)
    return {"files": saved, "meta": meta, "checks": checks, "warnings": warnings,
            "renderer": "matplotlib"}


# ---------------------------------------------------------------------------
# pure-python SVG renderer
# ---------------------------------------------------------------------------

SVG_FONT_FAMILY = ("Arial, Helvetica, 'Microsoft YaHei', 'Noto Sans CJK SC', "
                   "'Source Han Sans SC', 'PingFang SC', 'SimHei', 'DejaVu Sans', sans-serif")


class SvgCanvas:
    def __init__(self, width_pt, height_pt):
        self.w = float(width_pt)
        self.h = float(height_pt)
        self.defs = []
        self.body = []
        self._patterns = {}
        self._gradients = {}

    def add(self, s):
        self.body.append(s)

    def pattern(self, color, hatch_index):
        if not hatch_index:
            return color
        kind = hatch_index % 6
        if kind == 0:
            return color
        key = (color, kind)
        if key in self._patterns:
            return self._patterns[key]
        pid = f"pat{len(self._patterns)}"
        lum = _luminance(color)
        line_col = "#FFFFFF" if lum < 0.5 else "#222222"
        if kind == 1:
            body = (f'<rect width="4" height="4" fill="{color}"/>'
                    f'<line x1="0" y1="4" x2="4" y2="0" stroke="{line_col}" stroke-width="1.1"/>')
        elif kind == 2:
            body = (f'<rect width="4" height="4" fill="{color}"/>'
                    f'<line x1="0" y1="0" x2="4" y2="4" stroke="{line_col}" stroke-width="1.1"/>')
        elif kind == 3:
            body = (f'<rect width="4" height="4" fill="{color}"/>'
                    f'<circle cx="1" cy="1" r="0.7" fill="{line_col}"/>'
                    f'<circle cx="3" cy="3" r="0.7" fill="{line_col}"/>')
        elif kind == 4:
            body = (f'<rect width="4" height="4" fill="{color}"/>'
                    f'<line x1="0" y1="2" x2="4" y2="2" stroke="{line_col}" stroke-width="1"/>'
                    f'<line x1="2" y1="0" x2="2" y2="4" stroke="{line_col}" stroke-width="1"/>')
        else:
            body = (f'<rect width="4" height="4" fill="{color}"/>'
                    f'<line x1="0" y1="2" x2="4" y2="2" stroke="{line_col}" stroke-width="1"/>')
        self.defs.append(
            f'<pattern id="{pid}" width="4" height="4" patternUnits="userSpaceOnUse">'
            f'{body}</pattern>')
        self._patterns[key] = f"url(#{pid})"
        return self._patterns[key]

    def gradient(self, colors, vertical=True):
        key = tuple(colors)
        if key in self._gradients:
            return f"url(#{self._gradients[key]})"
        gid = f"grad{len(self._gradients)}"
        n = len(colors) - 1
        stops = "".join(
            f'<stop offset="{i / n:.3f}" stop-color="{c}"/>'
            for i, c in enumerate(colors))
        if vertical:
            g = (f'<linearGradient id="{gid}" x1="0" y1="1" x2="0" y2="0">'
                 f'{stops}</linearGradient>')
        else:
            g = (f'<linearGradient id="{gid}" x1="0" y1="0" x2="1" y2="0">'
                 f'{stops}</linearGradient>')
        self.defs.append(g)
        self._gradients[key] = gid
        return f"url(#{gid})"

    def rect(self, x, y, w, h, fill="none", stroke="none", sw=0.6, opacity=1.0,
             extra=""):
        self.add(f'<rect x="{x:.2f}" y="{y:.2f}" width="{max(w, 0):.2f}" '
                 f'height="{max(h, 0):.2f}" fill="{fill}" stroke="{stroke}" '
                 f'stroke-width="{sw:.2f}" opacity="{opacity:.3f}" {extra}/>')

    def line(self, x1, y1, x2, y2, stroke="#222222", sw=0.6, dash=None, opacity=1.0,
             extra=""):
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
                 f'stroke="{stroke}" stroke-width="{sw:.2f}" opacity="{opacity:.3f}"'
                 f'{dash_attr} {extra}/>')

    def polyline(self, pts, stroke="#222222", sw=1.0, fill="none", dash=None,
                 opacity=1.0, extra=""):
        if not pts:
            return
        s = " ".join(f"{x:.2f},{y:.2f}" for x, y in pts)
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<polyline points="{s}" fill="{fill}" stroke="{stroke}" '
                 f'stroke-width="{sw:.2f}" stroke-linejoin="round" '
                 f'stroke-linecap="round" opacity="{opacity:.3f}"{dash_attr} {extra}/>')

    def polygon(self, pts, fill="#000000", stroke="none", sw=0.5, opacity=1.0,
                extra=""):
        if not pts:
            return
        s = " ".join(f"{x:.2f},{y:.2f}" for x, y in pts)
        self.add(f'<polygon points="{s}" fill="{fill}" stroke="{stroke}" '
                 f'stroke-width="{sw:.2f}" opacity="{opacity:.3f}" {extra}/>')

    def circle(self, cx, cy, r, fill="#000000", stroke="none", sw=0.4,
               opacity=1.0):
        self.add(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{max(r, 0.1):.2f}" '
                 f'fill="{fill}" stroke="{stroke}" stroke-width="{sw:.2f}" '
                 f'opacity="{opacity:.3f}"/>')

    def text(self, x, y, s, size=8.0, anchor="start", fill="#111111",
             weight="normal", rotate=None, opacity=1.0, extra=""):
        if s is None:
            return
        s = str(s)
        if not s:
            return
        tr = f' transform="rotate({rotate:.2f} {x:.2f} {y:.2f})"' if rotate else ""
        self.add(f'<text x="{x:.2f}" y="{y:.2f}" font-family="{SVG_FONT_FAMILY}" '
                 f'font-size="{size:.2f}" fill="{fill}" text-anchor="{anchor}" '
                 f'font-weight="{weight}" opacity="{opacity:.3f}"{tr} {extra}>'
                 f'{xml_escape(s)}</text>')

    def to_string(self):
        defs = "<defs>" + "".join(self.defs) + "</defs>" if self.defs else ""
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w / 72.0:.3f}in" '
            f'height="{self.h / 72.0:.3f}in" viewBox="0 0 {self.w:.2f} {self.h:.2f}" '
            'role="img">\n'
            f'<rect x="0" y="0" width="{self.w:.2f}" height="{self.h:.2f}" fill="#FFFFFF"/>\n'
            f'{defs}\n' + "\n".join(self.body) + "\n</svg>\n"
        )


def _svg_marker(canvas, x, y, kind, size, fill, stroke="none", sw=0.4, opacity=1.0):
    r = size * 0.5
    if kind == "s":
        canvas.rect(x - r, y - r, size, size, fill=fill, stroke=stroke, sw=sw,
                    opacity=opacity)
    elif kind == "^":
        canvas.polygon([(x, y - r), (x + r, y + r), (x - r, y + r)], fill=fill,
                       stroke=stroke, sw=sw, opacity=opacity)
    elif kind == "v":
        canvas.polygon([(x - r, y - r), (x + r, y - r), (x, y + r)], fill=fill,
                       stroke=stroke, sw=sw, opacity=opacity)
    elif kind == "D":
        canvas.polygon([(x, y - r), (x + r, y), (x, y + r), (x - r, y)],
                       fill=fill, stroke=stroke, sw=sw, opacity=opacity)
    elif kind == "P":
        canvas.line(x - r, y, x + r, y, stroke=fill, sw=max(sw, 0.8), opacity=opacity)
        canvas.line(x, y - r, x, y + r, stroke=fill, sw=max(sw, 0.8), opacity=opacity)
    elif kind == "X":
        canvas.line(x - r, y - r, x + r, y + r, stroke=fill, sw=max(sw, 0.8), opacity=opacity)
        canvas.line(x - r, y + r, x + r, y - r, stroke=fill, sw=max(sw, 0.8), opacity=opacity)
    elif kind == "*":
        pts = []
        for i in range(10):
            ang = -math.pi / 2 + i * math.pi / 5
            rr = r if i % 2 == 0 else r * 0.42
            pts.append((x + rr * math.cos(ang), y + rr * math.sin(ang)))
        canvas.polygon(pts, fill=fill, stroke=stroke, sw=sw, opacity=opacity)
    else:
        canvas.circle(x, y, r, fill=fill, stroke=stroke, sw=sw, opacity=opacity)


def _nice_ticks(lo, hi, target=5, log=False):
    try:
        if not (math.isfinite(lo) and math.isfinite(hi)):
            return [lo]
    except TypeError:
        return [lo]
    if hi <= lo:
        return [lo]
    if log:
        tlo, thi = math.log10(max(lo, 1e-300)), math.log10(max(hi, 1e-300))
        tt = _nice_ticks(tlo, thi, target=max(2, target - 1))
        return [10 ** t for t in tt]
    span = hi - lo
    raw = span / max(1, target)
    if raw <= 0:
        return [lo, hi]
    mag = 10 ** math.floor(math.log10(raw))
    step = 10 * mag
    for m in (1.0, 2.0, 2.5, 5.0, 10.0):
        if raw <= m * mag:
            step = m * mag
            break
    start = math.ceil((lo - 1e-12 * max(1.0, abs(lo))) / step) * step
    ticks = []
    v = start
    guard = 0
    while v <= hi + 1e-9 * max(1.0, abs(hi)) and guard < 30:
        ticks.append(round(v, 12))
        v += step
        guard += 1
    if len(ticks) < 2:
        ticks = [lo, hi]
    return ticks


def _legend_entries(prep):
    chart = prep["chart"]
    entries = []
    if chart in ("box", "violin", "strip", "bar") and prep.get("hue_name"):
        for i, hv in enumerate(prep.get("hue_levels") or []):
            entries.append({"kind": "patch", "color": PALETTE[i % len(PALETTE)],
                            "hatch": i, "label": str(hv)})
    elif chart == "hist" and prep.get("hue_name"):
        for i, s in enumerate(prep.get("series") or []):
            entries.append({"kind": "line", "color": PALETTE[i % len(PALETTE)],
                            "style": i, "label": str(s["hue"]), "marker": None})
    elif chart == "scatter" and prep.get("hue_name") and prep.get("hue_kind") == "categorical":
        for i, hv in enumerate(prep.get("hue_levels") or []):
            entries.append({"kind": "marker", "color": PALETTE[i % len(PALETTE)],
                            "marker": MARKERS[i % len(MARKERS)], "label": str(hv)})
    elif chart == "line" and prep.get("hue_name"):
        for i, s in enumerate(prep.get("series") or []):
            entries.append({"kind": "line", "color": PALETTE[i % len(PALETTE)],
                            "style": i, "label": str(s["hue"]),
                            "marker": MARKERS[i % len(MARKERS)]})
    return entries


def _wrap_legend(entries, max_w, size):
    rows, row, rw = [], [], 0.0
    for e in entries:
        ew = 10.0 + 2.5 + text_width_pt(e["label"], size) + 8.0
        if row and rw + ew > max_w:
            rows.append(row)
            row, rw = [], 0.0
        row.append((e, ew))
        rw += ew
    if row:
        rows.append(row)
    return rows


def _draw_legend(canvas, rows, center_x, y_top, size):
    row_h = size * 1.55
    for r_i, row in enumerate(rows):
        total = sum(w for _, w in row)
        x = center_x - total / 2.0
        yy = y_top + r_i * row_h + row_h * 0.62
        for e, ew in row:
            if e["kind"] == "patch":
                fill = canvas.pattern(e["color"], e.get("hatch", 0))
                canvas.rect(x, yy - size * 0.72, size * 0.9, size * 0.9, fill=fill,
                            stroke="#222222", sw=0.5)
            elif e["kind"] == "marker":
                _svg_marker(canvas, x + size * 0.45, yy - size * 0.28,
                            e["marker"], size * 0.62, e["color"], opacity=0.9)
            else:
                ls = e.get("style", 0)
                dash = ["", "3 2", "1.5 1.5", "4 1.5 1 1.5"][ls % 4]
                ymid = yy - size * 0.28
                canvas.line(x, ymid, x + size * 0.95, ymid, stroke=e["color"],
                            sw=1.1, dash=dash or None)
                if e.get("marker"):
                    _svg_marker(canvas, x + size * 0.48, ymid, e["marker"],
                                size * 0.55, e["color"])
            canvas.text(x + 10.0 + 2.5, yy, e["label"], size=size, anchor="start")
            x += ew


def _svg_plan(prep, fig_spec, style, cell, title):
    """Compute margins, tick labels and the plot rectangle for an SVG panel."""
    cx, cy, cw, ch = cell
    chart = prep["chart"]
    tick = style["tick"]
    label_size = style["label"]
    title_size = style["title"]
    legend_size = style["legend"]
    entries = _legend_entries(prep)
    # ------- y axis info
    y_axis = None
    y_ticks = []
    y_labels = []
    if chart == "corr":
        y_labels = list(prep["columns"])
        x_labels = [_display_label(c, 22) for c in prep["columns"]]
    elif chart == "heatmap":
        y_labels = list(prep["y_categories"])
        x_labels = [_display_label(c, 22) for c in prep["x_categories"]]
    else:
        y_axis = _compute_y_axis(prep)
        if y_axis["log"]:
            y_ticks = _nice_ticks(y_axis["lo"], y_axis["hi"], target=5, log=True)
            y_labels = [fmt_num(v, 4) for v in y_ticks]
        else:
            y_ticks = _nice_ticks(y_axis["lo"], y_axis["hi"], target=5)
            y_labels = [fmt_num(v, 4) for v in y_ticks]
    ytick_w = max([text_width_pt(s, tick) for s in y_labels] + [0.0])
    if chart in ("corr", "heatmap") and ytick_w > cw * 0.32:
        y_labels = [_truncate_display(s, 12) for s in y_labels]
        ytick_w = max([text_width_pt(s, tick) for s in y_labels] + [0.0])
    ylabel = ""
    if chart != "corr":
        ylabel = prep.get("y_label") or ""
    left = 7.0 + ytick_w + (4.0 if ytick_w else 0.0)
    if ylabel:
        left += label_size + 5.0
    # ------- x axis info
    x_axis = None
    x_tick_info = None  # (kind, values, labels)
    xlabel = prep.get("x_label") or "" if chart not in ("corr",) else ""
    if chart in ("box", "violin", "strip", "bar"):
        x_tick_info = ("cat", list(range(len(prep["categories"]))),
                       [str(c) for c in prep["categories"]])
    elif chart in ("hist",):
        x_axis = {"lo": prep["edges"][0], "hi": prep["edges"][-1], "log": False,
                  "is_time": False}
        xt = _nice_ticks(x_axis["lo"], x_axis["hi"], target=5)
        x_tick_info = ("num", xt, [fmt_num(v, 4) for v in xt])
    elif chart in ("scatter", "line"):
        x_axis = _compute_x_axis(prep)
        is_time = bool(prep.get("x_is_time")) and chart == "line"
        if x_axis["log"]:
            xt = _nice_ticks(x_axis["lo"], x_axis["hi"], target=5, log=True)
            x_labels_ = [fmt_num(v, 4) for v in xt]
        else:
            xt = _nice_ticks(x_axis["lo"], x_axis["hi"], target=5)
            if is_time:
                x_labels_ = [days_to_label(v) for v in xt]
            else:
                x_labels_ = [fmt_num(v, 4) for v in xt]
        x_tick_info = ("num", xt, x_labels_)
        x_axis["is_time"] = is_time
    elif chart in ("corr", "heatmap"):
        x_tick_info = ("cat", list(range(len(x_labels))), [str(s) for s in x_labels])
    else:
        x_tick_info = ("cat", [], [])
    # ------- right margin (colorbar?)
    colorbar = None
    cb_label = ""
    cb_ticks = []
    if chart == "corr":
        colorbar = {"kind": "diverging", "vmin": -1.0, "vmax": 1.0}
        cb_label = "Pearson r" if prep["method"] == "pearson" else "Spearman rho"
        cb_ticks = [-1.0, -0.5, 0.0, 0.5, 1.0]
    elif chart == "heatmap":
        colorbar = {"kind": "viridis", "vmin": prep["vmin"], "vmax": prep["vmax"]}
        cb_label = prep["z_label"]
        cb_ticks = [prep["vmin"], (prep["vmin"] + prep["vmax"]) / 2.0, prep["vmax"]]
    elif chart == "scatter" and prep.get("hue_name") and prep.get("hue_kind") == "continuous":
        hv = [p["hue"] for p in prep["points"]]
        colorbar = {"kind": "viridis", "vmin": min(hv), "vmax": max(hv)}
        unit = _unit_for(fig_spec.get("units") or {}, prep["hue_name"]) or ""
        cb_label = prep["hue_name"] + (f" ({unit})" if unit else "")
        cb_ticks = [min(hv), (min(hv) + max(hv)) / 2.0, max(hv)]
    right = 8.0
    if colorbar:
        cb_tick_w = max(text_width_pt(fmt_num(v, 4), tick) for v in cb_ticks)
        right = 6.0 + 8.0 + 3.0 + cb_tick_w + 4.0 + label_size + 4.0
    # ------- plot width estimate, x rotation, bottom margin
    plot_w_est = max(cw - left - right, 30.0)
    if chart in ("corr", "heatmap") and x_tick_info and x_tick_info[2]:
        n_lab = max(len(x_tick_info[2]), 1)
        if plot_w_est / n_lab < 13.0:
            raw_names = prep["columns"] if chart == "corr" else prep["x_categories"]
            x_tick_info = ("cat", x_tick_info[1],
                           [_truncate_display(c, 10) for c in raw_names])
    rot = 0
    if x_tick_info and x_tick_info[1]:
        labels = x_tick_info[2]
        rot = _x_rotation(labels, plot_w_est, tick)
    if x_tick_info and x_tick_info[0] == "cat" and chart not in ("corr", "heatmap") and \
            len(prep.get("categories") or []) == 1 and (prep.get("categories") or [""])[0] == "":
        rot = 0
        x_tick_info = ("cat", [], [])
        xlabel = ""
    if x_tick_info and x_tick_info[2]:
        W, nlines = _label_metrics(x_tick_info[2], tick)
        if rot:
            H = nlines * tick * 1.3
            rad = math.radians(rot)
            tick_h = min(W * math.sin(rad) + H * math.cos(rad) + 4.0, 95.0)
        else:
            tick_h = tick * 1.45 * nlines
    else:
        tick_h = 0.0
    bottom = 6.0 + tick_h
    if xlabel:
        bottom += label_size + 4.0
    # ------- title / legend / top margin
    n_title_lines = (str(title).count("\n") + 1) if title else 0
    title_h = (title_size * 1.55 * n_title_lines + 3.0) if title else 0.0
    legend_rows = _wrap_legend(entries, plot_w_est, legend_size) if entries else []
    legend_h = len(legend_rows) * legend_size * 1.55
    top = 5.0 + title_h + (legend_h if legend_rows else 0.0) + 4.0
    # ------- final plot rect
    px0 = cx + left
    py0 = cy + top
    pw = max(cw - left - right, 20.0)
    ph = max(ch - top - bottom, 20.0)
    return {
        "cell": cell, "plot": (px0, py0, pw, ph), "left": left, "right": right,
        "top": top, "bottom": bottom, "rotation": rot, "title": title,
        "legend_rows": legend_rows, "legend_size": legend_size,
        "legend_h": legend_h, "title_h": title_h,
        "y_axis": y_axis, "y_ticks": y_ticks, "y_labels": y_labels,
        "x_axis": x_axis, "x_tick_info": x_tick_info,
        "xlabel": xlabel, "ylabel": ylabel,
        "colorbar": colorbar, "cb_label": cb_label, "cb_ticks": cb_ticks,
        "tick": tick, "label_size": label_size, "title_size": title_size,
        "chart": chart, "entries": entries,
    }


def _svg_y_mapper(plan):
    px0, py0, pw, ph = plan["plot"]
    ya = plan["y_axis"]
    if ya is None:
        return lambda v: py0 + ph / 2.0
    lo, hi = ya["lo"], ya["hi"]
    if ya["log"]:
        tlo, thi = math.log10(lo), math.log10(hi)
        return lambda v: py0 + ph - (math.log10(max(v, 1e-300)) - tlo) / (thi - tlo) * ph
    return lambda v: py0 + ph - (v - lo) / (hi - lo) * ph


def _svg_x_mapper(plan, prep):
    px0, py0, pw, ph = plan["plot"]
    chart = prep["chart"]
    if chart in ("box", "violin", "strip", "bar"):
        cats = prep["categories"]
        span = len(cats) + 0.2
        return lambda pos: px0 + (pos + 0.6) / span * pw
    if chart in ("corr", "heatmap"):
        nx = len(prep.get("x_categories") or prep.get("columns") or [])
        return lambda pos: px0 + (pos + 0.5) / max(nx, 1) * pw
    xa = plan["x_axis"]
    lo, hi = xa["lo"], xa["hi"]
    if xa["log"]:
        tlo, thi = math.log10(lo), math.log10(hi)
        return lambda v: px0 + (math.log10(max(v, 1e-300)) - tlo) / (thi - tlo) * pw
    return lambda v: px0 + (v - lo) / (hi - lo) * pw


def _svg_draw_axes(canvas, plan, prep, style):
    px0, py0, pw, ph = plan["plot"]
    tick = plan["tick"]
    chart = prep["chart"]
    xmap = _svg_x_mapper(plan, prep)
    # grid + y ticks
    if chart not in ("corr", "heatmap") and plan["y_axis"] is not None:
        ymap = _svg_y_mapper(plan)
        for t, lab in zip(plan["y_ticks"], plan["y_labels"]):
            yy = ymap(t)
            if py0 - 1 <= yy <= py0 + ph + 1:
                canvas.line(px0, yy, px0 + pw, yy, stroke="#E2E2E2", sw=0.4)
                canvas.line(px0 - 2.5, yy, px0, yy, stroke="#333333", sw=0.55)
                canvas.text(px0 - 4.5, yy + tick * 0.34, lab, size=tick,
                            anchor="end", fill="#111111")
        if plan["ylabel"]:
            canvas.text(px0 - plan["left"] + tick * 0.65 + 1.0,
                        py0 + ph / 2.0, plan["ylabel"], size=plan["label_size"],
                        anchor="middle", rotate=-90)
    elif chart in ("corr", "heatmap"):
        n = len(plan["y_labels"])
        for i, lab in enumerate(plan["y_labels"]):
            yy = py0 + (i + 0.5) / max(n, 1) * ph
            canvas.text(px0 - 4.0, yy + tick * 0.34, lab, size=tick, anchor="end")
        if plan["ylabel"]:
            canvas.text(px0 - plan["left"] + tick * 0.65 + 1.0,
                        py0 + ph / 2.0, plan["ylabel"], size=plan["label_size"],
                        anchor="middle", rotate=-90)
    # x ticks
    info = plan["x_tick_info"]
    if info and info[1]:
        kind, vals, labels = info
        rot = plan["rotation"]
        base_y = py0 + ph
        for v, lab in zip(vals, labels):
            if kind == "cat":
                if chart in ("corr", "heatmap"):
                    xx = px0 + (v + 0.5) / max(len(vals), 1) * pw
                else:
                    xx = xmap(v)
            else:
                xx = xmap(v)
            if xx < px0 - 1 or xx > px0 + pw + 1:
                continue
            canvas.line(xx, base_y, xx, base_y + 2.5, stroke="#333333", sw=0.55)
            lines = str(lab).split("\n")
            line_h = tick * 1.30
            rad = math.radians(rot) if rot else 0.0
            for li, part in enumerate(lines):
                if rot:
                    ox = xx - li * line_h * math.sin(rad)
                    oy = base_y + 4.0 + tick + li * line_h * math.cos(rad)
                    canvas.text(ox, oy, part, size=tick, anchor="end", rotate=-rot)
                else:
                    canvas.text(xx, base_y + 4.0 + tick + li * line_h, part,
                                size=tick, anchor="middle")
    if plan["xlabel"]:
        canvas.text(px0 + pw / 2.0, py0 + ph + plan["bottom"] - 2.0,
                    plan["xlabel"], size=plan["label_size"], anchor="middle")
    # spines
    canvas.line(px0, py0, px0, py0 + ph, stroke="#333333", sw=style["spine"])
    if chart not in ("corr", "heatmap"):
        canvas.line(px0, py0 + ph, px0 + pw, py0 + ph, stroke="#333333", sw=style["spine"])
    else:
        canvas.line(px0, py0 + ph, px0 + pw, py0 + ph, stroke="#333333", sw=style["spine"])


def _svg_draw_brackets(canvas, plan, prep, style):
    ya = plan.get("y_axis")
    if not ya or not ya.get("brackets"):
        return
    px0, py0, pw, ph = plan["plot"]
    xmap = _svg_x_mapper(plan, prep)
    ymap = _svg_y_mapper(plan)
    span_pt = ph
    for b in ya["brackets"]:
        x1, x2 = xmap(b["i"]), xmap(b["j"])
        yy = ymap(b["y"])
        off = span_pt * 0.018
        canvas.polyline([(x1, yy + off), (x1, yy), (x2, yy), (x2, yy + off)],
                        stroke="#222222", sw=0.6, fill="none")
        canvas.text((x1 + x2) / 2.0, yy - 2.0, b["stars"],
                    size=style["annot"], anchor="middle")


def _svg_draw_colorbar(canvas, plan, prep, style):
    cb = plan.get("colorbar")
    if not cb:
        return
    px0, py0, pw, ph = plan["plot"]
    tick = plan["tick"]
    bar_w = 8.0
    bar_x = px0 + pw + 8.0
    vmin, vmax = cb["vmin"], cb["vmax"]
    if vmax <= vmin:
        vmax = vmin + 1e-12
    if cb["kind"] == "diverging":
        stops = [_sequential_color(t / 4.0, "rdbu_r") for t in range(5)]
    else:
        stops = [_sequential_color(t / 6.0, "viridis") for t in range(7)]
    fill = canvas.gradient(stops, vertical=True)
    canvas.rect(bar_x, py0, bar_w, ph, fill=fill, stroke="#777777", sw=0.4)
    for v in plan["cb_ticks"]:
        yy = py0 + ph - (v - vmin) / (vmax - vmin) * ph
        canvas.line(bar_x + bar_w, yy, bar_x + bar_w + 2.5, yy, stroke="#333333", sw=0.5)
        canvas.text(bar_x + bar_w + 4.0, yy + tick * 0.34, fmt_num(v, 4),
                    size=tick, anchor="start")
    if plan["cb_label"]:
        canvas.text(bar_x + bar_w + 6.0 + max(text_width_pt(fmt_num(v, 4), tick)
                                              for v in plan["cb_ticks"]) + tick * 0.3,
                    py0 + ph / 2.0, plan["cb_label"], size=plan["label_size"],
                    anchor="middle", rotate=-90)


def _svg_draw_panel(canvas, prep, fig_spec, style, cell, title=None):
    plan = _svg_plan(prep, fig_spec, style, cell, title)
    px0, py0, pw, ph = plan["plot"]
    chart = prep["chart"]
    xmap = _svg_x_mapper(plan, prep)
    ymap = _svg_y_mapper(plan)
    # title (may contain line breaks from wrapping)
    if title:
        for li, line in enumerate(str(title).split("\n")):
            canvas.text(px0 + pw / 2.0,
                        plan["cell"][1] + 4.0 + plan["title_size"] +
                        li * plan["title_size"] * 1.5,
                        line, size=plan["title_size"], anchor="middle", weight="bold")
    # legend
    if plan["legend_rows"]:
        legend_top = plan["cell"][1] + 5.0 + plan["title_h"]
        _draw_legend(canvas, plan["legend_rows"], px0 + pw / 2.0, legend_top,
                     plan["legend_size"])
    _svg_draw_axes(canvas, plan, prep, style)

    if chart in ("box", "violin", "strip"):
        cats = prep["categories"]
        C = len(cats)
        H = len(prep["hue_levels"]) if prep["hue_name"] else 1
        w_each = 0.8 / H
        for s in prep["series"]:
            hi = s["hue_index"]
            pos = s["x_index"] + ((hi - (H - 1) / 2.0) * w_each if H > 1 else 0.0)
            cx = xmap(pos)
            slot_w = pw / (C + 0.2)
            box_w = slot_w * w_each * 0.88
            color = PALETTE[hi % len(PALETTE)] if prep["hue_name"] else PALETTE[0]
            fill = canvas.pattern(color, hi if prep["hue_name"] else 0)
            st = s["box"]
            if chart in ("box", "violin"):
                if chart == "violin":
                    # simple symmetric density-free violin silhouette from quartiles
                    top = ymap(st["whishi"]) if st["whishi"] > st["q3"] else ymap(st["q3"])
                    bot = ymap(st["whislo"]) if st["whislo"] < st["q1"] else ymap(st["q1"])
                    mid = (top + bot) / 2.0
                    half = box_w * 0.42
                    canvas.polygon([(cx, top), (cx + half * 0.35, top + (mid - top) * 0.25),
                                    (cx + half, mid), (cx + half * 0.35, bot + (mid - bot) * 0.25),
                                    (cx, bot), (cx - half * 0.35, bot + (mid - bot) * 0.25),
                                    (cx - half, mid), (cx - half * 0.35, top + (mid - top) * 0.25)],
                                   fill=color, stroke="#222222", sw=0.5, opacity=0.5)
                y1, y3 = ymap(st["q3"]), ymap(st["q1"])
                canvas.rect(cx - box_w / 2.0, min(y1, y3), box_w, max(abs(y3 - y1), 0.8),
                            fill=fill, stroke="#222222", sw=0.6)
                canvas.line(cx, ymap(st["whishi"]), cx, ymap(st["q3"]),
                            stroke="#333333", sw=0.6)
                canvas.line(cx, ymap(st["q1"]), cx, ymap(st["whislo"]),
                            stroke="#333333", sw=0.6)
                for yv in (st["whishi"], st["whislo"]):
                    canvas.line(cx - box_w * 0.28, ymap(yv), cx + box_w * 0.28, ymap(yv),
                                stroke="#333333", sw=0.6)
                canvas.line(cx - box_w / 2.0, ymap(st["median"]),
                            cx + box_w / 2.0, ymap(st["median"]),
                            stroke="#111111", sw=0.9)
                if not prep["show_points"]:
                    for ov in st["outliers"]:
                        canvas.circle(cx, ymap(ov), 1.6, fill="#FFFFFF",
                                      stroke="#555555", sw=0.5)
            if prep["show_points"]:
                amp = prep["jitter"] if H == 1 else w_each * 0.32
                offs = _jitter_offsets(len(s["values"]), amp,
                                       seed=hi * 31 + s["x_index"] * 17)
                for o, v in zip(offs, s["values"]):
                    xx = cx + o * slot_w
                    yy = ymap(v)
                    if chart == "strip" or prep["hue_name"]:
                        _svg_marker(canvas, xx, yy,
                                    MARKERS[hi % len(MARKERS)] if prep["hue_name"] else "o",
                                    style["point"] * 0.42, color,
                                    opacity=0.75 if chart == "strip" else 0.5)
                    else:
                        canvas.circle(xx, yy, style["point"] * 0.18, fill=color,
                                      opacity=0.42)
        _svg_draw_brackets(canvas, plan, prep, style)
    elif chart == "bar":
        cats = prep["categories"]
        C = len(cats)
        H = len(prep["hue_levels"]) if prep["hue_name"] else 1
        w_each = 0.8 / H
        slot_w = pw / (C + 0.2)
        base_y = ymap(plan["y_axis"]["baseline"]) if plan["y_axis"]["log"] else ymap(0.0)
        for s in prep["series"]:
            hi = s["hue_index"]
            pos = s["x_index"] + ((hi - (H - 1) / 2.0) * w_each if H > 1 else 0.0)
            cx = xmap(pos)
            bw = slot_w * w_each * 0.86
            color = PALETTE[hi % len(PALETTE)] if prep["hue_name"] else PALETTE[0]
            fill = canvas.pattern(color, hi if prep["hue_name"] else 0)
            est = s["estimate"]
            yy = ymap(est)
            top = min(yy, base_y)
            canvas.rect(cx - bw / 2.0, top, bw, max(abs(base_y - yy), 0.5),
                        fill=fill, stroke="#222222", sw=0.55)
            if s["err"] is not None and s["err"] > 0:
                err = s["err"]
                if plan["y_axis"]["log"]:
                    lo_val = max(est - err, plan["y_axis"]["lo"] * 1.0001)
                    hi_val = est + err
                else:
                    lo_val, hi_val = est - err, est + err
                yl, yh = ymap(lo_val), ymap(hi_val)
                canvas.line(cx, yl, cx, yh, stroke="#333333", sw=0.65)
                canvas.line(cx - bw * 0.22, yl, cx + bw * 0.22, yl, stroke="#333333", sw=0.65)
                canvas.line(cx - bw * 0.22, yh, cx + bw * 0.22, yh, stroke="#333333", sw=0.65)
            if prep.get("annotate_values"):
                topv = est + (s["err"] or 0.0)
                if plan["y_axis"]["log"]:
                    ty = ymap(topv * 1.06) - 1.5
                elif est < 0:
                    ty = ymap(est - (s["err"] or 0.0)) + style["annot"] + 1.0
                else:
                    ty = ymap(topv) - 2.0
                canvas.text(cx, ty, fmt_num(est, 3), size=style["annot"],
                            anchor="middle")
            if prep["show_points"]:
                amp = (w_each * 0.32) if H > 1 else 0.22
                offs = _jitter_offsets(len(s["values"]), amp,
                                       seed=hi * 31 + s["x_index"] * 17)
                for o, v in zip(offs, s["values"]):
                    _svg_marker(canvas, cx + o * slot_w, ymap(v),
                                MARKERS[hi % len(MARKERS)] if prep["hue_name"] else "o",
                                style["point"] * 0.40,
                                "#333333" if not prep["hue_name"] else color,
                                opacity=0.55)
        _svg_draw_brackets(canvas, plan, prep, style)
    elif chart == "hist":
        edges = prep["edges"]
        base_y = ymap(plan["y_axis"]["baseline"]) if plan["y_axis"]["log"] else ymap(0.0)
        for idx, s in enumerate(prep["series"]):
            color = PALETTE[idx % len(PALETTE)] if prep["hue_name"] else PALETTE[0]
            if prep["hue_name"]:
                pts = []
                for i, h in enumerate(s["heights"]):
                    x_e = xmap(edges[i])
                    pts.append((x_e, ymap(h)))
                    pts.append((xmap(edges[i + 1]), ymap(h)))
                canvas.polyline(pts, stroke=color, sw=1.1,
                                dash=["", "3 2", "1.5 1.5", "4 1.5 1 1.5"][idx % 4] or None)
                canvas.line(xmap(s["median"]), py0, xmap(s["median"]), py0 + ph,
                            stroke=color, sw=0.7, dash="1.5 1.5", opacity=0.8)
            else:
                for i, h in enumerate(s["heights"]):
                    x0 = xmap(edges[i])
                    x1 = xmap(edges[i + 1])
                    yy = ymap(h)
                    top = min(yy, base_y)
                    hgt = abs(base_y - yy)
                    if hgt <= 0:
                        continue
                    canvas.rect(x0, top, max(x1 - x0, 0.3), hgt, fill=color,
                                stroke="#FFFFFF", sw=0.35, opacity=0.85)
                canvas.line(xmap(s["median"]), py0, xmap(s["median"]), py0 + ph,
                            stroke="#222222", sw=0.8, dash="1.5 1.5")
            if len(prep["series"]) > 1:
                pass
    elif chart == "scatter":
        pts = prep["points"]
        xa = plan["x_axis"]
        ya = plan["y_axis"]
        # regression band + line first
        reg = prep.get("regression")
        if reg and reg["n"] >= 3:
            x0, x1 = reg["x_min"], reg["x_max"]
            if xa["log"]:
                x0 = max(x0, xa["lo"] * 1.0001)
                x1 = max(x1, x0 * 1.0001)
            nline = 80
            xs = [x0 + (x1 - x0) * i / (nline - 1) for i in range(nline)]
            if reg.get("t_crit") is not None and not (isinstance(reg["t_crit"], float)
                                                      and math.isnan(reg["t_crit"])):
                upper, lower = [], []
                for x in xs:
                    se = reg["_se_line"](x)
                    yh = reg["_y_hat"](x)
                    lo_v = yh - reg["t_crit"] * se
                    hi_v = yh + reg["t_crit"] * se
                    if ya["log"]:
                        lo_v = max(lo_v, ya["lo"] * 1.0001)
                    upper.append((xmap(x), ymap(hi_v)))
                    lower.append((xmap(x), ymap(lo_v)))
                canvas.polygon(upper + list(reversed(lower)), fill="#555555",
                               opacity=0.15)
            canvas.polyline([(xmap(x), ymap(reg["_y_hat"](x))) for x in xs],
                            stroke="#222222", sw=1.0)
        if prep.get("hue_name") and prep["hue_kind"] == "categorical":
            for hi, hv in enumerate(prep["hue_levels"]):
                color = PALETTE[hi % len(PALETTE)]
                marker = MARKERS[hi % len(MARKERS)]
                for p in pts:
                    if p.get("cat") != hv:
                        continue
                    _svg_marker(canvas, xmap(p["x"]), ymap(p["y"]), marker,
                                style["point"] * 0.42, color, opacity=prep["alpha"])
        elif prep.get("hue_name") and prep["hue_kind"] == "continuous":
            cb = plan.get("colorbar")
            vmin, vmax = cb["vmin"], cb["vmax"]
            for p in pts:
                t = 0.5 if vmax <= vmin else (p["hue"] - vmin) / (vmax - vmin)
                color = _sequential_color(t, "viridis")
                canvas.circle(xmap(p["x"]), ymap(p["y"]), style["point"] * 0.19,
                              fill=color, opacity=prep["alpha"])
        else:
            for p in pts:
                canvas.circle(xmap(p["x"]), ymap(p["y"]), style["point"] * 0.19,
                              fill=PALETTE[0], opacity=prep["alpha"])
        if prep.get("annotate_r") and reg:
            ann = f"r = {_fmt_r(reg['r'])}, {_p_phrase(reg['p'])}, n = {reg['n']}"
            tw = text_width_pt(ann, style["annot"])
            canvas.rect(px0 + 3, py0 + 3, tw + 6, style["annot"] * 1.55,
                        fill="#FFFFFF", opacity=0.78)
            canvas.text(px0 + 6, py0 + 3 + style["annot"] * 1.1, ann,
                        size=style["annot"], anchor="start")
    elif chart == "line":
        for idx, s in enumerate(prep["series"]):
            color = PALETTE[idx % len(PALETTE)] if prep["hue_name"] else PALETTE[0]
            dash = ["", "3 2", "1.5 1.5", "4 1.5 1 1.5"][idx % 4] if prep["hue_name"] else ""
            marker = MARKERS[idx % len(MARKERS)] if prep["hue_name"] else "o"
            if prep["error_type"] != "none" and any(p["err"] is not None for p in s["points"]):
                upper, lower = [], []
                for p in s["points"]:
                    e = p["err"] or 0.0
                    lo_v, hi_v = p["mean"] - e, p["mean"] + e
                    if prep.get("log_y"):
                        lo_v = max(lo_v, p["mean"] / 2.0)
                    upper.append((xmap(p["x"]), ymap(hi_v)))
                    lower.append((xmap(p["x"]), ymap(lo_v)))
                canvas.polygon(upper + list(reversed(lower)), fill=color, opacity=0.16)
            canvas.polyline([(xmap(p["x"]), ymap(p["mean"])) for p in s["points"]],
                            stroke=color, sw=1.0 if not prep["hue_name"] else 1.1,
                            dash=dash or None)
            for p in s["points"]:
                _svg_marker(canvas, xmap(p["x"]), ymap(p["mean"]), marker,
                            style["point"] * 0.45, color)
    elif chart in ("corr", "heatmap"):
        if chart == "corr":
            n = len(prep["columns"])
            mat = prep["matrix"]
            cw_ = pw / n
            ch_ = ph / n
            for i in range(n):
                for j in range(n):
                    v = mat[i][j]
                    if v is None:
                        fill = "#E6E6E6"
                    else:
                        fill = _sequential_color((max(-1.0, min(1.0, v)) + 1.0) / 2.0,
                                                 "rdbu_r")
                    canvas.rect(px0 + j * cw_, py0 + i * ch_, cw_, ch_, fill=fill,
                                stroke="#FFFFFF", sw=0.4)
                    if prep["annotate"] and v is not None and n <= 12:
                        fs = style["annot"] if n <= 8 else style["annot"] * 0.88
                        canvas.text(px0 + (j + 0.5) * cw_, py0 + (i + 0.5) * ch_ + fs * 0.35,
                                    f"{v:.2f}", size=fs, anchor="middle",
                                    fill="#FFFFFF" if abs(v) > 0.55 else "#111111")
        else:
            mat = prep["matrix"]
            ny, nx = len(mat), len(mat[0]) if mat else 0
            cw_ = pw / max(nx, 1)
            ch_ = ph / max(ny, 1)
            vmin, vmax = prep["vmin"], prep["vmax"]
            for i in range(ny):
                for j in range(nx):
                    v = mat[i][j]
                    if v is None:
                        fill = "#E6E6E6"
                    else:
                        t = 0.5 if vmax <= vmin else (v - vmin) / (vmax - vmin)
                        fill = _sequential_color(t, "viridis")
                    canvas.rect(px0 + j * cw_, py0 + i * ch_, cw_, ch_, fill=fill,
                                stroke="#FFFFFF", sw=0.4)
                    if prep["annotate"] and v is not None:
                        t = 0.5 if vmax <= vmin else (v - vmin) / (vmax - vmin)
                        canvas.text(px0 + (j + 0.5) * cw_, py0 + (i + 0.5) * ch_ + style["annot"] * 0.35,
                                    fmt_num(v, 3), size=style["annot"], anchor="middle",
                                    fill="#FFFFFF" if t > 0.6 else "#111111")
    _svg_draw_colorbar(canvas, plan, prep, style)
    return plan


def _svg_render(prep, fig_spec, out_base, formats, dpi, env):
    style = _style_for(fig_spec.get("width", "single"))
    width_in = style["figsize"][0]
    warnings = []
    checks = []
    chart = prep["chart"]
    if chart == "composite":
        rows, cols = fig_spec["layout"]
        panel_h = 2.3 if style["width"] != "double" else 2.65
        height_in = rows * panel_h + 0.3
        canvas = SvgCanvas(width_in * 72.0, height_in * 72.0)
        overall_title = fig_spec.get("title")
        top = 0.0
        if overall_title:
            canvas.text(width_in * 36.0, 14.0, overall_title,
                        size=style["title"] + 0.5, anchor="middle", weight="bold")
            top = 20.0
        avail_h = height_in * 72.0 - top - 4.0
        cell_w = (width_in * 72.0 - 8.0) / cols
        cell_h = avail_h / rows
        max_chars = _title_max_chars(width_in, cols, style["title"])
        for idx, p in enumerate(prep["panels"]):
            r, c = divmod(idx, cols)
            cell = (4.0 + c * cell_w, top + 2.0 + r * cell_h, cell_w, cell_h)
            ptitle = p["id"]
            if p.get("title"):
                ptitle = f"{p['id']}  {p['title']}"
            ptitle = _wrap_title(ptitle, max_chars)
            _svg_draw_panel(canvas, p["prep"], p["fig"], style, cell, title=ptitle)
    else:
        height_in = style["figsize"][1]
        canvas = SvgCanvas(width_in * 72.0, height_in * 72.0)
        cell = (0.0, 0.0, width_in * 72.0, height_in * 72.0)
        title = fig_spec.get("title")
        if title:
            title = _wrap_title(title, _title_max_chars(width_in, 1, style["title"]))
        _svg_draw_panel(canvas, prep, fig_spec, style, cell, title=title)
    svg_text = canvas.to_string()
    svg_path = Path(str(out_base) + ".svg")
    svg_path.write_text(svg_text, encoding="utf-8")
    files = {"svg": str(svg_path)}
    missing = [f for f in formats if f != "svg"]
    if missing:
        warnings.append(
            "pure-SVG renderer can only write SVG; requested formats were not produced: "
            + ", ".join(missing))
    # XML validity check
    try:
        ET.fromstring(svg_text)
        xml_ok = True
        xml_detail = "SVG parses as XML"
    except ET.ParseError as exc:
        xml_ok = False
        xml_detail = f"SVG XML parse error: {exc}"
    checks.append({"check": "svg_xml_valid", "status": "pass" if xml_ok else "fail",
                   "detail": xml_detail})
    # text presence checks
    required = []
    if prep.get("x_label"):
        required.append(prep["x_label"])
    if prep.get("y_label"):
        required.append(prep["y_label"])
    if chart == "composite":
        for p in prep["panels"]:
            if p["prep"].get("x_label"):
                required.append(p["prep"]["x_label"])
            if p["prep"].get("y_label"):
                required.append(p["prep"]["y_label"])
    missing_text = [t for t in required if t and xml_escape(t) not in svg_text]
    checks.append({"check": "axis_labels_present_in_svg",
                   "status": "pass" if not missing_text else "fail",
                   "detail": "all axis labels found" if not missing_text
                   else f"missing: {missing_text}"})
    glyph_ok = "\ufffd" not in svg_text
    checks.append({"check": "font_glyphs", "status": "pass" if glyph_ok else "warn",
                   "detail": "SVG text kept editable; viewer must provide a font that "
                             "covers the labels"})
    checks.append({"check": "files_written", "status": "pass",
                   "detail": ", ".join(sorted(files))})
    meta = {
        "renderer": "svg",
        "renderer_note": "pure standard-library SVG fallback; PNG/PDF not produced",
        "figure_size_inches": [width_in, height_in],
        "dpi_requested": dpi,
        "dpi_note": "SVG is vector; raster DPI is not applicable",
        "font": {"embedded": False, "family": "Arial, Helvetica, CJK system fallbacks"},
        "files": files,
        "language": prep.get("language"),
        "width": fig_spec.get("width"),
    }
    return {"files": files, "meta": meta, "checks": checks, "warnings": warnings,
            "renderer": "svg"}


# ---------------------------------------------------------------------------
# render dispatch, file checks, consistency checks
# ---------------------------------------------------------------------------


def _png_info(path):
    info = {"width": None, "height": None, "dpi": None}
    try:
        with open(path, "rb") as fh:
            sig = fh.read(8)
            if sig != b"\x89PNG\r\n\x1a\n":
                return info
            while True:
                head = fh.read(8)
                if len(head) < 8:
                    break
                length = int.from_bytes(head[:4], "big")
                ctype = head[4:8]
                data = fh.read(length)
                fh.read(4)  # CRC
                if ctype == b"IHDR" and len(data) >= 8:
                    info["width"] = int.from_bytes(data[:4], "big")
                    info["height"] = int.from_bytes(data[4:8], "big")
                elif ctype == b"pHYs" and len(data) >= 9:
                    ppx = int.from_bytes(data[:4], "big")
                    ppy = int.from_bytes(data[4:8], "big")
                    unit = data[8]
                    if unit == 1:
                        info["dpi"] = round(ppx * 0.0254, 1)
                        info["dpi_y"] = round(ppy * 0.0254, 1)
                elif ctype == b"IEND":
                    break
    except OSError:
        pass
    return info


def _format_checks(files, formats, dpi):
    checks = []
    details = []
    ok = True
    for fmt, path in files.items():
        p = Path(path)
        if not p.exists() or p.stat().st_size < 100:
            ok = False
            details.append(f"{fmt}: missing or too small")
            continue
        head = p.read_bytes()[:4096]
        if fmt == "svg":
            text_ok = head.lstrip().startswith(b"<?xml") or head.lstrip().startswith(b"<svg")
            if not text_ok:
                ok = False
            details.append(f"svg: {p.stat().st_size} bytes")
            checks.append({"check": "svg_signature", "status": "pass" if text_ok else "fail",
                           "detail": f"{p.name} ({p.stat().st_size} bytes)"})
        elif fmt == "png":
            info = _png_info(p)
            good = head.startswith(b"\x89PNG")
            if not good:
                ok = False
            dpi_ok = info.get("dpi") is not None and abs(info["dpi"] - dpi) <= max(2.0, dpi * 0.02)
            checks.append({"check": "png_signature", "status": "pass" if good else "fail",
                           "detail": f"{p.name} {info.get('width')}x{info.get('height')} px, "
                                     f"{info.get('dpi')} dpi (requested {dpi})"})
            checks.append({"check": "png_dpi", "status": "pass" if dpi_ok else "warn",
                           "detail": f"pHYs dpi = {info.get('dpi')}; requested {dpi}"})
            details.append(f"png: {info.get('width')}x{info.get('height')} px @ {info.get('dpi')} dpi")
        elif fmt == "pdf":
            good = head.startswith(b"%PDF-")
            if not good:
                ok = False
            tail = p.read_bytes()[-2048:]
            eof = b"%%EOF" in tail
            checks.append({"check": "pdf_signature",
                           "status": "pass" if good and eof else "fail",
                           "detail": f"{p.name} ({p.stat().st_size} bytes, EOF marker="
                                     f"{'yes' if eof else 'no'})"})
            details.append(f"pdf: {p.stat().st_size} bytes")
    checks.append({"check": "requested_formats_written",
                   "status": "pass" if ok else "fail",
                   "detail": "; ".join(details)})
    return checks


def _consistency_checks(prep, fig, files, captions):
    checks = []
    chart = prep["chart"]

    def add(name, status, detail):
        checks.append({"check": name, "status": status, "detail": detail})

    # axis labels in SVG text layer (when present) or renderer metadata
    if "svg" in files:
        try:
            svg_text = Path(files["svg"]).read_text(encoding="utf-8")
        except OSError:
            svg_text = ""
        required = []
        if chart == "composite":
            for p in prep["panels"]:
                if p["prep"].get("x_label"):
                    required.append(p["prep"]["x_label"])
                if p["prep"].get("y_label"):
                    required.append(p["prep"]["y_label"])
        else:
            if prep.get("x_label"):
                required.append(prep["x_label"])
            if prep.get("y_label"):
                required.append(prep["y_label"])
        required = [r for r in required if r]
        missing = [r for r in required if r and xml_escape(r) not in svg_text]
        add("axis_labels_in_output", "pass" if not missing else "fail",
            "all axis labels found in the SVG text layer" if not missing
            else f"labels not found verbatim: {missing}")
        if chart == "composite":
            letters = [p["id"] for p in prep["panels"]]
            missing_letters = [l for l in letters if l not in svg_text]
            add("panel_labels_present", "pass" if not missing_letters else "fail",
                f"panel labels present: {letters}" if not missing_letters
                else f"missing panel labels: {missing_letters}")
    elif chart == "composite":
        add("panel_labels_present", "pass",
            "panel labels are set in the renderer metadata (no SVG text layer requested)")

    # y range covers data
    if chart not in ("corr", "heatmap"):
        try:
            ya = _compute_y_axis(prep)
            lo, hi = ya["data_lo"], ya["data_hi"]
            covers = ya["lo"] <= lo + 1e-9 * max(1.0, abs(lo)) and \
                ya["hi"] >= hi - 1e-9 * max(1.0, abs(hi))
            add("y_axis_covers_data", "pass" if covers else "fail",
                f"plotted y range [{fmt_num(lo, 4)}, {fmt_num(hi, 4)}] inside axis "
                f"[{fmt_num(ya['lo'], 4)}, {fmt_num(ya['hi'], 4)}]")
        except Exception as exc:
            add("y_axis_covers_data", "fail", f"could not verify: {exc}")

    if chart in ("box", "violin", "strip"):
        total = sum(s["n"] for s in prep["series"])
        ok = total == prep["n_used"]
        add("plotted_counts_match_used_rows", "pass" if ok else "fail",
            f"sum of series n = {total}, rows used = {prep['n_used']}")
        max_diff = 0.0
        for s in prep["series"]:
            st = _box_stats(s["values"])
            for k in ("median", "q1", "q3"):
                max_diff = max(max_diff, abs(st[k] - s["box"][k]))
        add("box_statistics_recomputed", "pass" if max_diff < 1e-6 else "fail",
            f"max |recomputed - stored| = {max_diff:.2e} for median/Q1/Q3")
    elif chart == "bar":
        total = sum(s["n"] for s in prep["series"])
        ok = total == prep["n_used"]
        add("plotted_counts_match_used_rows", "pass" if ok else "fail",
            f"sum of bar n = {total}, rows used = {prep['n_used']}")
        max_diff = 0.0
        for s in prep["series"]:
            vals = s["values"]
            if prep["agg"] == "mean":
                est = mean(vals)
            elif prep["agg"] == "median":
                est = quantile(vals, 0.5)
            elif prep["agg"] == "sum":
                est = sum(vals)
            else:
                est = float(len(vals))
            max_diff = max(max_diff, abs(est - s["estimate"]))
        add("bar_heights_match_raw_values", "pass" if max_diff < 1e-6 else "fail",
            f"max |recomputed - plotted estimate| = {max_diff:.2e}")
    elif chart == "hist":
        total = sum(s["n"] for s in prep["series"])
        ok = total == prep["n_used"]
        add("plotted_counts_match_used_rows", "pass" if ok else "fail",
            f"sum of histogram n = {total}, rows used = {prep['n_used']}")
        max_diff = 0.0
        for s in prep["series"]:
            total_count = sum(s["counts"])
            max_diff = max(max_diff, abs(total_count - s["n"]))
            if prep["density"] and prep["bins"]:
                expected = s["n"] * prep["bin_width"] * sum(s["heights"])
                max_diff = max(max_diff, abs(expected - s["n"]))
        add("histogram_counts_match_n", "pass" if max_diff < 1e-6 else "fail",
            f"max |sum(counts) - n| or density normalisation error = {max_diff:.2e}")
    elif chart == "scatter":
        ok = prep["n_points"] == prep["n_used"]
        add("plotted_counts_match_used_rows", "pass" if ok else "fail",
            f"points plotted = {prep['n_points']}, rows used = {prep['n_used']}")
        reg = prep.get("regression")
        if reg:
            recomputed = linear_regression([p["x"] for p in prep["points"]],
                                           [p["y"] for p in prep["points"]])
            ok = recomputed is not None and abs(recomputed["r"] - reg["r"]) < 1e-9
            add("regression_matches_raw_points", "pass" if ok else "fail",
                f"stored r = {reg['r']:.6f}, recomputed r = "
                f"{recomputed['r'] if recomputed else 'NA'}")
    elif chart == "line":
        add("line_series_points_present", "pass" if all(s["points"] for s in prep["series"])
            else "fail", f"{len(prep['series'])} series, "
                        f"{sum(len(s['points']) for s in prep['series'])} x positions")
    elif chart == "corr":
        vals = [v for row in prep["matrix"] for v in row if v is not None]
        ok = all(-1.0000001 <= v <= 1.0000001 for v in vals) and \
            all(abs(prep["matrix"][i][i] - 1.0) < 1e-9 for i in range(len(prep["columns"])))
        add("correlation_matrix_valid", "pass" if ok else "fail",
            f"{len(prep['columns'])} variables; r range "
            f"[{min(vals):.3f}, {max(vals):.3f}]; diagonal = 1; colour scale fixed to [-1, 1]")
        add("colorbar_range_fixed", "pass", "diverging colour scale spans -1 to 1")
    elif chart == "heatmap":
        vals = [v for row in prep["matrix"] for v in row if v is not None]
        ok = abs(min(vals) - prep["vmin"]) < 1e-9 and abs(max(vals) - prep["vmax"]) < 1e-9
        add("heatmap_color_limits_match_data", "pass" if ok else "fail",
            f"colour range [{fmt_num(prep['vmin'], 5)}, {fmt_num(prep['vmax'], 5)}] equals "
            f"cell range [{fmt_num(min(vals), 5)}, {fmt_num(max(vals), 5)}]")
    elif chart == "composite":
        for p in prep["panels"]:
            sub = _consistency_checks(p["prep"], p["fig"], files, {})
            for c in sub:
                if c["check"] in ("y_axis_covers_data", "plotted_counts_match_used_rows",
                                  "box_statistics_recomputed", "bar_heights_match_raw_values",
                                  "histogram_counts_match_n", "correlation_matrix_valid",
                                  "heatmap_color_limits_match_data"):
                    checks.append({"check": f"panel_{p['id']}_{c['check']}",
                                   "status": c["status"], "detail": c["detail"]})

    enc = _encoding_summary(prep)
    if chart != "composite":
        add("greyscale_encoding", enc["status"],
            enc["detail"] or "no categorical colour encoding")
    # caption sanity
    cap = (captions or {}).get("en", "") + " " + (captions or {}).get("zh", "")
    if cap.strip():
        has_n = ("n =" in cap) or ("n=" in cap) or ("样本量" in cap)
        add("caption_reports_sample_size", "pass" if has_n else "fail",
            "caption contains n" if has_n else "caption does not state n")
        error_drawn = False
        if chart == "bar":
            error_drawn = any(s.get("err") is not None for s in prep.get("series", []))
        elif chart == "line":
            error_drawn = any(p.get("err") is not None for s in prep.get("series", [])
                              for p in s.get("points", []))
        if prep.get("error_type") not in (None, "none") and error_drawn:
            has_err = any(k in cap for k in ("SD", "SEM", "CI", "标准差", "标准误", "置信区间"))
            add("caption_defines_error_bars", "pass" if has_err else "fail",
                "error-bar definition present" if has_err else "error-bar definition missing")
        if prep.get("significance"):
            has_sig = any(k in cap for k in ("Holm", "p < 0.05", "p < 0.01", "显著性"))
            add("caption_reports_significance_method",
                "pass" if has_sig else "warn",
                "significance method/correction present" if has_sig
                else "significance method missing from caption")
    return checks


def render_figure(ds, fig, ctx, out_base, formats=None, dpi=None, renderer="auto"):
    """Prepare, render and QA one normalised figure spec. Returns a result record."""
    ctx = dict(ctx or {})
    env = ctx.get("env") or probe_environment()
    formats = list(formats or fig.get("formats", FORMATS_ALLOWED))
    formats = [f for f in FORMATS_ALLOWED if f in formats]
    dpi = int(dpi or fig.get("dpi", 300))
    prep = prepare_figure(ds, fig, ctx)
    if ctx.get("duplicates") is not None:
        prep["duplicates"] = ctx["duplicates"]
    has_cjk = _prep_has_cjk(prep)
    chosen = renderer
    warnings = []
    if renderer == "auto":
        if not env["modules"].get("matplotlib"):
            chosen = "svg"
            warnings.append("matplotlib not available; using the pure-SVG renderer")
        elif has_cjk and not env["cjk_fonts"].get("matplotlib"):
            chosen = "svg"
            warnings.append(
                "CJK labels requested but no CJK font is available to matplotlib; "
                "using the pure-SVG renderer to avoid missing-glyph boxes")
        else:
            chosen = "matplotlib"
    elif renderer == "matplotlib":
        if not env["modules"].get("matplotlib"):
            chosen = "svg"
            warnings.append("matplotlib requested but unavailable; fell back to pure SVG")
        elif has_cjk and not env["cjk_fonts"].get("matplotlib"):
            chosen = "svg"
            warnings.append(
                "CJK labels requested but no CJK font is available to matplotlib; "
                "used the pure-SVG renderer instead")
    elif renderer == "svg":
        chosen = "svg"
    else:
        raise SpecError(f"unknown renderer '{renderer}' (use auto/matplotlib/svg)")
    if chosen == "matplotlib":
        rendered = _mpl_render(prep, fig, out_base, formats, dpi, env, use_cjk=has_cjk)
    else:
        rendered = _svg_render(prep, fig, out_base, formats, dpi, env)
    files = rendered["files"]
    produced = [f for f in formats if f in files]
    missing = [f for f in formats if f not in files]
    captions = build_captions(fig, prep, ctx)
    checks = list(rendered["checks"])
    checks += _format_checks(files, produced, dpi)
    checks += _consistency_checks(prep, fig, files, captions)
    warnings = warnings + rendered["warnings"]
    lang = ctx.get("language") or prep.get("language", "en")
    caption = captions["en"] if lang != "zh" else captions["zh"]
    record = {
        "id": fig["id"],
        "chart": fig["chart"],
        "requested_chart": fig.get("_requested_chart"),
        "title": fig.get("title"),
        "caption": caption,
        "caption_en": captions["en"],
        "caption_zh": captions["zh"],
        "files": files,
        "formats": produced,
        "missing_formats": missing,
        "renderer": rendered["renderer"],
        "renderer_meta": rendered["meta"],
        "stats": figure_stats(fig, prep),
        "checks": checks,
        "warnings": warnings,
        "language": lang,
    }
    if fig.get("_rejection"):
        record["chart_rejection"] = fig["_rejection"]
    return record


# ---------------------------------------------------------------------------
# self-test
# ---------------------------------------------------------------------------


def self_test():
    import traceback
    tmp = Path(tempfile.mkdtemp(prefix="viz_engine_selftest_"))
    try:
        # --- statistics sanity
        p = t_sf_two_sided(2.0, 10)
        assert abs(p - 0.0734) < 2e-3, f"t two-sided p wrong: {p}"
        r, p, n = pearson([1, 2, 3, 4, 5], [2, 4, 6, 8, 11])
        assert 0.98 < r < 1.0 and n == 5, f"pearson wrong: {r}"
        rr = linear_regression([1, 2, 3, 4, 5], [2, 4, 6, 8, 10])
        assert abs(rr["slope"] - 2.0) < 1e-9 and abs(rr["r"] - 1.0) < 1e-9
        mw = mann_whitney([1, 2, 3], [4, 5, 6])
        assert 0.05 < mw["p"] < 0.2, f"mann-whitney exact p suspicious: {mw}"
        wt = welch_t([1, 2, 3, 4, 5], [2, 3, 4, 5, 6])
        assert 0.0 <= wt["p"] <= 1.0
        av = anova_oneway([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
        assert av["p"] < 0.01, f"anova p wrong: {av}"
        kw = kruskal_wallis([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
        assert kw["p"] < 0.05, f"kruskal p wrong: {kw}"
        adj = holm_adjust([0.01, 0.04, 0.03])
        assert abs(adj[0] - 0.03) < 1e-9 and abs(adj[1] - 0.06) < 1e-9
        # --- data loading: CSV / JSON / SQLite / xlsx-less path
        csv_path = tmp / "toy.csv"
        csv_path.write_text(
            "group,value,note\nA,1.0,x\nA,2.0,y\nA,,z\nB,2.5,p\nB,3.5,q\nB,4.5,r\n",
            encoding="utf-8")
        ds = load_dataset(csv_path)
        assert ds.n == 6 and len(ds.columns) == 3
        assert ds.types["value"]["dtype"] == "numeric"
        assert ds.types["value"]["missing"] == 1
        assert ds.types["group"]["dtype"] == "categorical"
        prof = profile_dataset(ds)
        assert prof["n_rows"] == 6 and prof["groups"]
        json_path = tmp / "toy.json"
        json_path.write_text(json.dumps({"records": [
            {"a": 1, "b": "x"}, {"a": 2, "b": "y"}]}), encoding="utf-8")
        assert load_dataset(json_path).n == 2
        db_path = tmp / "toy.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE t (g TEXT, v REAL)")
        conn.executemany("INSERT INTO t VALUES (?, ?)", [("A", 1.0), ("A", 2.0),
                                                         ("B", 3.0), ("B", 4.0)])
        conn.commit()
        conn.close()
        ds_db = load_dataset(db_path)
        assert ds_db.n == 4 and ds_db.table == "t"
        # --- auto spec + normalise + prepare + render
        task = "Compare value across group with boxplots and show individual points."
        spec_raw, rec = build_auto_spec([ds], task, {"case_id": "selftest"})
        assert spec_raw["figures"] and spec_raw["figures"][0]["chart"] in (
            "box", "violin", "strip", "bar")
        spec_norm, ctx = normalize_spec(spec_raw, [ds], {"case_id": "selftest",
                                                         "task_text": task})
        fig = spec_norm["figures"][0]
        ctx.update({"language": "en", "units": {}, "figure_number": 1,
                    "duplicates": prof["duplicate_rows"]})
        env = probe_environment()
        rec1 = render_figure(fig["_ds_obj"], fig, ctx, tmp / "fig1",
                             formats=["svg"], dpi=150, renderer="svg")
        assert Path(rec1["files"]["svg"]).exists()
        assert "n = " in rec1["caption_en"]
        assert not [c for c in rec1["checks"] if c["status"] == "fail"], rec1["checks"]
        if env["modules"].get("matplotlib"):
            rec2 = render_figure(fig["_ds_obj"], fig, ctx, tmp / "fig1_mpl",
                                 formats=fig["formats"], dpi=150, renderer="matplotlib")
            for fmt in fig["formats"]:
                assert fmt in rec2["files"], f"missing {fmt}"
            fails = [c for c in rec2["checks"] if c["status"] == "fail"]
            assert not fails, f"matplotlib checks failed: {fails}"
            assert rec2["stats"]["series"], "stats empty"
        # --- pie rejection
        raw_pie = {"figures": [{"chart": "pie", "x": "group", "y": "value"}]}
        spec_pie, _ = normalize_spec(raw_pie, [ds], {"task_text": "pie"})
        assert spec_pie["figures"][0]["chart"] == "bar"
        assert "_rejection" in spec_pie["figures"][0]
        # --- missing column must raise a clear error
        try:
            normalize_spec({"figures": [{"chart": "box", "x": "nope", "y": "value"}]},
                           [ds], {"task_text": ""})
            raise AssertionError("missing column did not raise")
        except SpecError:
            pass
        print("SELF-TEST OK viz_engine", VERSION)
        print("  temp dir:", tmp)
        return 0
    except Exception:
        traceback.print_exc()
        print("SELF-TEST FAILED viz_engine")
        return 1


# === APPEND POINT ===


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="viz_engine.py",
        description="FigureSmith core engine: data loading, statistics, chart "
                    "selection, rendering (matplotlib or pure-SVG), captions, QA.",
    )
    ap.add_argument("--self-test", action="store_true",
                    help="run the built-in self-test (no input files needed)")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args(argv)
    if args.version:
        print(f"viz_engine {VERSION}")
        return 0
    if args.self_test:
        return self_test()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

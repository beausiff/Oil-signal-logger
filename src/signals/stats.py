"""Pure python statistics for the leading indicator test: rank correlation, partial correlation, and the
circular shift test. No numpy so the report runs anywhere the repo runs.

Circular shift test: the feature series is rotated against the outcome series by every offset of at least
`min_shift` steps (no random numbers, so the result is reproducible). That keeps the feature's own
autocorrelation, the overlap of the outcome windows and the gaps, which a plain shuffle or a naive
t test would destroy or ignore. p = (1 + number of shifts at least as extreme) / (1 + shifts).
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

Vec = Sequence[Optional[float]]


def ranks(values: Sequence[Optional[float]]) -> List[Optional[float]]:
    idx = sorted((v, i) for i, v in enumerate(values) if v is not None)
    out: List[Optional[float]] = [None] * len(values)
    i = 0
    while i < len(idx):
        j = i
        while j + 1 < len(idx) and idx[j + 1][0] == idx[i][0]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            out[idx[k][1]] = avg
        i = j + 1
    return out


def pearson(x: Vec, y: Vec, min_n: int = 20) -> Optional[float]:
    n = sx = sy = sxx = syy = sxy = 0.0
    for a, b in zip(x, y):
        if a is None or b is None:
            continue
        n += 1
        sx += a
        sy += b
        sxx += a * a
        syy += b * b
        sxy += a * b
    if n < min_n:
        return None
    vx, vy = sxx - sx * sx / n, syy - sy * sy / n
    if vx <= 1e-12 or vy <= 1e-12:
        return None
    return (sxy - sx * sy / n) / math.sqrt(vx * vy)


def spearman(x: Vec, y: Vec, min_n: int = 20) -> Optional[float]:
    both = [(a, b) for a, b in zip(x, y) if a is not None and b is not None]
    if len(both) < min_n:
        return None
    return pearson(ranks([a for a, _ in both]), ranks([b for _, b in both]), min_n)


def shifted(x: Sequence, k: int) -> list:
    n = len(x)
    k %= n
    return list(x[-k:]) + list(x[:-k]) if k else list(x)


def shift_offsets(n: int, min_shift: int, max_shifts: int) -> List[int]:
    allowed = list(range(min_shift, n - min_shift + 1))
    if len(allowed) <= max_shifts:
        return allowed
    step = len(allowed) / float(max_shifts)
    return [allowed[int(i * step)] for i in range(max_shifts)]


def circular_shift_test(x: Vec, y: Vec, min_shift: int = 48, max_shifts: int = 600, controls: Sequence[Vec] = ()) -> dict:
    """Observed rank correlation (or partial rank correlation given `controls`) and its circular shift p value.
    Features are ranked once over their own non-missing values; each shift then recomputes the statistic over
    the pairs present. Returns {"n", "stat", "p", "shifts"}; stat None when too few pairs."""
    n = len(x)
    rx, ry = ranks(x), ranks(y)
    rz = [ranks(c) for c in controls]
    if rz:
        def stat(xv):
            return partial_corr(xv, ry, rz)
    else:
        def stat(xv):
            return pearson(xv, ry)
    obs = stat(rx)
    n_pairs = sum(1 for a, b in zip(rx, ry) if a is not None and b is not None)
    if obs is None:
        return {"n": n_pairs, "stat": None, "p": None, "shifts": 0}
    offs = shift_offsets(n, min_shift, max_shifts)
    extreme = used = 0
    for k in offs:
        s = stat(shifted(rx, k))
        if s is None:
            continue
        used += 1
        if abs(s) >= abs(obs) - 1e-12:
            extreme += 1
    return {"n": n_pairs, "stat": obs, "p": (1 + extreme) / (1 + used) if used else None, "shifts": used}


def _solve(a: List[List[float]], b: List[float]) -> Optional[List[float]]:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[piv][c]) < 1e-12:
            return None
        m[c], m[piv] = m[piv], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def residuals(y: Vec, zs: Sequence[Vec]) -> List[Optional[float]]:
    """OLS residuals of y on an intercept and the zs, over rows where all are present; None elsewhere."""
    rows = [i for i in range(len(y)) if y[i] is not None and all(z[i] is not None for z in zs)]
    out: List[Optional[float]] = [None] * len(y)
    k = len(zs) + 1
    if len(rows) < k + 10:
        return out
    xtx = [[0.0] * k for _ in range(k)]
    xty = [0.0] * k
    for i in rows:
        v = [1.0] + [z[i] for z in zs]
        for a in range(k):
            xty[a] += v[a] * y[i]
            for b in range(k):
                xtx[a][b] += v[a] * v[b]
    beta = _solve(xtx, xty)
    if beta is None:
        return out
    for i in rows:
        out[i] = y[i] - beta[0] - sum(beta[j + 1] * zs[j][i] for j in range(len(zs)))
    return out


def partial_corr(x: Vec, y: Vec, zs: Sequence[Vec]) -> Optional[float]:
    rows_ok = [i for i in range(len(x)) if x[i] is not None and y[i] is not None and all(z[i] is not None for z in zs)]
    if len(rows_ok) < len(zs) + 12:
        return None
    keep = set(rows_ok)
    xs = [x[i] if i in keep else None for i in range(len(x))]
    ys = [y[i] if i in keep else None for i in range(len(y))]
    zk = [[z[i] if i in keep else None for i in range(len(z))] for z in zs]
    return pearson(residuals(xs, zk), residuals(ys, zk), min_n=len(zs) + 12)


def sign_hit_rate(x: Vec, y: Vec) -> Tuple[Optional[float], int]:
    hits = tot = 0
    for a, b in zip(x, y):
        if a is None or b is None or a == 0 or b == 0:
            continue
        tot += 1
        hits += (a > 0) == (b > 0)
    return (hits / tot if tot else None), tot


def mean(xs: Sequence[Optional[float]]) -> Optional[float]:
    v = [x for x in xs if x is not None]
    return sum(v) / len(v) if v else None


def stdev(xs: Sequence[Optional[float]]) -> Optional[float]:
    v = [x for x in xs if x is not None]
    if len(v) < 3:
        return None
    m = sum(v) / len(v)
    return math.sqrt(sum((a - m) ** 2 for a in v) / (len(v) - 1))

"""Exact clock-calibration math for single-station timing quality control.

Clock model (per session, shared by every coverage segment of one station):

    UTC = a * local_ms + b,   with the drift bound  |a - 1| <= 500 ppm.

Each calibration point says: at the station-local reading ``local_ms`` the
true UTC instant lies inside the CLOSED interval ``[utc_lo_ms, utc_hi_ms]``.
A parameter pair ``(a, b)`` is feasible iff it satisfies every calibration
point and the drift bound.  If no pair satisfies all points, the whole
submitted batch is rejected and the previously committed set is kept.

For a merged coverage segment ``[c, e)`` (local ms, half-open) we report

* corrected start  ``a*c + b``  -- its achievable [lo, hi] over the feasible
  parameter set, and
* duration         ``(a*e + b) - (a*c + b) = a*(e - c)`` -- the SAME pair
  ``(a, b)`` maps both segment ends (``b`` cancels), so the duration bounds
  are ``a_lo*L .. a_hi*L`` with ``L = e - c``; the two ends never mix
  parameters from different feasible pairs.

All arithmetic uses :class:`fractions.Fraction`, so the reported bounds are
exact; they are only converted to float at the API boundary.

Implementation: for a candidate slope ``a`` the offset ``b`` must satisfy
``L(a) <= b <= U(a)`` with

    L(a) = max_i (utc_lo_i - a*t_i)   (upper envelope of lines in ``a``)
    U(a) = min_i (utc_hi_i - a*t_i)   (lower envelope of lines in ``a``)

The feasible slopes are ``{a in [1-eps, 1+eps] : L(a) <= U(a)}`` -- an
interval because ``U - L`` is concave.  Envelopes are built in
``O(P log P)``; each objective is then evaluated at envelope breakpoints,
which is exact for piecewise-linear objectives.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Iterable, Optional

DRIFT_PPM = 500
EPSILON = Fraction(DRIFT_PPM, 1_000_000)
A_LO_BOUND = 1 - EPSILON
A_HI_BOUND = 1 + EPSILON

# A calibration point: (local_ms, utc_lo_ms, utc_hi_ms), all integer ms.
PointTuple = tuple[int, int, int]

# Envelope segment: (slope, intercept, x_from); x_from=None means -inf.
_EnvSeg = tuple[Fraction, Fraction, Optional[Fraction]]


def _upper_envelope(lines: Iterable[tuple[Fraction, Fraction]]) -> list[_EnvSeg]:
    """Upper envelope (pointwise max) of lines ``y = m*x + k``.

    Returns segments ``[(m, k, x_from), ...]`` with strictly increasing
    slopes and strictly increasing ``x_from``; the first ``x_from`` is
    ``None`` (-inf) and each line is the maximum on
    ``[x_from, next_x_from)``.  Exact rational arithmetic throughout.
    """
    pts: list[tuple[Fraction, Fraction]] = []
    for m, k in sorted(lines, key=lambda lk: (lk[0], lk[1])):
        if pts and pts[-1][0] == m:
            # Same slope: only the larger intercept can ever be on top.
            if k <= pts[-1][1]:
                continue
            pts.pop()
        pts.append((m, k))

    env: list[list] = []  # [m, k, x_from]
    for m, k in pts:
        x_from: Optional[Fraction] = None
        while env:
            m2, k2, x2 = env[-1]
            # Slopes are strictly increasing, so m > m2 and the new line
            # overtakes env[-1] at x = (k2 - k) / (m - m2).
            x = (k2 - k) / (m - m2)
            if x2 is None or x > x2:
                x_from = x
                break
            # env[-1] is never the maximum: the new line overtakes it at or
            # before the point where env[-1] itself becomes maximal.
            env.pop()
        env.append([m, k, x_from])
    return [(m, k, x) for m, k, x in env]


def _line_at(env: list[_EnvSeg], x: Fraction) -> tuple[Fraction, Fraction]:
    """Return the (slope, intercept) of the envelope line active at ``x``."""
    chosen = env[0]
    for seg in env:
        x_from = seg[2]
        if x_from is None or x_from <= x:
            chosen = seg
        else:
            break
    return chosen[0], chosen[1]


def _value_at(env: list[_EnvSeg], x: Fraction) -> Fraction:
    m, k = _line_at(env, x)
    return m * x + k


class CalibrationModel:
    """Feasible ``(a, b)`` set induced by one station's calibration points.

    The stored (committed) point sets are feasible by construction -- the
    service rejects infeasible batches -- but this class computes
    feasibility explicitly so callers can check candidate batches before
    committing them.
    """

    def __init__(self, points: Iterable[PointTuple]):
        self._points: list[tuple[Fraction, Fraction, Fraction]] = [
            (Fraction(t), Fraction(lo), Fraction(hi)) for t, lo, hi in points
        ]
        self.point_count = len(self._points)
        self._built = False
        self._feas: Optional[tuple[Fraction, Fraction]] = None
        self._L_env: list[_EnvSeg] = []
        self._U_env: list[_EnvSeg] = []

    # ------------------------------------------------------------------
    # Core geometry
    # ------------------------------------------------------------------

    def _build(self) -> None:
        if self._built:
            return
        self._built = True
        if not self._points:
            return
        # L(a) = max_i (lo_i - t_i*a): upper envelope of slopes -t_i.
        self._L_env = _upper_envelope([(-t, lo) for t, lo, _hi in self._points])
        # U(a) = min_i (hi_i - t_i*a) = -max_i (t_i*a - hi_i).
        neg = _upper_envelope([(t, -hi) for t, _lo, hi in self._points])
        self._U_env = [(-m, -k, x) for m, k, x in neg]
        self._feas = self._feasible_interval()

    def _feasible_interval(self) -> Optional[tuple[Fraction, Fraction]]:
        """Exact feasible slope interval ``[a_min, a_max]`` or ``None``."""
        bps = {A_LO_BOUND, A_HI_BOUND}
        for env in (self._L_env, self._U_env):
            for _m, _k, x in env:
                if x is not None and A_LO_BOUND < x < A_HI_BOUND:
                    bps.add(x)
        xs = sorted(bps)

        a_min: Optional[Fraction] = None
        a_max: Optional[Fraction] = None
        for p, q in zip(xs, xs[1:]):
            lm, lk = _line_at(self._L_env, p)
            um, uk = _line_at(self._U_env, p)
            gm, gk = um - lm, uk - lk  # g(a) = U(a) - L(a) on [p, q]
            gp = gm * p + gk
            gq = gm * q + gk
            if gp >= 0 and gq >= 0:
                lo_cand, hi_cand = p, q
            elif gp >= 0:
                # g drops below zero inside the piece; root at -gk/gm (gm < 0).
                r = -gk / gm
                lo_cand, hi_cand = p, r
            elif gq >= 0:
                # g rises into feasibility; root at -gk/gm (gm > 0).
                r = -gk / gm
                lo_cand, hi_cand = r, q
            else:
                continue
            a_min = lo_cand if a_min is None else min(a_min, lo_cand)
            a_max = hi_cand if a_max is None else max(a_max, hi_cand)
        if a_min is None:
            return None
        return a_min, a_max

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def feasible(self) -> bool:
        """True iff some (a, b) within the drift bound satisfies all points."""
        self._build()
        return self._feas is not None

    def a_range(self) -> tuple[Fraction, Fraction]:
        """Exact ``(a_min, a_max)`` projection of the feasible set."""
        self._build()
        if self._feas is None:
            raise ValueError("calibration point set is infeasible or empty")
        return self._feas

    def map_range(self, local_ms: int) -> tuple[Fraction, Fraction]:
        """Exact achievable range of ``a*local_ms + b`` over the feasible set.

        The lower bound minimizes the convex piecewise-linear function
        ``a*c + L(a)``; the upper bound maximizes the concave
        ``a*c + U(a)``.  Extrema of piecewise-linear functions are attained
        at breakpoints or interval ends, so evaluating exactly those points
        is exact.
        """
        a_min, a_max = self.a_range()
        c = Fraction(local_ms)

        lo_candidates = [
            a_min * c + _value_at(self._L_env, a_min),
            a_max * c + _value_at(self._L_env, a_max),
        ]
        for m, k, x in self._L_env:
            if x is not None and a_min < x < a_max:
                lo_candidates.append(x * c + m * x + k)

        hi_candidates = [
            a_min * c + _value_at(self._U_env, a_min),
            a_max * c + _value_at(self._U_env, a_max),
        ]
        for m, k, x in self._U_env:
            if x is not None and a_min < x < a_max:
                hi_candidates.append(x * c + m * x + k)

        return min(lo_candidates), max(hi_candidates)

    def duration_range(self, length_ms: int) -> tuple[Fraction, Fraction]:
        """Exact UTC duration range of a local span of ``length_ms`` ms.

        Both segment ends are mapped with the SAME feasible pair (a, b), so
        the duration is ``a * length_ms`` (``b`` cancels) and the bounds are
        ``a_min * L`` / ``a_max * L`` -- never a mix of different pairs.
        """
        a_min, a_max = self.a_range()
        L = Fraction(length_ms)
        return a_min * L, a_max * L

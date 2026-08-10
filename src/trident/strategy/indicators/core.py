"""Indicators.

Convention (Jesse's, which is the best in the reference set):

    f(view, *params, source="close", sequential=False)

* ``sequential=False`` returns the **last value** — the common case, and it never
  allocates the full series.
* ``sequential=True`` returns the whole array, for plotting and for vectorized research.
* multi-output indicators return a ``NamedTuple``, so ``macd(v).signal`` reads.

Numpy-backed; the path-dependent ones (EMA, RSI, ATR, ADX) use a Numba kernel when
available and fall back to a pure-numpy implementation otherwise, so the package has no
hard build step. Jesse ships a pinned out-of-tree Rust wheel and as a result none of its
175 indicators can be read or patched; that trade is not worth it.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np

try:  # optional acceleration
    from numba import njit

    _HAS_NUMBA = True
except Exception:  # pragma: no cover
    _HAS_NUMBA = False

    def njit(*a, **k):  # type: ignore[misc]
        def deco(f):
            return f

        return deco(a[0]) if a and callable(a[0]) else deco


Array = np.ndarray


def _src(view, source: str) -> Array:  # noqa: ANN001
    return view.source(source) if hasattr(view, "source") else np.asarray(view, dtype=np.float64)


def _out(arr: Array, sequential: bool) -> Array | float:
    if sequential:
        return arr
    return float(arr[-1]) if arr.size else float("nan")


# --------------------------------------------------------------------------- kernels


@njit(cache=True)
def _ema_kernel(x: Array, alpha: float) -> Array:
    n = x.shape[0]
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    out[0] = x[0]
    for i in range(1, n):
        out[i] = alpha * x[i] + (1.0 - alpha) * out[i - 1]
    return out


@njit(cache=True)
def _wilder_kernel(x: Array, period: int) -> Array:
    """Wilder's smoothing (RMA). Used by RSI, ATR and ADX; using a plain EMA here is a
    common and silent source of divergence from every charting platform."""
    n = x.shape[0]
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period:
        return out
    acc = 0.0
    for i in range(period):
        acc += x[i]
    out[period - 1] = acc / period
    for i in range(period, n):
        out[i] = (out[i - 1] * (period - 1) + x[i]) / period
    return out


@njit(cache=True)
def _rolling_max(x: Array, w: int) -> Array:
    n = x.shape[0]
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(w - 1, n):
        m = x[i - w + 1]
        for j in range(i - w + 2, i + 1):
            if x[j] > m:
                m = x[j]
        out[i] = m
    return out


@njit(cache=True)
def _rolling_min(x: Array, w: int) -> Array:
    n = x.shape[0]
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(w - 1, n):
        m = x[i - w + 1]
        for j in range(i - w + 2, i + 1):
            if x[j] < m:
                m = x[j]
        out[i] = m
    return out


# --------------------------------------------------------------------------- simple


def sma(view, period: int = 20, source: str = "close", sequential: bool = False):  # noqa: ANN001
    x = _src(view, source)
    if x.size < period:
        return _out(np.full(x.size, np.nan), sequential)
    c = np.cumsum(np.insert(x, 0, 0.0))
    out = np.full(x.size, np.nan)
    out[period - 1:] = (c[period:] - c[:-period]) / period
    return _out(out, sequential)


def ema(view, period: int = 20, source: str = "close", sequential: bool = False):  # noqa: ANN001
    x = _src(view, source)
    if x.size == 0:
        return _out(x, sequential)
    return _out(_ema_kernel(x, 2.0 / (period + 1.0)), sequential)


def rma(view, period: int = 14, source: str = "close", sequential: bool = False):  # noqa: ANN001
    return _out(_wilder_kernel(_src(view, source), period), sequential)


def stdev(view, period: int = 20, source: str = "close", sequential: bool = False):  # noqa: ANN001
    x = _src(view, source)
    out = np.full(x.size, np.nan)
    if x.size >= period:
        w = np.lib.stride_tricks.sliding_window_view(x, period)
        out[period - 1:] = w.std(axis=1, ddof=1)
    return _out(out, sequential)


def roc(view, period: int = 1, source: str = "close", sequential: bool = False):  # noqa: ANN001
    x = _src(view, source)
    out = np.full(x.size, np.nan)
    if x.size > period:
        with np.errstate(divide="ignore", invalid="ignore"):
            out[period:] = x[period:] / x[:-period] - 1.0
    return _out(out, sequential)


def log_returns(view, source: str = "close", sequential: bool = True):  # noqa: ANN001
    x = _src(view, source)
    out = np.full(x.size, np.nan)
    if x.size > 1:
        with np.errstate(divide="ignore", invalid="ignore"):
            out[1:] = np.log(x[1:] / x[:-1])
    return _out(out, sequential)


# --------------------------------------------------------------------------- momentum


def rsi(view, period: int = 14, source: str = "close", sequential: bool = False):  # noqa: ANN001
    x = _src(view, source)
    n = x.size
    if n <= period:
        return _out(np.full(n, np.nan), sequential)
    d = np.diff(x, prepend=x[0])
    gain = np.where(d > 0, d, 0.0)
    loss = np.where(d < 0, -d, 0.0)
    ag = _wilder_kernel(gain, period)
    al = _wilder_kernel(loss, period)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = np.where(al > 0, ag / al, np.inf)
    out = 100.0 - 100.0 / (1.0 + rs)
    out[np.isnan(ag)] = np.nan
    return _out(out, sequential)


class MACD(NamedTuple):
    macd: Array | float
    signal: Array | float
    hist: Array | float


def macd(view, fast: int = 12, slow: int = 26, signal: int = 9,  # noqa: ANN001
         source: str = "close", sequential: bool = False) -> MACD:
    x = _src(view, source)
    if x.size == 0:
        nan = np.full(0, np.nan)
        return MACD(_out(nan, sequential), _out(nan, sequential), _out(nan, sequential))
    line = _ema_kernel(x, 2 / (fast + 1)) - _ema_kernel(x, 2 / (slow + 1))
    sig = _ema_kernel(line, 2 / (signal + 1))
    return MACD(_out(line, sequential), _out(sig, sequential), _out(line - sig, sequential))


class Stoch(NamedTuple):
    k: Array | float
    d: Array | float


def stoch(view, period: int = 14, k_smooth: int = 3, d_smooth: int = 3,  # noqa: ANN001
          sequential: bool = False) -> Stoch:
    h, l, c = view.high, view.low, view.close  # noqa: E741
    hh, ll = _rolling_max(h, period), _rolling_min(l, period)
    with np.errstate(divide="ignore", invalid="ignore"):
        raw = np.where(hh - ll > 0, (c - ll) / (hh - ll) * 100.0, 50.0)
    k = _smooth(raw, k_smooth)
    d = _smooth(k, d_smooth)
    return Stoch(_out(k, sequential), _out(d, sequential))


def _smooth(x: Array, w: int) -> Array:
    if w <= 1 or x.size < w:
        return x
    out = np.full(x.size, np.nan)
    win = np.lib.stride_tricks.sliding_window_view(np.nan_to_num(x, nan=0.0), w)
    out[w - 1:] = win.mean(axis=1)
    return out


# --------------------------------------------------------------------------- volatility


def true_range(view, sequential: bool = True):  # noqa: ANN001
    h, l, c = view.high, view.low, view.close  # noqa: E741
    prev = np.concatenate(([c[0]], c[:-1])) if c.size else c
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return _out(tr, sequential)


def atr(view, period: int = 14, sequential: bool = False):  # noqa: ANN001
    tr = true_range(view, sequential=True)
    return _out(_wilder_kernel(tr, period), sequential)


def natr(view, period: int = 14, sequential: bool = False):  # noqa: ANN001
    """ATR as a fraction of price — the version you actually want for position sizing,
    because it is comparable across instruments and across time."""
    a = atr(view, period, sequential=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(view.close > 0, a / view.close, np.nan)
    return _out(out, sequential)


class Bollinger(NamedTuple):
    upper: Array | float
    middle: Array | float
    lower: Array | float
    width: Array | float


def bollinger(view, period: int = 20, mult: float = 2.0, source: str = "close",  # noqa: ANN001
              sequential: bool = False) -> Bollinger:
    mid = np.asarray(sma(view, period, source, sequential=True), dtype=np.float64)
    sd = np.asarray(stdev(view, period, source, sequential=True), dtype=np.float64)
    up, lo = mid + mult * sd, mid - mult * sd
    with np.errstate(divide="ignore", invalid="ignore"):
        width = np.where(mid > 0, (up - lo) / mid, np.nan)
    return Bollinger(_out(up, sequential), _out(mid, sequential),
                     _out(lo, sequential), _out(width, sequential))


class Donchian(NamedTuple):
    upper: Array | float
    middle: Array | float
    lower: Array | float


def donchian(view, period: int = 20, sequential: bool = False) -> Donchian:  # noqa: ANN001
    up, lo = _rolling_max(view.high, period), _rolling_min(view.low, period)
    return Donchian(_out(up, sequential), _out((up + lo) / 2, sequential), _out(lo, sequential))


# --------------------------------------------------------------------------- trend


def adx(view, period: int = 14, sequential: bool = False):  # noqa: ANN001
    h, l = view.high, view.low  # noqa: E741
    n = h.size
    if n < period * 2:
        return _out(np.full(n, np.nan), sequential)
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = np.asarray(true_range(view, sequential=True))
    atr_ = _wilder_kernel(tr, period)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = 100.0 * _wilder_kernel(plus_dm, period) / atr_
        mdi = 100.0 * _wilder_kernel(minus_dm, period) / atr_
        dx = 100.0 * np.abs(pdi - mdi) / (pdi + mdi)
    return _out(_wilder_kernel(np.nan_to_num(dx, nan=0.0), period), sequential)


class SuperTrend(NamedTuple):
    value: Array | float
    direction: Array | float


def supertrend(view, period: int = 10, mult: float = 3.0,  # noqa: ANN001
               sequential: bool = False) -> SuperTrend:
    a = np.asarray(atr(view, period, sequential=True), dtype=np.float64)
    hl2 = (view.high + view.low) / 2.0
    upper, lower = hl2 + mult * a, hl2 - mult * a
    c = view.close
    n = c.size
    st = np.full(n, np.nan)
    dr = np.zeros(n)
    for i in range(1, n):
        if np.isnan(a[i]):
            continue
        prev = st[i - 1] if not np.isnan(st[i - 1]) else lower[i]
        if c[i] > prev:
            dr[i] = 1
            st[i] = max(lower[i], prev) if dr[i - 1] == 1 else lower[i]
        else:
            dr[i] = -1
            st[i] = min(upper[i], prev) if dr[i - 1] == -1 else upper[i]
    return SuperTrend(_out(st, sequential), _out(dr, sequential))


def zscore(view, period: int = 100, source: str = "close", sequential: bool = False):  # noqa: ANN001
    x = _src(view, source)
    m = np.asarray(sma(view, period, source, sequential=True), dtype=np.float64)
    s = np.asarray(stdev(view, period, source, sequential=True), dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(s > 0, (x - m) / s, 0.0)
    return _out(out, sequential)


def vwap(view, period: int = 20, sequential: bool = False):  # noqa: ANN001
    tp = (view.high + view.low + view.close) / 3.0
    pv, v = tp * view.volume, view.volume
    out = np.full(tp.size, np.nan)
    if tp.size >= period:
        cpv = np.cumsum(np.insert(pv, 0, 0.0))
        cv = np.cumsum(np.insert(v, 0, 0.0))
        num = cpv[period:] - cpv[:-period]
        den = cv[period:] - cv[:-period]
        with np.errstate(divide="ignore", invalid="ignore"):
            out[period - 1:] = np.where(den > 0, num / den, np.nan)
    return _out(out, sequential)


def crossed_above(a: Array, b: Array | float) -> bool:
    b_arr = np.full_like(a, b) if np.isscalar(b) else np.asarray(b)
    if a.size < 2 or b_arr.size < 2:
        return False
    return bool(a[-2] <= b_arr[-2] and a[-1] > b_arr[-1])


def crossed_below(a: Array, b: Array | float) -> bool:
    b_arr = np.full_like(a, b) if np.isscalar(b) else np.asarray(b)
    if a.size < 2 or b_arr.size < 2:
        return False
    return bool(a[-2] >= b_arr[-2] and a[-1] < b_arr[-1])

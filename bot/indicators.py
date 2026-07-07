"""Индикаторы: EMA, MACD(12,26,9), ATR, кресты/импульсы MACD, свечные паттерны.

Все функции работают с pandas и не имеют побочных эффектов.
Вся логика считается ТОЛЬКО по закрытым свечам — незакрытую свечу в df не передавать.
"""
import numpy as np
import pandas as pd

from bot import config as cfg


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def macd(close: pd.Series) -> pd.DataFrame:
    """MACD на EMA. Колонки: macd, signal, hist."""
    line = ema(close, cfg.MACD_FAST) - ema(close, cfg.MACD_SLOW)
    sig = line.ewm(span=cfg.MACD_SIGNAL, adjust=False).mean()
    return pd.DataFrame({"macd": line, "signal": sig, "hist": line - sig})


def atr(df: pd.DataFrame, period: int | None = None) -> pd.Series:
    """ATR: SMA истинного диапазона за period свечей."""
    period = period or cfg.ATR_PERIOD
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(period).mean()


def macd_cross_age(m: pd.DataFrame) -> tuple[str | None, int | None]:
    """Последний крест macd/signal: ('up'|'down', возраст в свечах от последней закрытой).

    Возраст 0 = крест на последней закрытой свече.
    """
    diff = np.sign((m["macd"] - m["signal"]).to_numpy())
    for age in range(len(diff) - 1):
        i = len(diff) - 1 - age
        if diff[i] != 0 and diff[i - 1] != 0 and diff[i] != diff[i - 1]:
            return ("up" if diff[i] > 0 else "down"), age
    return None, None


def hist_impulse(m: pd.DataFrame, close: float) -> str | None:
    """Импульс гистограммы: 'bull' | 'bear' | None.

    bull: hist > 0, растёт HIST_IMPULSE_BARS свечей подряд, и линия MACD
    выше нуля либо не глубже MACD_NEAR_ZERO_PCT*цена под ним — один тик
    вверх в глубокой медвежьей зоне импульсом не считается. bear — зеркально.
    """
    h = m["hist"]
    if len(h) < cfg.HIST_IMPULSE_BARS + 1:
        return None
    last = float(h.iloc[-1])
    if last == 0 or np.isnan(last):
        return None

    tail = h.iloc[-(cfg.HIST_IMPULSE_BARS + 1):].to_numpy()
    line = float(m["macd"].iloc[-1])
    zero_tol = cfg.MACD_NEAR_ZERO_PCT * close

    if last > 0 and bool(np.all(np.diff(tail) > 0)) and line > -zero_tol:
        return "bull"
    if last < 0 and bool(np.all(np.diff(tail) < 0)) and line < zero_tol:
        return "bear"
    return None


def macd_recovery(m: pd.DataFrame) -> str | None:
    """Разворот MACD из «чужой» зоны: 'bull' | 'bear' | None.

    bull: линия MACD ниже нуля, но гистограмма растёт HIST_IMPULSE_BARS свечей
    подряд — давление медведей ослабевает (недельный сетап со скриншота 6).
    bear — зеркально. Более ранний и слабый признак, чем hist_impulse.
    """
    h = m["hist"]
    if len(h) < cfg.HIST_IMPULSE_BARS + 1:
        return None
    tail = h.iloc[-(cfg.HIST_IMPULSE_BARS + 1):].to_numpy()
    if np.isnan(tail).any():
        return None
    line = float(m["macd"].iloc[-1])
    if line < 0 and bool(np.all(np.diff(tail) > 0)):
        return "bull"
    if line > 0 and bool(np.all(np.diff(tail) < 0)):
        return "bear"
    return None


def candle_pattern(o: float, h: float, l: float, c: float) -> str | None:
    """Разворотный паттерн последней закрытой свечи: 'doji' | 'hammer' | 'star' | None.

    doji — нерешительность (тело <= DOJI_BODY_MAX диапазона), направление
    определяет контекст (какая EMA рядом). hammer — длинная нижняя тень
    (бессилие продавцов, бычий). star (падающая звезда) — зеркально медвежий.
    """
    rng = h - l
    if rng <= 0:
        return None
    body = abs(c - o)
    upper = h - max(o, c)
    lower = min(o, c) - l
    # молот/звезда специфичнее доджи: доджи с длинной тенью — это они же
    if (lower >= cfg.HAMMER_WICK_BODY * body
            and lower >= cfg.HAMMER_WICK_RANGE * rng
            and upper <= cfg.HAMMER_OPP_MAX * rng):
        return "hammer"
    if (upper >= cfg.HAMMER_WICK_BODY * body
            and upper >= cfg.HAMMER_WICK_RANGE * rng
            and lower <= cfg.HAMMER_OPP_MAX * rng):
        return "star"
    if body <= cfg.DOJI_BODY_MAX * rng:
        return "doji"
    return None

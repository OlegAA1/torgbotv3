"""Мультитаймфреймовый сигнал long/short (стратегия со скриншотов, см. README).

Каждый ТФ из TIMEFRAMES получает балл в пользу лонга (+) или шорта (-):
  * свежий крест MACD (не старше MACD_CROSS_MAX_AGE свечей своего ТФ)  +-1.0
  * иначе импульс гистограммы                                          +-0.7
  * иначе разворот MACD из «чужой» зоны (линия под нулём, hist растёт)  +-0.5
  * цена относительно EMA50 и EMA200 своего ТФ                    по +-0.3
  * разворотная свеча (доджи/молот/звезда) у EMA20/50/200               +-0.5

Итог = сумма баллов с весами TF_WEIGHTS, нормированная к [-1, +1].
Сигнал требует ВСЕ условия сразу:
  1) |итог| >= SCORE_THRESHOLD;
  2) триггер на ENTRY_TF: свежий крест MACD или импульс гистограммы в сторону сделки;
  3) разворотная свеча у EMA хотя бы на PATTERN_MIN_COUNT из PATTERN_TFS;
  4) старшие ТФ (D+W) не голосуют против (SENIOR_VETO);
  5) есть цель: ближайшая дневная EMA по ходу сделки (или экстремум
     TP_FALLBACK_DAYS дневных свечей, если цена уже за всеми EMA).

check() всегда возвращает SignalCheck со значениями всех факторов —
в журнал пишется каждая проверка, даже без сигнала.
"""
import logging
from dataclasses import dataclass, field

import pandas as pd

from bot import config as cfg
from bot import indicators as ind

log = logging.getLogger("bot.signals")

# максимум модуля балла одного ТФ: 1.0 (MACD) + 0.3 + 0.3 (EMA) + 0.5 (паттерн)
SCORE_MAX_PER_TF = 2.1


@dataclass
class TFView:
    """Разбор одного таймфрейма по последней закрытой свече."""
    tf: str
    close: float
    ema20: float | None
    ema50: float | None
    ema200: float | None
    macd: float
    macd_signal: float
    hist: float
    cross_dir: str | None      # 'up' | 'down'
    cross_age: int | None
    impulse: str | None        # 'bull' | 'bear'
    recovery: str | None       # 'bull' | 'bear' — разворот из «чужой» зоны
    pattern: str | None        # 'doji' | 'hammer' | 'star'
    pattern_side: str | None   # 'bull' | 'bear' — паттерн у EMA, засчитан в эту сторону
    pattern_ema: int | None    # период EMA, у которой найден паттерн
    atr: float | None
    score: float = 0.0         # балл ТФ, лонг положительный


@dataclass
class SignalCheck:
    ts: pd.Timestamp
    symbol: str
    close: float
    score: float               # нормированный итог, -1..+1
    views: dict[str, TFView] = field(default_factory=dict)
    senior_score: float = 0.0  # взвешенный голос D+W (ненормированный)
    entry_trigger: str | None = None   # 'cross' | 'impulse' на ENTRY_TF
    patterns: list[str] = field(default_factory=list)  # 'D:hammer@EMA20', ...
    tp_target: float | None = None
    tp_source: str | None = None       # 'EMA20' | 'EMA50' | 'EMA200' | 'swing'
    atr: float | None = None           # ATR рабочего ТФ
    direction: str | None = None       # 'long' | 'short' | None — итог
    reasons: list[str] = field(default_factory=list)   # почему сигнала нет


class Deduper:
    """Не повторять сигнал (символ, направление) SIGNAL_DEDUP_BARS свечей ENTRY_TF."""

    def __init__(self):
        self._seen: dict[tuple[str, str], pd.Timestamp] = {}

    def is_dup(self, symbol: str, direction: str, ts: pd.Timestamp) -> bool:
        key = (symbol, direction)
        first = self._seen.get(key)
        bar = pd.Timedelta(minutes=cfg.TF_MINUTES[cfg.ENTRY_TF])
        if first is not None and ts - first < cfg.SIGNAL_DEDUP_BARS * bar:
            return True
        self._seen[key] = ts
        return False


def _pattern_context(df: pd.DataFrame, pattern: str,
                     emas: dict[int, float | None],
                     atr_val: float | None) -> tuple[str | None, int | None]:
    """Сторона паттерна по контексту EMA: (side 'bull'|'bear'|None, период EMA).

    Молот у EMA, тестируемой снизу вверх ценой (EMA в зоне лоя), — бычий.
    Звезда у EMA над ценой — медвежья. Доджи — по положению ближайшей EMA:
    EMA под свечой = тест поддержки (бычий), над свечой = тест сопротивления.
    """
    if atr_val is None or not atr_val > 0:
        return None, None
    zone = cfg.EMA_ZONE_ATR * atr_val
    high = float(df["high"].iloc[-1])
    low = float(df["low"].iloc[-1])
    close = float(df["close"].iloc[-1])

    best_side, best_period, best_dist = None, None, float("inf")
    for period, e in emas.items():
        if e is None:
            continue
        if pattern in ("doji", "hammer"):
            dist = abs(low - e)
            if dist <= zone and e <= close and dist < best_dist:
                best_side, best_period, best_dist = "bull", period, dist
        if pattern in ("doji", "star"):
            dist = abs(high - e)
            if dist <= zone and e >= close and dist < best_dist:
                best_side, best_period, best_dist = "bear", period, dist
    return best_side, best_period


def analyze_tf(df: pd.DataFrame, tf: str) -> TFView | None:
    """Разбор одного ТФ. None, если истории мало даже для MACD."""
    if len(df) < cfg.MACD_SLOW + cfg.MACD_SIGNAL:
        return None
    close_s = df["close"]
    close = float(close_s.iloc[-1])

    emas: dict[int, float | None] = {}
    for period in (20, 50, 200):
        emas[period] = float(ind.ema(close_s, period).iloc[-1]) if len(df) >= period else None

    m = ind.macd(close_s)
    cross_dir, cross_age = ind.macd_cross_age(m)
    impulse = ind.hist_impulse(m, close)
    recovery = ind.macd_recovery(m)
    atr_val = float(ind.atr(df).iloc[-1]) if len(df) > cfg.ATR_PERIOD else None
    if atr_val is not None and not atr_val > 0:
        atr_val = None

    bar = df.iloc[-1]
    pattern = ind.candle_pattern(float(bar["open"]), float(bar["high"]),
                                 float(bar["low"]), float(bar["close"]))
    pattern_side, pattern_ema = (None, None)
    if pattern is not None:
        pattern_side, pattern_ema = _pattern_context(df, pattern, emas, atr_val)

    score = 0.0
    fresh = cross_age is not None and cross_age <= cfg.MACD_CROSS_MAX_AGE
    if fresh and cross_dir == "up":
        score += 1.0
    elif fresh and cross_dir == "down":
        score -= 1.0
    elif impulse == "bull":
        score += 0.7
    elif impulse == "bear":
        score -= 0.7
    elif recovery == "bull":
        score += 0.5
    elif recovery == "bear":
        score -= 0.5

    for period in (50, 200):
        e = emas[period]
        if e is not None:
            score += 0.3 if close > e else -0.3

    if pattern_side == "bull":
        score += 0.5
    elif pattern_side == "bear":
        score -= 0.5

    return TFView(
        tf=tf, close=close,
        ema20=emas[20], ema50=emas[50], ema200=emas[200],
        macd=float(m["macd"].iloc[-1]), macd_signal=float(m["signal"].iloc[-1]),
        hist=float(m["hist"].iloc[-1]),
        cross_dir=cross_dir, cross_age=cross_age,
        impulse=impulse, recovery=recovery,
        pattern=pattern, pattern_side=pattern_side, pattern_ema=pattern_ema,
        atr=atr_val, score=score,
    )


def _tp_target(view_d: TFView, df_d: pd.DataFrame,
               direction: str, price: float) -> tuple[float | None, str | None]:
    """Цель тейка: ближайшая дневная EMA по ходу сделки, иначе дневной экстремум.

    Как на скриншоте 5: тейк у EMA50 1D — ближайшего сопротивления над ценой.
    Если цена уже выше (ниже) всех дневных EMA — целимся в экстремум
    последних TP_FALLBACK_DAYS дневных свечей.
    """
    emas = {20: view_d.ema20, 50: view_d.ema50, 200: view_d.ema200}
    if direction == "long":
        floor = price * (1 + cfg.TP_MIN_DIST_PCT)
        above = {p: e for p, e in emas.items() if e is not None and e > floor}
        if above:
            period = min(above, key=lambda p: above[p])
            return above[period], f"EMA{period}"
        swing = float(df_d["high"].iloc[-cfg.TP_FALLBACK_DAYS:].max())
        return (swing, "swing") if swing > floor else (None, None)
    ceil = price * (1 - cfg.TP_MIN_DIST_PCT)
    below = {p: e for p, e in emas.items() if e is not None and e < ceil}
    if below:
        period = max(below, key=lambda p: below[p])
        return below[period], f"EMA{period}"
    swing = float(df_d["low"].iloc[-cfg.TP_FALLBACK_DAYS:].min())
    return (swing, "swing") if swing < ceil else (None, None)


def check(symbol: str, dfs: dict[str, pd.DataFrame]) -> SignalCheck:
    """Проверка сигнала на закрытии свечи ENTRY_TF. dfs: tf -> закрытые свечи."""
    df_entry = dfs[cfg.ENTRY_TF]
    ts = df_entry.index[-1]
    close = float(df_entry["close"].iloc[-1])

    views: dict[str, TFView] = {}
    for tf in cfg.TIMEFRAMES:
        df = dfs.get(tf)
        if df is None or df.empty:
            continue
        # диагностика: свеча ТФ старше двух периодов = данные не обновляются
        if ts - df.index[-1] > pd.Timedelta(minutes=2 * cfg.TF_MINUTES[tf]):
            log.warning("%s: последняя свеча %s слишком старая (%s) — ТФ пропущен",
                        symbol, tf, df.index[-1])
            continue
        v = analyze_tf(df, tf)
        if v is not None:
            views[tf] = v

    res = SignalCheck(ts=ts, symbol=symbol, close=close, score=0.0, views=views)
    if cfg.ENTRY_TF not in views or "D" not in views:
        res.reasons.append("нет данных рабочего или дневного ТФ")
        return res

    total = sum(cfg.TF_WEIGHTS[tf] * v.score for tf, v in views.items())
    max_total = sum(cfg.TF_WEIGHTS[tf] * SCORE_MAX_PER_TF for tf in views)
    res.score = total / max_total if max_total else 0.0
    res.senior_score = sum(cfg.TF_WEIGHTS[tf] * views[tf].score
                           for tf in ("D", "W") if tf in views)
    res.atr = views[cfg.ENTRY_TF].atr
    res.patterns = [f"{tf}:{v.pattern}@EMA{v.pattern_ema}"
                    for tf, v in views.items()
                    if tf in cfg.PATTERN_TFS and v.pattern_side is not None]

    if abs(res.score) < cfg.SCORE_THRESHOLD:
        res.reasons.append(f"балл {res.score:+.2f}, порог {cfg.SCORE_THRESHOLD}")
        return res
    direction = "long" if res.score > 0 else "short"

    # триггер на рабочем ТФ: свежий крест или импульс в сторону сделки
    ev = views[cfg.ENTRY_TF]
    fresh = ev.cross_age is not None and ev.cross_age <= cfg.MACD_CROSS_MAX_AGE
    want_cross = "up" if direction == "long" else "down"
    want_imp = "bull" if direction == "long" else "bear"
    if fresh and ev.cross_dir == want_cross:
        res.entry_trigger = "cross"
    elif ev.impulse == want_imp:
        res.entry_trigger = "impulse"
    else:
        res.reasons.append(f"{direction}: нет триггера на {cfg.ENTRY_TF}m "
                           f"(крест <= {cfg.MACD_CROSS_MAX_AGE} св. или импульс)")
        return res

    # разворотные свечи у EMA (подтверждение сетапа)
    want_side = "bull" if direction == "long" else "bear"
    matched = [p for tf, v in views.items() if tf in cfg.PATTERN_TFS
               and v.pattern_side == want_side
               for p in [f"{tf}:{v.pattern}@EMA{v.pattern_ema}"]]
    if len(matched) < cfg.PATTERN_MIN_COUNT:
        res.reasons.append(f"{direction}: разворотных свечей у EMA {len(matched)} "
                           f"< {cfg.PATTERN_MIN_COUNT} (нужно на {cfg.PATTERN_TFS})")
        return res

    # вето старших ТФ: дневка + неделька не должны голосовать против
    if cfg.SENIOR_VETO:
        if direction == "long" and res.senior_score < 0:
            res.reasons.append(f"long: старшие ТФ против (D+W {res.senior_score:+.2f})")
            return res
        if direction == "short" and res.senior_score > 0:
            res.reasons.append(f"short: старшие ТФ против (D+W {res.senior_score:+.2f})")
            return res

    tp, tp_source = _tp_target(views["D"], dfs["D"], direction, close)
    if tp is None:
        res.reasons.append(f"{direction}: нет цели (EMA 1D и экстремум "
                           f"{cfg.TP_FALLBACK_DAYS}д не по ходу сделки)")
        return res

    res.direction = direction
    res.tp_target, res.tp_source = tp, tp_source
    return res

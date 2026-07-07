"""Юнит-проверка индикаторов перед вводом бота в работу.

Печатает последние значения EMA/MACD и найденные паттерны по каждому ТФ —
сверить вручную с графиком TradingView/Bybit на тех же свечах (UTC!).
Плюс самопроверка MACD на синтетическом ряде против прямого расчёта EMA.

Запуск:  python -m tools.check_indicators [SYMBOL]
"""
import sys

import numpy as np
import pandas as pd
from pybit.unified_trading import HTTP

from bot import config as cfg
from bot import indicators as ind
from bot import signals
from bot.data import klines_to_df


def self_test_macd() -> None:
    """MACD должен совпадать с прямым расчётом EMA по определению."""
    rng = np.random.default_rng(42)
    close = pd.Series(100 + np.cumsum(rng.normal(0, 1, 300)))
    m = ind.macd(close)

    def ema_ref(s, n):
        a = 2 / (n + 1)
        out = [s.iloc[0]]
        for x in s.iloc[1:]:
            out.append(a * x + (1 - a) * out[-1])
        return pd.Series(out, index=s.index)

    line_ref = ema_ref(close, cfg.MACD_FAST) - ema_ref(close, cfg.MACD_SLOW)
    sig_ref = ema_ref(line_ref, cfg.MACD_SIGNAL)
    assert np.allclose(m["macd"], line_ref, atol=1e-9), "MACD line mismatch"
    assert np.allclose(m["signal"], sig_ref, atol=1e-9), "MACD signal mismatch"
    print("самопроверка MACD против эталонного EMA: OK")


def self_test_patterns() -> None:
    """Паттерны по определению: молот, звезда, доджи, обычная свеча."""
    assert ind.candle_pattern(100, 100.5, 96, 100.2) == "hammer"
    assert ind.candle_pattern(100, 104, 99.8, 100.2) == "star"
    assert ind.candle_pattern(100, 101, 99, 100.05) == "doji"
    assert ind.candle_pattern(100, 103, 99.8, 102.8) is None
    print("самопроверка свечных паттернов: OK")


def show_real(symbol: str) -> None:
    http = HTTP(demo=cfg.DEMO)
    dfs: dict[str, pd.DataFrame] = {}
    for tf in cfg.TIMEFRAMES:
        resp = http.get_kline(category=cfg.CATEGORY, symbol=symbol,
                              interval=tf, limit=cfg.HISTORY_LIMIT)
        dfs[tf] = klines_to_df(resp["result"]["list"]).iloc[:-1]  # только закрытые

    print(f"\n{symbol}: разбор по ТФ (последняя закрытая свеча, время UTC):")
    for tf in cfg.TIMEFRAMES:
        v = signals.analyze_tf(dfs[tf], tf)
        if v is None:
            print(f"  {tf:>4}: мало истории")
            continue
        pat = f"{v.pattern}@EMA{v.pattern_ema}({v.pattern_side})" if v.pattern_side else (v.pattern or "—")
        print(f"  {tf:>4}: close={v.close:<12.6g} EMA50={v.ema50 or float('nan'):<12.6g} "
              f"EMA200={v.ema200 or float('nan'):<12.6g} macd={v.macd:.6g} "
              f"cross={v.cross_dir}/{v.cross_age} imp={v.impulse or '—'} "
              f"rec={v.recovery or '—'} pattern={pat} балл={v.score:+.2f}")

    s = signals.check(symbol, dfs)
    print(f"\nИтоговый балл: {s.score:+.3f} (порог {cfg.SCORE_THRESHOLD}), "
          f"D+W: {s.senior_score:+.2f}")
    if s.direction:
        print(f"СИГНАЛ: {s.direction} | триггер {s.entry_trigger} | "
              f"цель {s.tp_source} {s.tp_target:.6g}")
    else:
        print("Сигнала нет: " + "; ".join(s.reasons))
    print("\nСверить macd/EMA с TradingView (MACD 12/26/9, EMA 20/50/200) на тех же свечах.")


if __name__ == "__main__":
    self_test_macd()
    self_test_patterns()
    show_real(sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT")

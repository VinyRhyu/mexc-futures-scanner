"""Audit frozen Telegram alerts against public MEXC one-minute futures candles."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
from pathlib import Path

from mexc_scanner.mexc import MexcClient, SourceError


MINUTE = 60
BLOCK = 720 * MINUTE


def inspect_candle(signal, minute, values, delivery_minute):
    opening, high, low, closing = values
    stop, target = Decimal(signal["stop"]), Decimal(signal["target"])
    long = signal["side"] == "LONG"
    hit_stop = low <= stop if long else high >= stop
    hit_target = high >= target if long else low <= target
    if not (hit_stop or hit_target):
        return None
    if minute == delivery_minute and signal["sent_at"] > minute:
        return "AMBIGUO_NO_MINUTO_DO_ENVIO"
    if opening <= stop if long else opening >= stop:
        return "STOP"
    if opening >= target if long else opening <= target:
        return "ALVO"
    if hit_stop and hit_target:
        return "AMBIGUO_ALVO_E_STOP"
    return "STOP" if hit_stop else "ALVO"


def load_candles(client, symbol, first, end):
    count = (end - first) // MINUTE
    data = client.candles(symbol, "Min1", count, end)
    output = {}
    for ts, o, h, l, c in zip(data["time"], data["open"], data["high"],
                              data["low"], data["close"], strict=True):
        ts = int(ts)
        if not first <= ts < end:
            continue
        values = tuple(Decimal(str(x)) for x in (o, h, l, c))
        opening, high, low, closing = values
        if (ts % MINUTE or ts in output or not all(v.is_finite() for v in values)
                or not 0 < low <= min(opening, closing) <= max(opening, closing) <= high):
            raise ValueError(f"candle inconsistente em {ts}")
        output[ts] = values
    return output


def audit_symbol(client, cutoff, symbol, signals):
    seen_blocks = {}
    results = []
    for signal in signals:
        entry_minute = signal["sent_at"] // MINUTE * MINUTE
        result = dict(signal, status="SEM_TOQUE", checked=0)
        for minute in range(entry_minute, cutoff, MINUTE):
            start = minute // BLOCK * BLOCK
            try:
                if start not in seen_blocks:
                    seen_blocks[start] = load_candles(client, symbol, start, min(start + BLOCK, cutoff))
                values = seen_blocks[start].get(minute)
                if values is None:
                    raise ValueError(f"candle ausente em {minute}")
            except (SourceError, ValueError, KeyError) as error:
                result.update(status="SEM_DADOS_COMPLETOS", event_at=minute, detail=str(error))
                break
            result["checked"] += 1
            outcome = inspect_candle(signal, minute, values, entry_minute)
            if outcome:
                result.update(status=outcome, event_at=minute, candle=list(map(str, values)))
                break
        if result["checked"] == 0 and result["status"] == "SEM_TOQUE":
            result["status"] = "SEM_CANDLE_FECHADO_APOS_ENVIO"
        results.append(result)
    return results


def main():
    client = MexcClient(timeout=10)
    sent = 1795613680
    for frame in (60, 300, 900):
        first = sent // frame * frame
        data = client._get("/api/v1/contract/kline/HYPE_USDT", {
            "interval": "Min" + str(frame // 60),
            "start": first - frame, "end": first + 48 * 3600,
        })
        bars = [[int(t), str(o), str(h), str(l), str(c)] for t,o,h,l,c in
                zip(data["time"], data["open"], data["high"], data["low"], data["close"], strict=True)
                if int(t) >= first]
        payload = {"frame":frame,"expected":first,"bars":bars[:25],"first_available":bars[0][0] if bars else None,
                   "touches":[b for b in bars if Decimal(b[2]) >= Decimal("57.828")
                              or Decimal(b[3]) <= Decimal("57.098")][:3]}
        print("HYPE_CHECK " + json.dumps(payload), flush=True)
    Path("resultado.json").write_text("{}", encoding="utf-8")


if __name__ == "__main__":
    main()

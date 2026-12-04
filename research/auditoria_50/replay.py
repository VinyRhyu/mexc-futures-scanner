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
    inputs = json.loads(Path("research/auditoria_50/alertas.json").read_text(encoding="utf-8"))
    signals = inputs["alerts"]
    cutoff = inputs["cutoff"] // MINUTE * MINUTE
    assert len(signals) == len({s["id"] for s in signals}) == 50
    client = MexcClient(timeout=12)
    assert cutoff <= client.server_time()
    groups = defaultdict(list)
    for signal in signals:
        assert signal["account_status"] == "VIAVEL_SIMULADO"
        assert Decimal(signal["entry_low"]) <= Decimal(signal["entry"]) <= Decimal(signal["entry_high"])
        assert 0 <= signal["sent_at"] - signal["entry_quote_at"] <= 10
        assert signal["sent_at"] < signal["expires_at"]
        groups[signal["symbol"]].append(signal)
    results = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for rows in pool.map(lambda g: audit_symbol(client, cutoff, *g), groups.items()):
            results.extend(rows)
    results.sort(key=lambda r: (r["sent_at"], r["id"]), reverse=True)
    assert len(results) == 50
    counts = Counter(r["status"] for r in results)
    for row in results:
        print("AUDIT_RESULT " + json.dumps(row, separators=(",", ":")), flush=True)
    print("AUDIT_COUNTS " + json.dumps(dict(counts), sort_keys=True), flush=True)
    Path("resultado.json").write_text(json.dumps({"cutoff": cutoff, "counts": counts, "results": results},
                                               indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

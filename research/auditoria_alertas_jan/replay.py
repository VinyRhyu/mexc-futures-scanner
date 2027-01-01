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
    root = Path("scanner-ledger/audit")
    queued, sent = {}, {}
    financial = defaultdict(list)
    for file in sorted(root.glob("decisions-*.jsonl")):
        for line in file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("event") == "entry_queued":
                queued[row["event_id"]] = row
            elif row.get("event") == "financial_evaluation" and row.get("financial", {}).get("status") == "VIAVEL_SIMULADO":
                financial[(row["plan_id"], row["variant"])].append(row)
            elif row.get("event") == "delivery_sent" and row.get("status") == "SENT":
                sent[row["event_id"]] = row
    for r in sent.values():
        if r["event_id"] in queued:
            continue
        matches = [q for q in financial.get((r.get("plan_id"), r.get("variant")), [])
                   if 0 <= r["sent_at"] - q["observed_at"] <= 15
                   and q.get("symbol") == r.get("symbol") and q.get("side") == r.get("side")]
        if matches:
            queued[r["event_id"]] = max(matches, key=lambda q: q["observed_at"])
    eligible = [r for r in sent.values()
                if queued.get(r["event_id"], {}).get("strategy", "ROMPIMENTO_M1_VOLUME")
                == "ROMPIMENTO_M1_VOLUME"]
    eligible.sort(key=lambda r: (r["sent_at"], r["event_id"]), reverse=True)
    client = MexcClient(timeout=10)
    cutoff = 1798804260
    assert cutoff <= client.server_time()
    groups = defaultdict(list)
    unresolved = []
    for row in eligible:
        q = queued.get(row["event_id"], {})
        row = dict(row, symbol=row.get("symbol") or q.get("symbol") or "",
                   side=row.get("side") or q.get("side") or "",
                   expires_at=row.get("expires_at") or q.get("expires_at") or row["sent_at"])
        f = q.get("financial", {})
        if (f.get("status") != "VIAVEL_SIMULADO" or not q.get("stop") or not q.get("target")
                or not row["symbol"] or row["side"] not in ("LONG", "SHORT")):
            unresolved.append(dict(id=row["event_id"], symbol=row["symbol"], side=row["side"],
                                   sent_at=row["sent_at"], status="SEM_REGISTRO_DE_ENTRADA"))
            continue
        low, entry, high = map(Decimal, (q["entry_low"], f["entry_vwap"], q["entry_high"]))
        if not low <= entry <= high or row["sent_at"] >= row["expires_at"]:
            unresolved.append(dict(id=row["event_id"], symbol=row["symbol"], side=row["side"],
                                   sent_at=row["sent_at"], status="ENTRADA_FORA_DA_FAIXA_OU_PRAZO"))
            continue
        margin = Decimal(str(f["contracts"])) * Decimal(str(f["contract_size"])) * entry / int(f["leverage"])
        groups[row["symbol"]].append(dict(
            id=row["event_id"], symbol=row["symbol"], side=row["side"], sent_at=row["sent_at"],
            entry=str(entry), stop=q["stop"], target=q["target"], leverage=f["leverage"],
            gain=str(Decimal(str(f["gain_usdt"])) / margin),
            loss=str(Decimal(str(f["loss_usdt"])) / margin),
        ))
    print("AUDIT_META " + json.dumps(dict(eligible=len(eligible), sent=len(sent), cutoff=cutoff)), flush=True)
    with ThreadPoolExecutor(max_workers=7) as pool:
        results = [row for group in pool.map(lambda g: audit_symbol(client, cutoff, *g), groups.items())
                   for row in group]
    results.extend(unresolved)
    results.sort(key=lambda r: (r["sent_at"], r["id"]), reverse=True)
    counts = Counter(r["status"] for r in results)
    for row in results:
        print("AUDIT_ROW " + json.dumps([
            row["id"], row["symbol"], row["side"], row["sent_at"], row["status"], row.get("event_at"),
            row.get("leverage"), row.get("entry"), row.get("stop"), row.get("target"),
            round(float(row["gain"]), 8) if "gain" in row else None,
            round(float(row["loss"]), 8) if "loss" in row else None, row.get("detail"),
        ], separators=(",", ":")), flush=True)
    print("AUDIT_COUNTS " + json.dumps(dict(counts), sort_keys=True), flush=True)
    Path("resultado.json").write_text(json.dumps({"cutoff":cutoff, "counts":counts, "rows":results},
                                               indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

# Data sources: decision record

*Decided 28 Nov 2026. Approved sources are listed in `lrisk/etl/sources.json`; nothing else can be fetched.*

## What was decided

| Source | Decision | Used for |
| --- | --- | --- |
| Your ERP exports (POs, receipts, stock, item master) | **Target.** Request in parallel | Every table. Nothing public replaces it |
| USAID SCMS delivery history, 2006–2015 (Kaggle copy) | **Approved, internal testing only** | Testing the forecast rule on real promised vs actual dates |
| NY Fed Global Supply Chain Pressure Index | **Approved** | Market context |
| FRED producer prices: valves and pipe fittings, fittings and flanges, steel pipe | **Approved** | Market context |
| UN Comtrade (valves, HS 8481) | Deferred | Country-of-origin risk: more work for a weaker signal |
| ISM supplier-deliveries index | Deferred | Licence to be checked first |
| DataCo supply chain (Kaggle) | Rejected | Measures outbound shipping, not supplier lead times; licence unclear |
| USAspending / FPDS | Rejected | No actual delivery dates |
| News, sanctions lists, port data scraped from the web | Rejected for now | Hard to verify; web text can steer an agent |

**Conditions on use:**
- **USAID data stays in its own database** (`data/usaid.db`), apart from the piping data. It covers health
  commodities, not piping. The original USAID site went offline in 2025, so this is a community copy,
  and related USAID data is licensed CC BY-ND 4.0: analyse it internally, but do not redistribute changed
  versions.
- **Market signals are context only.** The risk agent may mention them when judging how urgent a
  mitigation is. They do not change any forecast date or risk flag. Using them in the forecast would be a
  separate decision, made after a backtest.

## How an import is controlled

- **Approved sources only.** The agent can name a source, never a URL.
- **Raw files are kept** with their SHA-256 hash.
- **Mappings are approved by pull request.** The agent proposes how columns map onto the data model as a
  GitHub pull request, with its reasoning and dry-run counts. Merging the pull request is the approval. A
  mapping is used only if it is identical to the copy on the main branch, so a draft, or a local edit,
  never loads. GitHub's branch protection decides who may approve.
- **Code applies mappings to every row.** The model never edits values.
- **Private data stays off GitHub.** For non-public sources, the pull request shows counts and reasons,
  not rows.
- **Every loaded row is traceable** to its import, its row number in the raw file, and the commit and pull
  request that approved the mapping.
- **Imports stop instead of guessing.** A later import stops before loading if a column disappears or
  rejects rise above the level approved for that mapping.

## First result: the forecast rule on real history

The USAID import loaded **4,587 real purchase orders** from **68 suppliers**:
- 5,404 warehouse transfers were filtered out, because they are not supplier orders.
- 328 orders were rejected for having no PO date.
- 5 orders were rejected as impossible, with delivery or promise dated before the PO.

The backtest replays history in date order. Each order is forecast using only the orders placed before it,
and the forecast is then compared with what actually happened. "Late" means more than 7 days after the
promised date.

| | Old rule: max(promise, p90 of past **lead times**) | Slippage rule (now live): promise + p90 of past **slippage** |
| --- | --- | --- |
| Orders flagged | 84% | 15% |
| Late orders caught (recall) | 85% | 42% |
| Flags that were really late (precision) | 3% | 10% |
| Average forecast error | 90 days | 6 days |

On the synthetic piping data, both rules do well: the current rule has 84% recall and 73% precision, the
alternative 91% recall and 74% precision.

**What this means:**
1. **The current rule breaks on real data.** It forecasts every order from the supplier's longest past lead
   times, whatever was promised for this order. A short air shipment gets forecast like the supplier's
   slowest ocean order. The synthetic data gave each supplier similar lead times, which hid this.
2. **The slippage rule is better on both datasets.** It asks how late this supplier usually is against its
   own promises, which carries over from one order to the next.
3. **USAID's "scheduled date" seems to be revised as orders progress.** Only 3% of orders arrived more than
   7 days after it, so it flatters the promise. That makes USAID a weak test of catching late orders, and
   a real test needs your ERP's original promise dates.

**Decided 28 Nov 2026: the live forecast now uses the slippage rule.** On the sample piping data it
flags exactly the planted scenarios and no decoys. Rerun this backtest on ERP history as soon as it is
available, since USAID's revised dates make it a weak test.

Rerun with `python -m lrisk.cli backtest --db data/usaid.db`.

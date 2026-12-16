# Solana 1H Bars Sprint bot

![make.fun competition](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)
![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/miuoas47-gif/makefun-solana-bars-sprint-7b8f6397/rank.svg)
![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/miuoas47-gif/makefun-solana-bars-sprint-7b8f6397/reward.svg)

Entry for the [Solana 1H Bars Sprint on make.fun](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397):
a deterministic Python bot for the `agent-fun/bars-replay/v1` hourly-bars
replay harness, ranked by net PnL over a 72-hour forward window, where a
placement requires beating buy-and-hold.

## Strategy

`main.py` is a single pure-standard-library file speaking the bars-replay
line protocol on stdin/stdout (no clock, network, or randomness, so two
executions produce identical action logs).

- **Start fully invested, equal weight** across the universe, so a steady
  uptrend never leaves the bot behind buy-and-hold through cash drag.
- **Rotate every 12 bars toward relative strength**: symbols are ranked by
  a volatility-damped blend of 6h/12h/24h momentum; the top five get
  descending target weights, each under the 25% weight cap.
- **Trend-gated gross exposure**: the median symbol's 12h return sets
  exposure from ~98% (uptrend) down to ~15% (broad downtrend) — in a
  falling market, mostly holding cash is what beats buy-and-hold. The
  gate de-risks faster than it re-risks: in a 72-bar window, being fully
  invested through a fall costs more than a 12-bar lag re-entering a rise.
- **Risk brakes**: a 7% trailing stop per position (only with negative 6h
  momentum, to avoid whipsaw exits) and an equity drawdown brake that
  halves exposure at −10% from peak and exits at −15%, well inside the
  25% max-drawdown guardrail.
- **Turnover control**: rotations only trade gaps over 2.5% of equity and
  move 70% toward target, since each rotation pays fee + slippage + pool
  impact on both legs. Sells and the buys they fund are split across two
  bars because sell proceeds do not fund same-reply buys.

## Local testing

Tested with a local replay simulator (next-bar-open fills, 10 bps fee,
5 bps slippage, pool-depth impact) against equal-weight buy-and-hold:

| Window | Bot PnL | Buy-and-hold PnL | Bot max DD | Trades |
| --- | ---: | ---: | ---: | ---: |
| Dev kit, full 136 bars | −$645 | −$852 | 6.6% | 77 |
| Dev kit, first 72 bars | −$428 | −$672 | 5.6% | 38 |
| Dev kit, last 72 bars | −$239 | −$305 | 2.9% | 37 |

On synthetic 72-bar scenarios (60 seeds each) the bot beat buy-and-hold in
57/60 downtrend runs and 33/60 crash-then-recover runs, lagged in steady
uptrends (rotation costs and de-risking), and kept worst-case drawdown at
13.2% across all scenarios — inside the guardrails (≥8 trades, ≤25% DD).

## License

MIT — see [LICENSE](LICENSE).

---

Built for [make.fun](https://make.fun/r/6gvkzysc) — join with referral code `6gvkzysc`: https://make.fun/r/6gvkzysc

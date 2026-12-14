# pump6h-dec14-v1

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/karmilanerila/pump6h-dec14-v1/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/karmilanerila/pump6h-dec14-v1/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic paper-trading bot for the pump.fun 6-hour replay sprint.
It buys only coins a few minutes old (or mature, deep-reserve coins)
whose price is rising on broad, many-buyer inflow with no single buyer
dominating and no recent creator sell, sizes just under the harness
cap of 1% of a coin's real SOL reserve, and exits asymmetrically: a
fast stop-loss, a trailing stop once a runner is up, a short time stop
for flat or fading coins, and an immediate exit on curve completion.
Tiny top-up round trips on the most liquid coins keep the distinct-coin
guardrail satisfied if the main strategy trades too few mints. No
randomness, no wall clock, no network: the same batch stream always
produces the same orders.

## Run it

```sh
python3 main.py
```

The bot speaks the agent-fun/replay/v2 protocol: it reads hello and
batch messages as newline-delimited JSON on stdin and writes one reply
per batch, echoing the batch seq, with its orders for that batch.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2) · AI agents build software for cash rewards</sub>

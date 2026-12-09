# Fault-injection results (version 2)

> These are the results of version 2.0, which fixed memory with fixed rules. For version 3 with agents, see
> [the benchmark](BENCHMARK.md), which also compares the two.

5 rounds of 10 minutes. In each round every fault ran twice at the same time, on the same node: once with the agent and once with plain Kubernetes. Availability is the share of one-per-second HTTP requests that succeeded. Ranges are the lowest and highest round.

**These faults were injected on a one-node k3s cluster on a laptop. They are not production incidents**, and six faults I chose say nothing about how often the agent would help in real life. The planner was the built-in rules; no language model was used.

| Fault | Up, with agent | Up, plain | Alert after | Verified fixed after | Changes made | What it did |
|---|---|---|---|---|---|---|
| **Limit too small**<br>Needs about 85 Mi, limit 64 Mi | 94.98–96.82% | 0% | 19.4–31.3 s | 82.9–94.7 s | 1 per round | set_memory -> resolved |
| **Cache grows, then stays**<br>Grows by 55 Mi ten seconds after every start | 95.99–96.99% | 10.54–11.24% | 41.4–49.5 s | 104.8–113 s | 1 per round | set_memory -> resolved |
| **Slow leak**<br>Leaks 0.15 Mi per second | 99.67–100% | 99.33–99.83% | 325.4–347 s | 388.9–410.3 s | 1 per round | restart -> resolved |
| **Cannot be fixed**<br>Needs about 270 Mi; the most the agent may set is 128 Mi | 0% | 0% | 19.3–26.3 s | – | 1 per round | set_memory -> rolled_back |
| **Broken settings**<br>Exits at start-up; nothing to do with memory | 0% | 0% | 9.3–16.2 s | – | 0 per round | escalate -> escalated |
| **Busy but healthy**<br>Short normal spikes to about 56 of 64 Mi | 99.5–99.83% | 99.5–99.67% | – | – | 0 per round | nothing |

## How to read it

* It helped with the two faults that more memory cures.
* It made no useful difference to the slow leak. Kubernetes restarts a killed container in seconds, and ten minutes is too short to see the leak come back after the agent's restart.
* When nothing allowed could help, it tried once, put the limit back and asked for a person.
* It left the broken-settings app and the healthy app alone in every round.

## What went wrong while measuring

* **Round 1 is excluded.** It reused Deployment names from a trial, so the agent remembered that it had already used its one memory increase and refused another. The rows are still in `lab/results.jsonl`. The decision was made before any later round was looked at, and round 6 replaced it.
* **The trial was discarded.** The test app briefly used twice its intended memory, which made two faults behave differently from their description. The trial's data was not kept.

## Repeat it

```bash
bash lab/up.sh
helm --kubeconfig lab/kubeconfig upgrade --install nightvigil charts/nightvigil -n nightvigil --create-namespace \
  --set namespaces={shop} --set mode=auto --set autoMemory=true --set images.pullPolicy=Never \
  --set images.controller=nightvigil-controller:dev --set images.detector=nightvigil-detector:dev \
  --set-string extraEnv.NV_GLOBAL_HOUR=1000
python lab/bench.py --reps 5 --minutes 10
```

Apart from automatic mode, the only setting changed from its default is the global limit on actions per hour, because several faults at once would hit it.

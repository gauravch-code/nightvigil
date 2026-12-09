"""lab/results.jsonl -> docs/RESULTS.md and docs/results.json.  python lab/report.py"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXCLUDED = {1}  # reused Deployment names from a trial; see the note in the report
TEXT = {
    "undersized": ("Limit too small", "Needs about 85 Mi, limit 64 Mi"),
    "stuck-cache": ("Cache grows, then stays", "Grows by 55 Mi ten seconds after every start"),
    "slow-leak": ("Slow leak", "Leaks 0.15 Mi per second"),
    "hopeless": ("Cannot be fixed", "Needs about 270 Mi; the most the agent may set is 128 Mi"),
    "bad-config": ("Broken settings", "Exits at start-up; nothing to do with memory"),
    "busy-healthy": ("Busy but healthy", "Short normal spikes to about 56 of 64 Mi"),
}


def rng(xs: list[float], unit: str = "") -> str:
    xs = [x for x in xs if x is not None]
    if not xs:
        return "–"
    lo, hi = min(xs), max(xs)
    return f"{lo:g}{unit}" if lo == hi else f"{lo:g}–{hi:g}{unit}"


def summarise(rows: list[dict]) -> list[dict]:
    out = []
    for s, (title, what) in TEXT.items():
        a = [r for r in rows if r["scenario"] == s and r["arm"] == "agent"]
        p = [r for r in rows if r["scenario"] == s and r["arm"] == "plain"]
        out.append({
            "scenario": s, "title": title, "what": what, "rounds": len(a),
            "agent_availability": [r["availability"] for r in a], "plain_availability": [r["availability"] for r in p],
            "agent_healthy_at_end": sum(r["healthy_last_minute"] for r in a),
            "plain_healthy_at_end": sum(r["healthy_last_minute"] for r in p),
            "first_alert_s": [r["first_alert_s"] for r in a], "verified_s": [r["first_fix_done_s"] for r in a],
            "writes": [r["writes"] for r in a], "limit_at_end": sorted({r["limit_now"] for r in a}),
            "outcomes": sorted({f"{i[1]} -> {i[2]}" for r in a for i in r["incidents"]})})
    return out


def main() -> None:
    every = [json.loads(x) for x in (ROOT / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    rows = [r for r in every if r["rep"] not in EXCLUDED]
    rounds = sorted({r["rep"] for r in rows})
    data = summarise(rows)
    docs = ROOT.parent / "docs"
    (docs / "results.json").write_text(json.dumps({"rounds": rounds, "scenarios": data}, indent=1) + "\n",
                                       encoding="utf-8", newline="\n")
    md = ["# Fault-injection results", "",
          f"{len(rounds)} rounds of 10 minutes. In each round every fault ran twice at the same time, on the same node: "
          "once with the agent and once with plain Kubernetes. Availability is the share of one-per-second HTTP requests "
          "that succeeded. Ranges are the lowest and highest round.", "",
          "**These faults were injected on a one-node k3s cluster on a laptop. They are not production incidents**, and "
          "six faults I chose say nothing about how often the agent would help in real life. The planner was the "
          "built-in rules; no language model was used.", "",
          "| Fault | Up, with agent | Up, plain | Alert after | Verified fixed after | Changes made | What it did |",
          "|---|---|---|---|---|---|---|"]
    for d in data:
        md.append(f"| **{d['title']}**<br>{d['what']} | {rng(d['agent_availability'], '%')} | "
                  f"{rng(d['plain_availability'], '%')} | {rng(d['first_alert_s'], ' s')} | {rng(d['verified_s'], ' s')} | "
                  f"{rng(d['writes'])} per round | {'; '.join(d['outcomes']) or 'nothing'} |")
    md += ["", "## How to read it", "",
           "* It helped with the two faults that more memory cures.",
           "* It made no useful difference to the slow leak. Kubernetes restarts a killed container in seconds, and ten "
           "minutes is too short to see the leak come back after the agent's restart.",
           "* When nothing allowed could help, it tried once, put the limit back and asked for a person.",
           "* It left the broken-settings app and the healthy app alone in every round.", "",
           "## What went wrong while measuring", "",
           "* **Round 1 is excluded.** It reused Deployment names from a trial, so the agent remembered that it had "
           "already used its one memory increase and refused another. The rows are still in `lab/results.jsonl`. The "
           "decision was made before any later round was looked at, and round 6 replaced it.",
           "* **The trial was discarded.** The test app briefly used twice its intended memory, which made two faults "
           "behave differently from their description. The trial's data was not kept.", "",
           "## Repeat it", "", "```bash", "bash lab/up.sh",
           "helm --kubeconfig lab/kubeconfig upgrade --install nightvigil charts/nightvigil -n nightvigil --create-namespace \\",
           "  --set namespaces={shop} --set mode=auto --set autoMemory=true --set images.pullPolicy=Never \\",
           "  --set images.controller=nightvigil-controller:dev --set images.detector=nightvigil-detector:dev \\",
           "  --set-string extraEnv.NV_GLOBAL_HOUR=1000",
           "python lab/bench.py --reps 5 --minutes 10", "```", "",
           "Apart from automatic mode, the only setting changed from its default is the global limit on actions per "
           "hour, because several faults at once would hit it."]
    page = (docs / "index.html").read_text(encoding="utf-8")
    start, end = page.index('id="data">') + len('id="data">'), page.index("</script>", page.index('id="data">'))
    page = page[:start] + json.dumps({"rounds": rounds, "scenarios": data}) + page[end:]
    (docs / "index.html").write_text(page, encoding="utf-8", newline="\n")
    (docs / "RESULTS.md").write_text("\n".join(md) + "\n", encoding="utf-8", newline="\n")
    print("\n".join(md[8:16]))


if __name__ == "__main__":
    main()

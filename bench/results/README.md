# Peykan-Bench results

One JSON file per model run, as written by `peykan bench run`. To add a model,
run the full suite and open a pull request adding its file here:

```bash
pip install "peykan[bench]"
peykan bench run --provider anthropic --model claude-opus-5-5 --out bench/results/anthropic-claude-opus-5-5.json
```

Then rebuild the leaderboard that [peykan.ai/leaderboard](https://peykan.ai/leaderboard/) shows:

```bash
peykan bench leaderboard bench/results/*.json --out web/public/leaderboard/leaderboard.json
```

Only full-suite runs of the current benchmark version are ranked; results
files keep every answer and tool call, so a score can be checked.

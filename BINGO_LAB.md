# NAZA Bingo Lab

This is an offline Monte Carlo research module added alongside the existing NAZA CLI.

## Run

```bash
python bingo_simulator.py --cards 1 --trials 20000 --call-limit 45
```

Reproduce a run with a fixed seed:

```bash
python bingo_simulator.py --cards 3 --trials 100000 --call-limit 50 --seed 20261102
```

Get JSON output:

```bash
python bingo_simulator.py --cards 3 --trials 100000 --call-limit 50 --seed 20261102 --json
```

## Model

- 75-ball bingo (B: 1–15, I: 16–30, N: 31–45, G: 46–60, O: 61–75).
- Random cards have five unique numbers per column and a free center.
- Each simulated game draws a uniformly shuffled 1–75 sequence without replacement.
- The modeled win pattern is any horizontal row, vertical column, or either diagonal.
- The program estimates the fraction of trials where at least one selected card completes a line by the chosen call limit.
- The timing summary reports the median and 10th–90th percentile call count among simulated wins.

## Risk tier meaning

The LOW / MEDIUM / HIGH tier is a configurable descriptive bucket for the simulated probability by the call limit: LOW below 10%, MEDIUM from 10% to below 30%, HIGH at least 30%. HIGH means only that the event occurred more often in this simulation under its assumptions. It is **not** a forecast, guaranteed win, or evidence that a real bingo draw is predictable. These thresholds are illustrative, not calibrated betting advice.

Python's standard-library `random.Random` uses MT19937. MT19937 is deterministic and is not a cryptographic RNG. A fixed seed makes the run reproducible. The simulator is for research and entertainment, not for use as a live gaming device or to automate a bingo dabber.

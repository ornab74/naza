#!/usr/bin/env python3
"""
NAZA Bingo Lab — offline Monte Carlo simulator.

Research/education only. Uses Python's random.Random (MT19937) to simulate
uniform 75-ball draws without replacement. It does not predict real draws.
The LOW/MEDIUM/HIGH label describes the simulated chance of the selected
card set completing a line by the chosen call limit; HIGH is not a promise
or prediction of a real-world win.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
from typing import List, Sequence, Set, Tuple

Card = List[List[int | None]]

RANGES = ((1, 15), (16, 30), (31, 45), (46, 60), (61, 75))


def make_card(rng: random.Random) -> Card:
    cols = [rng.sample(range(lo, hi + 1), 5) for lo, hi in RANGES]
    card: Card = [[cols[c][r] for c in range(5)] for r in range(5)]
    card[2][2] = None  # traditional free center
    return card


def card_lines(card: Card) -> List[Set[int]]:
    lines: List[Set[int]] = []
    for r in range(5):
        lines.append({v for v in card[r] if v is not None})
    for c in range(5):
        lines.append({card[r][c] for r in range(5) if card[r][c] is not None})
    lines.append({card[i][i] for i in range(5) if card[i][i] is not None})
    lines.append({card[i][4 - i] for i in range(5) if card[i][4 - i] is not None})
    return lines


def earliest_line_call(card: Card, call_position: dict[int, int]) -> int:
    # A line is complete when its last non-free number is called.
    return min(max(call_position[n] for n in line) for line in card_lines(card))


def simulate(args: argparse.Namespace) -> dict:
    rng = random.Random(args.seed)  # CPython random.Random uses MT19937
    cards = [make_card(rng) for _ in range(args.cards)]
    card_lines_cache = [card_lines(card) for card in cards]

    wins_by_limit = 0
    win_calls: List[int] = []
    total_calls: List[int] = []

    for _ in range(args.trials):
        draw = rng.sample(range(1, 76), 75)  # no replacement
        positions = {number: i + 1 for i, number in enumerate(draw)}
        first_win = min(
            max(positions[n] for n in line)
            for lines in card_lines_cache
            for line in lines
        )
        total_calls.append(first_win)
        if first_win <= args.call_limit:
            wins_by_limit += 1
            win_calls.append(first_win)

    probability = wins_by_limit / args.trials
    if probability < 0.10:
        tier = "LOW"
    elif probability < 0.30:
        tier = "MEDIUM"
    else:
        tier = "HIGH"

    return {
        "seed": args.seed,
        "rng": "Python random.Random / MT19937",
        "cards": args.cards,
        "trials": args.trials,
        "pattern": "one horizontal row, vertical column, or diagonal",
        "call_limit": args.call_limit,
        "simulated_win_probability": probability,
        "risk_score": tier,
        "interpretation": (
            "HIGH means the simulated card set completed a line by the chosen "
            "call limit relatively often. It does not mean a real game is a win "
            "or that future calls can be predicted."
        ),
        "median_calls_among_wins": (
            statistics.median(win_calls) if win_calls else None
        ),
        "p10_calls_among_wins": (
            sorted(win_calls)[max(0, int(0.10 * len(win_calls)) - 1)]
            if win_calls else None
        ),
        "p90_calls_among_wins": (
            sorted(win_calls)[min(len(win_calls) - 1, int(0.90 * len(win_calls)))]
            if win_calls else None
        ),
        "example_draw": rng.sample(range(1, 76), 20),
        "example_card": cards[0],
        "all_games_eventually_win_line": True,
        "note": "This is a model estimate under uniform independent ball selection, not a real-world prediction."
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="NAZA offline bingo Monte Carlo lab")
    parser.add_argument("--cards", type=int, default=1, help="number of cards held (default 1)")
    parser.add_argument("--trials", type=int, default=20000, help="Monte Carlo games (default 20000)")
    parser.add_argument("--call-limit", type=int, default=45, help="evaluate line completion by this call number (5..75)")
    parser.add_argument("--seed", type=int, default=None, help="optional reproducible seed")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = parser.parse_args()

    if not 1 <= args.cards <= 100:
        parser.error("--cards must be between 1 and 100")
    if not 100 <= args.trials <= 2_000_000:
        parser.error("--trials must be between 100 and 2,000,000")
    if not 5 <= args.call_limit <= 75:
        parser.error("--call-limit must be between 5 and 75")

    result = simulate(args)
    if args.json:
        print(json.dumps(result, indent=2))
        return

    print("\nNAZA BINGO LAB — SIMULATION ONLY")
    print(f"RNG: {result['rng']} | Seed: {result['seed']}")
    print(f"Cards: {args.cards} | Trials: {args.trials:,} | Call limit: {args.call_limit}")
    print(f"Pattern: {result['pattern']}")
    print(f"Simulated chance of line by call {args.call_limit}: {result['simulated_win_probability']:.2%}")
    print(f"SIMULATION TIER: {result['risk_score']}")
    print(f"Median winning call (among wins): {result['median_calls_among_wins']}")
    print(f"10th–90th percentile winning calls: {result['p10_calls_among_wins']}–{result['p90_calls_among_wins']}")
    print("\nExample 20-number draw:", result["example_draw"])
    print("\nExample card (None = free center):")
    for row in result["example_card"]:
        print(" ".join("FREE" if n is None else f"{n:>4}" for n in row))
    print("\nIMPORTANT: HIGH is only a higher simulated probability under the model.")
    print("It is not a prediction, guarantee, or advantage over a fair random draw.")


if __name__ == "__main__":
    main()

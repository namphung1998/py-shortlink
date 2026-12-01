"""How random-code collisions grow with table size, versus counter-derived codes.

    uv run python scripts/collision_trend.py

A random 7-char code lands anywhere in the 62^7 space, so as `links` fills up
each insert is more likely to hit a taken code and retry. A code derived from
the counter never collides (except with a hand-picked alias), so it always
takes one attempt.
"""

from shortlink.codes import CODE_SPACE

COUNTS = [
    ("10M", 10**7),
    ("1B", 10**9),
    ("100B", 10**11),
    ("1T", 10**12),
    ("3T", 3 * 10**12),
]


def main() -> None:
    print(f"{'links':>6} {'collision p':>12} {'random attempts':>16} {'counter attempts':>17}")
    for label, n in COUNTS:
        p = n / CODE_SPACE
        print(f"{label:>6} {p:>11.2%} {1 / (1 - p):>16.2f} {1.0:>17.2f}")


if __name__ == "__main__":
    main()

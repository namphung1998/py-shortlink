import secrets

BASE62_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
CODE_LENGTH = 7
CODE_SPACE = 62**CODE_LENGTH

# Affine scramble: code value = (SCRAMBLE_A * id + SCRAMBLE_B) mod CODE_SPACE.
# A must be coprime to CODE_SPACE = 2^7 * 31^7, so it is odd and not a
# multiple of 31. A is about CODE_SPACE times the golden-ratio fraction, so
# consecutive IDs land far apart.
# This hides ordering but is NOT cryptographic: two (id, code) pairs are
# enough to solve for A and B. A Feistel network is the stronger alternative
# (spec §Stage 3).
SCRAMBLE_A = 2176477521915
SCRAMBLE_B = 1234567891


def random_code() -> str:
    return "".join(secrets.choice(BASE62_ALPHABET) for _ in range(CODE_LENGTH))


def encode_base62(n: int) -> str:
    if not 0 <= n < CODE_SPACE:
        raise ValueError(f"id out of range for {CODE_LENGTH}-char base62: {n}")
    digits = []
    for _ in range(CODE_LENGTH):
        n, remainder = divmod(n, 62)
        digits.append(BASE62_ALPHABET[remainder])
    return "".join(reversed(digits))


def decode_base62(s: str) -> int:
    if len(s) != CODE_LENGTH or any(char not in BASE62_ALPHABET for char in s):
        raise ValueError(f"not a {CODE_LENGTH}-char base62 code: {s!r}")
    value = 0
    for char in s:
        value = value * 62 + BASE62_ALPHABET.index(char)
    return value


def scramble(n: int) -> int:
    return (SCRAMBLE_A * n + SCRAMBLE_B) % CODE_SPACE


def unscramble(n: int) -> int:
    return ((n - SCRAMBLE_B) * pow(SCRAMBLE_A, -1, CODE_SPACE)) % CODE_SPACE


def code_for_id(n: int) -> str:
    return encode_base62(scramble(n))

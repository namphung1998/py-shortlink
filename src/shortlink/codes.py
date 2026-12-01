import secrets

BASE62_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
CODE_LENGTH = 7


def random_code() -> str:
    return "".join(secrets.choice(BASE62_ALPHABET) for _ in range(CODE_LENGTH))

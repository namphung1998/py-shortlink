from shortlink.codes import BASE62_ALPHABET, CODE_LENGTH, random_code


def test_random_code_shape():
    codes = [random_code() for _ in range(1000)]

    assert all(len(code) == CODE_LENGTH == 7 for code in codes)
    assert all(char in BASE62_ALPHABET for code in codes for char in code)
    assert len(set(codes)) > 990


def test_base62_alphabet_order():
    assert BASE62_ALPHABET == ("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")

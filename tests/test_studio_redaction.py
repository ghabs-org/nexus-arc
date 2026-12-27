"""Credentials disappear from shared text, other fields stay. All secrets are made up."""

import json
import random
import time

import pytest

from nexus.core.studio_execution import _label
from nexus.core.studio_redaction import redact

SECRET = "cd1234"


@pytest.mark.parametrize(
    "text,shown",
    [
        # Quotes, apostrophes, backslashes and separators inside a password
        ('password=ab"cd1234', "password=[redacted]"),
        ("password=ab'cd1234 error=quota", "password=[redacted] error=quota"),
        (r"password=ab\cd1234", "password=[redacted]"),
        ("password=ab,cd1234, error=quota", "password=[redacted], error=quota"),
        ('password="ab"cd1234", error=quota', 'password="[redacted]", error=quota'),
        ("password='a'\"cd1234", "password=[redacted]"),
        ('password="ab cd1234, error=quota', "password=[redacted], error=quota"),
        (
            r'{"password": "ab\"cd1234", "error": "quota"}',
            '{"password": "[redacted]", "error": "quota"}',
        ),
        (
            '{"m":"password=","error":"quota"}',
            '{"m":"password=[redacted],"error":"quota"}',
        ),
        # The other fields of a line with a header stay
        (
            '{"authorization": "denied", "error": "quota exceeded"}',
            '{"authorization": "[redacted]", "error": "quota exceeded"}',
        ),
        (
            "authorization: denied, error: quota exceeded",
            "authorization: [redacted], error: quota exceeded",
        ),
        (
            '{"m":"Authorization: Basic cd1234","error":"quota"}',
            '{"m":"Authorization: [redacted]","error":"quota"}',
        ),
        (
            'Authorization: Digest username="a b: c", response="cd1234", error="quota"',
            'Authorization: [redacted], error="quota"',
        ),
        (
            "Authorization: ApiKey user=bob key=cd1234 status=401",
            "Authorization: [redacted] status=401",
        ),
        (
            'curl -H "Authorization: Basic cd1234" https://api.test/v1',
            'curl -H "Authorization: [redacted]" https://api.test/v1',
        ),
        ("Authorization: Basic abc== cd1234", "Authorization: [redacted]"),
        ("Authorization: AWS KEYID:cd1234", "Authorization: [redacted]"),
        # Forms that used to leak
        (
            'headers["Authorization"] = "Basic cd1234"; retry = 3',
            'headers["Authorization"] = "[redacted]"; retry = 3',
        ),
        (
            '"Authorization" => "Basic cd1234", "a" => 1',
            '"Authorization" => "[redacted]", "a" => 1',
        ),
        ("Authorization%3A%20Basic%20cd1234&error=quota", "Authorization%3A[redacted]&error=quota"),
        (
            "%22authorization%22%3A%22Basic%20cd1234%22%2C%22error%22%3A%22quota%22",
            "%22authorization%22%3A[redacted]%2C%22error%22%3A%22quota%22",
        ),
        (
            "AWS_SECRET_ACCESS_KEY=cd1234 AWS_REGION=eu",
            "AWS_SECRET_ACCESS_KEY=[redacted] AWS_REGION=eu",
        ),
        ("secret_key=cd1234", "secret_key=[redacted]"),
        ("STUDIO_BEARER = cd1234", "STUDIO_BEARER = [redacted]"),
        ("bearer : cd1234, error=quota", "bearer : [redacted], error=quota"),
        ("Bearer cd1234", "Bearer [redacted]"),
        ("Cookie: sid=cd1234; status=cd1234\nHost: x", "Cookie: [redacted]\nHost: x"),
        (
            '{"Set-Cookie": ["a=1; Path=/", "b=cd1234"], "status": 401}',
            '{"Set-Cookie": ["[redacted]", "[redacted]"], "status": 401}',
        ),
        ("postgres://user:cd1234@db/x", "postgres://[redacted]@db/x"),
        ("postgres://user:a@b,cd1234@db/x", "postgres://[redacted]@db/x"),
        ("git+https://u:cd1234@git.test/repo@v1", "git+https://[redacted]@git.test/repo@v1"),
        (
            '{"url":"postgres://u:cd1234@db","owner":"a@b.test"}',
            '{"url":"postgres://[redacted]@db","owner":"a@b.test"}',
        ),
        ("redis://:cd1234@db:6379/0", "redis://[redacted]@db:6379/0"),
        ("postgres://user:ab/cd1234@db/x", "postgres://[redacted]@db/x"),
    ],
)
def test_value_is_hidden_and_the_rest_stays(text, shown):
    assert SECRET not in shown
    assert redact(text) == shown
    assert redact(shown) == shown


@pytest.mark.parametrize(
    "text",
    [
        "Authorization for user bob was denied because the quota is used up",
        "max tokens: 4; token count 12; the bearer's cookie jar; secretary: Ann",
        "https://host:8080/@scope/pkg and http://h:80, mail a@b.test",
        '{"type": "bearer", "error": "invalid_grant", "keys": 3}',
        "AWS_REGION=eu monkey=banana primary_key=id",
        "sort key=name, https://h.test/?monkey=1&keys=2",
        "Passwords and secrets are never stored. Reset the password, then sign in.",
    ],
)
def test_ordinary_text_stays_readable(text):
    assert _label(text) == text


def test_awkward_secrets_never_show_a_part():
    """Seeded mix of punctuation in secrets, in the places logs and tools put them."""
    rng = random.Random(7)
    parts = ("Zq8", "Xk3", "Wv7", "Yj5")
    plain = [
        "password={}",
        "a=1&token={}&error=KEEP",
        "secret={}, error: KEEP",
        '{{"m":"password={}","error":"KEEP"}}',
        "Authorization: {}\nKEEP",
        "https://u:{}@h/KEEP",
    ]
    quoted = ['{{"password": {}, "error": "KEEP"}}', 'h["Authorization"] = {}; error=KEEP']
    for _ in range(3000):
        secret = rng.choice(["", *"\"'\\([{</:=@$`"])
        for part in parts[: rng.randint(1, 4)]:
            secret += part + rng.choice("\"'\\()[]{}<>/:=+-_.!@#$%^*|~`?")
        for template in plain + quoted:
            value = json.dumps(secret) if template in quoted else secret
            if "://" in template:
                # A URL that has both "/" and "@" unencoded in its password is ambiguous.
                value = value.replace("/", "-")
            text = template.format(value)
            shown = redact(text)
            assert not any(part in shown for part in parts), text
            assert "KEEP" not in text or "KEEP" in shown, text


def test_shortening_comes_last():
    assert SECRET[:2] not in _label("x" * 225 + "https://u:cd1234@h/")[225:]


@pytest.mark.parametrize(
    "piece",
    [
        "authorization: \\",
        'authorization: "a ',
        'cookie: "a ',
        'cookie: \\"a ',
        "authorization: 'a \"b ",
        'password=["a","b ',
        "\\",
        "://a:",
        "a, ",
        'token="',
        "Cookie: a=b; ",
        "\n ",
        "a=",
        "&key=",
        "pwd='",
        "x",
    ],
)
def test_long_text_is_quick(piece):
    text = "authorization: " + piece * (100_000 // len(piece))
    started = time.process_time()
    # The second text ends in a field, so a closing quote far away must be ignored too.
    for ending in ("a", '","error":"x"'):
        redact(text + ending)
    # Normally well under a second. Quadratic scanning takes ten seconds or more.
    assert time.process_time() - started < 5

import hashlib
import hmac

import pytest

from nexus.plugins.builtin.git_webhook_policy_plugin import GitWebhookPolicyPlugin

BODY = b'{"action":"opened"}'


def _signature(secret):
    return "sha256=" + hmac.new(secret.encode(), BODY, hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def _default_setting(monkeypatch):
    monkeypatch.delenv("NEXUS_WEBHOOK_ALLOW_UNSIGNED", raising=False)


@pytest.mark.parametrize("secret", [None, "", "  ", "your_webhook_secret_here"])
def test_without_a_real_secret_every_event_is_refused(secret, monkeypatch):
    policy = GitWebhookPolicyPlugin()
    assert not policy.verify_signature(BODY, None, secret)
    assert not policy.verify_signature(BODY, _signature(secret or ""), secret)
    assert not policy.verify_signature(BODY, None, secret, gitlab_token_header=secret or "")
    monkeypatch.setenv("NEXUS_WEBHOOK_ALLOW_UNSIGNED", "true")
    assert policy.verify_signature(BODY, None, secret)


def test_a_secret_is_always_checked(monkeypatch):
    monkeypatch.setenv("NEXUS_WEBHOOK_ALLOW_UNSIGNED", "true")
    policy = GitWebhookPolicyPlugin()
    assert policy.verify_signature(BODY, _signature("s3cret"), "s3cret")
    assert policy.verify_signature(BODY, None, "s3cret", gitlab_token_header="s3cret")
    assert not policy.verify_signature(BODY, None, "s3cret")
    assert not policy.verify_signature(BODY, _signature("other"), "s3cret")
    assert not policy.verify_signature(BODY, None, "s3cret", gitlab_token_header="other")

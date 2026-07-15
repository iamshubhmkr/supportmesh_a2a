from agents.billing.card import card as billing_card
from agents.order.card import card as order_card
from agents.knowledge.card import card as knowledge_card


def test_cards_have_skills_and_tags():
    for c in (billing_card(), order_card(), knowledge_card()):
        assert c.name
        assert len(c.skills) >= 1
        assert all(s.tags for s in c.skills)


def test_billing_advertises_refund():
    tags = {t for s in billing_card().skills for t in s.tags}
    assert "refund" in tags


def test_card_declares_auth_when_enabled(monkeypatch):
    """Discovery is the contract: with AUTH_SECRET set the card must advertise the
    bearer-JWT requirement, so a peer learns it from the card — not from a 401."""
    from shared.config import get_settings

    c = billing_card()
    assert not c.security_requirements  # open by default

    monkeypatch.setattr(get_settings(), "auth_secret", "s" * 32)
    c = billing_card()
    assert "department_jwt" in c.security_schemes
    scheme = c.security_schemes["department_jwt"].http_auth_security_scheme
    assert scheme.scheme == "bearer" and scheme.bearer_format == "JWT"
    assert any("department_jwt" in req.schemes for req in c.security_requirements)

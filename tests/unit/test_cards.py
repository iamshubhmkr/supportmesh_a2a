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

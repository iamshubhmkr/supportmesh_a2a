from shared.a2a_common import build_card
from shared.config import get_settings


def card():
    return build_card(
        name="Knowledge Agent",
        description="Answers product, returns, shipping and warranty policy questions via RAG.",
        url=get_settings().knowledge_url,
        skills=[{
            "id": "policy_qa",
            "name": "Policy Q&A",
            "description": "Retrieve and answer questions about returns, refunds, shipping, warranty.",
            "tags": ["policy", "returns", "shipping", "warranty", "faq"],
        }],
    )

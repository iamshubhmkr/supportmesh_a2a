from shared.a2a_common import build_card
from shared.config import get_settings


def card():
    return build_card(
        name="Front Desk Agent",
        description="Customer-facing triage agent that discovers and orchestrates specialist agents.",
        url="http://front_desk:8001",
        skills=[{
            "id": "resolve_support_issue", "name": "Resolve Support Issue",
            "description": "Decompose a customer issue and coordinate billing, order and knowledge agents.",
            "tags": ["support", "triage", "orchestration"],
        }],
    )

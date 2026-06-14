from shared.a2a_common import build_card
from shared.config import get_settings


def card():
    return build_card(
        name="Billing Agent",
        description="Investigates charges and issues refunds (with verification) for the Finance dept.",
        url=get_settings().billing_url,
        skills=[
            {"id": "investigate_charges", "name": "Investigate Charges",
             "description": "Find charges on an order and detect duplicate billing.",
             "tags": ["billing", "charge", "duplicate", "payment"]},
            {"id": "issue_refund", "name": "Issue Refund",
             "description": "Refund a verified duplicate or eligible charge.",
             "tags": ["refund", "money", "billing"]},
        ],
    )

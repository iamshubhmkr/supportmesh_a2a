from shared.a2a_common import build_card
from shared.config import get_settings


def card():
    return build_card(
        name="Order Agent",
        description="Shipment status, tracking and delivery ETAs for the Logistics dept.",
        url=get_settings().order_url,
        skills=[{
            "id": "track_order", "name": "Track Order",
            "description": "Look up shipment status, carrier, tracking number and ETA.",
            "tags": ["order", "shipping", "tracking", "delivery", "package"],
        }],
    )

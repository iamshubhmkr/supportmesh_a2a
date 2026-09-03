from shared.telemetry import init_tracing
from shared.a2a_common import make_app
from agents.order.card import card
from agents.order.agent import handle

init_tracing("order-agent")
app = make_app(card(), handle, department="order")

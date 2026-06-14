from shared.telemetry import init_tracing
from shared.a2a_common import make_app
from agents.billing.card import card
from agents.billing.agent import handle

init_tracing("billing-agent")
app = make_app(card(), handle)

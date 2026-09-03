from shared.telemetry import init_tracing
from shared.a2a_common import make_app
from agents.knowledge.card import card
from agents.knowledge.agent import handle

init_tracing("knowledge-agent")
app = make_app(card(), handle, department="knowledge")

# Architecture Rules
- Agents are separate services. They communicate via the A2A protocol ONLY. No agent imports another agent's package; shared/ is the only shared code.
- No shared state between agents — no common dict, no common DB table for business logic. The A2A Task object is the only shared thing.
- One MCP server per specialist agent (billing, order). Knowledge does RAG directly (Bedrock Titan embeddings + in-memory cosine; lexical TF-IDF in mock) — no MCP. Front Desk has no MCP tools — it only delegates.
- Knowledge Agent stays framework-free (plain boto3 loop). Do not refactor it into LangGraph.
- Errors crossing the A2A boundary map to protocol task states (FAILED/REJECTED) with human-readable messages. Never leak stack traces between agents.

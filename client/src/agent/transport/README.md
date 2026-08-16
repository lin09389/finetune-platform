# Transport

This directory owns the authenticated `agent.client.v2` WebSocket used by the
Pi Workbench. UI components must not construct Agent endpoint URLs directly or
create an Agent `EventSource`; Training and evaluation streams remain in their
own service modules.

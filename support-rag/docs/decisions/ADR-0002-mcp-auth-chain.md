# ADR-0002: Per-hop service tokens instead of forwarding the chat key

## Context
The passenger authenticates to the chat API. The MCP server and backend need to know who the passenger is, and MCP security guidance forbids passing the original token through.

## Decision
- The API maps the chat key to a principal server-side (demo credential mapping).
- For each turn it mints a 120-second HS256 token: `iss=rahro-api`, `aud=rahro-mcp`, `sub=<user>`, `scope=<tool scopes>`. The MCP SDK's `TokenVerifier` checks signature, audience, expiry, issuer and role.
- Each MCP tool checks its own scope, then mints a 60-second backend token with `iss=rahro-mcp`, `aud=rahro-backend` and only that tool's scope.
- The backend has one secret per issuer and an issuer→role table: only `rahro-mcp` can assert `passenger`, only `rahro-api` can assert `operator`.
- Every read and write in the backend checks ownership. Foreign and missing rows both return `not_found`.

## Consequences
- A token for one hop is rejected by the next hop (different secret and audience).
- Tool arguments never carry identity. `get_ride(ride_id)` for another user's ride returns the same response as a missing ride.
- HS256 keeps the demo free of a key server. A deployment would use asymmetric keys per issuer and an identity provider instead of static demo keys.

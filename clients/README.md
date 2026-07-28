# Adding a client

The controller deliberately separates the common benchmark mechanics from
client-specific setup and API handling. A contribution adding a client must:

1. Add a pinned image and isolated state/download mounts to `docker-compose.yml`.
2. Add a minimal, documented configuration template under `configs/`.
3. Implement readiness, NZB submission, and terminal-success detection in the
   adapter registry in `run.py`.
4. Ensure the client uses the shared connection count, mock NNTP host, no
   bandwidth cap, and the selected scenario's post-processing policy. Declare
   unsupported PAR2, direct-unpack, archive, or API-contract scenarios in
   `CLIENT_CAPABILITIES`; never silently disable them.
5. Add a smoke test to the CI workflow. Do not claim a client is supported
   until that smoke test is passing.

An adapter must never translate a client failure into a successful benchmark
result. Unsupported features should be reported as an unsupported scenario,
not silently disabled only for that client.

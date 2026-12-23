# Security policy

**Report a vulnerability:** email **security@grapine.ai** with a description and steps to reproduce. Please do not open
a public issue for a security problem. We aim to acknowledge a report within 3 working days.

Playback records HTTP and tool calls so they can be replayed. Recorded fixtures can contain sensitive data. Sensitive
headers and secret-looking body keys are redacted at capture, but review what you record, and run the server on a
trusted network with `PLAYBACK_API_KEY` set. The local server is single-node and is not designed to be exposed to the
public internet.

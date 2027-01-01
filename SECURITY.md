# Security policy

NLBot is a small self-hosted project. Users operate their own bot, storage and integrations.

- Use the latest reviewed version. There is no guaranteed security response SLA.
- Do not publish production credentials, client records, logs, database backups or personal details in public issues.
- For a suspected security vulnerability, use **Security → Report a vulnerability** if the repository has private vulnerability reporting enabled. If it is unavailable, open a minimal issue asking the maintainer to establish a private reporting channel; do not include the vulnerability details publicly.
- Report the affected commit, a minimal reproduction with dummy data, impact and suggested mitigation.
- If a real secret has been exposed, rotate it immediately. Deleting a file or rewriting Git history does not revoke a credential.

The Compose file is a local evaluation setup, not a hardened public deployment. Bindings are loopback-only; example database credentials must not be used in publicly reachable installations. Keep `.env`, real business configuration and persistent data out of Git and container images. Enable Google Calendar or an LLM only when you have configured them intentionally; the LLM can receive user-provided chat text when enabled.

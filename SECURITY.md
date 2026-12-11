# Security boundaries

- Management binds to loopback and validates Host plus per-process tokens. Do not expose it through a public tunnel.
- Group text, references and attachments are untrusted data, never identity or authorization.
- Memory uses quoted message text and generation-sequence bounds. Compaction is not an authorization source.
- Keep one group per runtime directory/database. Keep all local configuration and credentials out of Git.
- Model output is validated before external writes; ambiguous writes are not blindly retried.
- This public source contains synthetic fixtures. No production identity, persona or conversation history is included.

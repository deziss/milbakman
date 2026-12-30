# Changelog

## 1.1.0 - 2026-12-30

- **MCP endpoint** (`./milvus.sh mcp`): read tools (generated config, backups, health, version, background
  job status) over Streamable HTTP with an API key; `backup_milvus` only with `MILBAKMAN_MCP_WRITES=true`.
  Off by default; settings and the key are MILBAKMAN_MCP_* in `.env` (or a key file). `mcp_server.py`
  lives next to `milvus.sh`.

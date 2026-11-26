# Third-Party Libraries & Licenses

## Swarm Controller Dependencies

| Library | Version | License | Source | Notes |
|---|---|---|---|---|
| Flask | >=3.0 | BSD-3-Clause | https://github.com/pallets/flask | Web framework, API server |
| flask-compress | >=1.14 | MIT | https://github.com/colour-science/flask-compress | Response compression |
| gunicorn | >=22.0 | MIT | https://github.com/benoitc/gunicorn | WSGI server |
| requests | >=2.31 | Apache-2.0 | https://github.com/psf/requests | HTTP client for LLM API calls |
| certifi | >=2024.0 | MPL-2.0 | https://github.com/certifi/python-certifi | CA bundle |
| PyYAML | >=6.0 | MIT | https://github.com/yaml/pyyaml | Prompt YAML loading |
| ddgs | >=9.0 | MIT | https://github.com/deedy5/ddgs | DuckDuckGo search fallback for `web_search` |
| httpx | >=0.28.1 | BSD-3-Clause | https://github.com/encode/httpx | HTTP client |
| html2text | >=2024.0 | GPL-3.0-or-later | https://github.com/Alir3z4/html2text | HTML to markdown for `fetch_url` |
| mcp | >=1.0,<2 | MIT | https://github.com/modelcontextprotocol/python-sdk | `swarm_mcp_server.py` (FastMCP v1 API) |
| pytest | >=9.0 | MIT | https://github.com/pytest-dev/pytest | Test suite (dev only) |
| pytest-mock | >=3.15 | MIT | https://github.com/pytest-dev/pytest-mock | Test suite (dev only) |
| playwright | >=1.58 | Apache-2.0 | https://github.com/microsoft/playwright-python | Dashboard browser tests (dev only) |

Versions are the minimums in `requirements.txt` / `requirements-dev.txt`;
licenses are from the installed packages' metadata. Optional RAG dependencies
(`chromadb`, `sentence-transformers`) are not installed by default.

## Godot Project Dependencies

| Library | Version | License | Source | Notes |
|---|---|---|---|---|
| GUT (Godot Unit Test) | 9.6.0 | MIT | https://github.com/bitwes/Gut | External dependency fetched into local cache; not bundled in this repo |


## LLM APIs (external services, not bundled)

| Service | Terms | Notes |
|---|---|---|
| MiniMax API | https://www.minimaxi.com/en/protocol/terms | Commercial use permitted under API terms |
| Anthropic API | https://www.anthropic.com/legal/aup | Commercial use permitted under API terms |
| OpenRouter | https://openrouter.ai/terms | Passes through to underlying model providers |

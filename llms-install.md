# Installing AdLoop: instructions for AI agents

AdLoop is an MCP server for Google Ads, Microsoft Advertising, Reddit Ads, LinkedIn Ads and Google Analytics. It comes in two editions with the same tools and safety model. Use the hosted one unless the user asks to self-host.

## Hosted (AdLoop Cloud, recommended)

There is nothing to install and no API key to ask for.

1. **Add the server to the app you are running in**, not to another app's configuration. Address: `https://mcp.getadloop.com/mcp`, transport Streamable HTTP, name `adloop`.
   - Cline: add it under **MCP Servers** → **Remote Servers** with **Streamable HTTP**, or in `cline_mcp_settings.json`:
     ```json
     {
       "mcpServers": {
         "adloop": {
           "type": "streamableHttp",
           "url": "https://mcp.getadloop.com/mcp"
         }
       }
     }
     ```
     Keep `"type": "streamableHttp"`: without it Cline assumes the older SSE transport.
   - Claude Code: `claude mcp add --transport http adloop https://mcp.getadloop.com/mcp`
   - Cursor: `{"mcpServers": {"adloop": {"url": "https://mcp.getadloop.com/mcp"}}}` in `~/.cursor/mcp.json`
   - VS Code: `{"servers": {"adloop": {"type": "http", "url": "https://mcp.getadloop.com/mcp"}}}` in the user `mcp.json`
   - Other apps: https://docs.getadloop.com/connect/overview
2. **Start the sign-in** (in Cline: **Authenticate** next to the server; in Claude Code: `/mcp` → AdLoop → **Authenticate**). The app opens AdLoop's sign-in page in the browser.
3. **Hand over to the user** for three steps that are theirs to take: creating the free account (or continuing with Google), clicking **Allow access**, and later signing in to their ad platform. Wait for them.
4. **Make the first call.** Run `health_check`. If no ad platform is connected yet, the answer contains a setup link: give it to the user, wait until they have connected Google Ads, Microsoft, Reddit or LinkedIn, then call `health_check` again. No reconnect is needed.

Only when the app cannot open a browser (a headless server) use an API key instead: the user creates it in the dashboard under **Settings → API keys**, and it goes in an `Authorization: Bearer` header. Never ask the user to paste a key into the chat when sign-in is possible.

## Self-hosted

Needs Python 3.11+ and the user's own Google Cloud project with Google Ads API access. Follow the **Setup** section of the README: `pip install adloop`, then `adloop init` (interactive; the user answers the prompts), then add the server as a local stdio command, for example `python -m adloop`.

## After setup

Every change to an ad account is prepared as a preview and applied only after the user approves it. Read the server's instructions before using any write tool.

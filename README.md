# Docker MCP Server

A **proper MCP-compliant** Docker management server. Speaks JSON-RPC 2.0 over stdin/stdout and communicates with the Docker daemon via `/var/run/docker.sock`.

Works with **Zed**, **Claude**, **Cursor**, **VS Code**, and any other MCP-compatible AI editor.

---

## Features

| Tool | What it does |
|---|---|
| `list_containers` | List all containers with status, image, ports |
| `inspect_container` | Detailed container info (network, mounts, env) |
| `start_container` | Start a stopped container |
| `stop_container` | Stop a running container |
| `restart_container` | Restart a container |
| `remove_container` | Remove a container (with optional force) |
| `logs_container` | Get recent log output |
| `exec_container` | Run a command inside a running container |
| `list_images` | List local Docker images |
| `pull_image` | Pull an image from a registry |
| `run_container` | Run a new container with ports, env, etc. |
| `remove_image` | Remove a local image |
| `docker_compose_ps` | List Compose services |
| `docker_compose_up` | Start Compose services |
| `docker_compose_down` | Stop and remove Compose services |
| `docker_compose_logs` | Get Compose service logs |

---

## Setup

### Option A: Run locally (recommended for Zed)

1. **Install dependencies:**
   ```bash
   pip3 install docker
   ```

2. **Make sure Docker is running** and `/var/run/docker.sock` is accessible.

3. **Test it works:**
   ```bash
   echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}' | python3 docker_mcp_server.py
   ```

4. **Add to Zed** (see [Zed Configuration](#zed-configuration) below).

### Option B: Run in Docker container

```bash
docker build -t docker-mcp-server .
docker run --rm -i \
  -v /var/run/docker.sock:/var/run/docker.sock \
  docker-mcp-server
```

---

## Zed Configuration

Add this to `~/.config/zed/settings.json` inside the root object:

```json
"context_servers": {
  "docker-mcp": {
    "command": "python3",
    "args": ["/Users/YOUR_USERNAME/Desktop/docker-mcp-server/docker_mcp_server.py"],
    "env": {
      "DOCKER_MCP_LOG": "/tmp/docker-mcp-server.log"
    }
  }
}
```

Replace `YOUR_USERNAME` with your macOS username.

Then reload Zed (`cmd-shift-p` > **Reload Window**). The agent will have 16 Docker tools available.

---

## Claude Desktop Configuration

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "docker": {
      "command": "python3",
      "args": ["/Users/YOUR_USERNAME/Desktop/docker-mcp-server/docker_mcp_server.py"],
      "env": {
        "DOCKER_MCP_LOG": "/tmp/docker-mcp-server.log"
      }
    }
  }
}
```

---

## Testing

### Via terminal (pipe JSON-RPC)

```bash
# Initialize
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}' | python3 docker_mcp_server.py

# List tools
echo '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' | python3 docker_mcp_server.py

# Call a tool
echo '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"list_containers","arguments":{"all":true}}}' | python3 docker_mcp_server.py
```

### Via MCP Inspector

```bash
npx @modelcontextprotocol/inspector python3 docker_mcp_server.py
```

---

## Architecture

```
AI Editor (Zed/Claude/Cursor)
    |  (stdin/stdout: JSON-RPC 2.0)
    v
docker_mcp_server.py
    |  (Python docker SDK)
    v
/var/run/docker.sock
    |
    v
Docker Daemon
```

---

## License

MIT

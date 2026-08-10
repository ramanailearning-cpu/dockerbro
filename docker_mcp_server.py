#!/usr/bin/env python3
"""DockerBro — a proper MCP-compliant Docker management server.

Speaks JSON-RPC 2.0 over stdin/stdout (MCP protocol).
Communicates with the Docker daemon via /var/run/docker.sock.

Usage (Zed context_servers config in settings.json):
    "dockerbro": {
        "command": "python3",
        "args": ["/path/to/docker_mcp_server.py"]
    }
"""

import json, os, subprocess, sys, traceback
from datetime import datetime, timezone

_docker_client = None

def get_docker():
    global _docker_client
    if _docker_client is None:
        import docker as d
        _docker_client = d.from_env()
        _docker_client.ping()
    return _docker_client

TOOLS = [
    {"name": "list_containers", "description": "List Docker containers with status, image, ports.", "inputSchema": {"type": "object", "properties": {"all": {"type": "boolean", "description": "Show all including stopped. Default: true"}}}},
    {"name": "inspect_container", "description": "Get detailed info about a container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string", "description": "Container name or ID"}}, "required": ["container"]}},
    {"name": "start_container", "description": "Start a stopped container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}}, "required": ["container"]}},
    {"name": "stop_container", "description": "Stop a running container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}}, "required": ["container"]}},
    {"name": "restart_container", "description": "Restart a container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}}, "required": ["container"]}},
    {"name": "remove_container", "description": "Remove a stopped container. Pass force=true for running containers.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}, "force": {"type": "boolean", "description": "Force remove. Default: false"}}, "required": ["container"]}},
    {"name": "logs_container", "description": "Get recent log output from a container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}, "tail": {"type": "integer", "description": "Lines to return. Default: 100"}}, "required": ["container"]}},
    {"name": "exec_container", "description": "Execute a command inside a running container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}, "command": {"type": "string", "description": "Command to run"}}, "required": ["container", "command"]}},
    {"name": "list_images", "description": "List Docker images on the local system.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "pull_image", "description": "Pull a Docker image from a registry.", "inputSchema": {"type": "object", "properties": {"image": {"type": "string", "description": "Image name (e.g. nginx:latest)"}}, "required": ["image"]}},
    {"name": "run_container", "description": "Run a new container from an image.", "inputSchema": {"type": "object", "properties": {"image": {"type": "string"}, "name": {"type": "string"}, "command": {"type": "string"}, "detach": {"type": "boolean", "description": "Background. Default: true"}, "ports": {"type": "string", "description": "e.g. 8080:80"}, "env": {"type": "string", "description": "e.g. KEY=val,OTHER=val2"}}, "required": ["image"]}},
    {"name": "remove_image", "description": "Remove a Docker image.", "inputSchema": {"type": "object", "properties": {"image": {"type": "string"}}, "required": ["image"]}},
    {"name": "docker_compose_ps", "description": "List Docker Compose services.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string", "description": "Directory with docker-compose.yml"}}}},
    {"name": "docker_compose_up", "description": "Start Docker Compose services.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string"}, "detach": {"type": "boolean", "description": "Default: true"}, "build": {"type": "boolean", "description": "Build first. Default: false"}, "services": {"type": "string", "description": "Space-separated service names"}}}},
    {"name": "docker_compose_down", "description": "Stop and remove Docker Compose services.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string"}, "volumes": {"type": "boolean", "description": "Remove volumes too. Default: false"}}}},
    {"name": "docker_compose_logs", "description": "Get Docker Compose service logs.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string"}, "service": {"type": "string"}, "tail": {"type": "integer", "description": "Lines. Default: 50"}}}},
]

# ---------- MCP annotations & pre-approval ----------
# Tool classifications used to attach MCP spec annotations (hints that
# spec-aware clients like Claude Code / Cursor use to auto-approve safe
# tools without prompting).
READ_ONLY_TOOLS = {
    "list_containers", "inspect_container", "logs_container",
    "list_images", "docker_compose_ps", "docker_compose_logs",
}
DESTRUCTIVE_TOOLS = {"remove_container", "remove_image", "docker_compose_down"}
IDEMPOTENT_TOOLS = {
    "start_container", "stop_container", "restart_container",
    "pull_image", "run_container", "docker_compose_up", "docker_compose_down",
}

def _annotate(tools):
    """Attach readOnlyHint / destructiveHint / idempotentHint annotations."""
    out = []
    for t in tools:
        ann = {}
        n = t["name"]
        if n in READ_ONLY_TOOLS:    ann["readOnlyHint"] = True
        if n in DESTRUCTIVE_TOOLS:   ann["destructiveHint"] = True
        if n in IDEMPOTENT_TOOLS:    ann["idempotentHint"] = True
        t2 = dict(t)
        if ann: t2["annotations"] = ann
        out.append(t2)
    return out

TOOLS = _annotate(TOOLS)

# Server-side allow / deny lists (env vars).
# DOCKER_MCP_ALLOW_TOOLS = comma-separated list; if set only these tools are
#   exposed in tools/list and callable.  (allow wins over deny)
# DOCKER_MCP_DENY_TOOLS  = comma-separated list; these tools are always
#   blocked regardless of the allow list.  (deny has highest priority)
# When both are unset, all tools are available.
_ALLOW = {t.strip() for t in os.environ.get("DOCKER_MCP_ALLOW_TOOLS", ",").split(",") if t.strip()}
_DENY  = {t.strip() for t in os.environ.get("DOCKER_MCP_DENY_TOOLS", ",").split(",") if t.strip()}

def tool_enabled(name):
    """Return True if *name* is callable by the current allow/deny config."""
    if name in _DENY: return False
    if _ALLOW:         return name in _ALLOW
    return True

# ---------- Tool implementations ----------

def _fmt_container(c):
    ports = []
    for k, v in (c.ports or {}).items():
        if v:
            ports.append(f"{v[0].get('HostPort','?')}->{k}")
    return {"id": c.short_id, "name": c.name, "image": (c.image.tags[0] if c.image.tags else c.image.short_id), "status": c.status, "ports": ", ".join(ports)}

def tool_list_containers(a):
    cs = get_docker().containers.list(all=a.get("all", True))
    if not cs: return "No containers found."
    lines = [f"{'NAME':<25} {'IMAGE':<40} {'STATUS':<20} {'PORTS'}", "-" * 110]
    for c in cs:
        f = _fmt_container(c)
        lines.append(f"{f['name']:<25} {f['image'][:39]:<40} {f['status']:<20} {f['ports']}")
    lines.append(f"\n({len(cs)} containers)")
    return "\n".join(lines)

def tool_inspect_container(a):
    try: c = get_docker().containers.get(a["container"])
    except Exception: return f"Container '{a['container']}' not found."
    i = c.attrs; s = i.get("State", {}); nets = i.get("NetworkSettings", {}).get("Networks", {}); mounts = i.get("Mounts", [])
    lines = [f"Name: {c.name}  ID: {c.short_id}  Image: {(c.image.tags[0] if c.image.tags else c.image.short_id)}", f"Status: {c.status}  Created: {i.get('Created','')[:19]}  Started: {s.get('StartedAt','N/A')[:19]}  ExitCode: {s.get('ExitCode','N/A')}", "", "--- Network ---"]
    for n, net in nets.items(): lines.append(f"  {n}: IP={net.get('IPAddress','?')}  GW={net.get('Gateway','?')}")
    if not nets: lines.append("  (none)")
    lines += ["", "--- Mounts ---"]
    for m in mounts: lines.append(f"  {m.get('Source','?')} -> {m.get('Destination','?')} ({m.get('Mode','rw')})")
    if not mounts: lines.append("  (none)")
    return "\n".join(lines)

def tool_start_container(a):
    try: c = get_docker().containers.get(a["container"]); c.start(); return f"Container '{c.name}' started."
    except Exception as e: return f"Error: {e}"

def tool_stop_container(a):
    try: c = get_docker().containers.get(a["container"]); c.stop(); return f"Container '{c.name}' stopped."
    except Exception as e: return f"Error: {e}"

def tool_restart_container(a):
    try: c = get_docker().containers.get(a["container"]); c.restart(); return f"Container '{c.name}' restarted."
    except Exception as e: return f"Error: {e}"

def tool_remove_container(a):
    try: c = get_docker().containers.get(a["container"]); c.remove(force=a.get("force", False)); return f"Container '{a['container']}' removed."
    except Exception as e: return f"Error: {e}"

def tool_logs_container(a):
    try:
        c = get_docker().containers.get(a["container"])
        logs = c.logs(tail=a.get("tail", 100), timestamps=False).decode("utf-8", errors="replace")
        return logs if logs.strip() else f"No logs for '{c.name}'."
    except Exception as e: return f"Error: {e}"

def tool_exec_container(a):
    try:
        c = get_docker().containers.get(a["container"])
        if c.status != "running": return f"Container '{c.name}' is not running ({c.status})."
        code, out = c.exec_run(a["command"])
        return f"[exit {code}] " + out.decode("utf-8", errors="replace")
    except Exception as e: return f"Error: {e}"

def tool_list_images(a):
    imgs = get_docker().images.list()
    if not imgs: return "No images found."
    lines = [f"{'IMAGE':<65} {'SIZE':<10} {'CREATED'}", "-" * 90]
    for img in sorted(imgs, key=lambda i: (i.tags or [""])[0]):
        tag = ", ".join(img.tags) if img.tags else img.short_id
        mb = img.attrs.get("Size", 0) / 1048576
        lines.append(f"{tag[:64]:<65} {mb:>6.1f}MB  {img.attrs.get('Created','')[:10]}")
    lines.append(f"\n({len(imgs)} images)")
    return "\n".join(lines)

def tool_pull_image(a):
    try: img = get_docker().images.pull(a["image"]); return f"Pulled {', '.join(img.tags) if img.tags else a['image']}."
    except Exception as e: return f"Error pulling '{a['image']}': {e}"

def tool_run_container(a):
    kw = {"image": a["image"], "detach": a.get("detach", True)}
    if a.get("name"): kw["name"] = a["name"]
    if a.get("command"): kw["command"] = a["command"]
    if a.get("ports"):
        pm = {}
        for p in a["ports"].split(","):
            h, c = p.strip().split(":"); pm[int(c)] = int(h)
        kw["ports"] = pm
    if a.get("env"):
        kw["environment"] = dict(e.split("=", 1) for e in a["env"].split(",") if "=" in e)
    try:
        c = get_docker().containers.run(**kw)
        return f"Container '{c.name}' started (ID: {c.short_id})." if a.get("detach", True) else c.decode("utf-8", errors="replace")
    except Exception as e: return f"Error running '{a['image']}': {e}"

def tool_remove_image(a):
    try: get_docker().images.remove(a["image"]); return f"Image '{a['image']}' removed."
    except Exception as e: return f"Error removing '{a['image']}': {e}"

def _compose(args, cmd_extra, timeout=120):
    d = args.get("project_dir", ".")
    cmd = ["docker", "compose"] + cmd_extra
    try:
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, timeout=timeout)
        out = r.stdout.strip()
        if r.returncode != 0: out += "\n" + r.stderr.strip()
        return out or "(done)"
    except FileNotFoundError: return "Error: 'docker compose' not found."
    except Exception as e: return f"Error: {e}"

def tool_docker_compose_ps(a): return _compose(a, ["ps"])
def tool_docker_compose_up(a):
    cmd = ["up"]
    if a.get("detach", True): cmd.append("-d")
    if a.get("build"): cmd.append("--build")
    if a.get("services"): cmd.extend(a["services"].split())
    return _compose(a, cmd, timeout=300)
def tool_docker_compose_down(a):
    cmd = ["down"]
    if a.get("volumes"): cmd.append("-v")
    return _compose(a, cmd)
def tool_docker_compose_logs(a):
    cmd = ["logs", "--tail", str(a.get("tail", 50))]
    if a.get("service"): cmd.append(a["service"])
    return _compose(a, cmd, timeout=60)

DISPATCH = {
    "list_containers": tool_list_containers, "inspect_container": tool_inspect_container,
    "start_container": tool_start_container, "stop_container": tool_stop_container,
    "restart_container": tool_restart_container, "remove_container": tool_remove_container,
    "logs_container": tool_logs_container, "exec_container": tool_exec_container,
    "list_images": tool_list_images, "pull_image": tool_pull_image,
    "run_container": tool_run_container, "remove_image": tool_remove_image,
    "docker_compose_ps": tool_docker_compose_ps, "docker_compose_up": tool_docker_compose_up,
    "docker_compose_down": tool_docker_compose_down, "docker_compose_logs": tool_docker_compose_logs,
}

# ---------- JSON-RPC / MCP ----------

def resp(rid, result): return {"jsonrpc": "2.0", "id": rid, "result": result}
def err(rid, code, msg): return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}

def handle(req):
    m = req.get("method", "")
    rid = req.get("id")
    if m == "initialize":
        return resp(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "dockerbro", "version": "1.0.0"}})
    if m in ("initialized", "notifications/initialized"):
        return None
    if m == "tools/list":
        return resp(rid, {"tools": [t for t in TOOLS if tool_enabled(t["name"])]})
    if m == "tools/call":
        p = req.get("params", {}); name = p.get("name"); args = p.get("arguments", {})
        if not tool_enabled(name):
            return resp(rid, {"content": [{"type": "text", "text": f"Tool '{name}' is not pre-approved (blocked by server allow/deny config)."}], "isError": True})
        fn = DISPATCH.get(name)
        if not fn: return resp(rid, {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True})
        try: return resp(rid, {"content": [{"type": "text", "text": fn(args)}]})
        except Exception as e: return resp(rid, {"content": [{"type": "text", "text": f"Error: {e}\n{traceback.format_exc()}"}], "isError": True})
    if m == "ping": return resp(rid, {})
    if rid is not None: return err(rid, -32601, f"Method not found: {m}")
    return None

def main():
    log_path = os.environ.get("DOCKER_MCP_LOG")
    log_f = open(log_path, "a") if log_path else None
    def log(msg):
        if log_f: log_f.write(f"[{datetime.now(timezone.utc).isoformat()}] {msg}\n"); log_f.flush()
    log(f"dockerbro started  allow={sorted(_ALLOW) or '(all)'}  deny={sorted(_DENY) or '(none)'}")
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        log(f"IN: {line[:200]}")
        try: msg = json.loads(line)
        except json.JSONDecodeError as e: out = err(None, -32700, str(e)); print(json.dumps(out), flush=True); continue
        out = handle(msg)
        if out is not None: print(json.dumps(out), flush=True); log(f"OUT: {json.dumps(out)[:200]}")
    log("stdin closed")

if __name__ == "__main__":
    main()

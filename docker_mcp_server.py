#!/usr/bin/env python3
"""DockerBro — a proper MCP-compliant Docker management server.

Speaks JSON-RPC 2.0 over stdin/stdout (MCP protocol).
Communicates with the Docker daemon via the local Docker socket/pipe or DOCKER_HOST.

Usage (Zed context_servers config in settings.json):
    "dockerbro": {
        "command": "dockerbro"
    }
"""

import ipaddress, json, os, re, stat, subprocess, sys, traceback
from datetime import datetime, timezone

_docker_client = None
_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
MAX_TAIL_LINES = 10000
MAX_OUTPUT_CHARS = 500_000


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
    {"name": "logs_container", "description": "Get recent log output from a container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}, "tail": {"type": "integer", "description": "Lines to return (1-10000). Default: 100"}}, "required": ["container"]}},
    {"name": "exec_container", "description": "Execute a command inside a running container.", "inputSchema": {"type": "object", "properties": {"container": {"type": "string"}, "command": {"type": "string", "description": "Command to run"}}, "required": ["container", "command"]}},
    {"name": "list_images", "description": "List Docker images on the local system.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "pull_image", "description": "Pull a Docker image from a registry.", "inputSchema": {"type": "object", "properties": {"image": {"type": "string", "description": "Image name (e.g. nginx:latest)"}}, "required": ["image"]}},
    {"name": "run_container", "description": "Run a new container from an image.", "inputSchema": {"type": "object", "properties": {"image": {"type": "string"}, "name": {"type": "string"}, "command": {"type": "string"}, "detach": {"type": "boolean", "description": "Background. Default: true"}, "ports": {"type": "string", "description": "e.g. 8080:80 (binds to 127.0.0.1 by default) or 0.0.0.0:8080:80"}, "env": {"type": "string", "description": "e.g. KEY=val,OTHER=val2"}}, "required": ["image"]}},
    {"name": "remove_image", "description": "Remove a Docker image.", "inputSchema": {"type": "object", "properties": {"image": {"type": "string"}}, "required": ["image"]}},
    {"name": "docker_compose_ps", "description": "List Docker Compose services.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string", "description": "Directory with docker-compose.yml"}}}},
    {"name": "docker_compose_up", "description": "Start Docker Compose services.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string"}, "detach": {"type": "boolean", "description": "Default: true"}, "build": {"type": "boolean", "description": "Build first. Default: false"}, "services": {"type": "string", "description": "Space-separated service names"}}}},
    {"name": "docker_compose_down", "description": "Stop and remove Docker Compose services.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string"}, "volumes": {"type": "boolean", "description": "Remove volumes too. Default: false"}}}},
    {"name": "docker_compose_logs", "description": "Get Docker Compose service logs.", "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string"}, "service": {"type": "string"}, "tail": {"type": "integer", "description": "Lines (1-10000). Default: 50"}}}},
]

# ---------- MCP annotations & pre-approval ----------
# Tool classifications used to attach MCP spec annotations (hints that
# spec-aware clients like Claude Code / Cursor use to auto-approve safe
# tools without prompting).
READ_ONLY_TOOLS = {
    "list_containers", "inspect_container", "logs_container",
    "list_images", "docker_compose_ps", "docker_compose_logs",
}
DESTRUCTIVE_TOOLS = {
    "remove_container", "remove_image", "exec_container", "docker_compose_down",
}
IDEMPOTENT_TOOLS = {
    "start_container", "stop_container", "restart_container",
    "pull_image", "docker_compose_up", "docker_compose_down",
}
OPEN_WORLD_TOOLS = {
    "pull_image", "run_container", "exec_container", "docker_compose_up",
}


def _annotate(tools):
    """Attach readOnlyHint / destructiveHint / idempotentHint / openWorldHint annotations."""
    out = []
    for t in tools:
        ann = {}
        n = t["name"]
        if n in READ_ONLY_TOOLS:
            ann["readOnlyHint"] = True
            ann["destructiveHint"] = False
        if n in DESTRUCTIVE_TOOLS:
            ann["destructiveHint"] = True
        if n in IDEMPOTENT_TOOLS:
            ann["idempotentHint"] = True
        if n in OPEN_WORLD_TOOLS:
            ann["openWorldHint"] = True
        t2 = dict(t)
        if ann:
            t2["annotations"] = ann
        out.append(t2)
    return out


TOOLS = _annotate(TOOLS)

# Server-side allow / deny lists (env vars).
# DOCKER_MCP_ALLOW_TOOLS = comma-separated list; if set only these tools are
#   exposed in tools/list and callable.
# DOCKER_MCP_DENY_TOOLS  = comma-separated list; these tools are always
#   blocked regardless of the allow list.  (deny has highest priority)
# When both are unset, all tools are available.
_ALLOW = {t.strip() for t in os.environ.get("DOCKER_MCP_ALLOW_TOOLS", "").split(",") if t.strip()}
_DENY  = {t.strip() for t in os.environ.get("DOCKER_MCP_DENY_TOOLS", "").split(",") if t.strip()}

# Optional comma-separated list of allowed root directories for docker compose tools.
# When set, project_dir must resolve inside one of these directories.
_ALLOWED_DIRS = [
    os.path.realpath(os.path.expanduser(d.strip()))
    for d in os.environ.get("DOCKER_MCP_ALLOWED_DIRS", "").split(",")
    if d.strip()
]


def tool_enabled(name):
    """Return True if *name* is callable by the current allow/deny config."""
    if not isinstance(name, str):
        return False
    if name in _DENY:
        return False
    if _ALLOW:
        return name in _ALLOW
    return True


# ---------- Input validation & output helpers ----------

def _truncate(text, limit=MAX_OUTPUT_CHARS):
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def _validate_tail(val, default):
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError("tail must be an integer.")
    if val < 1 or val > MAX_TAIL_LINES:
        raise ValueError(f"tail must be between 1 and {MAX_TAIL_LINES}.")
    return val


def _validate_service_name(name):
    if not isinstance(name, str) or not _SERVICE_NAME_RE.match(name):
        raise ValueError(f"Invalid service name '{name}'. Only alphanumeric, '.', '_', '-' allowed (cannot start with '-').")
    return name


def _validate_port(val):
    port = int(val)
    if port < 1 or port > 65535:
        raise ValueError(f"Port out of range (1-65535): {port}")
    return port


def _resolve_project_dir(raw_dir):
    if raw_dir is None:
        raw_dir = "."
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        raise ValueError("project_dir must be a non-empty string.")
    real_dir = os.path.realpath(os.path.expanduser(raw_dir))
    if not os.path.isdir(real_dir):
        raise ValueError(f"Directory not found: '{raw_dir}'")
    if _ALLOWED_DIRS:
        allowed = False
        for root in _ALLOWED_DIRS:
            try:
                if os.path.commonpath([real_dir, root]) == root:
                    allowed = True
                    break
            except ValueError:
                continue
        if not allowed:
            raise ValueError("project_dir is outside DOCKER_MCP_ALLOWED_DIRS.")
    return real_dir


# ---------- Tool implementations ----------

def _fmt_container(c):
    ports = []
    for k, v in (c.ports or {}).items():
        if v:
            ports.append(f"{v[0].get('HostPort','?')}->{k}")
    return {"id": c.short_id, "name": c.name, "image": (c.image.tags[0] if c.image.tags else c.image.short_id), "status": c.status, "ports": ", ".join(ports)}


def tool_list_containers(a):
    cs = get_docker().containers.list(all=bool(a.get("all", True)))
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
    try: c = get_docker().containers.get(a["container"]); c.remove(force=bool(a.get("force", False))); return f"Container '{a['container']}' removed."
    except Exception as e: return f"Error: {e}"


def tool_logs_container(a):
    try:
        tail = _validate_tail(a.get("tail"), 100)
        c = get_docker().containers.get(a["container"])
        logs = c.logs(tail=tail, timestamps=False).decode("utf-8", errors="replace")
        return _truncate(logs) if logs.strip() else f"No logs for '{c.name}'."
    except Exception as e: return f"Error: {e}"


def tool_exec_container(a):
    try:
        c = get_docker().containers.get(a["container"])
        if c.status != "running": return f"Container '{c.name}' is not running ({c.status})."
        code, out = c.exec_run(a["command"])
        return _truncate(f"[exit {code}] " + out.decode("utf-8", errors="replace"))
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


def _parse_ports(ports_str):
    """Parse port mappings like '8080:80' (binds 127.0.0.1 by default) or '0.0.0.0:8080:80'."""
    pm = {}
    for entry in ports_str.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) == 2:
            host_ip = "127.0.0.1"
            host_port = _validate_port(parts[0].strip())
            container_port = _validate_port(parts[1].strip())
        elif len(parts) == 3:
            host_ip = parts[0].strip() or "127.0.0.1"
            ipaddress.ip_address(host_ip)
            host_port = _validate_port(parts[1].strip())
            container_port = _validate_port(parts[2].strip())
        else:
            raise ValueError(f"Invalid port mapping '{entry}'. Expected 'HOST:CONTAINER' or 'IP:HOST:CONTAINER'.")
        pm[container_port] = (host_ip, host_port)
    return pm


def tool_run_container(a):
    kw = {"image": a["image"], "detach": bool(a.get("detach", True))}
    if a.get("name"): kw["name"] = a["name"]
    if a.get("command"): kw["command"] = a["command"]
    if a.get("ports"):
        try:
            kw["ports"] = _parse_ports(a["ports"])
        except Exception as e:
            return f"Error: {e}"
    if a.get("env"):
        kw["environment"] = dict(e.split("=", 1) for e in a["env"].split(",") if "=" in e)
    try:
        c = get_docker().containers.run(**kw)
        return f"Container '{c.name}' started (ID: {c.short_id})." if kw["detach"] else _truncate(c.decode("utf-8", errors="replace"))
    except Exception as e: return f"Error running '{a['image']}': {e}"


def tool_remove_image(a):
    try: get_docker().images.remove(a["image"]); return f"Image '{a['image']}' removed."
    except Exception as e: return f"Error removing '{a['image']}': {e}"


def _compose(args, cmd_extra, timeout=120):
    try:
        d = _resolve_project_dir(args.get("project_dir"))
    except ValueError as e:
        return f"Error: {e}"
    cmd = ["docker", "compose"] + cmd_extra
    try:
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, timeout=timeout)
        out = r.stdout.strip()
        if r.returncode != 0: out += "\n" + r.stderr.strip()
        return _truncate(out) if out else "(done)"
    except FileNotFoundError: return "Error: 'docker compose' not found."
    except Exception as e: return f"Error: {e}"


def tool_docker_compose_ps(a): return _compose(a, ["ps"])


def tool_docker_compose_up(a):
    cmd = ["up"]
    if a.get("detach", True): cmd.append("-d")
    if a.get("build"): cmd.append("--build")
    if a.get("services"):
        try:
            services = [_validate_service_name(s) for s in str(a["services"]).split()]
        except ValueError as e:
            return f"Error: {e}"
        if services:
            cmd.append("--")
            cmd.extend(services)
    return _compose(a, cmd, timeout=300)


def tool_docker_compose_down(a):
    cmd = ["down"]
    if a.get("volumes"): cmd.append("-v")
    return _compose(a, cmd)


def tool_docker_compose_logs(a):
    try:
        tail = _validate_tail(a.get("tail"), 50)
    except ValueError as e:
        return f"Error: {e}"
    cmd = ["logs", "--tail", str(tail)]
    if a.get("service"):
        try:
            svc = _validate_service_name(a["service"])
        except ValueError as e:
            return f"Error: {e}"
        cmd.extend(["--", svc])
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

# ---------- Secure debug logging ----------

def _open_log_file(log_path):
    """Open log file with 0600 permissions, refusing symlinks and non-regular files."""
    if not log_path:
        return None
    if os.path.islink(log_path):
        raise OSError("DOCKER_MCP_LOG must not be a symlink.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(log_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("DOCKER_MCP_LOG must point to a regular file.")
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def _summarize_in(msg):
    """Return a redacted summary of an incoming JSON-RPC request (no argument values)."""
    if not isinstance(msg, dict):
        return f"invalid-request type={type(msg).__name__}"
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "tools/call":
        p = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        args = p.get("arguments") if isinstance(p.get("arguments"), dict) else {}
        return f"id={rid} method=tools/call tool={p.get('name')} arg_keys={sorted(args.keys())}"
    return f"id={rid} method={m}"


def _summarize_out(out):
    """Return a redacted summary of an outgoing JSON-RPC response (no payload body)."""
    if not isinstance(out, dict):
        return "invalid-response"
    rid = out.get("id")
    if "error" in out:
        return f"id={rid} rpc_error={out['error'].get('code')}"
    res = out.get("result") if isinstance(out.get("result"), dict) else {}
    return f"id={rid} ok isError={bool(res.get('isError', False))}"


# ---------- JSON-RPC / MCP ----------

def resp(rid, result): return {"jsonrpc": "2.0", "id": rid, "result": result}
def err(rid, code, msg): return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def handle(req, log_fn=None):
    if not isinstance(req, dict):
        return err(None, -32600, "Invalid Request: expected JSON object")
    m = req.get("method", "")
    rid = req.get("id")
    if not isinstance(m, str):
        return err(rid, -32600, "Invalid Request: method must be a string")
    if m == "initialize":
        return resp(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "dockerbro", "version": "1.0.2"}})
    if m in ("initialized", "notifications/initialized"):
        return None
    if m == "tools/list":
        return resp(rid, {"tools": [t for t in TOOLS if tool_enabled(t["name"])]})
    if m == "tools/call":
        p = req.get("params")
        if not isinstance(p, dict):
            return err(rid, -32602, "Invalid params: expected object")
        name = p.get("name")
        args = p.get("arguments", {})
        if not isinstance(name, str):
            return err(rid, -32602, "Invalid params: tool name must be a string")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return err(rid, -32602, "Invalid params: arguments must be an object")
        if not tool_enabled(name):
            return resp(rid, {"content": [{"type": "text", "text": f"Tool '{name}' is not pre-approved (blocked by server allow/deny config)."}], "isError": True})
        fn = DISPATCH.get(name)
        if not fn:
            return resp(rid, {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True})
        try:
            return resp(rid, {"content": [{"type": "text", "text": fn(args)}]})
        except Exception as e:
            if log_fn:
                log_fn(f"TRACEBACK ({name}): {traceback.format_exc()}")
            return resp(rid, {"content": [{"type": "text", "text": f"Error: {type(e).__name__}: {e}"}], "isError": True})
    if m == "ping":
        return resp(rid, {})
    if rid is not None:
        return err(rid, -32601, f"Method not found: {m}")
    return None


def main():
    log_path = os.environ.get("DOCKER_MCP_LOG")
    log_f = _open_log_file(log_path) if log_path else None
    def log(msg):
        if log_f:
            log_f.write(f"[{datetime.now(timezone.utc).isoformat()}] {msg}\n")
            log_f.flush()
    try:
        log(f"dockerbro started  allow={sorted(_ALLOW) or '(all)'}  deny={sorted(_DENY) or '(none)'}  allowed_dirs={len(_ALLOWED_DIRS) or '(all)'}")
        for line in sys.stdin:
            line = line.strip()
            if not line: continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as e:
                log("IN: invalid-json")
                out = err(None, -32700, str(e))
                print(json.dumps(out), flush=True)
                continue
            log(f"IN: {_summarize_in(msg)}")
            out = handle(msg, log_fn=log)
            if out is not None:
                print(json.dumps(out), flush=True)
                log(f"OUT: {_summarize_out(out)}")
        log("stdin closed")
    finally:
        if log_f:
            log_f.close()


if __name__ == "__main__":
    main()


"""Quartermaster setup: find what this machine runs and write the inventory.

  python agent/setup.py                 first run: host facts, a checklist of kinds, detection, review, write
  python agent/setup.py detect          later: re-scan and propose what the inventory does not have yet
  options: --yes (accept every proposal and default), --kinds strata,maya,... (skip the checklist),
           --skip id,id (leave these proposals out; for scripted runs with --yes),
           --home DIR (write the inventory, presets and key there; the agent reads it with QM_HOME=DIR),
           --force (setup over an existing inventory; the old one is kept as a .bak), --no-startup

What it reads: the OS (host name, CPU, RAM, nvidia-smi), the engines' own configuration files for ports,
model names and logs, listening ports and the command lines of the processes behind them, and a client's
configuration for the local URLs it points at. Files named like secrets are never opened. Nothing leaves
the machine; the owner confirms before anything is written. Stdlib only."""
from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WIN = platform.system() == "Windows"
HOMEDIR = Path.home()
LOCAL = Path(os.environ.get("LOCALAPPDATA") or HOMEDIR / "AppData" / "Local")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
KINDS = [("strata", "Strata"), ("maya", "Maya"), ("ollama", "Ollama"), ("llamacpp", "llama.cpp (llama-server)"),
         ("polystrata", "PolyStrata"), ("basalt", "Basalt"), ("ik-llamacpp", "ik_llama.cpp"), ("koboldcpp", "KoboldCpp"), ("tabbyapi", "TabbyAPI"),
         ("textgen", "textgen (text-generation-webui)"), ("foundry-local", "Foundry Local"),
         ("comfyui", "ComfyUI"), ("openwebui", "OpenWebUI"), ("pi", "Pi coding agent"), ("codex", "Codex CLI"),
         ("claude", "Claude Code")]
SECRET_NAMES = re.compile(r"(auth|token|secret|credential|password|\.key$)", re.I)
ARGS = {"yes": False, "kinds": None, "home": None, "force": False, "startup": None, "mode": "setup", "skip": None}


# ---- small helpers ---------------------------------------------------------------

def run(args, timeout=20, cwd=None):
    try:
        p = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout, cwd=cwd,
                           creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
        return p.returncode, p.stdout or "", p.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def get_json(url, timeout=2.0):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "null")
    except Exception:  # noqa: BLE001
        return 0, None


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ask(question: str, default: bool = True) -> bool:
    if ARGS["yes"]:
        return default
    if not sys.stdin or not sys.stdin.isatty():
        sys.exit(f"no terminal to answer '{question}': run with --yes to accept the defaults")
    a = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not a else a.startswith("y")


def ask_text(question: str, default: str) -> str:
    if ARGS["yes"] or not sys.stdin or not sys.stdin.isatty():
        return default
    a = input(f"{question} [{default}] ").strip()
    return a or default


def which(name: str) -> str | None:
    return shutil.which(name)


def py_in(root: Path) -> Path | None:
    for v in (".venv", "venv"):
        p = root / v / ("Scripts/python.exe" if WIN else "bin/python")
        if p.exists():
            return p
    return None


def version_token(text: str) -> str:
    m = re.search(r"\d+\.\d+(?:\.\d+)*", text or "")
    return m.group(0) if m else (text.strip().splitlines()[0][:40] if text.strip() else "")


def fixed_drives() -> list[Path]:
    if not WIN:
        return [Path("/")]
    out = []
    for c in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        if ctypes.windll.kernel32.GetDriveTypeW(f"{c}:\\") == 3:         # DRIVE_FIXED
            out.append(Path(f"{c}:\\"))
    return out


# ---- the host ----------------------------------------------------------------------

def ram_total_gib() -> float | None:
    if WIN:
        class M(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = M()
        m.dwLength = ctypes.sizeof(m)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return round(m.ullTotalPhys / 1024 ** 3, 1)
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return round(int(line.split()[1]) / 1024 ** 2, 1)
    except OSError:
        pass
    return None


def cpu_name() -> str:
    if WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown CPU"


def gpus() -> list[dict]:
    smi = which("nvidia-smi") or (r"C:\Windows\System32\nvidia-smi.exe" if WIN else "/usr/bin/nvidia-smi")
    rc, out, _ = run([smi, "--query-gpu=index,name,memory.total", "--format=csv,noheader,nounits"], timeout=15)
    found = []
    if rc == 0:
        for line in out.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                try:
                    total = int(float(parts[2]))
                except ValueError:
                    continue
                found.append({"index": int(parts[0]), "name": parts[1], "total_mib": total,
                              "free_card_mib": 4096 if total >= 24000 else 2048,
                              "_free_card": "the card counts as free for a load when nvidia-smi memory.used is below this; raise it if the bare desktop sits higher"})
    return found


def host_facts() -> dict:
    ram = ram_total_gib()
    return {"host": socket.gethostname(), "os": platform.platform(), "cpu": cpu_name(), "cores": os.cpu_count(),
            "ram_total_gib": ram, "gpus": gpus()}


# ---- running processes: the universal fallback -----------------------------------------

def listening() -> dict[int, int]:
    """{port: pid} for TCP listeners."""
    ports = {}
    if WIN:
        rc, out, _ = run(["netstat.exe", "-ano", "-p", "tcp"], timeout=15)
        for line in out.splitlines():
            p = line.split()
            if len(p) >= 5 and p[0] == "TCP" and p[3] == "LISTENING":
                try:
                    ports.setdefault(int(p[1].rsplit(":", 1)[1]), int(p[4]))
                except ValueError:
                    pass
    else:
        rc, out, _ = run(["ss", "-ltnp"], timeout=15)
        for line in out.splitlines()[1:]:
            p = line.split()
            m = re.search(r"pid=(\d+)", line)
            if len(p) >= 4 and m:
                try:
                    ports.setdefault(int(p[3].rsplit(":", 1)[1]), int(m.group(1)))
                except ValueError:
                    pass
    return ports


def cmdlines(pids: list[int]) -> dict[int, str]:
    if not pids:
        return {}
    if WIN:
        ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        flt = " -or ".join(f"$_.ProcessId -eq {int(p)}" for p in pids)
        rc, out, _ = run([ps, "-NoProfile", "-NonInteractive", "-Command",
                          f"Get-CimInstance Win32_Process | Where-Object {{ {flt} }} | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"], timeout=40)
        try:
            data = json.loads(out or "[]")
            data = data if isinstance(data, list) else [data]
            return {int(d["ProcessId"]): d.get("CommandLine") or "" for d in data if d}
        except (ValueError, KeyError, TypeError):
            return {}
    res = {}
    for p in pids:
        try:
            res[p] = Path(f"/proc/{p}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            pass
    return res


def argv_of(pid: int, cmd: str) -> list[str]:
    """A process's argv: exact from /proc on Linux, split from its command line elsewhere."""
    if not WIN:
        try:
            return [a.decode("utf-8", "replace") for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a]
        except OSError:
            pass
    return [a or b for a, b in re.findall(r"\"([^\"]+)\"|(\S+)", cmd)]


def router_list(port: int) -> list[dict]:
    """A llama.cpp router's GET /models: [{id, status: {value, args}, ...}], [] if it does not answer."""
    st, body = get_json(f"http://127.0.0.1:{port}/models")
    return [m for m in (body or {}).get("data", []) if isinstance(m, dict) and m.get("id")] if st == 200 and isinstance(body, dict) else []


def flag(args: list, name: str) -> str | None:
    args = [str(a) for a in args]
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None


def systemd_unit(pid: int) -> tuple[str, str] | None:
    """("user" | "system", "name.service") when systemd keeps this process, from its cgroup (Linux)."""
    if WIN:
        return None
    try:
        cg = Path(f"/proc/{pid}/cgroup").read_text().strip().splitlines()[-1].split(":", 2)[-1]
    except (OSError, IndexError):
        return None
    leaf = cg.rstrip("/").rsplit("/", 1)[-1]
    if not leaf.endswith(".service") or leaf.startswith("user@"):
        return None
    return ("user" if "/user@" in cg else "system"), leaf


def running_servers() -> list[dict]:
    """Recognisable engine processes behind listening ports: [{port, pid, kind, cmd}]. Two kinds are for telling
    apart only and no detector takes them: ollama-runner (Ollama's own llama-server, one per loaded model) and
    llamacpp-child (a model a llama.cpp router started on a port of its own)."""
    ports = listening()
    cl = cmdlines(sorted(set(ports.values())))
    found = []
    for port, pid in sorted(ports.items()):
        cmd = cl.get(pid, "")
        low = cmd.lower()
        kind = None
        if "polystrata" in low and ("server.py" in low or "polystrata.py" in low):
            kind = "polystrata"                    # the same serve/server.py --engine strata shape as Strata: the folder's name decides
        elif "serve.server" in low and "--engine-bin" in low and "basalt" in low:
            kind = "basalt"                        # python -m serve.server --engine-bin <root>/bin/basalt: the listener `basalt serve` starts
        elif ("serve\\server.py" in low or "serve/server.py" in low) and "--engine" in low and "strata" in low or "strata.exe" in low or "strata-dsv41" in low:
            kind = "strata"
        elif "maya.py" in low or "maya.exe" in low:
            kind = "maya"
        elif "llama-server" in low:
            # Ollama ships its runner as lib/ollama/llama-server: that one is Ollama's, not a llama.cpp install;
            # ik_llama.cpp builds a llama-server of the same name, told apart by the folder its path runs through
            before = low.split("llama-server", 1)[0]
            kind = "ollama-runner" if "ollama" in before else "ik-llamacpp" if "ik_llama" in before else "llamacpp"
        elif "koboldcpp" in low:
            kind = "koboldcpp"
        elif "tabbyapi" in low and ("main.py" in low or "start.py" in low):
            kind = "tabbyapi"
        elif ("textgen" in low or "text-generation-webui" in low) and "server.py" in low:
            kind = "textgen"
        elif "comfyui" in low and "main.py" in low:
            kind = "comfyui"
        elif "ollama" in low:
            kind = "ollama"
        if kind:
            found.append({"port": port, "pid": pid, "kind": kind, "cmd": cmd})
    children = set()
    for r in found:
        if r["kind"] != "llamacpp":
            continue
        st, props = get_json(f"http://127.0.0.1:{r['port']}/props")
        if (isinstance(props, dict) and props.get("role") == "router") or re.search(r"--models-(dir|preset)\b", r["cmd"]):
            r["kind"] = "llamacpp-router"
            for m in router_list(r["port"]):
                child = flag((m.get("status") or {}).get("args") or [], "--port") or ""
                if child.isdigit() and int(child):
                    children.add(int(child))
    for r in found:
        if r["kind"] == "llamacpp" and r["port"] in children:
            r["kind"] = "llamacpp-child"
    return found


def unit_key(u: dict) -> tuple:
    """What makes a unit the same unit for detect: its port, and for a router's model, which model."""
    return u.get("port"), u.get("router_model")


def quant_of(stem: str) -> str:
    m = re.search(r"(?:^|[-_.])(i?q\d(?:_[a-z0-9]+)*|bf16|f16|f32|mxfp4)$", stem, re.I)
    return m.group(1).upper() if m else ""


# ---- detectors ---------------------------------------------------------------------------

def strata_home(root: Path) -> Path:
    """Where a Strata checkout keeps its Terminal: since 0.2.16 terminal/ holds strata.py, serve/, the .venv, the
    strata-<model>.json run configs and the run-<model> launchers; before that, the root itself."""
    return root / "terminal" if (root / "terminal" / "strata.py").exists() else root


def detect_strata(seen: dict) -> dict:
    out = {"engines": [], "units": [], "notes": []}
    roots = [HOMEDIR / "Strata", LOCAL / "Strata", LOCAL / "Programs" / "Strata"]
    exe = which("strata")
    if exe:
        roots.insert(0, Path(exe).resolve().parent)
    root = next((r for r in roots if (r / "strata.py").exists() or (r / "terminal" / "strata.py").exists()
                 or (r / "engine" / "strata.exe").exists()), None)
    if not root:
        return out
    home = strata_home(root)
    py = py_in(home) or py_in(root) or Path(sys.executable)
    e = {"id": "strata", "kind": "strata", "name": "Strata", "root": str(root)}
    if (home / "strata.py").exists():
        e["version_cmd"] = [str(py), str(home / "strata.py"), "--version"]
    out["engines"].append(e)
    launchers = {b: b.read_text(encoding="utf-8", errors="replace") for b in home.glob("run-*.bat" if WIN else "run-*.sh")}
    for cfg in sorted(home.glob("strata-*.json")):
        if cfg.name.endswith(".shared-settings.json"):
            continue
        d = load_json(cfg)
        if not isinstance(d, dict) or not d.get("port"):
            continue
        uid = cfg.stem[len("strata-"):]
        bat = next((b for b, t in launchers.items() if cfg.name in t), None)
        argv = [str(bat)] if bat else [str(py), str(home / "serve" / "server.py"), "--engine", "strata", "--config", str(cfg), "--port", str(d["port"])]
        idle = d.get("idle_unload_s")
        args = [str(a) for a in d.get("args") or []]
        ctx = int(args[args.index("--max-context") + 1]) if "--max-context" in args[:-1] and args[args.index("--max-context") + 1].isdigit() else None
        out["units"].append({
            "id": uid, "engine": "strata", "kind": "strata", "name": d.get("model_name") or uid, "model": d.get("model_name") or "",
            "model_id": d.get("model_name"), "context": ctx, "vision": bool(d.get("vision")), "quant": "", "port": int(d["port"]),
            "footprint": {"vram_gib": None, "ram_gib": None},
            "start": {"argv": argv, "cwd": str(d.get("cwd") or home), "loads_at_start": True},
            "log": d.get("log") or str(home / f"{cfg.stem}.log"), "config": str(cfg),
            "timeouts": {"start_s": 360, "load_s": 360, "unload_s": 90},
            "notes": f"idle_unload_s {idle}" + ("; loads on the first inference request from anyone" if idle == 0 else ""),
            "parkable": idle == 0, "source": ""})
        seen[int(d["port"])] = uid
    launch = LOCAL / "Strata" / "launch"
    if launch.is_dir():
        for pj in sorted(launch.glob("*.json")):
            if pj.name.endswith(".choices.json"):
                continue
            d = load_json(pj)
            if not isinstance(d, dict) or not d.get("port"):
                continue
            preset = pj.stem
            out["units"].append({
                "id": preset, "engine": "strata", "kind": "strata-launch", "name": d.get("model_name") or preset,
                "model": d.get("model_name") or "", "model_id": d.get("model_name"), "context": None, "vision": True, "quant": "",
                "port": int(d["port"]), "footprint": {"vram_gib": None, "ram_gib": None}, "preset": preset,
                "python": str(py), "strata_py": str(home / "strata.py"), "cwd": str(d.get("cwd") or home),
                "log": d.get("log") or str(launch / f"{preset}.engine.log"),
                "timeouts": {"start_s": 420, "load_s": 420, "unload_s": 200},
                "notes": "launch namespace: start = strata launch --preset --no-tui --yes; stop = strata launch --stop --preset. No lazy load: the server IS the load.",
                "source": ""})
            if int(d["port"]) in seen:
                out["notes"].append(f"launch preset {preset} shares port {d['port']} with {seen[int(d['port'])]}: keep the ones you use")
            seen.setdefault(int(d["port"]), preset)
    return out


def detect_maya(seen: dict) -> dict:
    out = {"engines": [], "units": [], "notes": []}
    roots = [HOMEDIR / "Maya", HOMEDIR / "project-maya", LOCAL / "Maya"]
    root = next((r for r in roots if (r / "maya.py").exists()), None)
    if not root:
        return out
    py = py_in(root) or Path(sys.executable)
    e = {"id": "maya", "kind": "maya", "name": "Maya", "root": str(root)}
    if (root / "VERSION").exists():
        e["version_file"] = str(root / "VERSION")
    out["engines"].append(e)
    bats = {b: b.read_text(encoding="utf-8", errors="replace") for b in root.glob("run-*.bat")} if WIN else {}
    for cfg in sorted(root.glob("maya-*.json")):
        d = load_json(cfg)
        if not isinstance(d, dict) or not d.get("port"):
            continue
        uid = cfg.stem[len("maya-"):]
        bat = next((b for b, t in bats.items() if cfg.name in t), None)
        argv = [str(bat), "--plain"] if bat else [str(py), str(root / "maya.py"), "--config", str(cfg), "--port", str(d["port"]), "--plain"]
        out["units"].append({
            "id": f"maya-{uid}", "engine": "maya", "kind": "maya", "name": d.get("model_name") or uid, "model": d.get("model_name") or "",
            "model_id": d.get("model_name"), "context": None, "vision": bool(d.get("vision")), "quant": "", "port": int(d["port"]),
            "footprint": {"vram_gib": None, "ram_gib": None},
            "start": {"argv": argv, "cwd": str(d.get("cwd") or root), "loads_at_start": True},
            "log": d.get("log") or str(root / f"{cfg.stem}.log"), "config": str(cfg),
            "timeouts": {"start_s": 240, "load_s": 240, "unload_s": 60, "reload_s": 300},
            "context_choices": [32768, 131072, 262144, 524288, 1048576],
            "notes": f"idle_unload_s {d.get('idle_unload_s')}. After an engine crash prefer stop + start over a settings reload.",
            "source": ""})
        seen[int(d["port"])] = f"maya-{uid}"
    return out


def detect_ollama(seen: dict) -> dict:
    out = {"engines": [], "units": [], "notes": []}
    exe = which("ollama") or next((str(p) for p in (LOCAL / "Programs" / "Ollama" / "ollama.exe", Path("/usr/local/bin/ollama")) if p.exists()), None)
    host = os.environ.get("OLLAMA_HOST", "")
    port = int(host.rsplit(":", 1)[1]) if re.search(r":\d+$", host) else 11434
    st, v = get_json(f"http://127.0.0.1:{port}/api/version")
    if not exe and st != 200:
        return out
    out["engines"].append({"id": "ollama", "kind": "ollama", "name": "Ollama", "version_url": f"http://127.0.0.1:{port}/api/version", "version_path": "version"})
    out["units"].append({"id": "ollama", "engine": "ollama", "kind": "ollama", "name": "Ollama", "engine_label": "ollama",
                         "model": "small models, loaded on demand", "port": port, "vision": False, "context": None,
                         "footprint": {"vram_gib": None, "ram_gib": None}, "timeouts": {"unload_s": 60},
                         "notes": "Service, always up. Loads on demand. Unload = /api/generate keep_alive 0 per loaded model."})
    seen[port] = "ollama"
    if st == 200:
        st2, tags = get_json(f"http://127.0.0.1:{port}/api/tags")
        n = len((tags or {}).get("models", [])) if st2 == 200 else None
        out["notes"].append(f"Ollama {v.get('version') if isinstance(v, dict) else ''} answers on :{port}" + (f" with {n} models" if n is not None else ""))
    else:
        out["notes"].append(f"Ollama is installed ({exe}) but not answering on :{port}")
    return out


def start_for(r: dict, argv: list[str]) -> tuple[dict, str]:
    """How the agent should start a server it found running: its systemd user unit when systemd keeps it (never
    a second copy beside the unit), nothing for a system unit (that is root's), else the argv it runs with."""
    su = systemd_unit(r["pid"])
    if su and su[0] == "user":
        return {"systemd_user": su[1]}, f" (systemd user unit {su[1]})"
    if su:
        return {}, f" (system unit {su[1]}: start and stop it with sudo systemctl; the agent will not)"
    return {"argv": argv, "cwd": str(Path(argv[0]).parent) if argv else ""}, ""


def detect_llamacpp(seen: dict, running: list[dict]) -> dict:
    out = {"engines": [], "units": [], "notes": []}
    exe = which("llama-server") or next((str(p) for p in (HOMEDIR / "llama.cpp" / ("llama-server.exe" if WIN else "llama-server"),) if p.exists()), None)
    procs = [r for r in running if r["kind"] in ("llamacpp", "llamacpp-router")]
    if not exe and procs:
        first = argv_of(procs[0]["pid"], procs[0]["cmd"])[:1]
        exe = first[0] if first and Path(first[0]).exists() else None
    if not exe and not procs:
        return out
    e = {"id": "llamacpp", "kind": "llamacpp", "name": "llama.cpp"}
    if exe:
        # releases were tagged by build (b6123) and are now versions (v0.9.0); --version says "version: 0.8.0-dev
        # (build 11800, ...)" on a new build and "version: 6123 (abc)" on an old one: take whichever matches the tags
        e["root"], e["version_cmd"], e["version_re"] = str(Path(exe).parent), [exe, "--version"], r"version: (\d+\.\d+[\w.\-]*)|version: (\d+) \("
    out["engines"].append(e)
    taken = set(seen.values())
    for r in procs:
        if r["port"] in seen:
            continue
        argv = argv_of(r["pid"], r["cmd"])
        start, how = start_for(r, argv)
        if r["kind"] == "llamacpp-router":
            models = router_list(r["port"])
            for m in models:
                status = m.get("status") or {}
                args = status.get("args") or []
                gguf, ctx = flag(args, "--model") or "", flag(args, "--ctx-size") or ""
                uid = m["id"] if m["id"] not in taken else f"{m['id']}-{r['port']}"
                taken.add(uid)
                out["units"].append({
                    "id": uid, "engine": "llamacpp", "kind": "llamacpp-router", "name": m["id"], "model": Path(gguf).name if gguf else m["id"],
                    "router_model": m["id"], "context": int(ctx) if ctx.isdigit() else None,
                    "vision": "image" in ((m.get("architecture") or {}).get("input_modalities") or []),
                    "quant": quant_of(Path(gguf).stem if gguf else m["id"]), "port": r["port"], "footprint": {"vram_gib": None, "ram_gib": None},
                    "start": start, "log": "", "timeouts": {"start_s": 120, "load_s": 180, "unload_s": 60},
                    "notes": "one model of a llama.cpp router: load and unload through its API (POST /models/load, /models/unload); the router itself is never stopped from here"})
            seen[r["port"]] = "llamacpp-router"
            out["notes"].append(f"llama.cpp router on :{r['port']} offers {len(models)} model{'s' if len(models) != 1 else ''}{how}")
            continue
        m = re.search(r"(?:-m|--model)\s+\"?([^\"\s]+)", r["cmd"])
        model = Path(m.group(1)).stem if m else f"llama-server :{r['port']}"
        if start.get("argv"):
            start["loads_at_start"] = True
        out["units"].append({"id": f"llama-{r['port']}", "engine": "llamacpp", "kind": "llamacpp", "name": model, "model": model,
                             "context": None, "vision": False, "quant": quant_of(model), "port": r["port"], "footprint": {"vram_gib": None, "ram_gib": None},
                             "start": start, "log": "", "timeouts": {"start_s": 300, "load_s": 300, "unload_s": 30},
                             "notes": "described from the running process; one model for the server's life, unload = stop" + how})
        seen[r["port"]] = f"llama-{r['port']}"
    if exe and not procs:
        out["notes"].append(f"llama-server found at {exe}; a unit is proposed only while one is running (start it, then `detect`)")
    return out


# ---- the kinds added by record (2026-11-07): detectors written from each project's layout, not from a machine that
# runs it; `tested` in the catalog says which have been. Each proposes an engine when the install is found and a
# unit where the layout names one (a run config, a config file with a port) or a server is running.

def _first_root(cands, marker) -> Path | None:
    for r in cands:
        for p in (sorted(r.parent.glob(r.name)) if any(ch in r.name for ch in "*?") else [r]):
            if (p / marker).exists():
                return p
    return None


def _running_unit(r: dict, engine: str, kind: str, name: str, model_id: str, note: str, seen: dict) -> dict:
    """A unit for a server found running, as detect_llamacpp proposes them: its argv is how to start it again."""
    argv = argv_of(r["pid"], r["cmd"])
    start, how = start_for(r, argv)
    seen[r["port"]] = f"{engine}-{r['port']}"
    return {"id": f"{engine}-{r['port']}", "engine": engine, "kind": kind, "name": name, "model": name, "model_id": model_id,
            "context": None, "vision": False, "quant": quant_of(name), "port": r["port"], "footprint": {"vram_gib": None, "ram_gib": None},
            "start": start, "log": "", "timeouts": {"start_s": 300, "load_s": 600, "unload_s": 90}, "notes": note + how, "source": ""}


def detect_polystrata(seen: dict) -> dict:
    """PolyStrata keeps Strata's layout (strata-<model>.json and run-<model>.bat beside setup.py) in a folder of its
    own; the record drives it as Strata. Shared-settings files match the config glob and are not configs."""
    out = {"engines": [], "units": [], "notes": []}
    root = _first_root([HOMEDIR / "PolyStrata", LOCAL / "PolyStrata"], "polystrata.py")
    if not root:
        return out
    py = py_in(root) or Path(sys.executable)
    e = {"id": "polystrata", "kind": "polystrata", "name": "PolyStrata", "root": str(root)}
    build = root / "engine" / "BUILD.json"
    if build.exists():
        e["version_file"] = str(build)
    out["engines"].append(e)
    bats = {b: b.read_text(encoding="utf-8", errors="replace") for b in root.glob("run-*.bat" if WIN else "run-*.sh")}
    for cfg in sorted(root.glob("strata-*.json")):
        if cfg.name.endswith(".shared-settings.json"):
            continue
        d = load_json(cfg)
        if not isinstance(d, dict) or not d.get("port"):
            continue
        uid = "poly-" + cfg.stem[len("strata-"):]
        bat = next((b for b, t in bats.items() if cfg.name in t), None)
        argv = [str(bat)] if bat else [str(py), str(root / "serve" / "server.py"), "--engine", "strata", "--config", str(cfg), "--port", str(d["port"])]
        idle = d.get("idle_unload_s")
        out["units"].append({
            "id": uid, "engine": "polystrata", "kind": "polystrata", "name": d.get("model_name") or uid, "model": d.get("model_name") or "",
            "model_id": d.get("model_name"), "context": None, "vision": bool(d.get("vision")), "quant": "", "port": int(d["port"]),
            "footprint": {"vram_gib": None, "ram_gib": None},
            "start": {"argv": argv, "cwd": str(d.get("cwd") or root), "loads_at_start": True},
            "log": d.get("log") or str(root / f"{cfg.stem}.log"), "config": str(cfg),
            "timeouts": {"start_s": 360, "load_s": 360, "unload_s": 90},
            "notes": f"PolyStrata run config; idle_unload_s {idle}" + ("; loads on the first inference request from anyone" if idle == 0 else ""),
            "parkable": idle == 0, "source": ""})
        if int(d["port"]) in seen:
            out["notes"].append(f"PolyStrata {uid} shares port {d['port']} with {seen[int(d['port'])]}: one of them must move")
        seen.setdefault(int(d["port"]), uid)
    return out


def _basalt_config(path: Path) -> dict | None:
    """A Basalt serve config: {"models": [{"model": "<file>.basalt", ...}, ...], "server": {...}, "engine": {...}}."""
    d = load_json(path)
    models = d.get("models") if isinstance(d, dict) else None
    if not isinstance(models, list) or not models:
        return None
    if not all(isinstance(m, dict) and str(m.get("model") or "").lower().endswith(".basalt") for m in models):
        return None
    return d


def detect_basalt(seen: dict) -> dict:
    """Basalt (a Strata fork for Blackwell cards; the record drives it as Strata) is one install folder with
    bin/basalt, and a server is `basalt serve --config <file>.json`. Its configs have no fixed home: they are looked
    for beside the install, in a Basalt-data folder next to it, and in a Basalt-data folder at a fixed drive's root
    (where the model files, hundreds of GB each, tend to sit). A launcher in the config's folder that names the
    config is how the unit starts; on Windows a from-source build needs one, to put its CUDA runtime on PATH."""
    out = {"engines": [], "units": [], "notes": []}
    exe_name = "basalt.exe" if WIN else "basalt"
    root = _first_root([HOMEDIR / "Basalt", HOMEDIR / "basalt", LOCAL / "Basalt"], Path("bin") / exe_name)
    if not root:
        return out
    exe, py = root / "bin" / exe_name, py_in(root)
    e = {"id": "basalt", "kind": "basalt", "name": "Basalt", "root": str(root)}
    if (root / ".git").exists() and which("git"):
        # the binary has no --version (and a Windows build without its CUDA folder on PATH does not exit): ask git
        e["version_cmd"] = [which("git"), "-C", str(root), "describe", "--tags", "--always"]
    out["engines"].append(e)
    folders = [root, root.parent / "Basalt-data", root.parent / f"{root.name}-data"] + [d / "Basalt-data" for d in fixed_drives()]
    for folder in dict.fromkeys(f for f in folders if f.is_dir()):
        launchers = {}
        for pat in (("run-*.cmd", "run-*.bat") if WIN else ("run-*.sh",)):
            for b in folder.glob(pat):
                launchers[b] = b.read_text(encoding="utf-8", errors="replace")
        for cfg in sorted(folder.glob("*.json")):
            d = _basalt_config(cfg)
            if not d:
                continue
            server, engine, first = d.get("server") or {}, d.get("engine") or {}, d["models"][0]
            port = int(server.get("port") or 8080)
            stem = Path(str(first["model"])).stem
            alias = str(first.get("alias") or stem)
            uid = re.sub(r"[^a-z0-9]+", "-", alias.lower()).strip("-")
            uid = uid if uid.startswith("basalt") else f"basalt-{uid}"
            bat = next((b for b, t in launchers.items() if cfg.name in t), None)
            argv = [str(bat)] if bat else [str(exe), "serve", "--config", str(cfg)] + (["--python", str(py)] if py else [])
            more = len(d["models"]) - 1
            ctx = engine.get("max-context")
            out["units"].append({
                "id": uid, "engine": "basalt", "kind": "basalt", "name": alias, "model": stem, "model_id": alias,
                "context": int(ctx) if str(ctx or "").isdigit() else None, "vision": str(first.get("vision") or "off") != "off",
                "quant": quant_of(stem), "port": port, "footprint": {"vram_gib": None, "ram_gib": None},
                "start": {"argv": argv, "cwd": str(root), "loads_at_start": not server.get("lazy")},
                "log": "", "config": str(cfg), "timeouts": {"start_s": 600, "load_s": 600, "unload_s": 90},
                "notes": "Basalt serve config" + (f"; it lists {more} more model(s), which this unit does not switch to" if more else "")
                         + ("" if bat or not WIN else "; no launcher names this config: a from-source build needs one that puts its CUDA runtime on PATH"),
                "source": ""})
            if port in seen:
                out["notes"].append(f"Basalt {uid} shares port {port} with {seen[port]}: one of them must move")
            seen.setdefault(port, uid)
    return out


def detect_ik_llamacpp(seen: dict, running: list[dict]) -> dict:
    """ik_llama.cpp is built from source into build/bin; its server has llama.cpp's name, so a running one is this
    kind only when its path runs through the ik_llama.cpp folder (running_servers decides)."""
    out = {"engines": [], "units": [], "notes": []}
    root = next((r for r in (HOMEDIR / "ik_llama.cpp", LOCAL / "ik_llama.cpp") if r.is_dir()), None)
    exe = None
    if root:
        exe = next((p for p in (root / "build" / "bin" / "Release" / "llama-server.exe", root / "build" / "bin" / "llama-server.exe",
                                root / "build" / "bin" / "llama-server") if p.exists()), None)
    procs = [r for r in running if r["kind"] == "ik-llamacpp" and r["port"] not in seen]
    if not exe and not procs:
        return out
    e = {"id": "ik-llamacpp", "kind": "ik-llamacpp", "name": "ik_llama.cpp", "root": str(root or Path(argv_of(procs[0]["pid"], procs[0]["cmd"])[0]).parent)}
    if exe:
        e["version_cmd"], e["version_re"] = [str(exe), "--version"], r"version: (\d+) \("
    out["engines"].append(e)
    for r in procs:
        m = re.search(r"(?:-m|--model)\s+\"?([^\"\s]+)", r["cmd"])
        model = Path(m.group(1)).stem if m else f"llama-server :{r['port']}"
        u = _running_unit(r, "ik-llamacpp", "ik-llamacpp", model, model, "described from the running process; one model for the server's life, unload = stop", seen)
        if u["start"].get("argv"):
            u["start"]["loads_at_start"] = True
        out["units"].append(u)
    if exe and not procs:
        out["notes"].append(f"ik_llama.cpp server found at {exe}; a unit is proposed only while one is running (start it, then `detect`)")
    return out


def _launcher(r: dict) -> dict:
    """The process that was launched, for a server whose listener is a multiprocessing child (KoboldCpp's is:
    `koboldcpp.exe --multiprocessing-fork parent_pid=N ...`): the flags and the argv to start it again are the
    parent's. Walks up at most three generations; the port stays the listener's. Seen on Windows 2026-11-07."""
    pid, cmd = r["pid"], r["cmd"]
    for _ in range(3):
        m = re.search(r"parent_pid=(\d+)", cmd)
        if not m:
            break
        ppid = int(m.group(1))
        pc = cmdlines([ppid]).get(ppid, "")
        if not pc:
            break
        pid, cmd = ppid, pc
    return {**r, "pid": pid, "cmd": cmd}


def detect_koboldcpp(seen: dict, running: list[dict]) -> dict:
    """One executable; a unit is a running server's .kcpps (--config), which is what the admin API swaps to."""
    out = {"engines": [], "units": [], "notes": []}
    names = ["koboldcpp", "koboldcpp-nocuda", "koboldcpp-oldpc", "koboldcpp-linux-x64", "koboldcpp-linux-x64-nocuda"]
    exe = next((which(n) for n in names if which(n)), None)
    if not exe:
        for root in (HOMEDIR / "koboldcpp", HOMEDIR / "KoboldCpp", LOCAL / "koboldcpp"):
            exe = next((str(p) for n in names for p in (root / (n + ".exe" if WIN else n),) if p.exists()), None)
            if exe:
                break
    procs = [r for r in running if r["kind"] == "koboldcpp" and r["port"] not in seen]
    if not exe and not procs:
        return out
    e = {"id": "koboldcpp", "kind": "koboldcpp", "name": "KoboldCpp", "root": str(Path(exe).parent) if exe else ""}
    if procs:
        e["version_url"], e["version_path"] = f"http://127.0.0.1:{procs[0]['port']}/api/extra/version", "version"
    out["engines"].append(e)
    for r in procs:
        r = _launcher(r)
        m = re.search(r"--config\s+\"?([^\"\s]+)", r["cmd"])
        cfg = Path(m.group(1)).name if m else ""
        kcpps = load_json(Path(m.group(1))) if m and Path(m.group(1)).exists() else None
        admin = "--admin" in r["cmd"] or bool(isinstance(kcpps, dict) and kcpps.get("admin"))
        note = "a KoboldCpp launch config; swap and unload go through the admin API" if admin else \
               "started without --admin: Quartermaster can see and stop it, not swap or unload it; add --admin --admindir to its launch (or admin: true in the .kcpps)"
        model = Path(str(kcpps.get("model_param") or "")).name if isinstance(kcpps, dict) and kcpps.get("model_param") else ""
        out["units"].append(_running_unit(r, "koboldcpp", "koboldcpp", model or cfg or f"koboldcpp :{r['port']}", cfg, note, seen))
    if exe and not procs:
        out["notes"].append(f"KoboldCpp found at {exe}; a unit is proposed from a running server (start one with --admin --admindir, then `detect`)")
    return out


def _yaml_scalar(text: str, key: str) -> str:
    """One top-level-ish `key: value` from a simple YAML file, without a YAML library (TabbyAPI's config.yml)."""
    m = re.search(rf"^\s*{re.escape(key)}:\s*([^#\n]+)", text, re.M)
    return m.group(1).strip().strip("'\"") if m else ""


def detect_tabbyapi(seen: dict, running: list[dict]) -> dict:
    """A checkout with config.yml: one server, its port and model_name read from there."""
    out = {"engines": [], "units": [], "notes": []}
    root = _first_root([HOMEDIR / "tabbyAPI", HOMEDIR / "tabbyapi", LOCAL / "tabbyAPI"], "main.py")
    procs = [r for r in running if r["kind"] == "tabbyapi" and r["port"] not in seen]
    if not root and not procs:
        return out
    if not root and procs:
        root = Path(argv_of(procs[0]["pid"], procs[0]["cmd"])[-1]).parent
    e = {"id": "tabbyapi", "kind": "tabbyapi", "name": "TabbyAPI", "root": str(root)}
    out["engines"].append(e)
    cfg = root / "config.yml"
    text = cfg.read_text(encoding="utf-8", errors="replace") if cfg.exists() else ""
    port = int(_yaml_scalar(text, "port") or 5000) if (_yaml_scalar(text, "port") or "5000").isdigit() else 5000
    model = _yaml_scalar(text, "model_name")
    if port in seen:
        out["notes"].append(f"TabbyAPI's port {port} is {seen[port]}'s too: give one of them another (network.port in config.yml)")
        return out
    start = root / ("start.bat" if WIN else "start.sh")
    u = {"id": "tabbyapi", "engine": "tabbyapi", "kind": "tabbyapi", "name": model or "TabbyAPI", "model": model or "(loads by name)", "model_id": model,
         "context": None, "vision": False, "quant": "", "port": port, "footprint": {"vram_gib": None, "ram_gib": None},
         "start": {"argv": [str(start)], "cwd": str(root)}, "log": "", "config": str(cfg) if cfg.exists() else "",
         "auth": {"header": "x-admin-key", "key_file": str(root / "api_tokens.yml"), "key_re": r"^admin_key:\s*(\S+)"},
         "timeouts": {"start_s": 300, "load_s": 600, "unload_s": 60},
         "notes": "model_id is a folder under model_dir; set it to the model this unit should load" if not model else "model_name from config.yml", "source": ""}
    out["units"].append(u)
    seen[port] = "tabbyapi"
    if not cfg.exists():
        out["notes"].append("TabbyAPI has no config.yml yet (copy config_sample.yml); the unit assumes port 5000")
    return out


def detect_textgen(seen: dict, running: list[dict]) -> dict:
    """textgen (text-generation-webui): the API port and keys live in user_data/CMD_FLAGS.txt; --api must be on."""
    out = {"engines": [], "units": [], "notes": []}
    root = _first_root([HOMEDIR / "textgen", HOMEDIR / "text-generation-webui", HOMEDIR / "textgen-portable*", LOCAL / "textgen"], "server.py")
    procs = [r for r in running if r["kind"] == "textgen" and r["port"] not in seen]
    if not root and not procs:
        return out
    if not root:
        root = Path(argv_of(procs[0]["pid"], procs[0]["cmd"])[-1]).parent
    e = {"id": "textgen", "kind": "textgen", "name": "textgen", "root": str(root)}
    m = re.search(r"textgen-portable-(\d+\.\d+)", root.name)
    if m:
        e["version"] = m.group(1)
    out["engines"].append(e)
    flags_file = root / "user_data" / "CMD_FLAGS.txt"
    flags = flags_file.read_text(encoding="utf-8", errors="replace") if flags_file.exists() else ""
    api_on = "--api" in flags or any("--api" in r["cmd"] for r in procs)
    m = re.search(r"--api-port\s+(\d+)", flags) or next((re.search(r"--api-port\s+(\d+)", r["cmd"]) for r in procs if "--api-port" in r["cmd"]), None)
    port = int(m.group(1)) if m else 5000
    if not api_on:
        out["notes"].append(f"textgen at {root} has its API off: put --api (and --api-port, --admin-key) in {flags_file} and `detect` again")
        return out
    if port in seen:
        out["notes"].append(f"textgen's API port {port} is {seen[port]}'s too: set --api-port to another")
        return out
    start = root / ("start_windows.bat" if WIN else "start_linux.sh")
    out["units"].append({"id": "textgen", "engine": "textgen", "kind": "textgen", "name": "textgen", "model": "(loads by name)", "model_id": "",
                         "context": None, "vision": False, "quant": "", "port": port, "footprint": {"vram_gib": None, "ram_gib": None},
                         "start": {"argv": [str(start)], "cwd": str(root)}, "log": "", "config": str(flags_file) if flags_file.exists() else "",
                         "auth": {"header": "Authorization", "prefix": "Bearer ", "key_file": str(flags_file), "key_re": r"--admin-key\s+(\S+)"},
                         "timeouts": {"start_s": 300, "load_s": 600, "unload_s": 60},
                         "notes": "set model_id to a name from GET /v1/internal/model/list; the admin key is read from CMD_FLAGS.txt when --admin-key is set", "source": ""})
    seen[port] = "textgen"
    return out


def detect_foundry(seen: dict) -> dict:
    """The foundry CLI; a unit needs the fixed port the owner starts the daemon on, so only the engine is proposed."""
    out = {"engines": [], "units": [], "notes": []}
    exe = which("foundry")
    if not exe:
        return out
    out["engines"].append({"id": "foundry-local", "kind": "foundry-local", "name": "Foundry Local", "root": str(Path(exe).parent),
                           "version_cmd": [exe, "--version"]})
    out["notes"].append("Foundry Local: start its daemon on a fixed port (foundry server start --port <port> --idle-timeout 0) and add a unit of kind "
                        "foundry-local with that port and a model alias as model_id; the catalog guide shows it")
    return out


def comfy_python(root: Path, proc: dict | None) -> Path:
    """The interpreter to start ComfyUI with. A running ComfyUI's own interpreter wins; otherwise, of the venvs
    beside or inside the checkout, the one carrying the most accelerators (sage attention, triton, xformers):
    two venvs can both start ComfyUI and differ in exactly what the owner's launch flags need."""
    if proc:
        m = re.match(r"\s*\"?([^\"]+?python[w]?\.exe|\S*python[0-9.]*)\"?\s", proc["cmd"] + " ", re.I)
        if m and Path(m.group(1)).exists():
            return Path(m.group(1))
    cands = [p for p in (py_in(root), py_in(root.parent)) if p]
    if not cands:
        return Path(sys.executable)
    if len(cands) == 1:
        return cands[0]

    def score(py: Path) -> int:
        rc, o, _ = run([py, "-c", "import importlib.util as u;print(sum(bool(u.find_spec(m)) for m in ('torch','aiohttp','sageattention','triton','xformers')))"], timeout=60)
        try:
            return int(o.strip()) if rc == 0 else -1
        except ValueError:
            return -1
    return max(cands, key=score)


def detect_comfyui(seen: dict, running: list[dict]) -> dict:
    out = {"engines": [], "units": [], "notes": []}
    cands = [HOMEDIR / "ComfyUI" / "ComfyUI", HOMEDIR / "ComfyUI", HOMEDIR / "comfy" / "ComfyUI"]
    for d in fixed_drives():
        cands += [d / "ComfyUI" / "ComfyUI", d / "ComfyUI", d / "AI" / "ComfyUI", d / "comfy" / "ComfyUI"]
    root = next((c for c in cands if (c / "main.py").exists() and (c / "comfy").is_dir()), None)
    proc = next((r for r in running if r["kind"] == "comfyui"), None)
    if not root and proc:
        m = re.search(r"\"?([^\"\s]*main\.py)", proc["cmd"], re.I)
        if m:
            root = Path(m.group(1)).resolve().parent
    if not root:
        return out
    py = comfy_python(root, proc)
    port = proc["port"] if proc else 8188
    ver = ""
    vf = root / "comfyui_version.py"
    if vf.exists():
        ver = version_token(vf.read_text(encoding="utf-8", errors="replace"))
    out["service"] = {
        "_comment": "The agent starts exactly this argv, stops only a process on this port whose command line contains 'match', and asks ComfyUI to drop its models with POST /free. ComfyUI has no login: never add --listen (the agent refuses to start it with one). Add your own flags to argv (sage attention, xformers off).",
        "name": "ComfyUI", "url": f"http://127.0.0.1:{port}", "open_url": f"http://127.0.0.1:{port}", "port": port,
        "start": {"argv": [str(py), str(root / "main.py")], "cwd": str(root)},
        "match": "ComfyUI\\main.py" if WIN else "ComfyUI/main.py", "log": str(root / "user" / "comfyui.log"),
        "timeouts": {"start_s": 240, "stop_s": 60, "free_s": 120},
        "update": {"repo": str(root), "python": str(py), "backup_root": str(root.parent / "update-backups"), "pins": ["torch", "torchvision", "torchaudio"]}}
    out["notes"].append(f"ComfyUI {ver} at {root}" + (" (running)" if proc else ""))
    seen[port] = "comfyui"
    return out


OWUI_CTL_UNITS = {"start": "owui-ctl-start.service", "stop": "owui-ctl-stop.service", "update": "owui-ctl-update.service"}


def webui_unit(port: int, scope: str = "system") -> tuple[str, str] | None:
    """(unit, user) of a running systemd service, at system or user scope, whose command line serves OpenWebUI
    on port, from systemd's own view of the unit (ExecStart and User only: its environment may hold secrets)."""
    sc = ["systemctl"] + (["--user"] if scope == "user" else [])
    rc, o, _ = run(sc + ["list-units", "--type=service", "--state=running", "--no-legend", "--plain"], timeout=15)
    for name in (l.split()[0] for l in (o.splitlines() if rc == 0 else []) if l.split()):
        if "webui" not in name.lower():
            continue
        rc, s, _ = run(sc + ["show", name, "-p", "User", "-p", "ExecStart"], timeout=15)
        props = dict(l.split("=", 1) for l in s.splitlines() if "=" in l)
        exe = props.get("ExecStart", "")
        m = re.search(r"--port[ =](\d+)", exe)
        if "open-webui" in exe and (int(m.group(1)) if m else 8080) == port:
            return name, props.get("User") or ("root" if scope == "system" else os.environ.get("USER", "you"))
    return None


def container_on(port: int, image_hint: str) -> dict | None:
    """The running container that publishes this host port from an image whose name contains image_hint, as
    `docker inspect` describes it; None without docker or without such a container."""
    docker = which("docker")
    if not docker:
        return None
    rc, o, _ = run([docker, "ps", "-q"], timeout=20)
    ids = o.split() if rc == 0 else []
    if not ids:
        return None
    rc, o, _ = run([docker, "inspect", *ids], timeout=40)
    try:
        found = json.loads(o) if rc == 0 else []
    except ValueError:
        return None
    for c in found:
        if image_hint not in ((c.get("Config") or {}).get("Image") or ""):
            continue
        published = {int(b["HostPort"]) for binds in ((c.get("NetworkSettings") or {}).get("Ports") or {}).values()
                     for b in (binds or []) if str(b.get("HostPort", "")).isdigit()}
        if port in published:
            c["_docker"] = docker
            return c
    return None


def compose_block(c: dict, port: int) -> dict | None:
    """The openwebui tile for a container Docker Compose started (its labels say so), or None for one it did not."""
    lb = (c.get("Config") or {}).get("Labels") or {}
    project, service = lb.get("com.docker.compose.project"), lb.get("com.docker.compose.service")
    if not (project and service):
        return None
    files = [f.strip() for f in (lb.get("com.docker.compose.project.config_files") or "").split(",") if f.strip()]
    # what an update copies: the container's named volumes, its own state; bind mounts are the owner's folders
    vols = [m["Destination"] for m in c.get("Mounts") or [] if m.get("Type") == "volume" and m.get("Destination")]
    restart = ((c.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "no"
    back = "Start brings it back, and so does Docker's own next start" if restart == "always" else \
        "It stays stopped, through a reboot too, until Start"
    return {
        "_comment": f"OpenWebUI as the Compose service {service} of project {project}. The agent runs docker compose on exactly these: "
                    "start is up -d --no-recreate, stop is stop (the container stays), and update copies backup_paths (the data, the "
                    "database among it) into a Docker volume beside them with the running image's own tar, pulls, recreates and waits "
                    "for /health, rolling image and data back if the new version does not come up. backup: volume (the default), "
                    "host (a tarball under backup_root, readable by this account) or none. It reads /health and /api/version and "
                    "nothing of OpenWebUI's data.",
        "name": "OpenWebUI", "model": f"docker compose · {project}/{service}",
        "url": f"http://127.0.0.1:{port}", "open_url": f"http://localhost:{port}", "driver": "docker-compose",
        "compose": {"docker": c["_docker"], "project": project, "project_dir": lb.get("com.docker.compose.project.working_dir") or "",
                    "files": files, "service": service, "backup": "volume", "backup_paths": vols, "keep_backups": 3},
        "stop_note": f"This stops the container for everyone using OpenWebUI (restart policy {restart}). {back}.",
    }


def detect_openwebui() -> dict:
    out = {"notes": []}
    port = next((p for p in (3000, 8080) if get_json(f"http://127.0.0.1:{p}/health")[0] == 200), None)
    tasks = {}
    if WIN:
        for verb in ("start", "stop", "update"):
            rc, o, e = run(["schtasks.exe", "/Query", "/TN", f"owui-ctl-{verb}"], timeout=15)
            tasks[verb] = "run" if rc == 0 else ("gated" if "denied" in (o + e).lower() else "missing")
    if any(v != "missing" for v in tasks.values()):
        out["service"] = {
            "_comment": "OpenWebUI driven by three Windows scheduled tasks (start/stop/update) whose scripts live where only administrators can write; the agent runs them by name and passes them nothing.",
            "name": "OpenWebUI", "url": f"http://127.0.0.1:{port or 3000}", "open_url": f"http://localhost:{port or 3000}",
            "tasks": {"start": "owui-ctl-start", "stop": "owui-ctl-stop", "update": "owui-ctl-update"}}
        out["notes"].append(f"OpenWebUI: scheduled tasks {tasks}; answering on :{port}" if port else f"OpenWebUI: scheduled tasks {tasks}; not answering")
        return out
    unit = webui_unit(port) if port and not WIN else None
    if unit:
        # a system unit is root's: the agent starts three sealed control units, which polkit lets the owner start
        name, user = unit
        installed = [v for v, u in OWUI_CTL_UNITS.items() if run(["systemctl", "show", u, "-p", "LoadState", "--value"], timeout=10)[1].strip() == "loaded"]
        out["service"] = {
            "_comment": f"OpenWebUI as the systemd system unit {name}, running as {user}. The agent reads /health and /api/version from the URL and starts the three control units below by name with --no-ask-password, passing nothing; what they do as root is theirs (contrib/openwebui-systemd). It reads their log and nothing of OpenWebUI's.",
            "name": "OpenWebUI", "model": f"system unit · user {user}", "url": f"http://127.0.0.1:{port}", "open_url": f"http://127.0.0.1:{port}",
            "driver": "systemd", "scope": "system", "units": dict(OWUI_CTL_UNITS), "ctl_log": "/var/log/owui-ctl.log",
            "install_hint": "install the three owui-ctl units and the polkit rule from contrib/openwebui-systemd, as root"}
        out["notes"].append(f"OpenWebUI is the system unit {name} (user {user}) on :{port}; control units installed: {', '.join(installed) or 'none yet'}")
        return out
    unit = webui_unit(port, "user") if port and not WIN else None
    if unit:
        # a user unit is the owner's own: start and stop it directly; an update needs a unit of the owner's making
        name, _ = unit
        out["service"] = {
            "_comment": f"OpenWebUI as the systemd user unit {name}. The agent starts and stops that unit and reads /health and /api/version; add units.update (a oneshot of yours) for an Update button.",
            "name": "OpenWebUI", "model": "user unit", "url": f"http://127.0.0.1:{port}", "open_url": f"http://127.0.0.1:{port}",
            "driver": "systemd", "scope": "user", "units": {"start": {"unit": name, "verb": "start"}, "stop": {"unit": name, "verb": "stop"}},
            "install_hint": "name a oneshot user unit of yours as units.update for an Update button"}
        out["notes"].append(f"OpenWebUI is the user unit {name} on :{port}: start and stop through it")
        return out
    c = container_on(port, "open-webui/open-webui") if port else None
    block = compose_block(c, port) if c else None
    if block:
        out["service"] = block
        cp = block["compose"]
        out["notes"].append(f"OpenWebUI is the Compose service {cp['service']} of {cp['project']} ({cp['project_dir']}) on :{port}; "
                            f"an update copies {', '.join(cp['backup_paths']) or 'nothing (no named volume)'} into a Docker volume beside the data")
        return out
    if c:
        out["notes"].append(f"OpenWebUI answers on :{port} from a container Compose did not start (docker run); "
                            "the tile drives Compose projects, so none is written: put it in a compose file to get one")
    elif port:
        out["notes"].append(f"OpenWebUI answers on :{port} from a process; no driver for that yet, so no tile is written")
    return out


def client(cid: str, name: str, exe: str | None, cfg: Path | None, bindings: list[dict]) -> dict | None:
    if not exe:
        return None
    rc, o, e = run([exe, "--version"], timeout=20)
    c = {"id": cid, "name": name, "exe": exe, "version_cmd": [exe, "--version"], "version": version_token(o or e)}
    if cfg:
        c["config"] = str(cfg)
    if bindings:
        c["bindings"] = bindings
    u = node_update(cid, exe)
    if u:
        c["update"] = u
    return c


def pnpm_owns(exe: str, pkg: str) -> bool:
    """exe is pnpm's global shim for pkg: it sits in pnpm's global bin dir, pnpm lists the package, and the
    package names exe among its bins. The dir alone proves nothing: ~/.local/bin is also where native
    installers (Claude Code's) put their programs."""
    pm = which("pnpm")
    if not pm:
        return False
    rc, o, _ = run([pm, "config", "get", "global-bin-dir"], timeout=20)   # `pnpm bin -g` refuses while the dir is off PATH
    bindir = o.strip().splitlines()[-1].strip() if rc == 0 and o.strip() else ""
    if bindir in ("", "undefined"):
        bindir = os.environ.get("PNPM_HOME", "")
    same = lambda a: os.path.normcase(os.path.realpath(a))
    if not bindir or same(os.path.dirname(exe)) != same(bindir):
        return False
    rc, o, _ = run([pm, "ls", "-g", pkg, "--json", "--depth=0"], timeout=60)
    try:
        roots = json.loads(o or "[]")
    except ValueError:
        return False
    for r in roots if isinstance(roots, list) else [roots]:
        d = ((r or {}).get("dependencies") or {}).get(pkg)
        if d is None:
            continue
        bins = (load_json(Path(d.get("path") or "") / "package.json") or {}).get("bin") if d.get("path") else None
        if bins is None:
            return True                                  # listed, bins unreadable: the dir and the listing decide
        names = set(bins) if isinstance(bins, dict) else {pkg.split("/")[-1]}
        return (Path(exe).stem if WIN else Path(exe).name) in names
    return False


def node_update(cid: str, exe: str) -> dict | None:
    """The update block for a client whose kind updates through npm but which pnpm installed; None otherwise."""
    rec = (load_json(ROOT / "catalog" / f"{cid}.json") or {}).get("update") or {}
    if rec.get("recipe") == "npm-global" and rec.get("package") and pnpm_owns(exe, rec["package"]):
        return {"recipe": "pnpm-global", "note": f"installed through pnpm: pnpm view for the newest version, pnpm add -g {rec['package']}@<version> to move; the previous version is recorded and restorable."}
    return None


def local_url(u: str) -> bool:
    return bool(re.match(r"https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|$)", u or ""))


def detect_clients(kinds: set[str]) -> dict:
    out = {"clients": [], "notes": []}
    if "pi" in kinds:
        cfg = HOMEDIR / ".pi" / "agent" / "models.json"
        binds = []
        d = load_json(cfg) if cfg.exists() else None
        for pname, p in ((d or {}).get("providers") or {}).items():
            url = (p or {}).get("baseUrl") or (p or {}).get("base_url") or ""
            if local_url(url):
                binds.append({"name": pname, "url": url})
        c = client("pi", "Pi", which("pi"), cfg if cfg.exists() else None, binds)
        if c:
            out["clients"].append(c)
    if "codex" in kinds:
        cfg = HOMEDIR / ".codex" / "config.toml"
        binds = []
        if cfg.exists():
            text = cfg.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"\[model_providers\.([^\]]+)\][^\[]*?base_url\s*=\s*\"([^\"]+)\"", text, re.S):
                if local_url(m.group(2)):
                    binds.append({"name": m.group(1), "url": m.group(2)})
        c = client("codex", "Codex CLI", which("codex"), cfg if cfg.exists() else None, binds)
        if c:
            out["clients"].append(c)
    if "claude" in kinds:
        c = client("claude", "Claude Code", which("claude"), None, [])
        if c:
            out["clients"].append(c)
    return out


# ---- putting it together -------------------------------------------------------------------

def detect_all(kinds: set[str]) -> dict:
    seen: dict[int, str] = {}
    running = running_servers()
    found = {"engines": [], "units": [], "services": {}, "clients": [], "notes": []}

    def take(r):
        for k in ("engines", "units", "clients", "notes"):
            found[k] += r.get(k, [])
        return r
    if "strata" in kinds:
        take(detect_strata(seen))
    if "maya" in kinds:
        take(detect_maya(seen))
    if "ollama" in kinds:
        take(detect_ollama(seen))
    if "llamacpp" in kinds:
        take(detect_llamacpp(seen, running))
    if "polystrata" in kinds:
        take(detect_polystrata(seen))
    if "basalt" in kinds:
        take(detect_basalt(seen))
    if "ik-llamacpp" in kinds:
        take(detect_ik_llamacpp(seen, running))
    if "koboldcpp" in kinds:
        take(detect_koboldcpp(seen, running))
    if "tabbyapi" in kinds:
        take(detect_tabbyapi(seen, running))
    if "textgen" in kinds:
        take(detect_textgen(seen, running))
    if "foundry-local" in kinds:
        take(detect_foundry(seen))
    if "comfyui" in kinds:
        r = take(detect_comfyui(seen, running))
        if r.get("service"):
            found["services"]["comfyui"] = r["service"]
    if "openwebui" in kinds:
        r = take(detect_openwebui())
        if r.get("service"):
            found["services"]["openwebui"] = r["service"]
    take(detect_clients(kinds))
    for r in running:
        if r["port"] in seen:
            continue
        if r["kind"] in ("strata", "maya", "polystrata", "basalt", "koboldcpp", "tabbyapi", "textgen") and not any(e["id"] == r["kind"] for e in found["engines"]):
            found["notes"].append(f"a {r['kind']} server is listening on :{r['port']} (pid {r['pid']}) but its install was not found: {r['cmd'][:120]}")
    skip = set(ARGS["skip"] or [])
    if skip:
        found["units"] = [u for u in found["units"] if u["id"] not in skip]
        found["clients"] = [c for c in found["clients"] if c["id"] not in skip]
        found["engines"] = [e for e in found["engines"] if e["id"] not in skip]
    for u in found["units"]:
        u["running"] = any(r["port"] == u["port"] for r in running)
    # an engine with nothing to show is a bare band: say so instead of proposing it
    with_units = {u["engine"] for u in found["units"]}
    for e in [e for e in found["engines"] if e["id"] not in with_units]:
        found["engines"].remove(e)
        found["notes"].append(f"{e['name']} is installed ({e.get('root', '')}) but no unit was found for it; add one by hand when you have one")
    return found


def show(hf: dict, found: dict) -> None:
    g = ", ".join(f"GPU {x['index']}: {x['name']} {x['total_mib']} MiB" for x in hf["gpus"]) or "no NVIDIA GPU seen"
    print(f"\nHost  {hf['host']}  ({hf['os']})\n      {hf['cpu']}, {hf['cores']} threads, {hf['ram_total_gib']} GiB RAM\n      {g}")
    if found["engines"]:
        print("\nEngines")
        for e in found["engines"]:
            print(f"  {e['id']:<10} {e['name']:<10} {e.get('root', '')}")
    if found["units"]:
        print("\nUnits")
        for u in found["units"]:
            print(f"  {u['id']:<28} {u['engine']:<8} :{u['port']:<6} {u['name'][:36]:<36} {'running' if u.get('running') else ''}")
    if found["services"]:
        print("\nServices")
        for k, s in found["services"].items():
            print(f"  {k:<10} {s['url']}")
    if found["clients"]:
        print("\nClients")
        for c in found["clients"]:
            b = ", ".join(x["url"].split("//")[1].split("/")[0] for x in c.get("bindings", []))
            via = " (pnpm)" if (c.get("update") or {}).get("recipe") == "pnpm-global" else ""
            print(f"  {c['id']:<8} {(c['version'] or '?') + via:<10} {('-> ' + b) if b else ''}")
    if found["notes"]:
        print("\nNotes")
        for n in found["notes"]:
            print(f"  - {n}")
    print()


def inventory_from(hf: dict, found: dict, owner: str) -> dict:
    ram = hf["ram_total_gib"] or 0
    inv = {"_comment": "Written by agent/setup.py; edit freely. The agent executes only what is written here. Footprints (vram_gib, ram_gib), contexts and quants are yours to fill in: setup cannot measure them. After editing: POST /api/reload or restart the agent.",
           "schema": 2, "host": hf["host"], "owner": owner, "cpu": hf["cpu"], "os": hf["os"],
           "gpus": hf["gpus"] or [{"index": 0, "name": "no NVIDIA GPU found", "total_mib": 0, "free_card_mib": 2048}],
           "ram_total_gib": ram, "pin_budget_gib": round(ram * 0.5), "commit_warn_gib": 16, "poll_s": 2.0,
           "policy": {"park_8099_default": False, "unload_ollama_on_resident": True, "free_comfyui_on_resident": True, "humans_only": True},
           "engines": found["engines"], "units": [{k: v for k, v in u.items() if k != "running"} for u in found["units"]],
           "shims": [], "clients": found["clients"]}
    for k, s in found["services"].items():
        inv[k] = s
    return inv


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def launchers(home: Path) -> None:
    if not WIN:
        dest = ROOT if home == HERE else home
        unit = dest / "quartermaster.service"
        env = f"Environment=QM_HOME={home}\n" if home != HERE else ""
        unit.write_text(f"""[Unit]
Description=Quartermaster host agent (loopback only)
After=network.target

[Service]
Type=simple
WorkingDirectory={HERE}
{env}ExecStart={sys.executable} {HERE / 'quartermaster_agent.py'}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
""", encoding="utf-8", newline="\n")
        print(f"  wrote {unit.name}: a systemd user unit. To start the agent at login:\n"
              f"    mkdir -p ~/.config/systemd/user && cp \"{unit}\" ~/.config/systemd/user/ && systemctl --user enable --now quartermaster\n"
              f"  (loginctl enable-linger $USER keeps it running when you are logged out)")
        return
    pyw = Path(sys.executable).with_name("pythonw.exe")
    pyw = pyw if pyw.exists() else Path(sys.executable)
    env = f"set QM_HOME={home}\r\n" if home != HERE else ""
    dest = ROOT if home == HERE else home            # a separate home gets its own launchers, beside its inventory
    agent = HERE / "quartermaster_agent.py"
    cmd = dest / "Quartermaster Agent.cmd"
    cmd.write_text(f"@echo off\r\nrem Copy this file into shell:startup to start the Quartermaster agent at logon.\r\n{env}"
                   f"start \"\" /D \"{HERE}\" \"{pyw}\" \"{agent}\"\r\n", encoding="utf-8", newline="")
    bat = dest / "run-quartermaster.bat"
    bat.write_text(f"@echo off\r\nrem Quartermaster: start the host agent (if it is not up) and the UI container, then open the page.\r\n"
                   f"cd /d \"{ROOT}\"\r\n{env}"
                   f"curl -s -m 2 -o nul http://127.0.0.1:8790/ || start \"\" /D \"{HERE}\" \"{pyw}\" \"{agent}\"\r\n"
                   f"docker compose up -d --build\r\nif errorlevel 1 (\r\n  echo docker compose failed; the agent's own page is at http://127.0.0.1:8790/\r\n  pause\r\n  exit /b 1\r\n)\r\n"
                   f"start http://127.0.0.1:8800/\r\n", encoding="utf-8", newline="")
    print(f"  wrote {cmd.name} and {bat.name}")
    if ARGS["startup"] is not False and ask("Start the agent at logon (copy the .cmd into your Startup folder)?", False):
        su = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        try:
            shutil.copy2(cmd, su / cmd.name)
            print(f"  copied to {su}")
        except OSError as e:
            print(f"  could not copy into {su}: {e}")


def do_setup(home: Path) -> int:
    inv_path = home / "inventory.json"
    if inv_path.exists() and not ARGS["force"]:
        print(f"{inv_path} exists. Run `setup.py detect` to add what is new, or `setup.py --force` to start over (the old file is kept as a .bak).")
        return 2
    print("Quartermaster setup: nothing is written until you say so.")
    hf = host_facts()
    kinds = set(ARGS["kinds"] or [])
    if not kinds:
        print("\nWhich of these should it look for?")
        for k, label in KINDS:
            if ask(f"  {label}?", True):
                kinds.add(k)
    found = detect_all(kinds)
    show(hf, found)
    if not found["engines"] and not found["services"]:
        print("Nothing to manage was found. The inventory can still be written and filled in by hand (agent/inventory.example.json shows the shape).")
    owner = ask_text("Owner's name (shown by the themes that address you)", os.environ.get("USERNAME") or os.environ.get("USER") or "Dave")
    inv = inventory_from(hf, found, owner)
    block = self_block(assume_launcher=True)
    if ask(f"Record how this installation updates itself ({self_summary(block)})?", True):
        inv["self"] = block
    if not ask(f"Write {inv_path}?", True):
        print("nothing written")
        return 1
    home.mkdir(parents=True, exist_ok=True)
    if inv_path.exists():
        bak = inv_path.with_name(f"inventory.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(inv_path, bak)
        print(f"  old inventory kept as {bak.name}")
    write_json(inv_path, inv)
    print(f"  wrote {inv_path}")
    pre = home / "presets.json"
    if not pre.exists():
        presets = [{"id": "clear", "name": "Clear the card", "desc": "Nothing resident: small models and image work get the whole card", "steps": [{"op": "unload_all"}]}]
        for u in inv["units"]:
            if u["kind"] in ("strata", "strata-launch", "maya", "llamacpp", "llamacpp-router") and not u.get("legacy"):
                presets.append({"id": f"resident-{u['id']}", "name": f"{u['name'][:30]} resident", "desc": f"{u['name']} on :{u['port']}, nothing else on the card",
                                "steps": [{"op": "make_resident", "target": u["id"]}]})
        write_json(pre, {"presets": presets})
        print(f"  wrote {pre.name} ({len(presets)} presets)")
    key = home / "agent.key"
    if not key.exists():
        key.write_text(secrets.token_hex(32), encoding="utf-8", newline="\n")
        print(f"  wrote {key.name}")
    launchers(home)
    if (ROOT / ".git").is_dir() and (ROOT / "tools" / "scrub_check.py").exists() and not (ROOT / ".git" / "hooks" / "pre-commit").exists():
        if ask("This checkout is a git repository: install the scrub check as its pre-commit hook?", True):
            run([sys.executable, ROOT / "tools" / "scrub_check.py", "--install-hook"], timeout=30)
            print("  hook installed")
    print(f"\nNext: fill in footprints and contexts in {inv_path.name}, then start the agent:\n  python {HERE / 'quartermaster_agent.py'} --debug"
          + (f"\n  (with QM_HOME={home})" if home != HERE else "") + "\nand open http://127.0.0.1:8790/")
    return 0


SELF_SEEN = ("repo", "remote", "branch", "restart", "container")    # the self block's fields detection can see


def self_block(assume_launcher: bool = False) -> dict:
    """The inventory's `self` block for this checkout, from the running agent if there is one. A fresh setup on Linux
    assumes the systemd user unit it writes (the check says so plainly if the agent turns out to run otherwise)."""
    import selfupdate
    b = selfupdate.propose_block(ROOT, int(os.environ.get("QM_PORT") or 8790))
    if assume_launcher and b["restart"]["via"] == "none":
        b["restart"] = {"via": "respawn"} if WIN else {"via": "systemd-user", "unit": "quartermaster.service"}
    return b


def self_summary(b: dict) -> str:
    r = b.get("restart") or {}
    via = {"systemd-user": f"restarts through the systemd user unit {r.get('unit')}", "respawn": "restarts by starting itself again (Windows)",
           "none": "nothing restarts it: you do"}.get(r.get("via"), str(r.get("via")))
    return (f"{via}; updates from {b.get('remote')}/{b.get('branch')}" if b.get("remote") else via + "; not a git checkout") + \
           ("; rebuilds the page's container" if b.get("container") else "")


def do_detect(home: Path) -> int:
    inv_path = home / "inventory.json"
    inv = load_json(inv_path)
    if not isinstance(inv, dict):
        print(f"no inventory at {inv_path}: run setup first")
        return 2
    if int(inv.get("schema") or 1) < 2:
        print("the inventory is schema 1: start the agent once to migrate it, then run detect again")
        return 2
    kinds = set(ARGS["kinds"] or [k for k, _ in KINDS])
    found = detect_all(kinds)
    have_e = {e["id"] for e in inv.get("engines", [])}
    have_u = {u["id"] for u in inv.get("units", [])}
    have_k = {unit_key(u) for u in inv.get("units", [])}
    have_c = {c["id"] for c in inv.get("clients", [])}
    new_e = [e for e in found["engines"] if e["id"] not in have_e]
    new_u = [u for u in found["units"] if u["id"] not in have_u and unit_key(u) not in have_k]
    new_s = {k: s for k, s in found["services"].items() if k not in inv}
    new_c = [c for c in found["clients"] if c["id"] not in have_c]
    # a listed client installed by another manager than its kind's recipe assumes (pnpm, not npm)
    re_c = [(c, x["update"]) for c in inv.get("clients", []) for x in found["clients"] if x["id"] == c["id"] and x.get("update") and not c.get("update")]
    # how Quartermaster itself restarts and where it updates from (docs/self-update.md): only the fields detection can
    # see are compared, so anything the owner set by hand (require_signed, say) is kept
    have_self = inv.get("self") or None
    seen = self_block()
    want_self = {**(have_self or seen), **{k: seen[k] for k in SELF_SEEN}}
    self_new = want_self if want_self != have_self else None
    for n in found["notes"]:
        print(f"  - {n}")
    if not (new_e or new_u or new_s or new_c or re_c or self_new):
        print("nothing new: the inventory already has everything detection can see")
        return 0
    changed = False
    if self_new and not have_self:
        if ask(f"Record how this installation updates itself ({self_summary(self_new)})?", True):
            inv["self"] = self_new; changed = True
    elif self_new:
        diff = "; ".join(f"{k}: {json.dumps(have_self.get(k))} -> {json.dumps(self_new.get(k))}" for k in SELF_SEEN if have_self.get(k) != self_new.get(k))
        if ask(f"Update how this installation updates itself ({diff})?", True):
            inv["self"] = self_new; changed = True
    for e in new_e:
        if ask(f"Add engine {e['id']} ({e.get('root', e['name'])})?", True):
            inv.setdefault("engines", []).append(e); changed = True
    for u in new_u:
        u = {k: v for k, v in u.items() if k != "running"}
        if u["engine"] not in {e["id"] for e in inv.get("engines", [])}:
            continue
        if ask(f"Add unit {u['id']} ({u['engine']} :{u['port']} {u['name'][:40]})?", True):
            inv.setdefault("units", []).append(u); changed = True
    for k, s in new_s.items():
        if ask(f"Add the {s['name']} tile ({s['url']})?", True):
            inv[k] = s; changed = True
    for c in new_c:
        if ask(f"Add client {c['id']} ({c['version'] or '?'})?", True):
            inv.setdefault("clients", []).append(c); changed = True
    for c, upd in re_c:
        if ask(f"Update client {c['id']} through {upd['recipe'].split('-')[0]}, which installed it?", True):
            c["update"] = upd; changed = True
    if not changed:
        print("nothing added")
        return 0
    bak = inv_path.with_name(f"inventory.{time.strftime('%Y%m%d-%H%M%S')}.bak")
    shutil.copy2(inv_path, bak)
    write_json(inv_path, inv)
    print(f"  wrote {inv_path} (previous kept as {bak.name}); POST /api/reload or restart the agent")
    return 0


def main(argv: list[str]) -> int:
    args = list(argv)
    if args and args[0] in ("setup", "detect"):
        ARGS["mode"] = args.pop(0)
    while args:
        a = args.pop(0)
        if a == "--yes":
            ARGS["yes"] = True
        elif a == "--force":
            ARGS["force"] = True
        elif a == "--no-startup":
            ARGS["startup"] = False
        elif a == "--kinds" and args:
            ARGS["kinds"] = [k.strip() for k in args.pop(0).split(",") if k.strip()]
        elif a == "--skip" and args:
            ARGS["skip"] = [k.strip() for k in args.pop(0).split(",") if k.strip()]
        elif a == "--home" and args:
            ARGS["home"] = Path(args.pop(0)).resolve()
        elif a in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            sys.exit(f"unknown argument {a!r}; --help lists them")
    bad = [k for k in (ARGS["kinds"] or []) if k not in dict(KINDS)]
    if bad:
        sys.exit(f"unknown kinds {bad}; known: {', '.join(k for k, _ in KINDS)}")
    home = ARGS["home"] or HERE
    return do_detect(home) if ARGS["mode"] == "detect" else do_setup(home)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

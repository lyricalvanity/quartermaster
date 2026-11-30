"""A bench for updating Quartermaster itself (docs/self-update.md): a disposable install with an agent of its own,
driven through every apply case, on Linux or Windows. It touches nothing else on the machine: the install's inventory
is the example's with every engine, unit, client and service taken out, so its agent polls nothing.

    python tools/selfupdate_bench.py [--restart respawn|systemd-user] [--cases B,C,rollback,preflight,crash,dirty,others]
                                     [--committed] [--keep]

It builds, in a fresh temporary folder:
  remote.git   a bare clone of this checkout
  author/      a clone that pushes the test commits (first, this checkout's uncommitted changes, unless --committed)
  install/     the installation under test, with home/ as its QM_HOME and an agent on a free port
The agent is started detached for --restart respawn (the Windows default; on Linux, an agent nothing supervises) or
under a transient systemd user unit with Restart=on-failure for --restart systemd-user (Linux). Each case pushes a
commit, runs check_self and apply_self (or rollback_self) through the agent's API, and checks what came of it. At
the end the bench stops the agent it started and removes the folder, unless --keep.

The crash case waits for the helper's whole watch (60 s) and a rollback: about 75 s. Stdlib only."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "agent"))
import platform_host as host  # noqa: E402
import selfupdate  # noqa: E402

G = ["git", "-c", "user.email=bench@example.invalid", "-c", "user.name=bench", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]
STRIP = ("engines", "units", "shims", "clients", "openwebui", "comfyui", "art", "presets")


class Bench:
    def __init__(self, restart: str, committed: bool, keep: bool):
        self.restart, self.keep = restart, keep
        self.dir = Path(tempfile.mkdtemp(prefix="qm-bench-"))
        self.remote, self.author, self.install, self.home = (self.dir / n for n in ("remote.git", "author", "install", "home"))
        self.port = free_port()
        self.unit = f"qm-bench-{self.port}.service"
        self.results: list[tuple[str, bool, str]] = []
        self.build(committed)

    # ---- building ----------------------------------------------------------------------------------------------
    def git(self, repo, *a, check=True) -> str:
        p = subprocess.run([*G, "-C", str(repo), *a], capture_output=True, text=True)
        if check and p.returncode:
            raise SystemExit(f"git {' '.join(a)} in {repo}: {p.stderr.strip()}")
        return p.stdout.strip()

    def build(self, committed: bool) -> None:
        self.git(self.dir, "clone", "-q", "--bare", str(ROOT), str(self.remote))
        self.git(self.dir, "clone", "-q", str(self.remote), str(self.author))
        if not committed:
            # raw and NUL-separated: a stripped listing loses the first entry's leading space, and with it the first
            # letter of its path (" M agent/x" would become "gent/x"); renames off, so each entry is one path
            raw = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"],
                                 capture_output=True, text=True, check=True).stdout
            changed = [e[3:] for e in raw.split("\0") if len(e) > 3]
            for rel in changed:
                src, dst = ROOT / rel, self.author / rel
                if src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                elif dst.exists():
                    dst.unlink()
            if changed:
                self.commit("the code under test (this checkout's uncommitted changes)", lambda root: None)
        self.git(self.dir, "clone", "-q", str(self.remote), str(self.install))
        if not committed:                                 # the install must hold exactly the code under test
            wrong = [rel for rel in changed if (ROOT / rel).is_file() and (ROOT / rel).read_bytes() != (self.install / rel).read_bytes()]
            if wrong:
                raise SystemExit(f"the install does not hold the code under test: {', '.join(wrong)} (bench left in {self.dir})")
        self.home.mkdir()
        (self.home / "agent.key").write_text(secrets.token_hex(32), encoding="utf-8")
        inv = json.loads((ROOT / "agent" / "inventory.example.json").read_text(encoding="utf-8"))
        for k in list(inv):
            if k in STRIP or k.startswith("_"):
                inv.pop(k)
        restart = {"via": "systemd-user", "unit": self.unit} if self.restart == "systemd-user" else {"via": "respawn"}
        inv.update(host="bench", owner="bench", self={"repo": str(self.install), "remote": "origin", "branch": self.git(self.install, "branch", "--show-current"),
                                                    "restart": restart, "container": None, "require_signed": False})
        (self.home / "inventory.json").write_text(json.dumps(inv, indent=2), encoding="utf-8")
        self.key = (self.home / "agent.key").read_text(encoding="utf-8").strip()
        self.start_agent()

    def start_agent(self) -> None:
        env = {**os.environ, "QM_HOME": str(self.home), "QM_PORT": str(self.port)}
        script = self.install / "agent" / "quartermaster_agent.py"
        if self.restart == "systemd-user":
            subprocess.run(["systemd-run", "--user", "--unit", self.unit, "--quiet", "-p", "Restart=on-failure", "-p", "RestartSec=2",
                            "-E", f"QM_HOME={self.home}", "-E", f"QM_PORT={self.port}", f"--working-directory={script.parent}",
                            sys.executable, str(script)], check=True)
        else:
            py = Path(sys.executable)
            if host.WINDOWS and py.name.lower() == "python.exe" and py.with_name("pythonw.exe").exists():
                py = py.with_name("pythonw.exe")          # as the Startup launcher runs it
            selfupdate.spawn_detached([py, script], cwd=str(script.parent), env=env, out=open(self.dir / "agent-first.out", "ab"))
        if not self.wait(lambda s: True, 40):
            raise SystemExit(f"the bench agent did not answer on :{self.port} (see {self.dir})")

    def stop_agent(self) -> None:
        if self.restart == "systemd-user":
            subprocess.run(["systemctl", "--user", "stop", self.unit], capture_output=True)
            return
        for pid in host.pid_listening(self.port):         # whatever the helper last started: this bench's own agent
            host.kill_tree(pid)

    def close(self) -> None:
        self.stop_agent()
        if self.keep:
            print(f"kept: {self.dir}")
        else:
            shutil.rmtree(self.dir, ignore_errors=True)

    # ---- driving ---------------------------------------------------------------------------------------------------
    def commit(self, msg, edit) -> str:
        edit(self.author)
        self.git(self.author, "add", "-A")
        self.git(self.author, "commit", "-q", "-m", msg)
        self.git(self.author, "push", "-q", "origin", "HEAD")
        return self.git(self.author, "rev-parse", "HEAD")

    def revert_last(self) -> None:
        self.git(self.author, "revert", "--no-edit", "HEAD")
        self.git(self.author, "push", "-q", "origin", "HEAD")

    def call(self, method, path, body=None, timeout=10):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")

    def state(self):
        try:
            return self.call("GET", "/api/state")
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def wait(self, pred, seconds):
        end = time.time() + seconds
        while time.time() < end:
            s = self.state()
            if s and s.get("self") and pred(s):
                return s
            time.sleep(1.0)
        return None

    def op(self, name, args=None, wait=300):
        try:
            r = self.call("POST", "/api/action", {"op": name, "args": args or {}, "by": "cli"})
        except urllib.error.HTTPError as e:
            return {"status": "refused", "error": json.loads(e.read() or b"{}").get("error"), "steps": []}
        pid, end, last = r["plan"]["id"], time.time() + wait, None
        while time.time() < end:
            time.sleep(0.7)
            try:
                pl = self.call("GET", "/api/plans")
            except (urllib.error.URLError, OSError):
                return {**(last or {"steps": []}), "dropped": True}  # the agent went away: the hand-over, after its last step
            cur = pl.get("current") or {}
            p = cur if cur.get("id") == pid else next((x for x in pl.get("recent", []) if x["id"] == pid), None)
            if p:
                last = p
                if p["status"] not in ("queued", "running"):
                    return p
        return {**(last or {"steps": []}), "status": "timeout"}

    def check(self) -> dict:
        self.op("check_self")
        return ((self.state() or {}).get("updates") or {}).get("quartermaster") or {}

    def me(self) -> dict:
        return (self.state() or {}).get("self") or {}

    def head(self) -> str:
        return self.git(self.install, "rev-parse", "HEAD")

    def record(self, name, ok, detail=""):
        self.results.append((name, bool(ok), detail))
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)

    def settled_update(self, running, seconds=150):
        return self.wait(lambda s: s["self"].get("running") == running and (s["self"].get("last_update") or {}).get("state") == "done", seconds)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def append(rel, text):
    def edit(root):
        p = root / rel
        p.write_text(p.read_text(encoding="utf-8") + text, encoding="utf-8")
    return edit


# ---- the cases -----------------------------------------------------------------------------------------------------

def case_B(b: Bench):
    t = b.commit("bench: page only", append("ui/app.js", "\n// bench B\n"))
    u = b.check()
    b.record("B check: no restart, Update offered", u.get("path") == "B" and u.get("can_apply"), f"path {u.get('path')} {u.get('apply_blocked') or ''}")
    running = b.me().get("running")
    p = b.op("apply_self", {"confirm": True})
    me = b.me()
    b.record("B apply: the checkout moved, the agent did not restart", p.get("status") == "done" and b.head() == t and me.get("running") == running
             and not me.get("restart_due") and (me.get("last_update") or {}).get("result") == "updated", f"{p.get('status')} {p.get('error') or ''}")


def case_C(b: Bench):
    t = b.commit("bench: agent code", append("agent/quartermaster_agent.py", "\n# bench C\n"))
    u = b.check()
    b.record("C check: agent code, Update offered", u.get("path") == "C" and u.get("can_apply"), f"path {u.get('path')} {u.get('apply_blocked') or ''}")
    p = b.op("apply_self", {"confirm": True})
    b.record("C apply: handed over", p.get("status") == "done" or p.get("dropped"), f"{p.get('status')} {p.get('error') or ''}")
    s = b.settled_update(t)
    lu = ((s or {}).get("self") or {}).get("last_update") or {}
    b.record("C restart: the new agent runs the new head", s and lu.get("result") == "updated", f"result {lu.get('result')} · {' | '.join(lu.get('log') or [])[-160:]}")


def case_rollback(b: Bench):
    lu = b.me().get("last_update") or {}
    if not lu.get("can_rollback"):
        return b.record("rollback: an update to undo", False, "run C first")
    frm = lu["from"]
    p = b.op("rollback_self", {"confirm": True})
    s = b.settled_update(frm)
    lu2 = ((s or {}).get("self") or {}).get("last_update") or {}
    b.record("rollback: back where the update started, restarted", s and b.head() == frm and lu2.get("kind") == "rollback" and lu2.get("result") == "updated",
             f"{p.get('status')} {p.get('error') or ''} result {lu2.get('result')}")
    u = b.check()
    b.op("apply_self", {"confirm": True})
    s = b.settled_update(u.get("target"))
    b.record("forward again after the rollback", s is not None)


def case_preflight(b: Bench):
    before, running = b.head(), b.me().get("running")
    b.commit("bench: a syntax error", append("agent/quartermaster_agent.py", "\ndef broken(:\n    pass\n"))
    b.check()
    p = b.op("apply_self", {"confirm": True})
    me = b.me()
    b.record("preflight: a syntax error stops it before any restart; the checkout goes back",
             p.get("status") == "failed" and "test run" in (p.get("error") or "") and b.head() == before and me.get("running") == running,
             (p.get("error") or "")[:110])
    b.revert_last()


def case_crash(b: Bench):
    before = b.head()
    def refuse(root):
        f = root / "agent" / "quartermaster_agent.py"
        s = f.read_text(encoding="utf-8")
        f.write_text(s.replace("    if SELFTEST:\n        sys.exit(selftest())\n",
                               "    if SELFTEST:\n        sys.exit(selftest())\n    raise SystemExit('bench: this version refuses to start')\n", 1), encoding="utf-8")
    b.commit("bench: refuses to start", refuse)
    b.check()
    p = b.op("apply_self", {"confirm": True})
    b.record("crash: passes the preflight (the crash is past it), handed over", p.get("status") == "done" or p.get("dropped"), f"{p.get('status')} {p.get('error') or ''}")
    s = b.settled_update(before, 200)
    lu = ((s or {}).get("self") or {}).get("last_update") or {}
    rec = json.loads((Path(lu["folder"]) / "record.json").read_text(encoding="utf-8")) if lu.get("folder") else {}
    b.record("crash: the helper put the old version back, and it runs", s and lu.get("result") == "rolled back" and b.head() == before, f"result {lu.get('result')}")
    b.record("crash: the failure's output was kept", any("refuses to start" in l for l in rec.get("failure_log") or []), f"{len(rec.get('failure_log') or [])} lines")
    b.revert_last()


def case_dirty(b: Bench):
    b.check()
    f = b.install / "ui" / "app.js"
    keep = f.read_bytes()
    f.write_bytes(keep + b"\n// edited after the check\n")
    p = b.op("apply_self", {"confirm": True})
    f.write_bytes(keep)
    b.record("changes after the check: refused before anything moves", p.get("status") == "failed" and "uncommitted" in (p.get("error") or ""), (p.get("error") or "")[:100])
    p = b.op("apply_self", {"confirm": False})
    b.record("no confirm: refused", p.get("status") == "failed" and "confirm" in (p.get("error") or ""))


def case_others(b: Bench):
    h2 = b.dir / "home2"
    h2.mkdir(exist_ok=True)
    for n in ("agent.key", "inventory.json"):
        (h2 / n).write_bytes((b.home / n).read_bytes())
    port2 = free_port()
    script = b.install / "agent" / "quartermaster_agent.py"
    other = selfupdate.spawn_detached([sys.executable, script], cwd=str(script.parent), env={**os.environ, "QM_HOME": str(h2), "QM_PORT": str(port2)})
    time.sleep(4)
    b.commit("bench: page again", append("ui/app.js", "\n// bench others\n"))
    u = b.check()
    b.record("another agent on the checkout: Update not offered", not u.get("can_apply") and "another agent" in (u.get("apply_blocked") or ""), u.get("apply_blocked") or "")
    host.kill_tree(other.pid)


CASES = {"B": case_B, "C": case_C, "rollback": case_rollback, "preflight": case_preflight, "crash": case_crash, "dirty": case_dirty, "others": case_others}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--restart", choices=("respawn", "systemd-user"), default="systemd-user" if not host.WINDOWS and shutil.which("systemd-run") else "respawn")
    ap.add_argument("--cases", default=",".join(CASES))
    ap.add_argument("--committed", action="store_true", help="test this checkout's HEAD, not its uncommitted changes")
    ap.add_argument("--keep", action="store_true", help="leave the bench folder (and its logs) in place")
    a = ap.parse_args()
    b = Bench(a.restart, a.committed, a.keep)
    print(f"bench in {b.dir}, agent on :{b.port}, restart {a.restart}, on {sys.platform}", flush=True)
    try:
        for name in a.cases.split(","):
            try:
                CASES[name](b)
            except Exception as e:  # noqa: BLE001
                b.record(f"{name}: raised", False, f"{type(e).__name__}: {e}")
    finally:
        b.close()
    ok = sum(1 for _, r, _ in b.results if r)
    print(f"\n{ok}/{len(b.results)} pass ({a.restart}, {sys.platform})")
    return 0 if ok == len(b.results) else 1


if __name__ == "__main__":
    sys.exit(main())

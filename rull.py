#!/usr/bin/env python3
"""rull: deploy a git checkout when its branch gets a push.

  rull <dir> [branch] <domain> [--port N] [--build CMD] [--start CMD]
                                 deploy <root>/<dir> to <domain>: unit, first deploy, nginx vhost, GitHub webhook.
                                 Branch defaults to main. Run it again to change a site.
  rull deploy <site> [--force]   fetch the branch, rebase the checkout onto it, build, restart, check the port
  rull status [--json]           the sites of this host
  rull hook <site>               add the webhook, or print its settings for a repo admin
  rull setup                     once per host: the agent; on the hub also the webhook receiver and its vhost
  rull agent | rull recv         what the units run
  rull --check                   self-test, offline

The checkout is the deploy: rull pulls in place, like `git pull --rebase`, so local commits stay on top.
Config: ~/.config/rull/config.json ($RULL_CONFIG). One file, Python 3.10+, stdlib only.
"""
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

RECV_PORT, AGENT_PORT = 2595, 2596
BUILD_TIMEOUT = 20 * 60
HEALTH_WAIT = 30              # seconds for a restarted site to accept a TCP connection on its port
PORTS = range(2600, 2700)     # where a new site gets its port when no vhost names one
CONF = Path(os.environ.get("RULL_CONFIG") or Path.home() / ".config/rull/config.json")
SECRET = CONF.with_name("secret")  # the hub's master webhook secret; each repo gets one derived from it
STATE = Path(os.environ.get("RULL_STATE") or "/var/lib/rull/state")  # drift reads <site>.json here
NGINX = Path("/etc/nginx/services")
EXE = "/usr/local/bin/rull"
ME = None


class Fail(Exception):
    pass


def sh(argv, timeout=20, **kw):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, **kw).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def root(argv, input=None):
    """The few root steps: unit files, systemctl, expose-service. The deploy user is a passwordless sudoer."""
    r = subprocess.run(["sudo", "-n", *argv], input=input, capture_output=True, text=True,
                       stdin=None if input is not None else subprocess.DEVNULL)
    if r.returncode:
        raise Fail(f"sudo {' '.join(argv[:2])}: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout


# ------------------------------------------------------------------ config and state

def load(path=None):
    try:
        cfg = json.loads(Path(path or CONF).read_text())
    except FileNotFoundError:
        cfg = {}
    cfg.setdefault("sites", {})
    return cfg


def save(cfg):
    CONF.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONF.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.replace(tmp, CONF)


def site_of(cfg, site):
    if site not in cfg["sites"]:
        raise Fail(f"{site}: no such site in {CONF}")
    return cfg["sites"][site]


def me():
    """This host's tailnet name, which can differ from its hostname."""
    global ME
    if ME is None:
        ME = os.environ.get("RULL_HOST") or whois(sh(["tailscale", "ip", "-4"]).strip().split("\n")[0]) or \
            socket.gethostname().split(".")[0].lower()
    return ME


def whois(ip):
    try:
        return str(json.loads(sh(["tailscale", "whois", "--json", ip], 10))["Node"]["Name"]).split(".")[0].lower() or None
    except (ValueError, KeyError, TypeError):
        return None


def notify(cfg, title, body):
    url = cfg.get("ntfy")
    if not url:
        return
    h = {"Title": title, "Tags": "rocket"}
    if cfg.get("ntfy_token"):
        try:
            h["Authorization"] = "Bearer " + Path(cfg["ntfy_token"]).expanduser().read_text().strip()
        except OSError as e:
            print(f"rull: ntfy token: {e}", file=sys.stderr)
    try:
        urllib.request.urlopen(urllib.request.Request(url, body.encode(), h), timeout=10).close()
    except OSError as e:
        print(f"rull: ntfy: {e}", file=sys.stderr)


def get_state(site):
    try:
        return json.loads((STATE / f"{site}.json").read_text())
    except (OSError, ValueError):
        return {}


def record(site, **kw):
    """What `status` and drift read. World-readable: it holds no secrets."""
    st = dict(get_state(site), site=site, **kw)
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / f".{site}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(st))
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE / f"{site}.json")
    return st


class lock:
    """One deploy per site at a time. A nudge during a deploy waits, then finds the newest commit."""

    def __init__(self, site):
        STATE.mkdir(parents=True, exist_ok=True)
        self.f = open(STATE / f"{site}.lock", "w")

    def __enter__(self):
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *a):
        self.f.close()


# ------------------------------------------------------------------ deploy

def git(d, *args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes")
    r = subprocess.run(["git", *args], cwd=d, env=env, capture_output=True, text=True, timeout=300,
                       stdin=subprocess.DEVNULL)
    if r.returncode:
        raise Fail(f"git {args[0]}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip()


def restart(site):
    root(["systemctl", "restart", f"rull-{site}.service"])


def healthy(site, port):
    """The port answers and it is this site's unit: an old unit on the same port must not pass for it."""
    end = time.time() + HEALTH_WAIT
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return sh(["systemctl", "is-active", f"rull-{site}.service"]).strip() == "active"
        except OSError:
            if time.time() > end:
                return False
            time.sleep(0.5)


def build(c, d, log):
    """The site's build, else `npm ci` when there is a lockfile. Runs as the checkout's owner, in the checkout."""
    cmd = c.get("build") or ("npm ci" if (d / "package-lock.json").exists() else None)
    if not cmd:
        return
    with open(log, "w") as lf:
        r = subprocess.run(["sh", "-c", cmd], cwd=d, env=dict(os.environ, CI="1"), stdout=lf,
                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=BUILD_TIMEOUT)
    if r.returncode:
        tail = log.read_text(errors="replace").strip().splitlines()[-3:]
        raise Fail(f"build exited {r.returncode}: " + " | ".join(tail))


def deploy(site, force=False, why="manual"):
    """0 deployed or up to date, 1 failed. On any failure the checkout goes back to the commit it was on.
    Never reset --hard, stash or clean: the checkout is someone's working copy."""
    cfg = load()
    c = site_of(cfg, site)
    d, log = Path(c["dir"]), STATE / f"{site}.log"
    base = dict(host=me(), repo=c["repo"], domain=c["domain"], branch=c["branch"])
    with lock(site):
        st, before, up, restarted = get_state(site), None, None, False

        def fail(msg):
            if not (st.get("ok") is False and st.get("msg") == msg):  # a repeat of the same failure is not sent again
                notify(cfg, f"rull {me()}: {site} failed", f"{c['repo']}@{c['branch']} {(up or '?')[:12]}: {msg}")
            record(site, **base, at=time.time(), ok=False, msg=msg, why=why, failed=up or st.get("failed"))
            print(f"{site}: {msg}", file=sys.stderr)
            return 1

        try:
            on = git(d, "rev-parse", "--abbrev-ref", "HEAD")
            if on != c["branch"]:
                raise Fail(f"{d} is on {on}, not {c['branch']}")
            if git(d, "status", "--porcelain", "--untracked-files=no"):
                raise Fail(f"{d} has uncommitted changes; commit or drop them")
            before = git(d, "rev-parse", "HEAD")
            git(d, "fetch", "-q", "origin", c["branch"])
            up = git(d, "rev-parse", "FETCH_HEAD")
            if not force and st.get("ok") and st.get("up") == up and st.get("sha") == before:
                print(f"{site}: up to date at {before[:12]}")
                return 0
            if not force and st.get("failed") == up:
                print(f"{site}: {up[:12]} failed before; push a fix or use --force", file=sys.stderr)
                return 1
            if subprocess.run(["git", "merge-base", "--is-ancestor", up, "HEAD"], cwd=d, capture_output=True).returncode:
                try:
                    git(d, "rebase", "-q", up)  # a fast-forward without local commits; with them, they stay on top
                except Fail as e:
                    if (d / ".git/rebase-merge").exists() or (d / ".git/rebase-apply").exists():
                        git(d, "rebase", "--abort")
                    raise Fail(f"no rebase onto {up[:12]}, resolve by hand: {e}")
            build(c, d, log)
            restart(site)
            restarted = True
            if not healthy(site, c["port"]):
                raise Fail(f"no answer on port {c['port']}")
        except (Fail, OSError, subprocess.SubprocessError) as e:
            msg = str(e)
            if before and git(d, "rev-parse", "HEAD") != before:
                try:  # --keep moves HEAD back and refuses to touch a file with changes of its own
                    git(d, "reset", "-q", "--keep", before)
                    build(c, d, log)
                    if restarted:
                        restart(site)
                    msg += f"; back on {before[:12]}"
                except (Fail, OSError, subprocess.SubprocessError) as e2:
                    msg += f"; going back to {before[:12]} failed: {e2}"
            return fail(msg)
        head = git(d, "rev-parse", "HEAD")
        record(site, **base, sha=head, up=up, at=time.time(), ok=True, msg=f"deployed ({why})", why=why, failed=None)
        print(f"{site}: deployed {head[:12]}")
        return 0


def status(as_json):
    cfg = load()
    rows = [dict(get_state(s), site=s, domain=c["domain"], branch=c["branch"]) for s, c in cfg["sites"].items()]
    if as_json:
        return print(json.dumps(rows, indent=2))
    fmt = "{:<14} {:<10} {:<13} {:<17} {:<5} {}"
    print(fmt.format("SITE", "BRANCH", "SHA", "DEPLOYED", "OK", "DOMAIN / MESSAGE"))
    for r in rows:
        at = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"])) if r.get("at") else "-"
        print(fmt.format(r["site"], r["branch"], (r.get("sha") or "-")[:12], at,
                         {True: "ok", False: "FAIL"}.get(r.get("ok"), "-"), f"{r['domain']}  {r.get('msg') or ''}"))


# ------------------------------------------------------------------ add a site

UNIT = """[Unit]
Description=rull: {site} ({domain})
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory={dir}
ExecStart=/bin/sh -c "{start}"
Environment=PORT={port} HOST=127.0.0.1 HOME=/var/lib/rull-{site} RULL_DATA=/var/lib/rull-{site}
EnvironmentFile=-/etc/rull/{site}.env
DynamicUser=yes
StateDirectory=rull-{site}
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictNamespaces=yes
RestrictSUIDSGID=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
"""


def unit_quote(cmd):
    """A shell command as one double-quoted ExecStart argument. systemd expands $ and %, so both are doubled."""
    if "\n" in cmd:
        raise Fail("--start must be one line")
    return cmd.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")


def site_name(dirname):
    s = re.sub(r"[^a-z0-9-]+", "-", dirname.lower()).strip("-")[:40]
    if not s:
        raise Fail(f"{dirname!r}: no usable site name")
    return s


def slug(url):
    m = re.search(r"github\.com[:/]+([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    if not m:
        raise Fail(f"origin {url!r} is not a GitHub repo")
    return m[1]


def vhost_port(domain):
    """The port an existing nginx vhost for this domain proxies to, so a site can take over from an old unit."""
    for f in sorted(NGINX.glob("*.conf")) if NGINX.is_dir() else []:
        t = f.read_text(errors="replace")
        if re.search(rf"server_name[^;]*(?<![\w.-]){re.escape(domain)}(?![\w.-])", t):
            m = re.search(r"proxy_pass\s+https?://(?:127\.0\.0\.1|localhost):(\d+)", t)
            return int(m[1]) if m else None
    return None


def listening(port):
    try:
        socket.create_connection(("127.0.0.1", port), 0.5).close()
        return True
    except OSError:
        return False


def free_port(cfg):
    used = {c.get("port") for c in cfg["sites"].values()}
    for p in PORTS:
        if p not in used and not listening(p):
            return p
    raise Fail("no free port in 2600-2699; pass --port")


def readable(d):
    """A site runs as its own user, so others must reach the checkout. Home dirs are often 750."""
    for p in [d, *d.parents]:
        if not p.stat().st_mode & 0o001 or (p == d and not p.stat().st_mode & 0o004):
            raise Fail(f"{p} is closed to other users, and the site runs as its own user. Open it: chmod o+rx {p}")


def build_ok(repo, build, login):
    """`npm ci` runs the repo's install scripts as the checkout's owner, a sudoer. Fine for your own repos.
    A repo others can push to needs a pinned --build that runs none of its code (`true` for no build)."""
    # ponytail: "others can push" is read as "owned by someone else"; a collaborator on your own repo slips through
    return bool(build) or repo.split("/")[0].lower() == login.lower()


def parse_add(args):
    o, pos, it = {}, [], iter(args)
    for a in it:
        if a in ("--port", "--build", "--start"):
            o[a[2:]] = next(it, None)
            if o[a[2:]] is None:
                raise Fail(f"{a} needs a value")
        elif a.startswith("-"):
            raise Fail(f"unknown option {a}")
        else:
            pos.append(a)
    if len(pos) not in (2, 3) or "." not in pos[-1]:
        raise Fail("usage: rull <dir> [branch] <domain> [--port N] [--build CMD] [--start CMD]")
    if "port" in o and not (o["port"].isdigit() and 0 < int(o["port"]) < 65536):
        raise Fail("--port is a number")
    return pos[0], (pos[1] if len(pos) == 3 else "main"), pos[-1].lower(), o


def add(args):
    name, branch, domain, o = parse_add(args)
    cfg = load()
    d = Path(cfg.get("root", "~/code")).expanduser() / name
    if not (d / ".git").exists():
        raise Fail(f"{d}: not a git checkout. Clone it there first.")
    site = site_name(d.name)
    old = cfg["sites"].get(site, {})
    repo = slug(git(d, "remote", "get-url", "origin"))
    if git(d, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        git(d, "checkout", "-q", branch)
    vport = vhost_port(domain)
    port = int(o["port"]) if "port" in o else vport or old.get("port") or free_port(cfg)
    if vport and vport != port:
        raise Fail(f"the vhost of {domain} proxies to {vport}, not {port}")
    if listening(port) and sh(["systemctl", "is-active", f"rull-{site}.service"]).strip() != "active":
        raise Fail(f"port {port} is taken. Stop what runs there first (sudo ss -ltnp 'sport = :{port}')")
    readable(d)
    c = {"dir": str(d), "repo": repo, "branch": branch, "domain": domain, "port": port,
         "build": o.get("build", old.get("build")), "start": o.get("start", old.get("start")) or "npm start"}
    if not build_ok(repo, c["build"], sh(["gh", "api", "user", "-q", ".login"]).strip() or "?"):
        raise Fail(f"{repo} is not yours, and the default build (npm ci) runs its scripts as you. "
                   "Pin one that runs none of its code, such as --build true")
    cfg["sites"][site] = c
    save(cfg)
    root(["install", "-d", "-m", "755", "/etc/rull"])
    root(["tee", f"/etc/systemd/system/rull-{site}.service"],
         UNIT.format(site=site, domain=domain, dir=d, start=unit_quote(c["start"]), port=port))
    root(["systemctl", "daemon-reload"])
    root(["systemctl", "enable", "-q", f"rull-{site}.service"])
    if deploy(site, force=True, why="add"):
        return 1  # no vhost or webhook for a site that does not run
    if vport is None:
        root(["expose-service", site, str(port), domain])
        print(f"{domain}: vhost and DNS record added")
    hook(site)
    print(f"{site}: {repo}@{branch} -> {domain} (port {port}). Secrets: /etc/rull/{site}.env (KEY=value, root only).")
    return 0


# ------------------------------------------------------------------ webhooks

def repo_secret(master, repo):
    """Each repo gets its own webhook secret, derived from the hub's. A repo admin who holds one can sign for that repo only."""
    return hmac.new(master, b"rull-webhook:" + repo.lower().encode(), hashlib.sha256).hexdigest()


def verify(master, body, header):
    """The payload when its signature matches the secret of the repo it names, else None.
    The repo name is read before the check, but only to pick the key."""
    try:
        p = json.loads(body)
        repo = p["repository"]["full_name"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(repo, str):
        return None
    want = "sha256=" + hmac.new(repo_secret(master, repo).encode(), body, hashlib.sha256).hexdigest()
    return p if hmac.compare_digest(want, header or "") else None


def gh(path, method="GET", data=None):
    r = subprocess.run(["gh", "api", path, "-X", method] + (["--input", "-"] if data else []),
                       input=json.dumps(data) if data else None, capture_output=True, text=True)
    if r.returncode:
        raise Fail(f"gh api {path}: {(r.stderr or r.stdout).strip()[-300:]}")
    return json.loads(r.stdout or "null")


def hook(site):
    cfg = load()
    c, url = site_of(cfg, site), cfg.get("url")
    if not url or not SECRET.exists():
        raise Fail(f"webhook: needs url in {CONF} and the hub's secret in {SECRET}")
    secret = repo_secret(SECRET.read_text().strip().encode(), c["repo"])
    try:
        if any(h.get("config", {}).get("url") == url for h in gh(f"repos/{c['repo']}/hooks")):
            return print(f"{c['repo']}: webhook to {url} exists")
        gh(f"repos/{c['repo']}/hooks", "POST", {"name": "web", "active": True, "events": ["push"], "config": {
            "url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"}})
        print(f"{c['repo']}: webhook to {url} added")
    except Fail as e:  # not admin of the repo: an admin adds it by hand
        print(f"{c['repo']}: no webhook ({e}).\nA repo admin adds it under Settings > Webhooks > Add webhook:\n"
              f"  Payload URL:  {url}\n  Content type: application/json\n  Secret:       {secret}\n"
              f"  Events:       Just the push event\nUntil then: rull deploy {site}")


def targets(cfg, repo, ref):
    """A push -> this host's sites that deploy it."""
    return [s for s, c in cfg["sites"].items()
            if c["repo"].lower() == str(repo).lower() and ref == f"refs/heads/{c['branch']}"]


def nudge_ok(cfg, caller, repo, ref):
    if not caller or caller != cfg.get("hub"):
        return 403, f"nudges come from {cfg.get('hub')} only", []
    hits = targets(cfg, repo, ref)
    return (202, "deploying " + ", ".join(hits), hits) if hits else (200, "nothing here", [])


def reply(h, code, text):
    b = text.encode()
    h.send_response(code)
    h.send_header("Content-Type", "text/plain; charset=utf-8")
    h.send_header("Content-Length", str(len(b)))
    h.end_headers()
    h.wfile.write(b)


def health_get(h):
    reply(h, 200 if h.path == "/health" else 404, "ok" if h.path == "/health" else "not found")


def recv():
    """On the hub, as rull-recv. systemd hands it the config and the secret (LoadCredential); it reads nothing else."""
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    cfg = load(Path(cred, "config") if cred else CONF)
    master = (Path(cred, "secret") if cred else SECRET).read_text().strip().encode()
    if len(master) < 20 or not cfg.get("hosts"):
        sys.exit("rull recv: needs the secret and hosts in the config")

    def nudge(host, body):
        ip = sh(["tailscale", "ip", "-4", host]).strip().split("\n")[0]
        try:
            req = urllib.request.Request(f"http://{ip}:{AGENT_PORT}/nudge", body, {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                print(f"rull recv: {host}: {r.read().decode()}", flush=True)
        except OSError as e:
            print(f"rull recv: {host}: {e}", flush=True)

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/github":
                return reply(self, 404, "not found")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 5 << 20:
                return reply(self, 413, "too big")
            p = verify(master, self.rfile.read(n), self.headers.get("X-Hub-Signature-256"))
            if p is None:
                return reply(self, 403, "bad signature")
            ev, repo = self.headers.get("X-GitHub-Event"), p["repository"]["full_name"]
            if ev == "ping":
                return reply(self, 200, f"pong: {repo}")
            if ev != "push" or p.get("deleted") or not isinstance(p.get("ref"), str):
                return reply(self, 204, "")
            # every host hears it; each deploys only its own sites, and fetches from GitHub itself
            body = json.dumps({"repo": repo, "ref": p["ref"]}).encode()
            for host in cfg["hosts"]:
                threading.Thread(target=nudge, args=(host, body), daemon=True).start()
            reply(self, 200, "nudged " + ", ".join(cfg["hosts"]))

        do_GET = health_get

        def log_message(self, *a):
            pass

    print(f"rull recv: on 127.0.0.1:{RECV_PORT}, hosts {' '.join(cfg['hosts'])}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", RECV_PORT), H).serve_forever()


def child(*args):
    """Run rull in a child and wait for it. Its output goes to the agent's journal.
    Never SIG_IGN SIGCHLD to reap instead: on Linux the children inherit it and every exit status reads 0."""
    r = subprocess.run([sys.executable, os.path.abspath(__file__), *args], stdin=subprocess.DEVNULL)
    print(f"rull agent: {' '.join(args)}: exit {r.returncode}", flush=True)
    return r.returncode


def agent():
    bind = sh(["tailscale", "ip", "-4"]).strip().split("\n")[0]
    if not bind:
        sys.exit("rull agent: no Tailscale address yet")

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            # straight over the tailnet only: behind a proxy, whois would name the proxy
            if self.path != "/nudge" or self.headers.get("X-Forwarded-For"):
                return reply(self, 404, "not found")
            try:
                b = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)))
                repo, ref = str(b["repo"]), str(b["ref"])
            except (ValueError, KeyError, TypeError) as e:
                return reply(self, 400, str(e))
            code, msg, hits = nudge_ok(load(), whois(self.client_address[0]), repo, ref)
            for s in hits:
                threading.Thread(target=child, args=("deploy", s, "--why", "push"), daemon=True).start()
            reply(self, code, msg)

        do_GET = health_get

        def log_message(self, *a):
            pass

    print(f"rull agent: {me()} on {bind}:{AGENT_PORT}, hub {load().get('hub')}", flush=True)
    ThreadingHTTPServer((bind, AGENT_PORT), H).serve_forever()


# ------------------------------------------------------------------ setup

AGENT_UNIT = """[Unit]
Description=rull agent: deploys this host's sites on a nudge from the hub
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 {exe} agent
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""

RECV_UNIT = """[Unit]
Description=rull recv: GitHub webhooks (public, via nginx)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=rull-recv
ExecStart=/usr/bin/python3 {exe} recv
LoadCredential=config:{conf}
LoadCredential=secret:{secret}
Restart=always
RestartSec=5
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
"""


def setup():
    cfg = load()
    if not cfg.get("hub") or not cfg.get("hosts") or not cfg.get("url"):
        raise Fail(f"{CONF}: set hub, hosts and url first (README)")
    user = os.environ.get("USER") or sh(["id", "-un"]).strip()
    if os.path.realpath(__file__) != EXE:
        root(["install", "-m", "755", os.path.realpath(__file__), EXE])
    root(["install", "-d", "-m", "755", "-o", user, "-g", user, str(STATE.parent), str(STATE)])
    u = Path.home() / ".config/systemd/user/rull-agent.service"
    u.parent.mkdir(parents=True, exist_ok=True)
    u.write_text(AGENT_UNIT.format(exe=EXE))
    for a in (["daemon-reload"], ["enable", "-q", "rull-agent"], ["restart", "rull-agent"]):
        subprocess.run(["systemctl", "--user", *a], check=True)
    print(f"{me()}: rull-agent running")
    if cfg["hub"] != me():
        if not SECRET.exists():
            print(f"for `rull hook`: copy {SECRET} from {cfg['hub']}")
        return
    if not SECRET.exists():
        old = os.umask(0o077)
        SECRET.write_text(secrets.token_hex(32) + "\n")
        os.umask(old)
    if subprocess.run(["id", "rull-recv"], capture_output=True).returncode:
        root(["useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", "rull-recv"])
    root(["tee", "/etc/systemd/system/rull-recv.service"], RECV_UNIT.format(exe=EXE, conf=CONF, secret=SECRET))
    for a in (["daemon-reload"], ["enable", "-q", "rull-recv"], ["restart", "rull-recv"]):
        root(["systemctl", *a])
    dom = urlparse(cfg["url"]).hostname
    if vhost_port(dom) is None:
        root(["expose-service", "rull", str(RECV_PORT), dom])
    print(f"{me()}: rull-recv running behind {cfg['url']}")


# ------------------------------------------------------------------ check

def check():
    import tempfile
    global ME, STATE, CONF, NGINX, HEALTH_WAIT
    saved = {k: globals()[k] for k in ("root", "notify", "healthy", "STATE", "CONF", "NGINX", "ME")}
    calls, sent, up = [], [], {"ok": True}
    globals()["root"] = lambda argv, input=None: calls.append(argv)
    globals()["notify"] = lambda cfg, title, body: sent.append(title)
    globals()["healthy"] = lambda site, port: up["ok"]
    ME, n = "vps1", 0

    def ok(cond, what):
        nonlocal n
        assert cond, what
        n += 1

    restarts = lambda: sum(1 for a in calls if a[:2] == ["systemctl", "restart"])
    try:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            STATE, CONF, NGINX = t / "state", t / "config.json", t / "nginx"
            G = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
            g = lambda d, *a: subprocess.run([*G, "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()
            origin, work, app = t / "origin.git", t / "work", t / "code" / "app"
            g(t, "init", "-q", "--bare", "-b", "main", str(origin))
            g(t, "clone", "-q", str(origin), str(work))
            g(work, "checkout", "-qb", "main")

            def push(build="true", text="x"):
                (work / "build.sh").write_text(build + "\n")
                (work / "a.txt").write_text(text + "\n")
                g(work, "add", "-A")
                g(work, "commit", "-q", "--allow-empty", "-m", text)
                g(work, "push", "-q", "origin", "main")
                return g(work, "rev-parse", "HEAD")

            head = lambda: g(app, "rev-parse", "HEAD")
            push("echo built > out.txt", "one")
            g(t, "clone", "-q", str(origin), str(app))
            save({"hub": "vps1", "sites": {"app": {"dir": str(app), "repo": "O/App", "branch": "main",
                                                   "domain": "app.example.com", "port": 1, "build": "sh build.sh"}}})
            ok(deploy("app") == 0 and (app / "out.txt").exists() and restarts() == 1, "first deploy: built, restarted")
            ok(get_state("app")["ok"] and get_state("app")["sha"] == head(), "state names the deployed commit")
            ok(deploy("app") == 0 and restarts() == 1, "nothing new: no restart")
            new = push(text="two")
            ok(deploy("app") == 0 and head() == new and restarts() == 2, "a push: pulled in place, restarted")
            (app / "local.txt").write_text("mine\n")
            g(app, "add", "local.txt")
            g(app, "commit", "-qm", "local")
            new = push(text="three")
            ok(deploy("app") == 0 and (app / "local.txt").exists() and head() != new, "local commit kept on top")
            ok(subprocess.run(["git", "merge-base", "--is-ancestor", new, "HEAD"], cwd=app).returncode == 0, "rebased onto the push")
            good = head()
            bad = push("echo ran >> ../ran.txt; exit 3", "four")
            ok(deploy("app") == 1 and head() == good, "failed build: the checkout goes back")
            st = get_state("app")
            ok(st["ok"] is False and st["failed"] == bad and "exited 3" in st["msg"] and st["sha"] == good, "failure recorded")
            ok(len(sent) == 1 and deploy("app") == 1 and len(sent) == 1, "a failed push is sent once")
            ok((t / "code/ran.txt").read_text().count("ran") == 1, "a failed push is not built again")
            push(text="five")
            ok(deploy("app") == 0 and get_state("app")["failed"] is None, "the fix deploys")
            (app / "a.txt").write_text("dirty\n")
            push(text="six")
            ok(deploy("app") == 1 and (app / "a.txt").read_text() == "dirty\n", "uncommitted changes: not touched")
            g(app, "checkout", "a.txt")
            ok(deploy("app") == 0, "clean again: deploys")
            good, r0, up["ok"] = head(), restarts(), False
            push(text="seven")
            ok(deploy("app") == 1 and head() == good and restarts() == r0 + 2, "no answer on the port: back and restarted")
            up["ok"] = True
            push(text="eight")
            ok(deploy("app") == 0, "after a health failure, the next push deploys")
            good = head()
            (app / "new.txt").write_text("untracked\n")
            (work / "new.txt").write_text("tracked\n")
            g(work, "add", "new.txt")
            g(work, "commit", "-qm", "new")
            g(work, "push", "-q", "origin", "main")
            ok(deploy("app") == 1 and head() == good and "untracked" in get_state("app")["msg"], "the real git error, not the abort's")
            (app / "new.txt").unlink()
            (app / "local.txt").write_text("conflict\n")
            g(app, "commit", "-qam", "local edit")
            (work / "local.txt").write_text("theirs\n")
            g(work, "add", "local.txt")
            g(work, "commit", "-qm", "theirs")
            g(work, "push", "-q", "origin", "main")
            good = head()
            ok(deploy("app") == 1 and head() == good and not (app / ".git/rebase-merge").exists(), "rebase conflict: aborted")
            g(app, "checkout", "-qb", "other")
            ok(deploy("app") == 1 and "not main" in get_state("app")["msg"], "the wrong branch: refused")
            os.environ.update(RULL_CONFIG=str(CONF), RULL_STATE=str(STATE), RULL_HOST="vps1")
            ok(child("deploy", "app") == 1, "a child's exit status reaches the agent")
            NGINX.mkdir()
            (NGINX / "a.conf").write_text("server { server_name app.example.com;\n location / { proxy_pass http://127.0.0.1:2620; } }")
            ok(vhost_port("app.example.com") == 2620 and vhost_port("x.app.example.com") is None, "vhost port by domain")
            ok(vhost_port("pp.example.com") is None, "domain match is whole")
            d2 = t / "closed"
            d2.mkdir(mode=0o750)
            try:
                readable(d2)
                ok(False, "a 750 dir must be refused")
            except Fail:
                n += 1
        master, body = b"x" * 32, b'{"ref":"refs/heads/main","repository":{"full_name":"O/A"}}'
        sig = "sha256=" + hmac.new(repo_secret(master, "o/a").encode(), body, hashlib.sha256).hexdigest()
        ok(verify(master, body, sig) and not verify(master, body + b" ", sig) and not verify(master, body, None), "hmac")
        other = body.replace(b"O/A", b"o/b")
        forged = "sha256=" + hmac.new(repo_secret(master, "o/a").encode(), other, hashlib.sha256).hexdigest()
        ok(verify(master, other, forged) is None, "one repo's secret cannot sign for another repo")
        ok(verify(master, b"[1]", sig) is None and verify(master, b"{", sig) is None, "junk body")
        cfg = {"hub": "vps1", "sites": {"a": {"repo": "O/A", "branch": "main"}, "b": {"repo": "o/a", "branch": "dev"}}}
        ok(targets(cfg, "o/a", "refs/heads/main") == ["a"] and targets(cfg, "o/a", "refs/tags/main") == [], "route")
        ok(nudge_ok(cfg, "vps2", "o/a", "refs/heads/main")[0] == 403 and nudge_ok(cfg, None, "o/a", "x")[0] == 403, "hub only")
        ok(nudge_ok(cfg, "vps1", "o/a", "refs/heads/dev")[2] == ["b"], "the hub's nudge deploys")
        ok(unit_quote('node "a b" $PORT 5%') == 'node \\"a b\\" $$PORT 5%%', "ExecStart quoting")
        ok(build_ok("me/a", None, "Me") and not build_ok("other/a", None, "me") and build_ok("other/a", "true", "me"),
           "someone else's repo needs a pinned build")
        ok(site_name("PAA") == "paa" and site_name("my_app.v2") == "my-app-v2", "site names")
        ok(slug("git@github.com:o/r.git") == "o/r" and slug("https://github.com/o/r") == "o/r", "github slug")
        ok(parse_add(["r", "a.example.com"])[:3] == ("r", "main", "a.example.com"), "branch defaults to main")
        ok(parse_add(["r", "dev", "a.example.com", "--port", "2690"])[1:] == ("dev", "a.example.com", {"port": "2690"}), "args")
        for bad in (["r"], ["r", "nodomain"], ["r", "a.example.com", "--port", "x"], ["r", "a.example.com", "--start"]):
            try:
                parse_add(bad)
                ok(False, f"accepted {bad}")
            except Fail:
                n += 1
    finally:
        globals().update(saved)
        for k in ("RULL_CONFIG", "RULL_STATE", "RULL_HOST"):
            os.environ.pop(k, None)
    print(f"rull --check: {n} passed")


def main(argv):
    cmd, rest = (argv[1] if len(argv) > 1 else ""), argv[2:]
    site = rest[0] if rest and not rest[0].startswith("-") else None
    try:
        if cmd == "deploy" and site:
            sys.exit(deploy(site, "--force" in rest, rest[rest.index("--why") + 1] if "--why" in rest[:-1] else "manual"))
        elif cmd == "status":
            status("--json" in rest)
        elif cmd == "hook" and site:
            hook(site)
        elif cmd == "setup":
            setup()
        elif cmd == "agent":
            agent()
        elif cmd == "recv":
            recv()
        elif cmd == "--check":
            check()
        elif cmd and not cmd.startswith("-"):
            sys.exit(add(argv[1:]))
        else:
            sys.exit(__doc__)
    except (Fail, KeyError, OSError, subprocess.SubprocessError) as e:
        sys.exit(f"rull: {e}")


if __name__ == "__main__":
    main(sys.argv)

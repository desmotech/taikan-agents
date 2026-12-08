"""Run scripts/autodeploy.sh against an isolated box layout with recording
shims for curl (GitHub, Slack), docker and systemctl. No network, no Docker."""

import fcntl
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "autodeploy.sh"
TOKEN = "github_pat_fake_autodeploy"
SLACK_TOKEN = "xoxb-fake-eng"

CURL = r'''
import json, os, shutil, sys, urllib.parse
shims = os.environ["SHIM_DIR"]
github = json.load(open(os.path.join(shims, "github.json")))
args = sys.argv[1:]
url = [a for a in args if a.startswith("https://")][-1]
headers, out, body, i = [], None, None, 0
while i < len(args):
    if args[i] == "-H":
        value = args[i + 1]
        headers += open(value[1:]).read().splitlines() if value.startswith("@") else [value]
    elif args[i] == "-o":
        out = args[i + 1]
    elif args[i] == "--data-binary":
        body = sys.stdin.read() if args[i + 1] == "@-" else args[i + 1]
    else:
        i += 1
        continue
    i += 2
bearer = [h.split(" ", 2)[2] for h in headers if h.startswith("Authorization: Bearer ")]
with open(os.path.join(shims, "curl.jsonl"), "a") as log:
    log.write(json.dumps({"url": url, "bearer": bearer, "body": body}) + "\n")
parsed = urllib.parse.urlparse(url)
if parsed.netloc == "slack.com":
    print('{"ok": true}')
elif parsed.path.endswith("/commits/main"):
    sys.stdout.write(github["main"])
elif "/actions/workflows/ci.yml/runs" in parsed.path:
    sha = urllib.parse.parse_qs(parsed.query)["head_sha"][0]
    run = github["runs"].get(sha)
    print(json.dumps({"total_count": int(bool(run)), "workflow_runs": [run] if run else []}))
elif "/tarball/" in parsed.path:
    if github.get("fail_tarball"):
        sys.stderr.write("curl: (22) The requested URL returned error: 502\n")
        sys.exit(22)
    shutil.copyfile(github["tarballs"][parsed.path.rsplit("/", 1)[1]], out)
else:
    sys.exit(22)
'''

DOCKER = r'''
import json, os, sys
shims = os.environ["SHIM_DIR"]
args = sys.argv[1:]
with open(os.path.join(shims, "docker.jsonl"), "a") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd(), "sha": os.environ.get("GIT_COMMIT_SHA")}) + "\n")
running_file = os.path.join(shims, "running")
running = set(open(running_file).read().split()) if os.path.exists(running_file) else set()
def save():
    open(running_file, "w").write("".join(s + "\n" for s in sorted(running)))
if args[:2] == ["compose", "ps"]:
    if "-q" in args:
        if args[-1] in running:
            print("id-" + args[-1])
    else:
        print("\n".join(sorted(running)))
elif args[:2] == ["compose", "build"]:
    sys.exit(1 if os.path.exists(os.path.join(shims, "fail_build")) else 0)
elif args[:2] == ["compose", "up"]:
    running.add(args[-1]); save()
elif args[:2] == ["compose", "stop"]:
    running.discard(args[-1]); save()
'''

SYSTEMCTL = r'''
import json, os, sys
with open(os.path.join(os.environ["SHIM_DIR"], "systemctl.jsonl"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
'''


class AutodeployDriver:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="taikan-autodeploy-")
        base = Path(self.temp.name)
        self.root = base / "srv"
        self.state_dir = self.root / "autodeploy"
        self.shims = base / "shims"
        self.fixtures = base / "fixtures"
        self.systemd = base / "systemd"
        for path in (self.root / "env", self.shims, self.fixtures, self.systemd):
            path.mkdir(parents=True)
        for name, code in (("curl", CURL), ("docker", DOCKER), ("systemctl", SYSTEMCTL)):
            shim = self.shims / name
            shim.write_text(f"#!{sys.executable}\n{code}")
            shim.chmod(0o755)
        self.github = {"main": "", "runs": {}, "tarballs": {}, "fail_tarball": False}
        self.trees = {}
        self._save_github()
        (self.root / "autodeploy.env").write_text(f"AUTODEPLOY_GITHUB_TOKEN={TOKEN}\n")
        self._lock = None

    def close(self):
        if self._lock:
            self._lock.close()
        self.temp.cleanup()

    def _save_github(self):
        (self.shims / "github.json").write_text(json.dumps(self.github))

    # --- commits on GitHub -------------------------------------------------

    def commit(self, base=None, changes=None):
        """A commit whose tree is `base`'s (or a minimal fleet) with `changes`,
        a mapping of relative path to content; returns its SHA."""
        files = dict(self.trees[base]) if base else {
            "compose.yaml": "services: {}\n",
            "Dockerfile": "FROM python:3.11-slim\n",
            "scripts/autodeploy.sh": SCRIPT.read_text(),
            "souls/eng.md": "eng soul\n",
            "souls/product.md": "product soul\n",
            "config/eng.yaml": "timezone: Asia/Jerusalem\n",
            "config/product.yaml": "timezone: Asia/Jerusalem\n",
            "docs/RUNBOOK.md": "runbook\n",
            "README.md": "readme\n",
        }
        files.update(changes or {})
        sha = hashlib.sha1(json.dumps(files, sort_keys=True).encode()).hexdigest()
        self.trees[sha] = files
        tarball = self.fixtures / f"{sha}.tar.gz"
        tarball.write_bytes(self._archive(files, f"desmotech-taikan-agents-{sha[:7]}/", "w:gz"))
        self.github["tarballs"][sha] = str(tarball)
        self._save_github()
        return sha

    def shipped_archive(self, sha):
        """The uncompressed, unprefixed tar that `git archive` ships."""
        path = self.fixtures / f"{sha}.tar"
        path.write_bytes(self._archive(self.trees[sha], "", "w"))
        return path

    @staticmethod
    def _archive(files, prefix, mode):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode=mode) as tar:
            for path, text in sorted(files.items()):
                data = text.encode()
                info = tarfile.TarInfo(prefix + path)
                info.size = len(data)
                info.mode = 0o755 if path.endswith(".sh") else 0o644
                tar.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def given_main(self, sha, status="completed", conclusion="success"):
        self.github["main"] = sha
        self.github["runs"][sha] = {"head_sha": sha, "status": status, "conclusion": conclusion}
        self._save_github()

    def given_download_fails(self):
        self.github["fail_tarball"] = True
        self._save_github()

    # --- box state ---------------------------------------------------------

    def given_deployed(self, sha):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["tar", "-xzf", self.github["tarballs"][sha], "-C", str(repo),
                        "--strip-components=1"], check=True)
        self.state_dir.mkdir(mode=0o700, exist_ok=True)
        for name in ("staged-sha", "deployed-sha"):
            (self.state_dir / name).write_text(sha + "\n")

    def given_bot(self, bot, enabled=True, running=True, busy=False, slack=False):
        env = [f"TAIKAN_AGENT_ENABLED={'true' if enabled else 'false'}"]
        if slack:
            env += [f"SLACK_BOT_TOKEN={SLACK_TOKEN}", "SLACK_HOME_CHANNEL=D_OWNER"]
        (self.root / "env" / f"{bot}.env").write_text("\n".join(env) + "\n")
        if running:
            with open(self.shims / "running", "a") as handle:
                handle.write(bot + "\n")
        self.given_busy(bot, busy)

    def given_busy(self, bot, busy):
        hermes = self.root / "data" / bot / ".hermes"
        hermes.mkdir(parents=True, exist_ok=True)
        (hermes / "gateway_state.json").write_text(json.dumps(
            {"gateway_state": "running", "active_agents": 1 if busy else 0}))

    def given_pending_since_minutes_ago(self, minutes):
        since = int((self.state_dir / "pending-since").read_text())
        (self.state_dir / "pending-since").write_text(f"{since - minutes * 60}\n")

    def given_lock_held(self):
        self.state_dir.mkdir(mode=0o700, exist_ok=True)
        self._lock = open(self.state_dir / "lock", "w")
        fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    # --- running -----------------------------------------------------------

    def run(self, *args, stdin=""):
        env = {
            "PATH": f"{self.shims}:{os.environ.get('PATH', os.defpath)}",
            "SHIM_DIR": str(self.shims),
            "AGENTS_ROOT": str(self.root),
            "AUTODEPLOY_SYSTEMD_DIR": str(self.systemd),
            "LANG": "C.UTF-8",
        }
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, input=stdin,
                              capture_output=True, text=True, timeout=60)

    # --- observations ------------------------------------------------------

    def _jsonl(self, name):
        path = self.shims / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def docker_calls(self):
        return [call["args"] for call in self._jsonl("docker.jsonl")]

    def docker_actions(self):
        """compose build/up/stop calls, without read-only `ps` queries."""
        return [call for call in self.docker_calls() if call[:2] != ["compose", "ps"]]

    def docker_shas(self):
        return {call["sha"] for call in self._jsonl("docker.jsonl")}

    def github_calls(self):
        return [call for call in self._jsonl("curl.jsonl") if "api.github.com" in call["url"]]

    def slack_messages(self):
        return [call for call in self._jsonl("curl.jsonl") if "slack.com" in call["url"]]

    def systemctl_calls(self):
        return self._jsonl("systemctl.jsonl")

    def state(self, name):
        path = self.state_dir / name
        return path.read_text().strip() if path.exists() else None

    def repo_file(self, relative):
        return (self.root / "repo" / relative).read_text()

    def leftovers(self):
        return [p.name for p in self.root.iterdir() if p.name in ("repo.new", "repo.old")]

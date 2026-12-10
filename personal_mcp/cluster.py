"""Cluster rules and the client side of the cluster session (see cluster_session.py).

Everything the agent sends is checked here before it reaches the server:
  - read-only commands: only programs on the allow list, optionally piped; no shell features; paths inside the
    remote roots
  - writes (upload, mkdir, submit, cancel) are separate operations with fixed shell snippets; never delete, never
    overwrite; paths are resolved on the server (realpath) and must stay inside the remote roots
"""
from __future__ import annotations

import base64
import json
import posixpath
import re
import secrets
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath


from .paths import PROJECT, load_config, sub

FORBIDDEN_TOKENS = {";", "&", "&&", "||", ">", ">>", "<", "<<", "(", ")", ">&", "<&", "|&", "&>"}
FORBIDDEN_CHARS = re.compile(r"[`$\\\n\r{}]")


class ClusterRefused(PermissionError):
    pass


def config() -> dict:
    return load_config("cluster.yaml")


def default_id(cid: str = "") -> str:
    """The cluster to use: the one named, or else the first one in the person's site.yaml (cluster: clusters:)."""
    if cid:
        return cid
    known = list(config().get("clusters") or {})
    if not known:
        raise ValueError("No cluster is set up yet: the person adds one under cluster: clusters: in their site.yaml "
                         "(template: config/site.example.yaml).")
    return known[0]


def cluster_cfg(cid: str) -> dict:
    c = (config().get("clusters") or {}).get(cid)
    if not c:
        raise ValueError(f"Unknown cluster {cid!r}. Known: {list((config().get('clusters') or {}))}")
    return c


# ------------------------------------------------------------------ path rules
def check_remote_path(p: str, roots: list[str], cwd: str) -> str:
    """Textual check (the server-side realpath check follows for writes). Returns the absolute path."""
    if not p or p.startswith("~") or "\x00" in p:
        raise ClusterRefused(f"Path {p!r} is not allowed (use paths inside {roots}).")
    parts = p.split("/")
    if ".." in parts:
        raise ClusterRefused(f"'..' is not allowed in paths ({p!r}).")
    ap = posixpath.normpath(p if p.startswith("/") else posixpath.join(cwd, p))
    if not any(ap == r or ap.startswith(r.rstrip("/") + "/") for r in roots):
        raise ClusterRefused(f"{ap!r} is outside the allowed remote folders {roots}.")
    return ap


def check_local_path(p: str, roots: list[str]) -> Path:
    lp = Path(p).expanduser().resolve()
    for r in roots:
        try:
            lp.relative_to(Path(r).expanduser().resolve())
            return lp
        except ValueError:
            continue
    raise ClusterRefused(f"{lp} is outside the allowed local folders {roots}.")


# ------------------------------------------------------------------ read-only command rules
def check_read_only(command: str, cfg_all: dict, roots: list[str], cwd: str) -> str:
    """Validate a read-only command line; returns it unchanged if allowed."""
    if FORBIDDEN_CHARS.search(command):
        raise ClusterRefused("Shell features ($, `, \\, braces, line breaks) are not allowed in cluster_run.")
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        toks = list(lex)
    except ValueError as ex:
        raise ClusterRefused(f"Could not parse the command: {ex}")
    if not toks:
        raise ClusterRefused("Empty command.")
    bad = [t for t in toks if t in FORBIDDEN_TOKENS]
    if bad:
        raise ClusterRefused(f"{bad} is not allowed: only plain commands, optionally joined with '|'.")
    allowed = set(cfg_all.get("read_only_commands") or [])
    refused = set(cfg_all.get("refused_options") or [])
    stages, cur = [], []
    for t in toks:
        if t == "|":
            stages.append(cur)
            cur = []
        else:
            cur.append(t)
    stages.append(cur)
    for st in stages:
        if not st:
            raise ClusterRefused("Empty pipeline stage.")
        prog, args = st[0], st[1:]
        if prog not in allowed:
            raise ClusterRefused(f"{prog!r} is not a read-only command here. Allowed: {sorted(allowed)}. "
                                 "Writes use cluster_upload / cluster_mkdir / cluster_submit.")
        for a in args:
            if a in refused or any(a.startswith(r + "=") for r in refused):
                raise ClusterRefused(f"Option {a!r} of {prog} can change or run things; refused.")
        if prog == "scontrol" and (not args or args[0] not in (cfg_all.get("scontrol_allowed") or ["show"])):
            raise ClusterRefused("Only 'scontrol show ...' is allowed.")
        if prog in ("sort", "tree") and any(a == "-o" or a.startswith("-o") or a.startswith("--output") for a in args):
            raise ClusterRefused(f"{prog} -o writes a file; refused.")
        if prog == "uniq" and len([a for a in args if not a.startswith("-")]) > 1:
            raise ClusterRefused("uniq with two file names writes the second one; refused.")
        if prog == "tail" and any(a in ("-f", "-F") or a.startswith("--follow") for a in args):
            raise ClusterRefused("tail -f never ends; use tail -n instead.")
        operands = [a for a in args if not a.startswith("-")]
        if prog == "grep" and operands and not any(a in ("-e", "-f") or a.startswith("--regexp") for a in args):
            operands = operands[1:]          # the first operand of grep is the pattern, not a path
        for a in operands:
            if "/" in a or a.startswith(".") or a.startswith("~"):
                check_remote_path(a, roots, cwd)
    return command


# ------------------------------------------------------------------ saved reports (cluster.yaml 'reports')
def list_reports(cfg_all: dict) -> dict:
    """{name: {about, params: {param: default}}} for the agent to choose from."""
    return {n: {"about": r.get("about", ""),
                "params": {p: (s or {}).get("default") for p, s in (r.get("params") or {}).items()}}
            for n, r in (cfg_all.get("reports") or {}).items()}


def report_script(name: str, params: dict | None, cfg_all: dict, roots: list[str], cwd: str) -> str:
    """The person-written snippet of a saved report, preceded by its parameters as quoted shell variables.
    Each value must fully match the parameter's pattern; 'path' parameters must stay inside the remote roots."""
    reports = cfg_all.get("reports") or {}
    r = reports.get(name)
    if not r:
        raise ClusterRefused(f"No saved report {name!r}. Saved reports: {sorted(reports)}.")
    spec = r.get("params") or {}
    params = {k: str(v) for k, v in (params or {}).items()}
    unknown = sorted(set(params) - set(spec))
    if unknown:
        raise ClusterRefused(f"Report {name!r} has no parameter(s) {unknown}; it takes {sorted(spec)}.")
    lines = []
    for p, s in spec.items():
        s = s or {}
        v = params.get(p, s.get("default"))
        if v is None:
            raise ClusterRefused(f"Report {name!r} needs the parameter {p!r}.")
        v = str(v)
        if len(v) > 200 or not re.fullmatch(s.get("pattern", r"[A-Za-z0-9_.:,-]*"), v):
            raise ClusterRefused(f"{p}={v!r} does not match {s.get('pattern')!r}.")
        if s.get("type") == "path":
            v = check_remote_path(v, roots, cwd)
        lines.append(f"{p}={q(v)}")
    return "\n".join(lines + [f"cd {q(cwd)}", r["script"]])


# ------------------------------------------------------------------ session client
def _state(cid: str) -> dict | None:
    f = sub("state") / f"cluster_{cid}.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _request(cid: str, req: dict, timeout: float) -> dict:
    st = _state(cid)
    if not st:
        raise RuntimeError(f"No open {cid} session. Ask the person to connect (cluster_connect).")
    with socket.create_connection(("127.0.0.1", int(st["port"])), timeout=10) as s:
        s.settimeout(timeout + 15)
        f = s.makefile("rwb")
        f.write((json.dumps({**req, "token": st["token"]}) + "\n").encode("utf-8"))
        f.flush()
        res = json.loads(f.readline().decode("utf-8"))
    if not res.get("ok"):
        raise RuntimeError(res.get("error", "cluster session error"))
    return res


def status(cid: str) -> dict:
    if _drop_stale(cid):
        return {"cluster": cid, "session": "closed (the previous session ended, e.g. the PC restarted)"}
    if not _state(cid):
        return {"cluster": cid, "session": "closed"}
    try:
        r = _request(cid, {"op": "status"}, 10)
        return {"cluster": cid, "session": "open" if r["ready"] else "waiting for the person to log in",
                "idle_s": r["idle_s"], "binary_downloads": bool(r.get("fetch"))}
    except Exception as ex:  # noqa: BLE001
        return {"cluster": cid, "session": f"unreachable ({ex})"}


def _drop_stale(cid: str) -> bool:
    """Remove the state file of a session whose process is gone (e.g. after a restart of the PC): its port refuses
    connections. A session that is alive but slow is never touched."""
    st = _state(cid)
    if not st:
        return False
    try:
        socket.create_connection(("127.0.0.1", int(st["port"])), timeout=5).close()
        return False
    except ConnectionRefusedError:
        (sub("state") / f"cluster_{cid}.json").unlink(missing_ok=True)
        return True
    except (OSError, KeyError, ValueError):
        return False


def launch_session(cid: str) -> str:
    cluster_cfg(cid)
    _drop_stale(cid)
    if _state(cid):
        return status(cid)["session"]
    # python.exe with a hidden console, not pythonw: Bitvise's sexec gives no output under a console-less parent
    py = PROJECT / ".venv" / "Scripts" / "python.exe"
    subprocess.Popen([str(py if py.exists() else sys.executable), "-m", "personal_mcp.cluster_session", cid],
                     cwd=str(PROJECT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,
                     creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    for _ in range(40):
        time.sleep(0.25)
        if _state(cid):
            break
    client = "Bitvise"
    return f"session window opened: the person types the {client} passphrase / Duo answer there"


def close_session(cid: str) -> str:
    if not _state(cid):
        return "no open session"
    _request(cid, {"op": "close"}, 15)
    return "closed"


def can_fetch(cid: str) -> bool:
    """Whether the open session supports binary fetch (sessions started before this feature do not)."""
    try:
        return bool(_request(cid, {"op": "status"}, 10).get("fetch"))
    except Exception:  # noqa: BLE001
        return False


def fetch(cid: str, script: str, local_tmp: str, max_bytes: int, timeout: float) -> dict:
    """Run a fetch_script; the session writes the raw bytes to local_tmp (a new file). -> {bytes, sha256, exit, output}"""
    jid = relay_job(cid)
    return _request(cid, {"op": "fetch", "script": via_relay(script, jid) if jid else script, "path": local_tmp,
                          "max_bytes": max_bytes, "timeout": timeout}, timeout)


def run_script(cid: str, script: str, timeout: float | None = None, direct: bool = False) -> tuple[str, int]:
    """Run a snippet in the session. With a relay job registered (and not `direct`), it runs on the relay's compute
    node instead of the login node."""
    c = cluster_cfg(cid)
    jid = None if direct else relay_job(cid)
    r = _request(cid, {"op": "run", "script": via_relay(script, jid) if jid else script,
                       "timeout": timeout or c.get("command_timeout_s", 120)},
                 timeout or c.get("command_timeout_s", 120))
    return r["output"], r["exit"]


# ------------------------------------------------------------------ relay: commands on a small CPU job
# A login node whose mount of the project storage hangs blocks every command (2026-10-18: login2 hung on
# the project file system while Slurm itself answered). With a relay, the login node only runs Slurm commands (squeue, srun);
# the snippet itself (cd, ls, upload, sbatch, downloads) runs on the relay job's compute node. Same checks, same
# snippets: only the place they run changes. The relay is a person-configured CPU job ('relay' in cluster.yaml).
RELAY_NAME = "pmcp_relay"
RELAY_EXIT = 7        # exit code when the relay job is not running (nothing was run)


def relay_cfg(cid: str) -> dict:
    """The relay settings from cluster.yaml, validated (they end up on an sbatch command line)."""
    rc = cluster_cfg(cid).get("relay")
    if not rc:
        raise ClusterRefused("No relay is configured for this cluster: the person adds a 'relay:' block "
                             "(partition, cpus, mem, time) to config/cluster.yaml.")
    rules = {"partition": r"[a-z0-9_]{1,40}", "cpus": r"[1-4]", "mem": r"[0-9]{1,3}[MG]",
             "time": r"([0-9]-)?[0-9]{1,2}:[0-9]{2}:[0-9]{2}"}
    out = {}
    for k, rx in rules.items():
        v = str(rc.get(k, "")).strip()
        if not re.fullmatch(rx, v):
            raise ClusterRefused(f"relay {k}={v!r} in cluster.yaml does not match {rx!r}.")
        out[k] = v
    return out


def _relay_file(cid: str) -> Path:
    return sub("state") / f"cluster_{cid}_relay.json"


def relay_job(cid: str) -> str | None:
    try:
        jid = str(json.loads(_relay_file(cid).read_text(encoding="utf-8")).get("job_id", ""))
    except Exception:  # noqa: BLE001
        return None
    return jid if re.fullmatch(r"\d+", jid) else None


def set_relay_job(cid: str, job_id: str | None) -> None:
    f = _relay_file(cid)
    if job_id is None:
        f.unlink(missing_ok=True)
        return
    if not re.fullmatch(r"\d+", job_id):
        raise ValueError(f"bad job id {job_id!r}")
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"job_id": job_id, "since": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
    tmp.replace(f)


def relay_start_script(rc: dict) -> str:
    """sbatch from /tmp with no file on the project storage: the login node never touches it."""
    return (f"cd /tmp && sbatch --parsable --job-name={RELAY_NAME} --partition={rc['partition']} "
            f"--nodes=1 --ntasks=1 --cpus-per-task={rc['cpus']} --mem={rc['mem']} --time={rc['time']} "
            "--chdir=/tmp --output=/dev/null --error=/dev/null --wrap='exec sleep infinity'")


def relay_status_script(job_id: str) -> str:
    if not re.fullmatch(r"\d+", job_id):
        raise ClusterRefused("bad relay job id")
    return (f"S=$(squeue -h -j {job_id} -o '%u|%T|%j|%N|%L' 2>/dev/null)\n"
            '[ -n "$S" ] || { echo "GONE"; exit 0; }\n'
            'echo "$S"')


def via_relay(script: str, job_id: str) -> str:
    """Wrap a snippet so it runs on the relay's node (srun --overlap into the running job). The snippet goes over
    stdin into a private temp file there and runs with stdin from /dev/null (as in the session itself)."""
    d = f"__PMCP_RELAY_{secrets.token_hex(8)}__"
    return "\n".join([
        f"__rs=$(squeue -h -j {job_id} -o %T 2>/dev/null)",
        f'[ "$__rs" = RUNNING ] || {{ echo "RELAY: relay job {job_id} is ${{__rs:-gone}}; nothing was run '
        f'(cluster_relay_status / cluster_relay_start)"; exit {RELAY_EXIT}; }}',
        f"srun --jobid={job_id} --overlap --nodes=1 --ntasks=1 --quiet "
        "bash -c 'f=$(mktemp); cat > \"$f\"; bash \"$f\" </dev/null; rc=$?; rm -f \"$f\"; exit $rc' <<'" + d + "'",
        script,
        d,
    ])


# ------------------------------------------------------------------ operations (fixed snippets)
def q(s: str) -> str:
    return shlex.quote(s)


def roots_case(roots: list[str], var: str) -> str:
    """Shell test that $var (already realpath'd) is inside one of the roots."""
    tests = " || ".join(f'[ "${var}" = {q(r)} ] || case "${var}" in {q(r.rstrip("/") + "/")}*) true;; *) false;; esac'
                        for r in roots)
    return f"( {tests} )"


def remote_guard(path: str, roots: list[str], must_exist: bool | None) -> str:
    """Snippet: resolve path on the server and stop unless it is inside the roots (and does/doesn't exist)."""
    s = [f"P=$(realpath -m -- {q(path)})",
         f"if ! {roots_case(roots, 'P')}; then echo 'REFUSED: resolves outside the allowed folders'; exit 3; fi"]
    if must_exist is True:
        s.append('[ -e "$P" ] || { echo "REFUSED: does not exist"; exit 4; }')
    if must_exist is False:
        s.append('[ -e "$P" ] && { echo "REFUSED: already exists (never overwritten)"; exit 5; }')
    return "\n".join(s)


def upload_script(remote: str, data: bytes, roots: list[str]) -> str:
    b64 = base64.encodebytes(data).decode("ascii")
    d = posixpath.dirname(remote)
    return "\n".join([
        remote_guard(d, roots, True),
        remote_guard(remote, roots, False),
        'T="$P.pmcp-part"',
        "base64 -d > \"$T\" <<'__PMCP_B64__'",
        b64.rstrip("\n"),
        "__PMCP_B64__",
        'mv -n -- "$T" "$P" && [ ! -e "$T" ] && echo "uploaded $(stat -c %s "$P") bytes to $P" || '
        '{ rm -f -- "$T"; echo "REFUSED: target appeared meanwhile"; exit 5; }',
    ])


def download_script(remote: str, roots: list[str], max_bytes: int) -> str:
    return "\n".join([
        remote_guard(remote, roots, True),
        '[ -f "$P" ] || { echo "REFUSED: not a regular file"; exit 4; }',
        f'S=$(stat -c %s "$P"); [ "$S" -le {max_bytes} ] || {{ echo "REFUSED: $S bytes is over the download limit"; exit 6; }}',
        'echo "__PMCP_B64_START__"',
        'base64 -w 76 "$P"',
    ])


BIN_HEADER = "__PMCP_BIN__"


def fetch_script(remote: str, roots: list[str], max_bytes: int) -> str:
    """Binary download through the same session: a size header, then the raw bytes (no base64)."""
    return "\n".join([
        remote_guard(remote, roots, True),
        '[ -f "$P" ] || { echo "REFUSED: not a regular file"; exit 4; }',
        f'S=$(stat -c %s "$P"); [ "$S" -le {max_bytes} ] || {{ echo "REFUSED: $S bytes is over the download limit"; exit 6; }}',
        f"printf '{BIN_HEADER} %s\\n' \"$S\"",
        'cat -- "$P"',
    ])


def checksum_script(remote: str, roots: list[str]) -> str:
    return "\n".join([remote_guard(remote, roots, True), 'sha256sum -- "$P" | cut -d " " -f 1'])


def mkdir_script(remote: str, roots: list[str]) -> str:
    return "\n".join([remote_guard(remote, roots, None), 'mkdir -p -- "$P" && echo "ok: $P"'])


def submit_script(remote: str, roots: list[str]) -> str:
    return "\n".join([
        remote_guard(remote, roots, True),
        '[ -f "$P" ] || { echo "REFUSED: not a file"; exit 4; }',
        'cd "$(dirname "$P")" && sbatch --parsable -- "$(basename "$P")"',
    ])


REMOVABLE = re.compile(r"\.(txt|log|ya?ml|sub|py|json)$", re.I)   # logs, settings, scripts; never data or results


def remove_script(paths: list[str], roots: list[str]) -> str:
    """Remove a few regular files (logs, settings, scripts) inside the roots. Data, results and folders are refused."""
    if not paths or len(paths) > 20:
        raise ClusterRefused("Give 1-20 files to remove.")
    for p in paths:
        if not REMOVABLE.search(p):
            raise ClusterRefused(f"{p!r}: only logs, settings and scripts (.txt .log .yaml .sub .py .json) can be removed; "
                                 "data and results never.")
    lines = []
    for p in paths:
        lines += [remote_guard(p, roots, True),
                  '[ -f "$P" ] && [ ! -L "$P" ] || { echo "REFUSED: not a regular file: $P"; exit 4; }']
    lines += [f'rm -f -- {" ".join(q(p) for p in paths)} && echo "removed {len(paths)} file(s)"']
    return "\n".join(lines)


def cancel_script(job_id: str) -> str:
    if not re.fullmatch(r"\d+(_\d+)?", job_id):
        raise ClusterRefused("Give one job id (digits, optionally _arrayindex).")
    return "\n".join([
        f"O=$(squeue -h -j {job_id} -o %u 2>/dev/null)",
        '[ -n "$O" ] || { echo "REFUSED: no such queued/running job"; exit 4; }',
        '[ "$O" = "$(whoami)" ] || { echo "REFUSED: not your job"; exit 5; }',
        f"scancel {job_id} && echo 'cancelled {job_id}'",
    ])

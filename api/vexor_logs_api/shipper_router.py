"""POST /api/v1/logs/deploy-shipper — remote install of vector / fluent-bit.

This re-uses the host_credentials rows already managed by vexor-api (see
``app/routers/credentials_router``). Linux hosts are installed over SSH;
Windows hosts over SMB with the same pusher as the NSClient++ agent
(``app/services/win_push.py``). Both run as streamed jobs so the GUI shows
live progress.
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from app.services import jobs
import tempfile
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

try:
    from app.services.auth import require_admin  # type: ignore
except Exception:
    def require_admin(): return None  # type: ignore

try:
    from app.services.auth import require_viewer  # type: ignore
except Exception:
    def require_viewer(): return None  # type: ignore

try:
    from app.routers.credentials_router import _key_path, _pw_path  # type: ignore
except Exception:
    def _key_path(cid): return None  # type: ignore
    def _pw_path(cid): return None   # type: ignore


log = logging.getLogger("vexor.logs.shipper")
def _db_query_one(sql: str, params: dict):
    import os, pymysql
    from urllib.parse import urlparse
    url = os.environ.get("VEXOR_DB_URL", "")
    if not url:
        # try reading /etc/vexor/db.env
        try:
            for ln in open("/etc/vexor/db.env"):
                if ln.startswith("VEXOR_DB_URL="):
                    url = ln.split("=", 1)[1].strip()
                    break
        except Exception:
            pass
    if not url:
        return None
    u = urlparse(url.replace("mysql+pymysql", "mysql").replace("mysql+asyncmy", "mysql"))
    conn = pymysql.connect(
        host=u.hostname or "127.0.0.1",
        port=u.port or 3306,
        user=u.username or "vexor",
        password=u.password or "",
        database=(u.path or "/vexor").lstrip("/"),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()
    finally:
        conn.close()

router = APIRouter(prefix="/api/v1/logs", tags=["logs-shipper"])

INSTALL_SCRIPT_DIR = Path("/opt/vexor/api/plugins/logs/install-scripts")

_INGEST_ENV = Path("/etc/vexor/logs-ingest.env")


def _ingest_token() -> str:
    """Return the log ingest token (matches the nginx `Bearer <token>` map).

    Shippers must send `Authorization: Bearer <token>` to /api/v1/logs/push or
    nginx returns 401. The token lives in VEXOR_LOGS_INGEST_TOKEN (env) or the
    root:vexor 0640 file /etc/vexor/logs-ingest.env, readable by the api user.
    """
    tok = os.environ.get("VEXOR_LOGS_INGEST_TOKEN", "").strip()
    if tok:
        return tok
    try:
        for ln in _INGEST_ENV.read_text().splitlines():
            ln = ln.strip()
            if ln.startswith("VEXOR_LOGS_INGEST_TOKEN="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


_URL_RE = re.compile(r"^https?://([A-Za-z0-9.\-]+|\[[0-9A-Fa-f:]+\])(:\d{1,5})?(/[A-Za-z0-9._~\-/]*)?$")


class DeployIn(BaseModel):
    host: str
    # "winrm" is kept for older clients and only returns manual instructions.
    transport: Literal["ssh", "smb", "winrm"] = "ssh"
    credentials_id: Optional[int] = None
    username: Optional[str] = None
    port: int = 22
    agent: Literal["vector", "fluentbit"] = "vector"
    vexor_url: Optional[str] = None
    token: str = ""
    # Where the install runs (master | auto | poller:<id>) and where the
    # shipper sends logs (auto | direct | poller). An explicit vexor_url wins
    # over data_path.
    route: str = "auto"
    data_path: str = "auto"

    @field_validator("vexor_url")
    @classmethod
    def _check_url(cls, v: Optional[str]) -> Optional[str]:
        # The URL is embedded in the remote install command line, so only a
        # plain scheme://host[:port][/path] is accepted (no quotes or spaces).
        if v is None or not v.strip():
            return None
        v = v.strip().rstrip("/")
        if not _URL_RE.match(v):
            raise ValueError("vexor_url must look like https://host[:port][/path]")
        return v
    logs: list[str] = Field(default_factory=lambda: ["/var/log"])


@router.get("/deploy-shipper/script", dependencies=[Depends(require_viewer)])
def get_script(agent: str = "vector", target: str = "linux") -> dict:
    """Return the install script contents so the UI can show / download it."""
    if target == "windows":
        candidates = [INSTALL_SCRIPT_DIR / "install-windows-agent.ps1",
                      Path("/opt/vexor/api/plugins/logs/scripts/install-windows-agent.ps1")]
    else:
        candidates = [INSTALL_SCRIPT_DIR / "install-linux-agent.sh",
                      Path("/opt/vexor/api/plugins/logs/scripts/install-linux-agent.sh")]
    for p in candidates:
        if p.exists():
            return {"path": str(p), "content": p.read_text()}
    raise HTTPException(404, "install script not packaged")


def _primary_ip() -> str:
    """Address of the interface used for the default route (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("192.0.2.1", 9))
            return sk.getsockname()[0]
    except OSError:
        return ""


def _public_url() -> str:
    """Where agents should send logs: the configured public URL, else this
    server's IP. The bare hostname is a last resort because managed hosts
    often cannot resolve it."""
    env = os.environ.get("VEXOR_PUBLIC_URL", "").strip()
    if env:
        return env.rstrip("/")
    ip = _primary_ip()
    return f"https://{ip}" if ip else f"https://{socket.gethostname()}"


@router.get("/deploy-shipper/defaults", dependencies=[Depends(require_viewer)])
def deploy_defaults() -> dict:
    """Default Vexor URL that the deploy form pre-fills (operator may change it)."""
    return {
        "vexor_url": _public_url(),
        "source": "configured" if os.environ.get("VEXOR_PUBLIC_URL", "").strip() else "ip",
    }


def _ssh_argv(host: str, port: int, user: str,
              key_path: Optional[str] = None,
              password: Optional[str] = None,
              remote_cmd: str = "") -> tuple[list, Optional[dict]]:
    """Build the ssh/sshpass argv + env (shared by _ssh_run and streamed jobs)."""
    base = ["-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=/var/lib/vexor/known_hosts",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=15",
            "-p", str(port)]
    if key_path:
        args = ["ssh", "-o", "BatchMode=yes", "-i", key_path] + base + [f"{user}@{host}", remote_cmd]
        env = None
    elif password:
        args = ["sshpass", "-e", "ssh",
                "-o", "PreferredAuthentications=password",
                "-o", "PubkeyAuthentication=no",
                "-o", "NumberOfPasswordPrompts=1"] + base + [f"{user}@{host}", remote_cmd]
        env = os.environ.copy()
        env["SSHPASS"] = password
    else:
        args = ["ssh", "-o", "BatchMode=yes"] + base + [f"{user}@{host}", remote_cmd]
        env = None
    return args, env


def _ssh_run(host: str, port: int, user: str,
             key_path: Optional[str] = None,
             password: Optional[str] = None,
             remote_cmd: str = "",
             stdin: Optional[bytes] = None,
             timeout: int = 300) -> tuple[int, str, str]:
    base = ["-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=/var/lib/vexor/known_hosts",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=15",
            "-p", str(port)]
    if key_path:
        args = ["ssh", "-o", "BatchMode=yes", "-i", key_path] + base + [f"{user}@{host}", remote_cmd]
        env = None
    elif password:
        # sshpass: pipes password to ssh; do NOT use BatchMode.
        args = ["sshpass", "-e", "ssh",
                "-o", "PreferredAuthentications=password",
                "-o", "PubkeyAuthentication=no",
                "-o", "NumberOfPasswordPrompts=1"] + base + [f"{user}@{host}", remote_cmd]
        env = os.environ.copy()
        env["SSHPASS"] = password
    else:
        args = ["ssh", "-o", "BatchMode=yes"] + base + [f"{user}@{host}", remote_cmd]
        env = None
    try:
        p = subprocess.run(args, input=stdin, capture_output=True, timeout=timeout, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except FileNotFoundError as e:
        return 127, "", f"binary missing: {e}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"


# ---------------------------------------------------------------------------
# Windows over SMB
#
# The installer and its packages are uploaded from this server, so Windows
# hosts need no internet access, only TCP 445 from Vexor and HTTPS back to it.
# Keep VECTOR_WIN_VERSION and the checksums in sync with $VectorVersion,
# $VectorSha256 and $NssmSha256 in scripts/install-windows-agent.ps1; CI
# compares them.
# ---------------------------------------------------------------------------
VECTOR_WIN_VERSION = "0.63.0"
_VECTOR_WIN_ZIP = f"vector-{VECTOR_WIN_VERSION}-x86_64-pc-windows-msvc.zip"
_WIN_PACKAGES = (
    (
        _VECTOR_WIN_ZIP,
        f"https://github.com/vectordotdev/vector/releases/download/v{VECTOR_WIN_VERSION}/{_VECTOR_WIN_ZIP}",
        "f424d0f40a951020b962e6a401775c16ebef79a97f5516e96d63ab122c8857d4",
    ),
    (
        "nssm-2.24.zip",
        "https://nssm.cc/release/nssm-2.24.zip",
        "727d1e42275c605e0f04aba98095c38a8e1e46def453cdffce42869428aa6743",
    ),
)
_WIN_PKG_CACHE = Path("/var/lib/vexor/windows/logshipper")
_WIN_DEFAULT_LOGS = ["Application", "System", "Security"]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ensure_win_package(name: str, url: str, sha256: str) -> Optional[Path]:
    """Return a cached, checksum-verified package, downloading it once.

    Failure is not fatal: the installer downloads the package itself when it
    is not uploaded, which works for hosts that do have internet access.
    """
    dest = _WIN_PKG_CACHE / name
    if dest.is_file() and _sha256(dest) == sha256:
        return dest
    part = dest.with_name(dest.name + ".part")
    try:
        _WIN_PKG_CACHE.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url, timeout=120) as resp, open(part, "wb") as fh:
            shutil.copyfileobj(resp, fh)
        if _sha256(part) != sha256:
            log.warning("checksum mismatch for %s from %s; not cached", name, url)
            part.unlink(missing_ok=True)
            return None
        os.replace(part, dest)
        return dest
    except Exception as exc:  # noqa: BLE001 - offline server, proxy, read-only fs
        log.warning("could not cache %s (%s); the host will download it", name, exc)
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _windows_logs(logs: list[str]) -> list[str]:
    """Event channels / file globs for Windows.

    The form defaults to /var/log, which means nothing on Windows; fall back to
    the standard event logs. ';' separates entries in the deploy environment.
    """
    out = [s.strip() for s in logs if s and s.strip() and not s.strip().startswith("/")]
    bad = [s for s in out if any(c in s for c in ';"\r\n')]
    if bad:
        raise HTTPException(400, f"invalid log source: {bad[0]!r}")
    return out or list(_WIN_DEFAULT_LOGS)


async def _route(body: DeployIn, targets: list[str], master_url: str, need: str = "") -> dict:
    """Poller to run on + URL the shipper sends to (see app.services.poller_relay)."""
    try:
        from app.database import async_session  # type: ignore
        from app.services import poller_relay as pr  # type: ignore
    except Exception:  # pragma: no cover - only without vexor-api
        return {"poller": None, "poller_id": None, "url": body.vexor_url or master_url,
                "route": "master"}
    async with async_session() as db:
        poller = await pr.resolve_route(db, targets, body.route, need=need or pr.FEATURE_RELAY)
        url, _ = await pr.data_url(db, targets, master_url.rstrip("/"), poller, body.data_path)
    return {
        "poller": poller,
        "poller_id": poller["id"] if poller else None,
        "url": (body.vexor_url or url).rstrip("/"),
        "route": f"poller:{poller['id']}" if poller else "master",
    }


async def _record(kind: str, body: DeployIn, rp: dict, job_id: str) -> None:
    try:
        from app.database import async_session  # type: ignore
        from app.services import poller_relay as pr  # type: ignore
    except Exception:  # pragma: no cover
        return
    params = body.model_dump(
        include={"transport", "credentials_id", "username", "port", "agent", "logs"}
    )
    async with async_session() as db:
        await pr.record(db, kind, [body.host], params, route=rp["route"], data=rp["url"],
                        poller=rp["poller"], job_id=job_id)


async def _deploy_smb(body: DeployIn, request: Request) -> dict:
    """Install Vector on a Windows host the same way the NSClient++ agent is pushed."""
    try:
        from app.routers.nrpe_bootstrap_router import _vexor_base_url  # type: ignore
        from app.routers.windows_agent_router import (  # type: ignore
            _SAFE_TARGET,
            _sweep_stale_push_temps,
            _win_push_script,
        )
        from app.services.crypto import decrypt  # type: ignore
    except Exception as exc:  # pragma: no cover - only without vexor-api
        raise HTTPException(500, f"Windows push is not available on this server: {exc}")

    if body.agent != "vector":
        raise HTTPException(400, "Only Vector is supported on Windows.")
    token = (body.token or "").strip() or _ingest_token()
    if not token:
        raise HTTPException(
            400, "No ingest token yet. Generate one first, otherwise the shipper cannot send logs."
        )

    target = body.host
    cred_id = body.credentials_id
    row = await asyncio.to_thread(
        _db_query_one, "SELECT address, credential_id FROM hosts WHERE name=%(n)s", {"n": body.host}
    )
    if row:
        target = row.get("address") or target
        cred_id = cred_id or row.get("credential_id")
    if not _SAFE_TARGET.match(target or ""):
        raise HTTPException(400, f"invalid target: {target!r}")
    if not cred_id:
        raise HTTPException(400, "Choose a Windows admin credential.")
    cred = await asyncio.to_thread(
        _db_query_one, "SELECT * FROM host_credentials WHERE id=%(i)s", {"i": cred_id}
    )
    if not cred:
        raise HTTPException(404, "credential not found")
    password = decrypt(cred.get("password_enc")) if cred.get("password_enc") else ""
    username = (cred.get("username") or "").strip()
    if not password or not username:
        raise HTTPException(400, "The credential needs a username and password for SMB push.")
    if not _win_push_script().is_file():
        raise HTTPException(500, "win_push.py not installed on this server")

    try:
        script = get_script("vector", "windows")["path"]
    except HTTPException:
        raise HTTPException(500, "install-windows-agent.ps1 not packaged")
    files = [{"local": script, "remote": "install-windows-agent.ps1"}]
    for name, url, sha in _WIN_PACKAGES:
        cached = await asyncio.to_thread(_ensure_win_package, name, url, sha)
        if cached:
            files.append({"local": str(cached), "remote": name})

    rp = await _route(
        body, [body.host],
        os.environ.get("VEXOR_PUBLIC_URL") or _vexor_base_url(request), need="deploy-smb",
    )
    cfg = {
        "targets": [target],
        "username": username,
        "domain": (cred.get("domain") or "").strip(),
        "concurrency": 1,
        "timeout": 900,
        "remote_subdir": "vexor-logs-" + secrets.token_hex(8),
        "entry": "install-windows-agent.ps1",
        "files": files,
        "env": {
            "VEXOR_URL": rp["url"],
            "VEXOR_LOG_TOKEN": token,
            "VEXOR_LOG_SOURCES": ";".join(_windows_logs(body.logs)),
            "VEXOR_LOG_HOST": body.host,
        },
    }
    _sweep_stale_push_temps()
    # The vexor-winpush- prefix lets the sweep remove it if the job never ends.
    fd, cfg_path = tempfile.mkstemp(prefix="vexor-winpush-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    job_id = jobs.start_local(
        [(f"Installing log shipper on {target}",
          [sys.executable, str(_win_push_script()), cfg_path])],
        env={**os.environ, "VEXOR_SMB_PASSWORD": password},
        cleanup_paths=[cfg_path],
        poller_id=rp["poller_id"],
    )
    await _record("logs-smb", body, rp, job_id)
    return {"ok": True, "job_id": job_id, "host": target, "user": username, "agent": "vector",
            "route": rp["route"], "vexor_url": rp["url"]}


@router.post("/deploy-shipper")
async def deploy(body: DeployIn, request: Request, _=Depends(require_admin)) -> dict:
    _decrypted_key_path = None
    if body.transport == "smb":
        return await _deploy_smb(body, request)
    if body.transport == "winrm":
        target = "windows"
        url = body.vexor_url or _public_url()
        try:
            content = get_script("vector", "windows")["content"]
        except HTTPException:
            content = ""
        return {
            "ok": False,
            "stage": "manual-required",
            "message": (
                "WinRM transport not yet implemented server-side. "
                "Run the following PowerShell on the Windows host:"
            ),
            "command": (
                f'curl.exe -k -o "$env:TEMP\\vexor-vector.ps1" '
                f"{url}/api/v1/logs/install-scripts/install-windows-agent.ps1; "
                f'powershell -ExecutionPolicy Bypass -File "$env:TEMP\\vexor-vector.ps1" '
                f'-VexorUrl {url} -Token "{body.token or _ingest_token() or "<TOKEN>"}" '
                f"-Agent {body.agent}"
            ),
            "script_preview": content[:2000],
        }
    # SSH path -----------------------------------------------------------
    user = body.username or "root"
    key: Optional[str] = None
    password: Optional[str] = None
    target_host = body.host

    # Look up host in hosts table to translate name -> address
    try:
        row = _db_query_one(
            "SELECT address, credential_id FROM hosts WHERE name=%(n)s",
            {"n": body.host},
        )
        if row:
            if row.get("address"):
                target_host = row["address"]
            if not body.credentials_id and row.get("credential_id"):
                body.credentials_id = row["credential_id"]
    except Exception as e:
        log.warning("host lookup failed: %s", e)

    # Look up credential username/password/key
    if body.credentials_id:
        try:
            cred = _db_query_one(
                "SELECT username, password_enc, private_key_enc "
                "FROM host_credentials WHERE id=%(i)s",
                {"i": body.credentials_id},
            )
            if cred:
                if cred.get("username") and not body.username:
                    user = cred["username"]
                try:
                    from app.services.crypto import decrypt  # type: ignore
                    pw = decrypt(cred.get("password_enc")) if cred.get("password_enc") else None
                    pk = decrypt(cred.get("private_key_enc")) if cred.get("private_key_enc") else None
                except Exception:
                    pw, pk = None, None
                if not pw:
                    pp = _pw_path(body.credentials_id)
                    if pp and Path(pp).exists():
                        pw = Path(pp).read_text().strip()
                if not pk:
                    kp = _key_path(body.credentials_id)
                    if kp and Path(kp).exists():
                        key = kp
                else:
                    import tempfile
                    tf = tempfile.NamedTemporaryFile(delete=False, mode="w", suffix=".key")
                    try:
                        tf.write(pk); tf.close()
                        os.chmod(tf.name, 0o600)
                    except Exception:
                        try: os.unlink(tf.name)
                        except Exception: pass
                        raise
                    key = tf.name
                    _decrypted_key_path = key  # cleaned up in finally below
                if pw and not key:
                    password = pw
        except Exception as e:
            log.warning("credential lookup failed: %s", e)

    if not key and not password:
        if _decrypted_key_path:
            try: os.unlink(_decrypted_key_path)
            except Exception: pass
        raise HTTPException(400, "no SSH credential available (need key or password)")

    # ---- key is now on disk; wrap remaining work in try/finally to ensure cleanup
    try:
        try:
            scr = get_script("vector", "linux")["content"]
        except HTTPException:
            raise HTTPException(500, "install-linux-agent.sh not packaged")
        token = (body.token or "").strip() or _ingest_token()
        if not token:
            raise HTTPException(
                400, "No ingest token yet. Generate one first, otherwise the shipper cannot send logs.")
        rp = await _route(body, [body.host], _public_url())
        url = rp["url"]
        args = [f"--vexor-url {shlex.quote(url)}",
            f"--token {shlex.quote(token)}",
            f"--agent {shlex.quote(body.agent)}",
            f"--host-name {shlex.quote(body.host)}"]
        for l in body.logs:
            args.append(f"--log {shlex.quote(l)}")
        # If using password auth user is non-root, prefix sudo with -S to read pw from stdin
        if password and user != "root":
            remote = f"sudo -S bash -s -- {" ".join(args)}"
            stdin_payload = (password + "\n").encode() + scr.encode("utf-8")
        else:
            remote = f"sudo bash -s -- {" ".join(args)}" if user != "root" else f"bash -s -- {" ".join(args)}"
            stdin_payload = scr.encode("utf-8")

        # Run the install as a streamed background job so the UI shows live
        # progress instead of an endless spinner. Ownership of the temp key is
        # handed to the job (cleaned up when it finishes).
        args, env = _ssh_argv(target_host, body.port, user,
                              key_path=key, password=password, remote_cmd=remote)
        cleanup = [_decrypted_key_path] if _decrypted_key_path else None
        job_id = jobs.start_local(
            [(f"Installing log shipper on {target_host}", args)],
            env=env, stdin=stdin_payload, cleanup_paths=cleanup,
            poller_id=rp["poller_id"],
        )
        _decrypted_key_path = None  # ownership transferred to the streamed job
        await _record("logs-ssh", body, rp, job_id)
        return {
            "ok": True,
            "job_id": job_id,
            "host": target_host,
            "user": user,
            "agent": body.agent,
            "route": rp["route"],
            "vexor_url": url,
        }
    finally:
        if _decrypted_key_path:
            try: os.unlink(_decrypted_key_path)
            except Exception: pass


async def _redeploy_logs(db, request, principal, target, params, route, data_path):
    body = DeployIn(host=target, route=route, data_path=data_path, token=_ingest_token(), **params)
    return (await deploy(body, request))["job_id"]


try:
    from app.services import poller_relay as _pr  # type: ignore

    _pr.register_redeployer("logs-ssh", _redeploy_logs)
    _pr.register_redeployer("logs-smb", _redeploy_logs)
except Exception:  # pragma: no cover - only without vexor-api
    pass

from fastapi.responses import PlainTextResponse, Response


@router.get("/ingest-token", dependencies=[Depends(require_admin)])
def get_ingest_token() -> dict:
    """Admin-only: reveal the current log ingest token so it can be shown in the
    GUI and injected into shipper install commands. Shippers authenticate to
    /api/v1/logs/push with `Authorization: Bearer <token>`."""
    tok = _ingest_token()
    return {"configured": bool(tok), "token": tok, "scheme": "Bearer"}


class RotateIn(BaseModel):
    ensure: bool = False


@router.get("/ingest-token/consumers", dependencies=[Depends(require_admin)])
def ingest_token_consumers(days: int = 7) -> dict:
    """Admin-only: hosts that recently shipped logs.

    Vexor keeps no registry of deployed shippers, so instead of guessing we
    report what actually reached the log store. Rotating the token stops every
    one of these from shipping until it is reconfigured with the new token.
    """
    days = max(1, min(int(days), 90))
    try:
        from . import _client

        rows = _client.query(
            f"_time:{days}d | stats by (host) count() as events, max(_time) as last_seen",
            limit=500,
        )
    except Exception as exc:
        # Never block the rotation UI just because the log store is unhappy.
        log.warning("could not list ingest consumers: %s", exc)
        return {"hosts": [], "days": days, "available": False}

    hosts = []
    for row in rows:
        name = str(row.get("host") or "").strip()
        if not name:
            # Rows without a host label come from local pipelines, not shippers.
            continue
        try:
            events = int(row.get("events") or 0)
        except (TypeError, ValueError):
            events = 0
        hosts.append({"host": name, "events": events, "last_seen": row.get("last_seen")})

    hosts.sort(key=lambda h: h["events"], reverse=True)
    return {"hosts": hosts, "days": days, "available": True}


@router.post("/ingest-token/rotate", dependencies=[Depends(require_admin)])
def rotate_ingest_token(body: Optional[RotateIn] = None) -> dict:
    """Admin-only: generate a new ingest token, or provision the first one.

    vexor-api runs as ``vexor`` with NoNewPrivileges and therefore cannot write
    /etc/nginx or reload nginx. The privileged work is handed to vexor-jobd
    (root), which writes both files atomically and rolls back if nginx rejects
    the result. With ``ensure`` an existing token is left untouched.
    """
    ensure = bool(body.ensure) if body else False
    if not ensure and not _ingest_token():
        # Nothing to invalidate yet -- this is a first provision, not a rotation.
        ensure = True

    try:
        if not os.path.isdir(jobs.QUEUE_DIR):
            raise RuntimeError("job queue directory is missing")
        job_id = jobs.submit("ingest-token-rotate", {"ensure": ensure})
    except Exception as exc:
        log.warning("could not submit ingest-token-rotate job: %s", exc)
        raise HTTPException(
            503,
            "The background job service is unavailable, so the token was not "
            "changed. Check that vexor-jobd is running.",
        )

    deadline = time.time() + 60.0
    grace = time.time() + 6.0
    state = None
    while time.time() < deadline:
        status = jobs.read_status(job_id)
        state = status.get("state") if status else None
        if state in ("ok", "failed"):
            break
        if state == "queued" and time.time() > grace:
            # jobd is not consuming the queue; nothing has been changed.
            raise HTTPException(
                503,
                "vexor-jobd is not processing jobs, so the token was not changed.",
            )
        time.sleep(0.5)

    if state != "ok":
        raise HTTPException(
            500,
            "The token could not be updated. nginx was left on its previous "
            "configuration; see the vexor-jobd log for details.",
        )

    tok = _ingest_token()
    return {
        "configured": bool(tok),
        "token": tok,
        "scheme": "Bearer",
        "rotated": not ensure,
    }

_ALLOWED_SCRIPTS = {
    "install-linux-agent.sh":              ("text/x-shellscript", "linux"),
    "install-linux-agent-interactive.sh":  ("text/x-shellscript", "linux"),
    "install-windows-agent.ps1":           ("text/x-powershell",  "windows"),
    "install-windows-agent-interactive.ps1": ("text/x-powershell","windows"),
}

@router.get("/install-scripts", dependencies=[Depends(require_viewer)])
def list_install_scripts() -> dict:
    out = []
    for name, (ctype, os_) in _ALLOWED_SCRIPTS.items():
        p = INSTALL_SCRIPT_DIR / name
        out.append({
            "name": name, "os": os_, "content_type": ctype,
            "available": p.exists(),
            "size": p.stat().st_size if p.exists() else 0,
            "interactive": "interactive" in name,
            "url": f"/api/v1/logs/install-scripts/{name}",
        })
    return {"scripts": out}

@router.get("/install-scripts/{name}")
def serve_install_script(name: str):
    meta = _ALLOWED_SCRIPTS.get(name)
    if not meta:
        raise HTTPException(404, "unknown install script")
    p = INSTALL_SCRIPT_DIR / name
    if not p.exists():
        raise HTTPException(404, "install script not packaged")
    return Response(
        content=p.read_bytes(),
        media_type=meta[0],
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


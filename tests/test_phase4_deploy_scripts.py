import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "backup_vps.sh"
DEPLOY_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "deploy_vps.sh"
REMOTE_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "akp_remote_deploy.sh"
CADDY_SNIPPET = REPO_ROOT / "deploy" / "caddy" / "Caddyfile.option-a.snippet"
RUNBOOK = REPO_ROOT / "docs" / "DEPLOYMENT_RUNBOOK.md"
ROLLBACK_DOC = REPO_ROOT / "docs" / "ROLLBACK.md"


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
        # Container inspect must not dump raw Env secrets
        assert ".Config.Env" not in text

    def test_deploy_script_safety_properties(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text
        assert "--no-deps" in text
        assert "-H @-" in text
        assert "X-API-Token: %s" in text
        assert "curl -H \"X-API-Token:" not in text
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
        env_file.write_text("LIVE_TRADING_ENABLED=false\n", encoding="utf-8")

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
        env_file.write_text(f"LIVE_TRADING_ENABLED=false\nPUSHKAR_API_TOKEN={short_val}\n", encoding="utf-8")
        res2 = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res2.returncode != 0
        assert "shorter than 32" in (res2.stdout + res2.stderr)
        assert short_val not in (res2.stdout + res2.stderr)

    def test_deploy_script_preflight_blocks_live_trading_enabled(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services:\n  app:\n    image: example\n", encoding="utf-8")
        env_file = tmp_path / ".env"
        dummy_tok = "b" * 40
        env_file.write_text(f"LIVE_TRADING_ENABLED=true\nPUSHKAR_API_TOKEN={dummy_tok}\n", encoding="utf-8")

        env = os.environ.copy()
        env.update({
            "DEPLOY_DIR": str(tmp_path),
            "COMPOSE_FILE": str(compose),
            "ENV_FILE": str(env_file),
        })
        res = subprocess.run(["bash", str(DEPLOY_SCRIPT)], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        assert "LIVE_TRADING_ENABLED must be false" in (res.stdout + res.stderr)
        assert dummy_tok not in (res.stdout + res.stderr)

    def test_caddy_option_a_snippet_and_docs_match_vps_topology(self):
        caddy = CADDY_SNIPPET.read_text(encoding="utf-8")
        assert "basic_auth" in caddy
        assert "header_up X-API-Token {$PUSHKAR_API_TOKEN}" in caddy
        assert "/api/health" in caddy
        assert "cryptoarb2-app-1:8888" in caddy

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
            "439638b",
            "21ddbb5",
        ]:
            assert expected in runbook, f"Missing {expected} in DEPLOYMENT_RUNBOOK.md"

        for expected in ["srv2268139", "cryptoarb2_app_data", "/docker/backups/cryptoarb2", "21ddbb5", "basic_auth"]:
            assert expected in rollback, f"Missing {expected} in ROLLBACK.md"

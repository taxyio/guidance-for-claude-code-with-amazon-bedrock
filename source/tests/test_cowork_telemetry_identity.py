# ABOUTME: Tests the Claude Desktop otlpHeadersHelper (per-user identity on Desktop telemetry).
# ABOUTME: Regression: Desktop sent only X-Cowork-Token, so its usage could not be attributed to users.

"""Claude Desktop telemetry had no user identity: the MDM profile only set static
otlpHeaders (X-Cowork-Token), so the collector could not add user.email and the
CloudWatch / Grafana dashboards showed macOS account names (or nothing per user)."""

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from claude_code_with_bedrock.cli.commands.package import PackageCommand
from claude_code_with_bedrock.cli.utils import cowork_3p
from claude_code_with_bedrock.cli.utils.cowork_3p import (
    COWORK_OTEL_HEADERS_HELPER_PLACEHOLDER,
    add_monitoring_config,
    build_mdm_config,
    generate_mobileconfig,
    generate_reg_file,
)
from claude_code_with_bedrock.cli.utils.cowork_telemetry import bash_block, helper_enabled, posix_script, windows_block
from claude_code_with_bedrock.config import Profile

REPO = Path(__file__).resolve().parents[2]
TOKEN = "cowork-token_123"


def _profile(**kw) -> Profile:
    base = {
        "name": "prof-1",
        "provider_domain": "example.okta.com",
        "client_id": "c",
        "credential_storage": "session",
        "aws_region": "eu-central-1",
        "identity_pool_name": "pool",
        "monitoring_enabled": True,
        "monitoring_mode": "central",
        "cowork_service_token": TOKEN,
        "otel_collector_endpoint": "http://collector.example:80",
    }
    base.update(kw)
    return Profile(**base)


def _mdm(profile, monkeypatch) -> dict:
    monkeypatch.setattr(cowork_3p, "get_stack_outputs", lambda *a, **k: {})
    cfg = build_mdm_config(bedrock_region="eu-central-1", model_aliases=["sonnet"])
    add_monitoring_config(cfg, profile, Console(file=open(os.devnull, "w")))
    return cfg


class TestMdm:
    def test_oidc_central_sets_helper_and_keeps_static_headers(self, monkeypatch):
        cfg = _mdm(_profile(), monkeypatch)
        assert cfg["otlpHeadersHelper"] == COWORK_OTEL_HEADERS_HELPER_PLACEHOLDER
        assert json.loads(cfg["otlpHeaders"]) == {"X-Cowork-Token": TOKEN}  # older Desktop versions

    @pytest.mark.parametrize("kw", [{"auth_type": "idc"}, {"auth_type": "none"}, {"monitoring_mode": "sidecar"}])
    def test_not_set_without_oidc_central(self, monkeypatch, kw):
        assert "otlpHeadersHelper" not in _mdm(_profile(**kw), monkeypatch)

    def test_resolved_per_os(self, monkeypatch, tmp_path):
        cfg = _mdm(_profile(), monkeypatch)
        mc = plistlib.loads(generate_mobileconfig(tmp_path, cfg).read_bytes())
        payload = next(c for c in mc["PayloadContent"] if c["PayloadType"] == "com.anthropic.claudefordesktop")
        assert payload["otlpHeadersHelper"] == "__CCWB_HOME__/claude-code-with-bedrock/cowork-otel-headers"
        raw = generate_reg_file(tmp_path, cfg).read_bytes()
        reg = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8")
        assert "cowork-otel-headers.cmd" in reg and COWORK_OTEL_HEADERS_HELPER_PLACEHOLDER not in reg


class TestInstallers:
    def test_enabled_only_for_oidc_central_monitoring(self):
        assert helper_enabled(_profile())
        assert not helper_enabled(_profile(monitoring_enabled=False))
        assert not helper_enabled(_profile(auth_type="idc"))
        assert not helper_enabled(_profile(name="bad name; rm -rf /"))  # spliced into scripts

    def test_installers_write_the_helper(self, tmp_path):
        (tmp_path / "sh").mkdir()
        (tmp_path / "bat").mkdir()
        sh = PackageCommand()._create_installer(tmp_path / "sh", _profile(), [("macos", Path("/tmp/x"))]).read_text()
        assert 'CCWB_OTEL_HDRS="$ACTUAL_HOME/claude-code-with-bedrock/cowork-otel-headers"' in sh
        bat = PackageCommand()._create_windows_installer(tmp_path / "bat", _profile()).read_text()
        assert "telemetry identity" in bat
        assert max(len(line) for line in bat.splitlines()) <= 8191

    def test_no_helper_without_monitoring(self, tmp_path):
        assert bash_block(_profile(monitoring_enabled=False)) == ""
        assert windows_block(_profile(monitoring_enabled=False)) == ""


FAKE_OTEL_HELPER = """#!/bin/sh
[ "$1" = "--profile" ] && [ "$2" = "prof-1" ] || exit 2
printf '%s' '{"authorization":"Bearer secret-id-token","x-user-email":"alice@example.com","x-user-id":"u-1","x-department":"eng"}'
"""


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("plutil"), reason="Claude Desktop helper uses macOS plutil"
)
class TestPosixScript:
    def _run(self, tmp_path, otel_helper):
        home = tmp_path / "home"
        (home / "claude-code-with-bedrock").mkdir(parents=True)
        if otel_helper:
            h = home / "claude-code-with-bedrock" / "otel-helper"
            h.write_text(otel_helper)
            h.chmod(0o755)
        script = tmp_path / "cowork-otel-headers"
        script.write_text(posix_script(_profile()))
        script.chmod(0o755)
        r = subprocess.run(
            [str(script)],
            env={**os.environ, "HOME": str(home), "TMPDIR": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stderr
        assert not list(tmp_path.glob("ccwb-otel.*"))  # temp file cleaned up
        return json.loads(r.stdout)

    def test_identity_headers_without_the_token(self, tmp_path):
        out = self._run(tmp_path, FAKE_OTEL_HELPER)
        assert out == {
            "x-user-email": "alice@example.com",
            "x-user-id": "u-1",
            "x-department": "eng",
            "X-Cowork-Token": TOKEN,
        }

    def test_falls_back_to_collector_token(self, tmp_path):
        assert self._run(tmp_path, None) == {"X-Cowork-Token": TOKEN}

    def test_falls_back_when_otel_helper_has_no_identity(self, tmp_path):
        assert self._run(tmp_path, "#!/bin/sh\necho '{}'\n") == {"X-Cowork-Token": TOKEN}


@pytest.mark.skipif(not shutil.which("pkgbuild") or not shutil.which("plutil"), reason="needs macOS pkgbuild/plutil")
def test_jamf_profile_points_helper_at_shim(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "claude-settings").mkdir(parents=True)
    generate_mobileconfig(dist, _mdm(_profile(), monkeypatch))
    for f in ("install.sh", "config.json", "cowork-credential-helper.sh", "credential-process-macos-arm64"):
        (dist / f).write_text("x")
    (dist / "claude-settings" / "settings.json").write_text("{}")
    r = subprocess.run(
        [str(REPO / "scripts/jamf/build-jamf-pkg.sh"), str(dist), "--version", "1.0.0"], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stdout + r.stderr
    mc = plistlib.loads((dist / "jamf" / "cowork-3p-jamf.mobileconfig").read_bytes())
    payload = next(c for c in mc["PayloadContent"] if c["PayloadType"] == "com.anthropic.claudefordesktop")
    assert payload["otlpHeadersHelper"] == "/usr/local/taxyio-ccwb/shims/cowork-otel-headers"
    shim = dist / "jamf" / "root" / "usr/local/taxyio-ccwb/shims/cowork-otel-headers"
    assert os.access(shim, os.X_OK) and "$HOME/claude-code-with-bedrock/cowork-otel-headers" in shim.read_text()

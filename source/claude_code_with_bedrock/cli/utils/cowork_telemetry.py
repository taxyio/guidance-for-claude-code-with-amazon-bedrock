# ABOUTME: Claude Desktop (Cowork) telemetry identity: the otlpHeadersHelper script installed next to otel-helper.
# ABOUTME: Prints otel-helper's x-user-* headers (minus authorization) plus X-Cowork-Token so the collector can attribute usage.

"""Per-user identity on Claude Desktop telemetry.

Without a helper, Claude Desktop sends its OTLP logs and metrics with only the
static ``otlpHeaders`` (``X-Cowork-Token``), so the collector cannot add
``user.email`` and Desktop usage is attributed to the macOS account name. The
``otlpHeadersHelper`` MDM key makes Desktop run a script for its OTLP headers;
ours prints the same identity headers Claude Code gets from ``otel-helper``
(``x-user-email``, ``x-user-id``, ``x-department``, ...), which the collector
maps to ``user.email`` / ``user_email``.

The script drops ``authorization`` (the Entra id_token): attribution only needs
the identity headers, and the collector endpoint may be plain http. It always
includes ``X-Cowork-Token`` (Desktop may replace rather than merge the static
headers) and falls back to the token alone if otel-helper fails, so telemetry
keeps flowing.

macOS uses ``plutil`` (always present, unlike python3); Windows uses PowerShell.
"""

from __future__ import annotations

import json
import re

from claude_code_with_bedrock.cli.utils.coexistence import encode_powershell
from claude_code_with_bedrock.cli.utils.cowork_3p import COWORK_OTEL_HEADERS_HELPER_NAME

_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")


def helper_enabled(profile) -> bool:
    """True when Desktop telemetry goes to the central collector with OIDC identity."""
    return (
        bool(getattr(profile, "monitoring_enabled", False))
        and getattr(profile, "monitoring_mode", "central") != "sidecar"
        and getattr(profile, "cowork_3p_enabled", True)
        and getattr(profile, "effective_auth_type", getattr(profile, "auth_type", "oidc")) == "oidc"
        and bool(_SAFE.match(str(getattr(profile, "name", "") or "")))
    )


def _token(profile) -> str:
    token = str(getattr(profile, "cowork_service_token", "") or "")
    return token if _SAFE.match(token) else ""


def posix_script(profile) -> str:
    token = _token(profile)
    add_token = f"    plutil -replace X-Cowork-Token -string '{token}' \"$T\" >/dev/null 2>&1\n" if token else ""
    fallback = json.dumps({"X-Cowork-Token": token}, separators=(",", ":")) if token else "{}"
    # plutil reads/writes JSON, but `plutil -lint` rejects JSON and a bare `{}` is parsed as
    # an OpenStep plist, so: validate by extracting x-user-email, and print the fallback directly.
    return f"""#!/bin/sh
# Claude Desktop otlpHeadersHelper (ccwb profile '{profile.name}'): prints the signed-in
# user's identity headers from otel-helper plus the Cowork collector token, as JSON.
# 'authorization' (the Entra token) is dropped: attribution only needs the x-user-* headers.
T=$(mktemp "${{TMPDIR:-/tmp}}/ccwb-otel.XXXXXX") || exit 1
trap 'rm -f "$T"' EXIT INT TERM
if "$HOME/claude-code-with-bedrock/otel-helper" --profile '{profile.name}' > "$T" 2>/dev/null \\
        && plutil -extract x-user-email raw "$T" >/dev/null 2>&1; then
    plutil -remove authorization "$T" >/dev/null 2>&1
{add_token}    plutil -convert json -o - "$T"
else
    printf '%s\\n' '{fallback}'
fi
"""


def powershell_script(profile) -> str:
    token = _token(profile)
    add_token = f"$h['X-Cowork-Token'] = '{token}'\n" if token else ""
    return f"""# Claude Desktop otlpHeadersHelper (ccwb profile '{profile.name}'): identity headers from
# otel-helper (without 'authorization') plus the Cowork collector token, as JSON.
$ErrorActionPreference = 'SilentlyContinue'
$h = [ordered]@{{}}
try {{
    $raw = & (Join-Path $env:USERPROFILE 'claude-code-with-bedrock\\otel-helper.exe') --profile '{profile.name}' 2>$null
    if ($raw) {{
        $o = ($raw -join '') | ConvertFrom-Json
        foreach ($p in $o.PSObject.Properties) {{ if ($p.Name -ne 'authorization') {{ $h[$p.Name] = $p.Value }} }}
    }}
}} catch {{ }}
{add_token}$h | ConvertTo-Json -Compress
"""


def bash_block(profile) -> str:
    """install.sh snippet writing ~/claude-code-with-bedrock/cowork-otel-headers."""
    if not helper_enabled(profile):
        return ""
    return (
        f"""
# Claude Desktop telemetry identity (otlpHeadersHelper): user headers from otel-helper.
echo
echo "Installing Claude Desktop telemetry helper..."
CCWB_OTEL_HDRS="$ACTUAL_HOME/claude-code-with-bedrock/{COWORK_OTEL_HEADERS_HELPER_NAME}"
rm -f "$CCWB_OTEL_HDRS"
cat > "$CCWB_OTEL_HDRS" <<'CCWB_OTEL_HDRS_EOF'
"""
        + posix_script(profile)
        + """CCWB_OTEL_HDRS_EOF
chmod 755 "$CCWB_OTEL_HDRS"
if [ -n "$SUDO_USER" ]; then chown "$ACTUAL_USER" "$CCWB_OTEL_HDRS"; fi
echo "OK Claude Desktop telemetry helper installed: $CCWB_OTEL_HDRS"
"""
    )


def windows_block(profile) -> str:
    """install.bat snippet writing cowork-otel-headers.ps1 and its .cmd wrapper."""
    if not helper_enabled(profile):
        return ""
    ps1 = powershell_script(profile)
    writer = f"""$d = Join-Path $env:USERPROFILE 'claude-code-with-bedrock'
New-Item -ItemType Directory -Force -Path $d | Out-Null
Set-Content -Encoding UTF8 -Path (Join-Path $d '{COWORK_OTEL_HEADERS_HELPER_NAME}.ps1') -Value @'
{ps1}'@
Set-Content -Encoding ASCII -Path (Join-Path $d '{COWORK_OTEL_HEADERS_HELPER_NAME}.cmd') -Value '@powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0{COWORK_OTEL_HEADERS_HELPER_NAME}.ps1"'
Write-Host 'OK Claude Desktop telemetry helper installed'
"""
    return f"""
REM Claude Desktop telemetry identity [otlpHeadersHelper]: user headers from otel-helper.
powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand {encode_powershell(writer)}
"""

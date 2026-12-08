"""Small Windows LAN agent. Runs under Task Scheduler as LocalSystem."""
import ctypes
import json
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / 'agent_config.json'
STATE_PATH = BASE_DIR / 'agent_token.json'
INTERVAL_SECONDS = 15


def read_json(path, fallback=None):
    try:
        with path.open('r', encoding='utf-8-sig') as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return fallback if fallback is not None else {}


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def post(url, payload, header_name, header_value, tls_context):
    body = json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(url, data=body, method='POST', headers={
        'Content-Type': 'application/json', header_name: header_value,
    })
    with urllib.request.urlopen(request, timeout=8, context=tls_context) as response:
        return json.loads(response.read().decode('utf-8') or '{}')


def make_tls_context(config):
    ca_path = config.get('ca_file')
    if not ca_path or not Path(ca_path).is_file():
        raise RuntimeError('Configured LAN server CA certificate is missing.')
    return ssl.create_default_context(cafile=ca_path)


def get_mac_address():
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
        "(Get-NetAdapter | Where-Object Status -eq 'Up' | Sort-Object LinkSpeed -Descending | Select-Object -First 1 -ExpandProperty MacAddress)"],
        capture_output=True, text=True, timeout=8, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    mac = re.sub(r'[^0-9A-Fa-f]', '', result.stdout.strip()).upper()
    if not re.fullmatch(r'[0-9A-F]{12}', mac):
        raise RuntimeError('Could not read the active network adapter MAC address.')
    return ':'.join(mac[i:i + 2] for i in range(0, 12, 2))


def enroll(config, tls_context):
    base_url = config['server_url'].rstrip('/')
    response = post(base_url + '/api/agent/register-lan', {
        'pc_name': config['pc_name'], 'mac_address': get_mac_address(),
    }, 'X-Enrollment-Key', config['enrollment_key'], tls_context)
    if not response.get('ok') or not response.get('agent_token'):
        raise RuntimeError(response.get('error', 'Enrollment failed.'))
    write_json(STATE_PATH, {'agent_token': response['agent_token']})
    config.pop('enrollment_key', None)
    write_json(CONFIG_PATH, config)
    return response['agent_token']


def collect_windows_errors():
    script = r"""$ErrorActionPreference = 'SilentlyContinue'
$since = (Get-Date).AddDays(-7)
$items = Get-WinEvent -FilterHashtable @{LogName=@('System','Application'); Level=@(1,2); StartTime=$since} -MaxEvents 100
$items | ForEach-Object {
  [pscustomobject]@{
    date_time = $_.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss zzz')
    level = if ($_.Level -eq 1) { 'Critical' } else { 'Error' }
    log = $_.LogName
    source = $_.ProviderName
    event_id = $_.Id
    message = (($_.Message -replace '\s+', ' ').Trim())
  }
} | ConvertTo-Json -Depth 3 -Compress
"""
    try:
        result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
            capture_output=True, text=True, timeout=25, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        output = result.stdout.strip()
        events = json.loads(output) if output else []
        if isinstance(events, dict):
            events = [events]
        return events[:100]
    except Exception:
        return []


def lock_active_session():
    try:
        wts = ctypes.WinDLL('wtsapi32', use_last_error=True)
        session_id = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
        if session_id == 0xFFFFFFFF:
            return False, 'No active console session.'
        if not wts.WTSDisconnectSession(None, session_id, False):
            return False, f'Could not lock active session (Windows error {ctypes.get_last_error()}).'
        return True, 'Active Windows session locked.'
    except Exception as error:
        return False, str(error)


def run_command(name):
    if name == 'lock':
        return lock_active_session(), {}
    if name == 'restart':
        subprocess.Popen(['shutdown.exe', '/r', '/t', '0', '/f'], creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return (True, 'Restart requested.'), {}
    if name == 'shutdown':
        subprocess.Popen(['shutdown.exe', '/s', '/t', '0', '/f'], creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return (True, 'Shutdown requested.'), {}
    if name == 'collect_errors':
        return (True, 'Windows System and Application error events collected.'), {'error_logs': collect_windows_errors()}
    return (False, 'Unsupported command.'), {}


def agent_loop():
    config = read_json(CONFIG_PATH)
    if not str(config.get('server_url', '')).startswith('https://'):
        raise RuntimeError('server_url must use HTTPS.')
    if not config.get('pc_name'):
        raise RuntimeError('pc_name is not configured.')
    tls_context = make_tls_context(config)
    token_state = read_json(STATE_PATH)
    token = token_state.get('agent_token')
    base_url = config['server_url'].rstrip('/')
    while True:
        try:
            if not token:
                token = enroll(config, tls_context)
            response = post(base_url + '/api/agent/pull-command', {'pc_name': config['pc_name']}, 'X-Agent-Token', token, tls_context)
            if response.get('no_command') or not response.get('command'):
                time.sleep(INTERVAL_SECONDS)
                continue
            ok, message, diagnostics = True, 'ok', {}
            try:
                (ok, message), diagnostics = run_command(response['command'])
            except Exception as error:
                ok, message = False, str(error)
            post(base_url + '/api/agent/ack-command', {
                'command_id': response['command_id'], 'ok': ok, 'message': message, 'diagnostics': diagnostics,
            }, 'X-Agent-Token', token, tls_context)
            time.sleep(INTERVAL_SECONDS)
        except urllib.error.HTTPError as error:
            time.sleep(INTERVAL_SECONDS)
        except Exception:
            time.sleep(INTERVAL_SECONDS)


if __name__ == '__main__':
    agent_loop()

"""配信確認scriptは合成credentialとfake curlで全routeを確認する。"""

import json
import os
import pty
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("origin", "extra_route", "stall"),
    [
        ("https://synthetic.invalid", False, ""),
        ("https://synthetic.invalid:8443", True, ""),
        ("https://[::1]:8443", False, ""),
        ("https://synthetic.invalid", False, "/api/dashboard"),
        ("https://synthetic.invalid", False, "/"),
    ],
)
def test_deployment_verifier_uses_the_route_contract_from_any_directory(
    tmp_path, extra_route, origin, stall
):
    root = tmp_path / "web"
    scripts = root / "edge/scripts"
    scripts.mkdir(parents=True)
    script = scripts / "verify-deployment.sh"
    shutil.copy2(ROOT / "web/edge/scripts/verify-deployment.sh", script)
    contracts = root / "contracts"
    contracts.mkdir()
    contract = json.loads((ROOT / "web/contracts/routes.json").read_text())
    if extra_route:
        contract["routes"]["/api/synthetic-added-view"] = "views/synthetic.json"
    (contracts / "routes.json").write_text(json.dumps(contract))
    routes = [*contract["computed"], *contract["routes"]]
    # Exercise an independent view before its first publication, too.
    unpublished = "/api/opportunities/us"
    binary = tmp_path / "bin"
    binary.mkdir()
    curl = binary / "curl"
    curl.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
args = sys.argv[1:]
assert args[0] == '--disable'
assert '--max-time' in args and 0 < int(args[args.index('--max-time') + 1]) <= 60
url = urlsplit(args[-1])
header = sys.stdin.read() if '--header' in args else ''
if url.scheme == 'http':
    status = 308
elif header != 'Authorization: Bearer synthetic-valid\\n':
    status = 401
else:
    status = 200 if url.path in json.loads(os.environ['VERIFIED_ROUTES']) else 404
if status != 401 and url.path == os.environ['SIMULATED_STALL']:
    status = 0
if '--dump-header' in args:
    Path(args[args.index('--dump-header') + 1]).write_text(
        'Cache-Control: no-store\\nStrict-Transport-Security: max-age=31536000\\n'
    )
with open(os.environ['VERIFY_LOG'], 'a') as log:
    log.write(json.dumps([url.path, status]) + '\\n')
print(status or '000', end='')
sys.exit(0 if status else 28)
""",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    log = tmp_path / "requests.jsonl"
    master, slave = pty.openpty()
    try:
        os.write(master, b"synthetic-valid\n")
        result = subprocess.run(
            [str(script)],
            cwd=tmp_path,
            stdin=slave,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={
                **os.environ,
                "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
                "WORKER_BASE_URL": origin,
                "VERIFIED_ROUTES": json.dumps([route for route in routes if route != unpublished]),
                "VERIFY_LOG": str(log),
                "SIMULATED_STALL": stall,
            },
        )
    finally:
        os.close(master)
        os.close(slave)
    requests = [json.loads(line) for line in log.read_text().splitlines()]
    assert "synthetic-valid" not in result.stdout + result.stderr
    if stall:
        assert result.returncode == 28
        assert requests[-1] == [stall, 0]
        assert "HTTP transfer failed (curl 28); no HTTP status verified" in result.stderr
        assert "verified " not in result.stdout
        return
    assert result.returncode == 0, result.stderr
    for route in routes:
        expected = 404 if route == unpublished else 200
        assert [status for path, status in requests if path == route] == [401, 401, expected]
    # Every current surface is covered; retired private data is probed without replaying old URLs.
    assert [status for path, status in requests if path == "/api/investment-proposals"] == [
        401,
        401,
        404,
    ]
    assert [status for path, status in requests if path == "/api/lake/current"] == [404]
    assert len(requests) == 3 * len(routes) + 5
    assert ["/", 308] in requests


@pytest.mark.parametrize(
    "origin",
    [
        "http://synthetic.invalid",
        "https://",
        "https://synthetic.invalid/",
        "https://synthetic.invalid/api",
        "https://synthetic-user@synthetic.invalid",
        "https://synthetic-user:synthetic-userinfo@synthetic.invalid",
        "https://synthetic.invalid?",
        "https://synthetic.invalid?synthetic=query",
        "https://synthetic.invalid#",
        "https://synthetic.invalid#synthetic-fragment",
        " https://synthetic.invalid",
        "https://synthetic.invalid ",
        "https://synthetic.invalid\t",
        "https://synthetic.invalid\n",
    ],
)
def test_deployment_verifier_rejects_non_origin_before_password_or_request(tmp_path, origin):
    binary = tmp_path / "bin"
    binary.mkdir()
    log = tmp_path / "unexpected-request"
    curl = binary / "curl"
    curl.write_text('#!/usr/bin/env bash\nprintf called > "$VERIFY_LOG"\nexit 99\n')
    curl.chmod(0o755)
    result = subprocess.run(
        [str(ROOT / "web/edge/scripts/verify-deployment.sh")],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={
            **os.environ,
            "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
            "WORKER_BASE_URL": origin,
            "VERIFY_LOG": str(log),
        },
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("WORKER_BASE_URL must be an HTTPS origin")
    assert "VIEW_PASSWORD" not in result.stderr
    assert "synthetic" not in result.stderr
    assert not log.exists()

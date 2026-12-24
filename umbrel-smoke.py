"""Disposable GitHub-hosted CI only. No raw container ports, host mounts or real credentials."""
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

# getumbrel/umbrel releases/2.1.1-manifest.txt, Docker-Image. Never boot an unpinned OS.
IMAGE = "ghcr.io/getumbrel/umbrelos@sha256:c517d38ca41b1b6e54248091f4817008039ae3ecd736eafc4198e2dca1808b91"
STORE = "/home/umbrel/umbrel/app-stores/getumbrel-umbrel-apps-github-53f74447"
NAME = "umbqa-" + uuid.uuid4().hex
VOLUME = NAME + "-data"
APP = "https://127.0.0.1:8836"
DASH = "https://127.0.0.1:18443"
VERSION = "1.23.0"
STEP = "checking the disposable runner"
LAST = ""


class Failure(Exception):
    """Fixed diagnostic codes only. No server error pages, CLI output or Playwright logs."""


def check(ok, code):
    if not ok:
        raise Failure(code)


def stage(label):
    global STEP
    STEP = label
    print(label, flush=True)


def retry(seconds, fn):
    global LAST
    end = time.monotonic() + seconds
    LAST = ""
    while time.monotonic() < end:
        try:
            result = fn()
            if result:
                LAST = ""
                return result
        except Exception as exc:
            LAST = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        time.sleep(3)
    raise Failure("timeout " + LAST)


def docker(*args, timeout=60):
    # Capturing both streams matters: Umbrel CLI output can contain private app credentials.
    result = subprocess.run(
        ["docker", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout
    )
    if result.returncode:
        # Only disclose executable names from the test, never CLI arguments or output.
        cmd = args[2] if args[0] == "exec" else args[0]
        code = next((x for x in ("permission denied", "not found", "no such file",
                                "already exists", "read-only", "timed out", "connection refused")
                     if x in (result.stdout+result.stderr).decode(errors="replace").lower()), "")
        raise Failure(f"{cmd} exit {result.returncode} {code}")
    return result.stdout.decode().strip()


def inside(*args, timeout=60):
    return docker("exec", NAME, *args, timeout=timeout)


def cli(method, app=True, timeout=90):
    values = ["--appId", "mashina"] if app else []
    # The Node CLI calls process.exit immediately after logging its JSON.
    # A pipe can truncate large registries. A file on the OS's private tmpfs
    # makes stdout synchronous and is removed before this invocation exits.
    raw = inside("sh", "-ec", """
        umask 077
        out=$(mktemp /tmp/mashina-qa.XXXXXXXX)
        trap 'rm -f -- "$out"' EXIT
        umbreld client "$@" > "$out"
        cat "$out"
    """, "qa", method, *values, timeout=timeout)
    if raw in ("", "undefined"):
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise Failure(f"{method} incomplete JSON at {error.pos} of {len(raw)}") from None


def boot():
    stage("Pulling the public amd64 umbrelOS 2.1.1 image by its release digest")
    docker("pull", "--quiet", IMAGE, timeout=600)
    stage("Starting isolated systemd and nested Docker on the disposable VM")
    docker("volume", "create", VOLUME)
    # Keep inbound services local to this runner. No host network, host Docker socket,
    # SSH, host directory, device pass-through flags or runner environment injection.
    docker(
        "run", "--detach", "--name", NAME, "--hostname", "umbrel",
        "--privileged", "--cgroupns=private", "--env", "container=docker",
        "--network", "bridge", "-p", "127.0.0.1:18443:443", "-p", "127.0.0.1:8836:8836",
        "--tmpfs", "/run", "--tmpfs", "/tmp:mode=1777",
        "--mount", f"type=volume,source={VOLUME},target=/data", IMAGE, "/sbin/init",
    )
    retry(200, lambda: inside("systemctl", "is-active", "docker", timeout=10) == "active")
    retry(100, lambda: inside("docker", "info", "--format", "{{.ServerVersion}}", timeout=10))
    retry(180, lambda: inside("systemctl", "is-active", "umbrel", timeout=10) == "active")


def synchronize():
    stage("Synchronizing the reviewed package into Umbrel's disposable official store")
    retry(240, lambda: inside("test", "-d", STORE + "/.git") == "")
    target = STORE + "/mashina"
    retry(35, lambda: any(repo["apps"] for repo in cli("appStore.registry.query", app=False)))
    stage("Creating a new app directory as the Umbrel store owner")
    inside("test", "!", "-e", target)
    docker("exec", "--user", "1000:1000", NAME, "mkdir", "-p", target + "/data/garage")
    stage("Installing the two public YAML files inside the test OS")
    for name in ("umbrel-app.yml", "docker-compose.yml"):
        source = Path("mashina") / name
        check(source.is_file() and not source.is_symlink(), "invalid-package-source")
        destination = target + "/" + name
        result = subprocess.run(["docker", "exec", "-i", "--user", "1000:1000", NAME, "tee", destination],
                                input=source.read_bytes(), capture_output=True, timeout=30)
        check(result.returncode == 0 and result.stdout == source.read_bytes(), "copy-failed")
    stage("Verifying MASHINA in Umbrel's app registry")
    def find_app():
        registry = cli("appStore.registry.query", app=False)
        return [a for repo in registry for a in repo["apps"] if a["id"] == "mashina"]
    match = retry(45, find_app)
    check(len(match) == 1 and match[0]["version"] == VERSION, "registry-mismatch")
    check(match[0]["requiresHttps"] and match[0]["compatible"], "manifest-incompatible")


def trpc(context, name, data=None):
    url = DASH + "/trpc/user." + name
    kwargs = {"timeout": 30000, "max_redirects": 0}
    if data is None:
        res = context.request.get(url, **kwargs)
    else:
        res = context.request.post(url, data=data, headers={"Origin": DASH}, **kwargs)
    check(res.ok, f"umbreld-http-{res.status}")
    return res.json()["result"]["data"]


def wait_ready():
    retry(320, lambda: cli("apps.state.query")["state"] == "ready")


def server_epoch():
    container = inside(
        "docker", "ps", "-q", "--filter", "label=com.docker.compose.project=mashina",
        "--filter", "label=com.docker.compose.service=server",
    )
    check(re.fullmatch("[a-f0-9]{12,64}", container), "no-running-mashina-service")
    return inside("docker", "inspect", "-f", "{{.State.StartedAt}}", container)


def inspect_app():
    apps = cli("apps.list.query", app=False)
    item = next(a for a in apps if a["id"] == "mashina")
    check(item["version"] == VERSION and item["port"] == 8836, "installed-app-mismatch")
    check(item["requiresHttps"], "missing-https-declaration")
    credentials = item["credentials"]
    check(credentials["defaultUsername"] == "admin", "unexpected-username")
    password = credentials["defaultPassword"]
    check(isinstance(password, str) and 12 <= len(password) <= 256, "invalid-initial-credential")
    return password


def open_session(browser, owner):
    context = browser.new_context(ignore_https_errors=True, service_workers="block")
    # Keep the browser and the synthetic passwords on this VM.
    def local_only(route):
        url = urlsplit(route.request.url)
        if url.hostname == "127.0.0.1" and url.scheme == "https" and url.port in (8836, 18443):
            return route.continue_()
        return route.abort()
    context.route("**/*", local_only)
    retry(80, lambda: bool(trpc(context, "login", {"password": owner})))
    return context


def check_gateway(context):
    for url in (APP, APP.replace("https:", "http:")):
        def gated():
            reply = context.request.get(url + "/", timeout=5000, max_redirects=0)
            return reply.status in (301, 302, 303, 307, 308) and "/app-auth?" in reply.headers.get("location", "")
        retry(60, gated)


def api(context, path, body=None, csrf=None, expect=200):
    url = APP + "/api/v1/" + path
    headers = {"Origin": APP}
    if csrf:
        headers["X-CSRF-Token"] = csrf
    if body is None:
        res = context.request.get(url, headers=headers, max_redirects=0, timeout=12000)
    else:
        res = context.request.post(url, data=body, headers=headers, max_redirects=0, timeout=12000)
    check(res.status == expect, f"app-{path}-http-{res.status}")
    return res.json()


def browser_login(context, password):
    retry(80, lambda: api(context, "health")["version"] == VERSION)
    check(api(context, "setup")["required"] is False, "owner-not-initialized")
    page = context.new_page()
    page.goto(APP, wait_until="domcontentloaded")
    page.locator('input[name="username"]').fill("admin")
    page.locator('input[name="password"]').fill(password)
    with page.expect_response(lambda r: r.url == APP + "/api/v1/login" and r.request.method == "POST") as login:
        page.locator('form button[type="submit"]').click()
    check(login.value.ok, f"browser-login-http-{login.value.status}")
    session = api(context, "session")
    check(session["username"] == "admin" and session["is_admin"] and not session["demo"], "wrong-owner")
    cookies = context.cookies([APP])
    check(any(c["name"] == "__Host-mashina" and c["secure"] and c["httpOnly"] for c in cookies), "session-cookie")
    return page, session


def exercise(browser):
    stage("Initializing only the new local umbrelOS account")
    owner = secrets.token_urlsafe(32)
    provisioning = browser.new_context(ignore_https_errors=True)
    retry(200, lambda: trpc(provisioning, "exists") is False)
    trpc(provisioning, "register", {"name": "Garage QA", "password": owner, "language": "en"})
    retry(90, lambda: trpc(provisioning, "exists") is True)
    provisioning.close()
    synchronize()
    stage("Installing MASHINA 1.23.0 through umbreld and waiting for ready")
    cli("apps.install.mutate", timeout=380)
    wait_ready()
    initial = inspect_app()
    before = server_epoch()
    stage("Checking app_proxy authentication on HTTP and HTTPS before login")
    guest = browser.new_context(ignore_https_errors=True)
    check_gateway(guest)
    guest.close()
    stage("Logging in via Umbrel HTTPS and the actual MASHINA browser form")
    context = open_session(browser, owner)
    page, session = browser_login(context, initial)
    stage("Creating one vehicle and changing the initial MASHINA password through the secure gateway")
    car = {
        "entity": "vehicle", "action": "create", "id": str(uuid.uuid4()),
        "operation_id": str(uuid.uuid4()), "data": {"name": "Umbrel test car"},
    }
    api(context, "mutate", car, session["csrf"])
    changed = secrets.token_urlsafe(32)
    api(context, "password", {"current_password": initial, "password": changed}, session["csrf"])
    context.close()

    stage("Restarting from Umbrel and verifying a new service start")
    cli("apps.restart.mutate", timeout=240)
    wait_ready()
    retry(100, lambda: server_epoch() != before)
    stage("Reopening in a fresh browser, checking the changed password and persisted vehicle")
    fresh = open_session(browser, owner)
    retry(80, lambda: api(fresh, "health")["version"] == VERSION)
    api(fresh, "login", {"username": "admin", "password": initial}, expect=401)
    page, current = browser_login(fresh, changed)
    check(session["id"] == current["id"], "account-id-changed")
    cars = api(fresh, "state")["vehicles"]
    check(len(cars) == 1 and cars[0]["id"] == car["id"], "missing-original-car")
    api(fresh, "mutate", car, current["csrf"])
    check(len(api(fresh, "state")["vehicles"]) == 1, "duplicate-car")
    page.get_by_text("Umbrel test car", exact=False).first.wait_for(timeout=20000)
    fresh.close()

    stage("Inspecting settled app logs locally without printing them")
    logs = cli("apps.logs.query")
    check(bool(logs), "empty-app-logs")
    check(all(value not in logs for value in (owner, initial, changed)), "credential-in-logs")
    check(not re.search(r"traceback \(most recent call last\)|\b(?:ERROR|FATAL|CRITICAL)\b", logs), "app-error-in-logs")
    print("PASS: umbrelOS 2.1.1 amd64, app_proxy on 8836, browser login, password rotation, restart, persistence and replay.")


def report_state():
    # Report only fixed service identifiers and allowlisted status values on failure.
    for service in ("docker", "umbrel", "network-online.target", "local-fs.target"):
        try:
            state = inside("systemctl", "show", service, "--property=ActiveState", "--value", timeout=8)
            if state in ("active", "inactive", "failed", "activating", "deactivating"):
                print(service, state)
        except Exception:
            pass
    try:
        state = cli("apps.state.query", timeout=15)["state"]
        if state in ("ready", "not-installed", "starting", "running", "stopped", "installing", "unknown"):
            print("mashina", state)
    except Exception:
        pass


def main():
    allowed = {
        "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_REPOSITORY": "kosavan/umbrel-apps",
        "GITHUB_REF": "refs/heads/check/mashina-1.23.0", "GITHUB_EVENT_NAME": "push",
    }
    if any(os.getenv(key) != value for key, value in allowed.items()) or platform.machine() != "x86_64":
        sys.exit("Refusing to run outside the isolated amd64 GitHub QA branch")
    if os.getenv("DOCKER_HOST") or os.getenv("DOCKER_CONTEXT") or docker("context", "show") != "default":
        sys.exit("Refusing a non-default Docker daemon")
    chrome = shutil.which("google-chrome")
    if not chrome:
        sys.exit("Chrome is required on the test runner")
    try:
        boot()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome, headless=True)
            try:
                exercise(browser)
            finally:
                browser.close()
    except Exception as error:
        print("FAILED:", STEP, str(error) if isinstance(error, Failure) else type(error).__name__)
        report_state()
        return 1
    finally:
        for arguments in (("rm", "-f", NAME), ("volume", "rm", VOLUME)):
            try:
                docker(*arguments)
            except Exception:
                print("Disposable runner teardown will finish cleanup")
    return 0


if __name__ == "__main__":
    sys.exit(main())

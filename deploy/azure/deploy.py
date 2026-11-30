#!/usr/bin/env python3
"""Package and deploy the opt-in Azure demo. No cloud changes without confirmation."""

import argparse
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SECRETS = []


def cli_path(path):
    executable = shutil.which("az") or ""
    if os.name != "nt" and executable.startswith("/mnt/"):
        return subprocess.check_output(["wslpath", "-w", str(Path(path).resolve())], text=True).strip()
    return str(Path(path).resolve())


def az(*args):
    result = subprocess.run(["az", *args, "--only-show-errors"], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True)
    if result.returncode:
        message = result.stderr.strip() or f"Azure CLI exited with code {result.returncode}"
        for secret in SECRETS:
            message = message.replace(secret, "[redacted]")
        raise RuntimeError(message)
    return json.loads(result.stdout) if result.stdout.strip() else None


def package(path):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        sources = list((ROOT / "recorder").glob("*.py")) + list((ROOT / "recorder").glob("requirements*.txt"))
        sources += [source for source in (ROOT / "web/public").iterdir()
                    if source.suffix in {".html", ".js", ".json", ".css", ".svg", ".png", ".ico", ".webmanifest"}]
        for source in sorted(sources):
            if source.is_file() and not source.name.startswith("."):
                archive.write(source, source.relative_to(ROOT).as_posix())
        for filename in ("web/stations.json", "VERSION"):
            archive.write(ROOT / filename, filename)
        for filename in ("function_app.py", "host.json"):
            archive.write(HERE / filename, filename)
        archive.writestr("requirements.txt", (HERE / "requirements.txt").read_text().replace(
            "../../recorder/", "recorder/"))


def verify_web(url, user, password, timeout=180):
    import base64
    header = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    expected_page = (ROOT / "web/public/index.html").read_bytes()
    deadline = time.monotonic() + timeout
    problem = "Functions have not started"
    while time.monotonic() < deadline:
        try:
            request = urllib.request.Request(url + "/api/config", headers={"Authorization": header})
            with urllib.request.urlopen(request, timeout=20) as result:
                config = json.load(result)
            if not isinstance(config, dict) or not {"shows", "episodes", "timers"} <= config.keys():
                raise ValueError("Unexpected configuration response")
            request = urllib.request.Request(url + "/", headers={"Authorization": header})
            with urllib.request.urlopen(request, timeout=20) as result:
                if result.read() != expected_page:
                    raise ValueError("The recorder UI is not being served at the root URL")
            try:
                urllib.request.urlopen(url + "/", timeout=20).close()
            except urllib.error.HTTPError as error:
                if error.code == 401:
                    return
                raise
            raise ValueError("The root URL is not password-protected")
        except urllib.error.HTTPError as error:
            problem = f"HTTP {error.code}"
        except (urllib.error.URLError, ValueError) as error:
            problem = str(error)
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"Package uploaded, but the private web UI did not become ready: {problem}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource-group", default="rg-raadio-demo")
    parser.add_argument("--location", default="northeurope")
    parser.add_argument("--image", help="Public image reference built with deploy/azure/Dockerfile")
    parser.add_argument("--user", default="raadio")
    parser.add_argument("--confirm-subscription", help="Explicit subscription name for non-interactive deployment")
    parser.add_argument("--password-stdin", action="store_true", help="Read the web password from standard input")
    parser.add_argument("--allow-weak-demo-password", action="store_true",
                        help="Allow a short password for a temporary demo only (unsafe on a public endpoint)")
    parser.add_argument("--package-only", type=Path, help="Create a source ZIP without accessing Azure")
    args = parser.parse_args()
    if args.package_only:
        package(args.package_only)
        print(f"Function source package: {args.package_only}")
        return
    if not args.image:
        parser.error("--image is required for deployment")
    account = az("account", "show", "-o", "json")
    print(f"Subscription: {account['name']} ({account['id']})")
    print(f"Resource group: {args.resource_group}; region: {args.location}; image: {args.image}")
    print("Creates billable resources. Demo estimate: EUR 1-3/month for ~4 recording hours/day,")
    print("provided the subscription's free allowances are unused. This is not a spending cap.")
    confirmation = args.confirm_subscription
    if confirmation is None:
        confirmation = input("Type the subscription name to confirm deployment: ").strip()
    if confirmation != account["name"]:
        raise SystemExit("Deployment cancelled; no resources created.")
    password = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else getpass.getpass(
        "Private demo password (at least 16 characters): ")
    if len(password) < (4 if args.allow_weak_demo_password else 16):
        raise SystemExit("Password is too short; no resources created.")
    if not args.password_stdin and getpass.getpass("Repeat password: ") != password:
        raise SystemExit("Passwords differ; no resources created.")
    if args.allow_weak_demo_password:
        print("WARNING: weak-password demo mode; change the password or remove the demo after testing.")
    SECRETS.append(password)
    subscription = account["id"]
    with tempfile.TemporaryDirectory(prefix="raadio-deploy-") as temp:
        temp = Path(temp)
        parameters = temp / "parameters.json"
        parameters.write_text(json.dumps({
            "jobImage": {"value": args.image},
            "webUser": {"value": args.user},
            "webPassword": {"value": password},
        }))
        parameters.chmod(0o600)
        az("bicep", "build", "--file", cli_path(HERE / "main.bicep"),
           "--outfile", cli_path(temp / "main.json"))
        for provider in ("Microsoft.App", "Microsoft.Web", "Microsoft.Storage", "Microsoft.ManagedIdentity"):
            az("provider", "register", "--namespace", provider, "--wait", "--subscription", subscription)
        az("group", "create", "--name", args.resource_group, "--location", args.location,
           "--subscription", subscription, "-o", "none")
        deployment = az(
            "deployment", "group", "create", "--resource-group", args.resource_group,
            "--subscription", subscription, "--name", "raadio-demo",
            "--template-file", cli_path(temp / "main.json"),
            "--parameters", "@" + cli_path(parameters), "-o", "json",
        )
        outputs = deployment["properties"]["outputs"]
        archive = temp / "functions.zip"
        package(archive)
        az("functionapp", "deployment", "source", "config-zip",
           "--resource-group", args.resource_group, "--subscription", subscription,
           "--name", outputs["functionName"]["value"], "--src", cli_path(archive),
           "--build-remote", "true", "--timeout", "900", "-o", "none")
        print("Checking the deployed UI and authentication...", flush=True)
        verify_web(outputs["webUrl"]["value"], args.user, password)
        print("Demo URL:", outputs["webUrl"]["value"])
        print("User:", args.user)
        print("The first schedule refresh can take a few minutes. Verify login and make a short test recording.")
        print(f"Cleanup: delete only the dedicated resource group {args.resource_group!r} in Azure Portal.")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit(str(error)) from error

"""Optional Azure Functions entry point; the existing web UI keeps the same API."""

import base64
import binascii
import hmac
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

import azure.functions as func

sys.path.insert(0, str(Path(__file__).resolve().parent / "recorder"))

from azure_runtime import Dispatcher, JobStarter, azure_env, station_schedule
from azure_storage import StorageBusy
from storage import make_storage
from webserver import (
    KEY_RE, LIVE_STALE_S, PUBLIC_DIR, STATIONS_FILE, TYPES, build_feed,
    normalize_config, normalize_err_schedule, parse_ts, show_slug, tallinn_day,
)

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)
STATIONS = {station["id"]: station for station in json.loads(STATIONS_FILE.read_text(encoding="utf-8"))}
COMMON_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                  "X-Content-Type-Options": "nosniff"}


class InvalidRequest(Exception):
    pass


@lru_cache(maxsize=1)
def get_store():
    return make_storage(azure_env())


def response(body="", status=200, content_type="text/plain; charset=utf-8", headers=None, head=False):
    headers = {**COMMON_HEADERS, "Content-Type": content_type, **(headers or {})}
    if head:
        headers["Content-Length"] = str(len(body.encode() if isinstance(body, str) else body))
    return func.HttpResponse(
        body=b"" if head else body, status_code=status,
        headers=headers,
    )


def json_response(data, status=200):
    return response(json.dumps(data, ensure_ascii=False), status, "application/json; charset=utf-8")


def authorized(header):
    if not header.startswith("Basic "):
        return False
    try:
        user, separator, password = base64.b64decode(header[6:], validate=True).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return False
    return bool(separator) and (
        hmac.compare_digest(user.encode(), os.environ.get("AUTH_USER", "").encode())
        & hmac.compare_digest(password.encode(), os.environ.get("AUTH_PASS", "").encode())
    )


def request_json(request, limit=1_000_000):
    body = request.get_body()
    if len(body) > limit:
        raise OverflowError("Request body is too large")
    try:
        result = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError) as error:
        raise InvalidRequest("Invalid JSON") from error
    if not isinstance(result, dict):
        raise InvalidRequest("JSON object required")
    return result


def normalize(normalizer, *args):
    try:
        return normalizer(*args)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise InvalidRequest("Invalid configuration") from error


def recordings(store, include_live=True):
    done = [meta for key, _ in store.list("rec/")
            if key.endswith(".json") and (meta := store.get_json(key))]
    items = list(done)
    if include_live:
        names = {meta["key"][4:] for meta in done}
        now = datetime.now(timezone.utc)
        for key, _ in store.list("live/"):
            if not key.endswith(".json"):
                continue
            meta = store.get_json(key)
            if (meta and meta.get("updated") and meta["key"][5:] not in names
                    and (now - parse_ts(meta["updated"])).total_seconds() < LIVE_STALE_S):
                items.append(meta)
    items.sort(key=lambda meta: meta["start"])
    items.sort(key=lambda meta: tallinn_day(meta["start"]), reverse=True)
    locked = set((store.get_json("locked.json", {}) or {}).get("keys", []))
    for meta in items:
        meta["locked"] = meta["key"] in locked
    return items


def set_locked(store, key, enabled):
    keys = set((store.get_json("locked.json", {}) or {}).get("keys", []))
    if enabled:
        keys.add(key)
    else:
        keys.discard(key)
    store.put_json("locked.json", {"keys": sorted(keys)})


def audio(store, key, request):
    if not KEY_RE.fullmatch(key) or not store.exists(key):
        return response("Not found", 404)
    filename = request.params.get("dl")
    if filename:
        filename = re.sub(r'[\\/:*?"<>|]+', " ", filename).strip()[:120] or key.rsplit("/", 1)[-1]
    return response(status=302, headers={"Location": store.audio_url(key, filename)})


def feed(store, path, request):
    parts = path.split("/")[2:]
    config = store.get_json("config.json", {}) or {}
    token = config.get("feed_token", "")
    if not parts or not token or not hmac.compare_digest(parts[0].encode(), token.encode()):
        return response("Not found", 404)
    if len(parts) == 4 and parts[1:3] == ["audio", "rec"]:
        return audio(store, "rec/" + parts[3], request)
    if len(parts) != 2 or not re.fullmatch(r"[\w-]+\.xml", parts[1]):
        return response("Not found", 404)
    slug = parts[1][:-4]
    named = next((item.get("name") for item in config.get("shows", []) + config.get("timers", [])
                  if show_slug(item.get("id")) == slug), None)
    parsed = urlparse(request.url)
    base = f"https://{parsed.netloc}"
    return response(
        build_feed(recordings(store, include_live=False), base, token, slug, named),
        content_type="application/rss+xml; charset=utf-8", head=request.method == "HEAD",
    )


def route(request):
    if not os.environ.get("AUTH_USER") or not os.environ.get("AUTH_PASS"):
        logging.error("AUTH_USER and AUTH_PASS must be configured")
        return response("Authentication is not configured", 503)
    path = urlparse(request.url).path
    method = request.method
    if method in ("GET", "HEAD") and path.startswith("/feed/"):
        return feed(get_store(), path, request)
    if not authorized(request.headers.get("Authorization", "")):
        return response("Sisselogimine vajalik", 401, headers={
            "WWW-Authenticate": 'Basic realm="Raadiosalvesti", charset="UTF-8"',
        })
    if path.startswith("/api/") or path.startswith("/audio/"):
        store = get_store()
        if path == "/api/schedule" and method == "GET":
            return json_response(station_schedule(store, STATIONS))
        if path == "/api/status" and method == "GET":
            return json_response(store.get_json("status.json"))
        if path == "/api/config":
            if method == "GET":
                return json_response({"shows": [], "episodes": [], "timers": [],
                                      **(store.get_json("config.json", {}) or {})})
            if method == "PUT":
                body = request_json(request)
                with store.lock("config"):
                    stored = store.get_json("config.json", {}) or {}
                    if body.get("base_updated") and stored.get("updated") and body["base_updated"] != stored["updated"]:
                        return json_response({"conflict": True, "config": {
                            "shows": [], "episodes": [], "timers": [], **stored,
                        }}, 409)
                    config = normalize(normalize_config, body)
                    store.put_json("config.json", config)
                return json_response(config)
        if path == "/api/err-schedule":
            if method == "GET":
                return json_response(store.get_json("err_schedule.json") or {"updated": None, "episodes": []})
            if method == "PUT":
                data = normalize(normalize_err_schedule, request_json(request, 4_000_000),
                                 {key for key, station in STATIONS.items()
                                  if station["schedule"]["type"] == "err"})
                store.put_json("err_schedule.json", data)
                return json_response({"updated": data["updated"], "count": len(data["episodes"])})
        if path == "/api/recordings":
            if method == "GET":
                return json_response(recordings(store))
            key = request.params.get("key", "")
            if method in ("PUT", "DELETE"):
                if not re.fullmatch(r"rec/[\w.-]+\.mp3", key):
                    return response("Invalid recording key", 400)
                with store.lock("recordings"):
                    if method == "PUT":
                        enabled = request.params.get("locked", "1") == "1"
                        set_locked(store, key, enabled)
                        return json_response({"key": key, "locked": enabled})
                    store.delete([key, key[:-4] + ".json"])
                    set_locked(store, key, False)
                    return response(status=204)
        if path.startswith("/audio/") and method in ("GET", "HEAD"):
            return audio(store, path[len("/audio/"):], request)
        return response("Not found", 404)
    if method in ("GET", "HEAD"):
        target = (PUBLIC_DIR / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
        if PUBLIC_DIR.resolve() not in target.parents or not target.is_file():
            return response("Not found", 404)
        return response(target.read_bytes(), content_type=TYPES.get(target.suffix, "application/octet-stream"),
                        head=method == "HEAD")
    return response("Method not allowed", 405)


def handle(request: func.HttpRequest) -> func.HttpResponse:
    try:
        result = route(request)
        if result.status_code >= 400:
            logging.warning("HTTP request rejected with status %s", result.status_code)
        return result
    except StorageBusy:
        logging.warning("Concurrent update; client should retry")
        return response("Another update is in progress; retry", 503, headers={"Retry-After": "1"})
    except OverflowError as error:
        logging.warning("Rejected oversized request")
        return response(str(error), 413)
    except InvalidRequest as error:
        logging.warning("Invalid API input: %s", error)
        return response("Invalid request", 400)
    except Exception:
        logging.exception("Azure API request failed")
        return response("Server error; inspect the function logs", 500)


@app.route(route="{*path}", methods=["GET", "HEAD", "PUT", "DELETE"], trigger_arg_name="request")
def http(request: func.HttpRequest) -> func.HttpResponse:
    return handle(request)


@app.route(route="", methods=["GET", "HEAD"], trigger_arg_name="request")
def index(request: func.HttpRequest) -> func.HttpResponse:
    return handle(request)


@app.timer_trigger(schedule="0 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def dispatch(timer: func.TimerRequest) -> None:
    store = get_store()
    Dispatcher(store, JobStarter(store.credential, os.environ["RAADIO_JOB_RESOURCE_ID"]), azure_env()).tick()

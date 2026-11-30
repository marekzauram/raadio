"""Azure contracts without a subscription; optional ffmpeg smoke test uses synthetic local audio."""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "recorder"))

import azure.functions as func
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure_runtime import Dispatcher, JobStarter, decode_episode, encode_episode, job_key, run_worker
from azure_storage import AzureStorage, StorageBusy
import kuku_recorder as core
from storage import LocalStorage, make_storage
import webserver


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = load_module("azure_function_app", ROOT / "deploy/azure/function_app.py")
deploy = load_module("azure_deploy", ROOT / "deploy/azure/deploy.py")


class TestStorage(LocalStorage):
    kind = "azure"

    @contextmanager
    def lock(self, name):
        yield lambda: None

    def create_json(self, key, data):
        if self.exists(key):
            return False
        self.put_json(key, data)
        return True

    def audio_url(self, key, filename=None):
        return "https://private.example/" + key + "?signed=read-only"


def episode(start=None, end=None, identifier="test:one"):
    now = datetime.now(timezone.utc)
    return {
        "id": identifier, "station": "kuku", "title": "Test",
        "start": (start or now + timedelta(minutes=1)).isoformat(),
        "end": (end or now + timedelta(minutes=31)).isoformat(),
        "show": {"id": "test:show", "name": "Test"}, "rerun": False,
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = TestStorage(self.temp.name)
        self.environment = patch.dict(os.environ, {"AUTH_USER": "raadio", "AUTH_PASS": "töö-password",
                                                   "RAADIO_TIMEZONE": "Europe/Tallinn"})
        self.environment.start()
        self.store_patch = patch.object(api, "get_store", return_value=self.store)
        self.store_patch.start()
        self.auth = "Basic " + base64.b64encode("raadio:töö-password".encode()).decode()

    def tearDown(self):
        self.store_patch.stop()
        self.environment.stop()
        self.temp.cleanup()

    def request(self, path, method="GET", body=None, auth=True, params=None):
        request = func.HttpRequest(
            method, "https://demo.example" + path,
            headers={"Authorization": self.auth} if auth else {}, params=params or {},
            body=json.dumps(body).encode() if body is not None else b"",
        )
        return api.http(request)

    def test_authentication_fails_closed(self):
        for path in ("/", "/api/config", "/audio/rec/a.mp3"):
            self.assertEqual(self.request(path, auth=False).status_code, 401)
        with patch.dict(os.environ, {"AUTH_PASS": ""}):
            self.assertEqual(self.request("/feed/token/koik.xml").status_code, 503)

    def test_function_bindings_match_python_parameters_and_include_root(self):
        routes = []
        for function in api.app.get_functions():
            bindings = json.loads(function.get_function_json())["bindings"]
            names = {binding["name"] for binding in bindings if binding["direction"] == "IN"}
            self.assertEqual(names, set(inspect.signature(function.get_user_function()).parameters))
            routes.extend(binding["route"] for binding in bindings if binding["type"] == "httpTrigger")
        self.assertIn("", routes)
        self.assertIn("{*path}", routes)

    def test_static_ui_and_utf8_login(self):
        result = self.request("/")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_body()[:15].lower(), b"<!doctype html>")
        self.assertEqual(self.request("/../recorder/storage.py").status_code, 404)

    def test_config_contract_and_optimistic_conflict(self):
        config = json.loads(self.request("/api/config", "PUT", {"shows": [], "timers": []}).get_body())
        self.assertIn("updated", config)
        result = self.request("/api/config", "PUT", {"base_updated": "old"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(json.loads(result.get_body())["config"]["updated"], config["updated"])

    def test_busy_storage_is_not_a_malformed_config_conflict(self):
        with patch.object(self.store, "lock", side_effect=StorageBusy("config")):
            result = self.request("/api/config", "PUT", {})
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.headers["Retry-After"], "1")

    def test_bad_json_shape_is_400_but_storage_failure_is_500(self):
        self.assertEqual(self.request("/api/config", "PUT", []).status_code, 400)
        self.assertEqual(self.request("/api/config", "PUT", {"timers": 5}).status_code, 400)
        with patch.object(self.store, "get_json", side_effect=ValueError("Corrupt stored JSON")):
            self.assertEqual(self.request("/api/config").status_code, 500)

    def test_api_matches_empty_local_contract(self):
        self.assertEqual(json.loads(self.request("/api/config").get_body()),
                         {"shows": [], "episodes": [], "timers": []})
        schedule = json.loads(self.request("/api/schedule").get_body())
        self.assertEqual(schedule["storage"], "azure")
        self.assertEqual(len(schedule["stations"]), len(api.STATIONS))
        self.assertIsNone(json.loads(self.request("/api/status").get_body()))

    def test_recording_locks_and_delete(self):
        self.store.put_json("rec/a.json", {"key": "rec/a.mp3", "start": "2026-01-01T22:30:00Z"})
        self.assertEqual(self.request("/api/recordings", "PUT", params={"key": "rec/a.mp3"}).status_code, 200)
        rows = json.loads(self.request("/api/recordings").get_body())
        self.assertTrue(rows[0]["locked"])
        self.assertEqual(self.request("/api/recordings", "DELETE", params={"key": "../config.json"}).status_code, 400)
        self.assertEqual(self.request("/api/recordings", "DELETE", params={"key": "rec/a.mp3"}).status_code, 204)
        self.assertFalse(self.store.exists("rec/a.json"))

    def test_audio_is_private_then_redirected_for_native_range_support(self):
        self.store.path("rec/a.mp3").parent.mkdir()
        self.store.path("rec/a.mp3").write_bytes(b"mp3")
        self.assertEqual(self.request("/audio/rec/a.mp3", auth=False).status_code, 401)
        result = self.request("/audio/rec/a.mp3")
        self.assertEqual(result.status_code, 302)
        self.assertIn("signed=read-only", result.headers["Location"])
        self.assertEqual(result.headers["Cache-Control"], "no-store")

    def test_feed_token_does_not_authorize_other_endpoints_or_live_audio(self):
        token = "a" * 24
        self.store.put_json("config.json", {"feed_token": token})
        result = self.request(f"/feed/{token}/koik.xml", auth=False)
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"<rss", result.get_body())
        self.assertEqual(self.request("/feed/wrong/koik.xml", auth=False).status_code, 404)
        self.assertEqual(self.request(f"/feed/{token}/audio/live/a.mp3", auth=False).status_code, 404)
        self.assertEqual(self.request("/api/config", auth=False).status_code, 401)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = TestStorage(self.temp.name)
        self.starter = Mock()
        self.starter.start.return_value = "execution-one"
        self.store.put_json("azure/scheduler.json", {"cleanup": datetime.now(timezone.utc).isoformat()})
        self.refresh = patch.object(core.Recorder, "refresh_schedule")
        self.refresh.start()

    def tearDown(self):
        self.refresh.stop()
        self.temp.cleanup()

    def configure(self, item):
        self.store.put_json("config.json", {"episodes": [item]})

    def tick(self):
        Dispatcher(self.store, self.starter, {"UPDATE_CHECK": "0"}).tick()

    def test_timedelta_round_trip_and_stable_identifier(self):
        item = {**episode(), "_pre": timedelta(seconds=30), "_post": timedelta(minutes=2)}
        self.assertEqual(decode_episode(json.loads(json.dumps(encode_episode(item)))), item)
        self.assertEqual(job_key(item), job_key(dict(item)))

    def test_future_episode_does_not_start_compute(self):
        self.configure(episode(start=datetime.now(timezone.utc) + timedelta(minutes=10)))
        self.tick()
        self.starter.start.assert_not_called()
        self.assertEqual(len(self.store.get_json("status.json")["next"]), 1)

    def test_dispatch_is_idempotent(self):
        item = episode()
        self.configure(item)
        self.tick()
        self.tick()
        self.starter.start.assert_called_once_with(job_key(item))
        self.assertEqual(self.store.get_json(job_key(item))["phase"], "starting")

    def test_ambiguous_start_failure_is_not_retried(self):
        self.starter.start.side_effect = TimeoutError("ARM response lost")
        self.configure(episode())
        self.tick()
        self.tick()
        self.assertEqual(self.starter.start.call_count, 1)
        self.assertIn("Job start failed", self.store.get_json("status.json")["last_error"])
        self.assertIn("ARM response lost", self.store.get_json("status.json")["last_error"])

    def test_job_api_surfaces_azure_error_response(self):
        error = HTTPError("https://management.azure.com/job/start", 400, "Bad Request", {},
                          io.BytesIO(b'{"error":{"code":"InvalidTemplate","message":"Missing container"}}'))
        starter = JobStarter(Mock(), "/job")
        starter.credential.get_token.return_value.token = "test-token"
        with patch("azure_runtime.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "HTTP 400.*InvalidTemplate"):
                starter.request("/start", {"containers": []})

    def test_stale_worker_is_reported(self):
        item = episode()
        self.configure(item)
        old = datetime.now(timezone.utc) - timedelta(minutes=6)
        self.store.put_json(job_key(item), {"episode": encode_episode(item), "phase": "running",
                                         "updated": old.isoformat()})
        self.tick()
        self.assertIn("stopped reporting", self.store.get_json("status.json")["last_error"])

    def test_worker_calls_existing_recorder_without_per_job_cleanup(self):
        item = episode(start=datetime.now(timezone.utc) - timedelta(seconds=10))
        self.store.put_json(job_key(item), {"episode": encode_episode(item), "phase": "starting"})
        with patch.object(core.Recorder, "record", return_value=True) as record:
            run_worker(self.store, job_key(item), {})
        self.assertFalse(record.call_args.kwargs["cleanup"])
        self.assertEqual(self.store.get_json(job_key(item))["phase"], "done")

    def test_worker_failure_is_not_success_shaped(self):
        item = episode(start=datetime.now(timezone.utc) - timedelta(seconds=10))
        self.store.put_json(job_key(item), {"episode": encode_episode(item), "phase": "starting"})
        with patch.object(core.Recorder, "record", return_value=False):
            with self.assertRaises(RuntimeError):
                run_worker(self.store, job_key(item), {})
        self.assertEqual(self.store.get_json(job_key(item))["phase"], "failed")

    def test_cancelled_immediate_recording_does_not_start_ffmpeg(self):
        item = episode(identifier="now:kuku:1")
        self.store.put_json(job_key(item), {"episode": encode_episode(item), "phase": "starting"})
        with patch.object(core.Recorder, "record") as record:
            run_worker(self.store, job_key(item), {})
        record.assert_not_called()
        self.assertEqual(self.store.get_json(job_key(item))["phase"], "cancelled")

    def test_explicit_timezone_does_not_depend_on_host_utc(self):
        timer = {"id": "timer:test", "station": "kuku", "name": "Morning", "days": [0],
                 "start": "07:00", "end": "08:00"}
        with patch.dict(os.environ, {"RAADIO_TIMEZONE": "Europe/Tallinn"}):
            for month, offset in ((1, 2), (7, 3)):
                now = datetime(2026, month, 5 if month == 1 else 6, 0, tzinfo=timezone.utc)
                result = core.expand_timers([timer], now)[0]
                self.assertEqual(core.parse_ts(result["start"]).hour, 7)
                self.assertEqual(core.parse_ts(result["start"]).utcoffset(), timedelta(hours=offset))
            self.assertEqual(webserver.tallinn_day("2026-01-01T22:30:00Z"), "2026-01-02")


class BlobTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.store = AzureStorage({}, service=self.service)
        self.blob = self.service.get_container_client.return_value.get_blob_client.return_value

    def test_missing_json_only_catches_not_found(self):
        self.blob.download_blob.side_effect = ResourceNotFoundError("missing")
        self.assertEqual(self.store.get_json("missing", {"default": True}), {"default": True})
        self.blob.download_blob.side_effect = PermissionError("forbidden")
        with self.assertRaises(PermissionError):
            self.store.get_json("missing")

    def test_claim_is_atomic_and_does_not_overwrite_existing_work(self):
        from azure.core.exceptions import ResourceExistsError
        self.assertTrue(self.store.create_json("azure/jobs/one.json", {"phase": "starting"}))
        self.blob.upload_blob.assert_called_once()
        self.assertFalse(self.blob.upload_blob.call_args.kwargs["overwrite"])
        self.blob.upload_blob.side_effect = ResourceExistsError("already claimed")
        self.assertFalse(self.store.create_json("azure/jobs/one.json", {"phase": "starting"}))

    def test_invalid_key(self):
        for key in ("../config.json", "/config.json", "rec/../../config.json", "rec\\bad"):
            with self.assertRaises(ValueError):
                self.store.blob(key)

    def test_lock_contention_is_explicit(self):
        error = HttpResponseError("busy")
        error.error_code = "LeaseAlreadyPresent"
        self.blob.acquire_lease.side_effect = error
        with self.assertRaises(StorageBusy):
            with self.store.lock("dispatcher"):
                self.fail("Lock should not be acquired")

    def test_lock_is_released(self):
        with self.store.lock("dispatcher"):
            pass
        self.blob.acquire_lease.return_value.release.assert_called_once()

    def test_local_backend_remains_default(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertIsInstance(make_storage({"LOCAL_DIR": temp}), LocalStorage)

    def test_package_has_required_entry_points_but_no_config_files(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "functions.zip"
            deploy.package(path)
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                for name in ("function_app.py", "host.json", "recorder/azure_storage.py",
                             "web/public/index.html", "web/stations.json"):
                    self.assertIn(name, names)
                self.assertNotIn("recorder/config.env", names)
                self.assertNotIn("recorder/config.env.example", names)
                self.assertNotIn(".git/config", names)
                requirements = archive.read("requirements.txt").decode()
                self.assertIn("-r recorder/requirements-azure.txt", requirements)


class DeploymentTests(unittest.TestCase):
    def test_readiness_requires_real_ui_and_anonymous_401(self):
        config = io.BytesIO(b'{"shows":[],"episodes":[],"timers":[]}')
        page = io.BytesIO((ROOT / "web/public/index.html").read_bytes())
        denied = HTTPError("https://demo.example/", 401, "Unauthorized", {}, None)
        with patch.object(deploy.urllib.request, "urlopen", side_effect=[config, page, denied]):
            deploy.verify_web("https://demo.example", "user", "test-password", timeout=1)

    def test_readiness_rejects_an_unprotected_root(self):
        config = io.BytesIO(b'{"shows":[],"episodes":[],"timers":[]}')
        page = io.BytesIO((ROOT / "web/public/index.html").read_bytes())
        with patch.object(deploy.urllib.request, "urlopen", side_effect=[config, page, io.BytesIO(b"public")]), \
                patch.object(deploy.time, "monotonic", side_effect=[0, 0, 2, 2]), \
                patch.object(deploy.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "not password-protected"):
                deploy.verify_web("https://demo.example", "user", "test-password", timeout=1)

    def test_cli_children_cannot_consume_password_stdin(self):
        result = subprocess.CompletedProcess(["az"], 0, stdout="{}", stderr="")
        with patch.object(deploy.subprocess, "run", return_value=result) as run:
            deploy.az("account", "show")
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def run_rejected(self, confirmation, password, allow_weak=False):
        argv = ["deploy.py", "--image", "example.invalid/test:one",
                "--confirm-subscription", confirmation, "--password-stdin"]
        if allow_weak:
            argv.append("--allow-weak-demo-password")
        with patch.object(sys, "argv", argv), patch.object(sys, "stdin", io.StringIO(password + "\n")), \
                patch.object(deploy, "az", return_value={"name": "Personal subscription", "id": "test-subscription"}) as az, \
                patch("builtins.print"):
            with self.assertRaises(SystemExit):
                deploy.main()
            self.assertEqual(az.call_count, 1)
            self.assertEqual(az.call_args.args[:2], ("account", "show"))

    def test_wrong_subscription_never_creates_resources(self):
        self.run_rejected("Wrong subscription", "long-enough-test-password")

    def test_short_password_requires_explicit_demo_exception(self):
        self.run_rejected("Personal subscription", "demo")

    def test_demo_exception_still_rejects_empty_password(self):
        self.run_rejected("Personal subscription", "", allow_weak=True)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for the synthetic-audio smoke test")
class RecorderSmokeTests(unittest.TestCase):
    def test_job_records_synthetic_stream_and_persists_playable_mp3(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            source = temp / "source.mp3"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "sine=frequency=440:sample_rate=44100", "-t", "1", "-ac", "2",
                 "-c:a", "libmp3lame", "-b:a", "128k", "-write_xing", "0",
                 "-id3v2_version", "0", str(source)], check=True,
            )
            samples = source.read_bytes()

            class Stream(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.end_headers()
                    try:
                        while True:
                            for offset in range(0, len(samples), 2048):
                                chunk = samples[offset:offset + 2048]
                                self.wfile.write(chunk)
                                self.wfile.flush()
                                time.sleep(len(chunk) / 16000)
                    except (BrokenPipeError, ConnectionResetError):
                        return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Stream)
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                store = TestStorage(temp / "data")
                now = datetime.now(timezone.utc)
                item = episode(start=now, end=now + timedelta(seconds=8))
                item["_pre"], item["_post"] = timedelta(0), timedelta(0)
                store.put_json(job_key(item), {"episode": encode_episode(item), "phase": "starting"})
                stations = json.loads(core.STATIONS_FILE.read_text())
                for station in stations:
                    if station["id"] == "kuku":
                        station["stream"] = f"http://127.0.0.1:{server.server_port}/synthetic.mp3"
                fixture = temp / "stations.json"
                fixture.write_text(json.dumps(stations))
                with patch.object(core, "STATIONS_FILE", fixture):
                    run_worker(store, job_key(item), {"UPDATE_CHECK": "0"})
                self.assertEqual(store.get_json(job_key(item))["phase"], "done")
                metadata = [store.get_json(key) for key, _ in store.list("rec/") if key.endswith(".json")]
                self.assertEqual(len(metadata), 1)
                self.assertGreater(metadata[0]["size"], 1000)
                self.assertGreaterEqual(metadata[0]["duration"], 5)
                self.assertLessEqual(metadata[0]["duration"], 15)
                self.assertTrue(store.exists(metadata[0]["key"]))
                self.assertEqual(store.list("live/"), [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()

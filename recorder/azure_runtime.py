"""Scale-to-zero scheduling for the existing recorder."""

import hashlib
import json
import logging
import os
import signal
import tempfile
import threading
import urllib.request
from urllib.error import HTTPError
from datetime import datetime, timedelta, timezone

from azure_storage import StorageBusy
from kuku_recorder import (
    CLEANUP_EVERY, POLL_SECONDS, PRE_ROLL, Recorder,
    norm_id, parse_ts, split_hours,
)

JOB_PREFIX = "azure/jobs/"
WARMUP = timedelta(minutes=2)
STALE_WORKER = timedelta(minutes=5)


def job_key(episode):
    value = f"{episode['id']}@{episode['start']}"
    return JOB_PREFIX + hashlib.sha256(value.encode()).hexdigest() + ".json"


def encode_episode(episode):
    return {key: value.total_seconds() if isinstance(value, timedelta) else value
            for key, value in episode.items()}


def decode_episode(episode):
    result = dict(episode)
    for key in ("_pre", "_post"):
        if key in result:
            result[key] = timedelta(seconds=result[key])
    return result


def station_schedule(store, stations):
    data = store.get_json("schedule.json", {}) or {}
    return {
        "stations": [
            {**{key: station.get(key) for key in ("id", "name", "short", "stream")},
             "schedule": station["schedule"],
             "server": station["id"] in data.get("server_stations", [])}
            for station in stations.values()
        ],
        "storage": "azure", "lan": None,
        "updated": data.get("updated"), "episodes": data.get("episodes", []),
    }


def load_schedule(recorder, control):
    data = recorder.get_json("schedule.json", {}) or {}
    recorder.schedule = data.get("episodes", [])
    recorder.by_station = {station: [] for station in data.get("server_stations", [])}
    for episode in recorder.schedule:
        recorder.by_station.setdefault(episode["station"], []).append(episode)
    recorder.schedule_at = parse_ts(data["updated"]) if data.get("updated") else None
    recorder.fetched_at = {key: parse_ts(value) for key, value in control.get("fetched_at", {}).items()}
    recorder.err_sched = recorder.get_json("err_schedule.json", {}) or {}


class JobStarter:
    def __init__(self, credential, resource_id):
        self.credential = credential
        self.url = "https://management.azure.com" + resource_id

    def request(self, suffix, body=None):
        token = self.credential.get_token("https://management.azure.com/.default").token
        request = urllib.request.Request(
            self.url + suffix + "?api-version=2024-03-01",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except HTTPError as error:
            detail = error.read(65536).decode("utf-8", errors="replace")
            raise RuntimeError(f"Azure job API returned HTTP {error.code}: {detail}") from error

    def start(self, key):
        template = self.request("")["properties"]["template"]
        container = template["containers"][0]
        container["env"] = [entry for entry in container.get("env", []) if entry["name"] != "RAADIO_JOB_KEY"]
        container["env"].append({"name": "RAADIO_JOB_KEY", "value": key})
        result = self.request("/start", {"containers": [container]})
        if not result.get("name"):
            raise RuntimeError("Azure did not return a job execution name; inspect the job before retrying")
        return result["name"]


class Dispatcher:
    def __init__(self, store, starter, env):
        self.store, self.starter, self.env = store, starter, env

    def tick(self):
        try:
            with self.store.lock("dispatcher") as check, tempfile.TemporaryDirectory(prefix="raadio-scheduler-") as temp:
                self._tick(temp, check)
        except StorageBusy:
            logging.info("Another dispatcher is already running")

    def _tick(self, temp, check):
        now = datetime.now(timezone.utc)
        control = self.store.get_json("azure/scheduler.json", {}) or {}
        recorder = Recorder(env=self.env, store=self.store, state_dir=temp)
        recorder.config = self.store.get_json("config.json", {}) or {}
        load_schedule(recorder, control)
        recorder.refresh_schedule()
        control["fetched_at"] = {key: value.isoformat() for key, value in recorder.fetched_at.items()}
        upcoming, errors = [], []
        for episode in recorder.wanted(recorder.config):
            for part in split_hours(episode):
                if parse_ts(part["end"]) <= now:
                    continue
                key = job_key(part)
                state = self.store.get_json(key)
                if state:
                    continue
                start = parse_ts(part["start"]) - part.get("_pre", PRE_ROLL)
                if start - WARMUP > now:
                    upcoming.append({field: part[field] for field in ("title", "start", "end")})
                    continue
                state = {
                    "phase": "starting", "episode": encode_episode(part),
                    "updated": now.isoformat(), "created": now.isoformat(),
                }
                # Persist before the ARM call: an ambiguous timeout must not start a duplicate.
                check()
                if not self.store.create_json(key, state):
                    continue
                try:
                    execution = self.starter.start(key)
                except Exception as error:
                    logging.exception("Could not start recording job: %s", key)
                    state.update(phase="uncertain", error=(
                        f"Job start failed: {error}; inspect Azure job executions before retrying"
                    ))
                    self.store.put_json(key, state)
                    errors.append(state["error"])
                    continue
                # The worker may already have published a heartbeat. Do not overwrite it.
                logging.info("Started recording execution %s", execution)

        recording = []
        for key, _ in self.store.list(JOB_PREFIX):
            state = self.store.get_json(key)
            if not state:
                continue
            updated = parse_ts(state["updated"])
            episode = decode_episode(state["episode"])
            if state["phase"] in ("starting", "running"):
                if now - updated > STALE_WORKER:
                    errors.append("Recording worker stopped reporting: " + episode["title"])
                else:
                    recording.append({
                        **{field: episode[field] for field in ("title", "start", "end")},
                        "bytes": state.get("bytes", 0),
                    })
            elif state["phase"] in ("failed", "uncertain") and now - updated < timedelta(days=1):
                errors.append(state.get("error", "Recording failed"))
            if now - updated > timedelta(days=3) and parse_ts(episode["end"]) < now:
                self.store.delete([key])

        last_cleanup = parse_ts(control["cleanup"]) if control.get("cleanup") else None
        if last_cleanup is None or now - last_cleanup >= CLEANUP_EVERY:
            with self.store.lock("recordings"):
                cleaned = recorder.cleanup()
            if cleaned:
                control["cleanup"] = now.isoformat()
            else:
                errors.append("Recording cleanup failed; inspect function logs")
        self.store.put_json("azure/scheduler.json", control)
        self.store.put_json("status.json", {
            "updated": now.isoformat(), "recording": recording,
            "next": sorted(upcoming, key=lambda episode: episode["start"])[:5],
            "last_error": "; ".join(dict.fromkeys(errors)) or None,
            "version": recorder.version, "version_date": None, "update": None,
            "azure": True, "docker": True,
        })


def run_worker(store, key, env):
    if not key.startswith(JOB_PREFIX) or not key.endswith(".json"):
        raise ValueError("Invalid recording job key")
    with store.lock(key.rsplit("/", 1)[-1]) as check, tempfile.TemporaryDirectory(prefix="raadio-worker-") as temp:
        state = store.get_json(key)
        if not state:
            raise ValueError("Recording job does not exist")
        if state["phase"] in ("done", "cancelled", "failed"):
            raise ValueError("Recording job is already finished")
        episode = decode_episode(state["episode"])
        recorder = Recorder(env=env, store=store, state_dir=temp)
        recorder.config = store.get_json("config.json", {}) or {}
        active_key = f"{episode['id']}@{episode['start']}"
        recorder.active[active_key] = {
            **{field: episode[field] for field in ("title", "start", "end")}, "bytes": 0,
        }
        stopped = threading.Event()
        monitor_errors = []

        def cancelled():
            if not str(episode["id"]).startswith("now:"):
                return False
            config = store.get_json("config.json", {}) or {}
            return not any(norm_id(item["id"]) == norm_id(episode["id"])
                           for item in config.get("episodes", []))

        def heartbeat():
            check()
            state.update(phase="running", updated=datetime.now(timezone.utc).isoformat(),
                         bytes=recorder.active.get(active_key, {}).get("bytes", 0))
            store.put_json(key, state)
            if cancelled():
                recorder.cancel.add(active_key)

        def monitor():
            while not stopped.wait(POLL_SECONDS):
                try:
                    heartbeat()
                except Exception as error:
                    logging.exception("Recording heartbeat failed")
                    monitor_errors.append(error)
                    recorder.cancel.add(active_key)
                    return

        def terminate(signum, frame):
            logging.warning("Recording received termination signal %s", signum)
            monitor_errors.append(RuntimeError("Recording interrupted by platform shutdown"))
            recorder.cancel.add(active_key)

        previous = signal.signal(signal.SIGTERM, terminate)
        thread = None
        phase = "failed"
        try:
            start = parse_ts(episode["start"]) - episode.get("_pre", PRE_ROLL)
            while datetime.now(timezone.utc) < start:
                heartbeat()
                if active_key in recorder.cancel:
                    phase = "cancelled"
                    return
                stopped.wait(min(POLL_SECONDS, max(0, (start - datetime.now(timezone.utc)).total_seconds())))
            heartbeat()
            if active_key in recorder.cancel:
                phase = "cancelled"
                return
            thread = threading.Thread(target=monitor, daemon=True)
            thread.start()
            success = recorder.record(active_key, episode, cleanup=False)
            if monitor_errors:
                raise monitor_errors[0]
            if not success:
                raise RuntimeError(recorder.last_error or "Recording failed")
            phase = "done"
        except Exception as error:
            state["error"] = str(error)
            raise
        finally:
            stopped.set()
            if thread is not None:
                thread.join()
            signal.signal(signal.SIGTERM, previous)
            state.update(phase=phase, updated=datetime.now(timezone.utc).isoformat())
            store.put_json(key, state)


def azure_env():
    return {**os.environ, "STORAGE": "azure", "UPDATE_CHECK": "0"}

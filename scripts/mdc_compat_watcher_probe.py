"""Verify live watch-directory override behavior with the immutable MDC image.

Only temporary containers, an internal network and synthetic files are used.
No production configuration, database or media is mounted or modified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import time
import traceback
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
import uuid

from mdc_compat_job_probe import MDC_IMAGE, LABEL, configure, run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--seed-file", type=Path, required=True)
    args = parser.parse_args()
    tag = "mdc-watch-" + uuid.uuid4().hex[:10]
    root = Path(tempfile.mkdtemp(prefix=tag + "-"))
    config = root / "config"
    for folder in ["watch/madouni", "watch/avni", "out/protected", "out/control"]:
        (config / folder).mkdir(parents=True, exist_ok=True)
    # Already present before either initialization or live override replacement.
    preexisting = config / "watch/madouni/TX-9999.mp4"
    preexisting.write_bytes(b"CNMUSE_SYNTHETIC_PREEXISTING_PROBE\n" * 16)
    (root / "service-output").mkdir()
    seed = configure(json.loads(args.seed_file.read_text()))
    seed["provider"]["series_type_keywords_in_path"]["cn"] = ["madouni", "avni"]
    seed["naming"].update(folder="{number}", file="{number}")
    seed["provider"]["configs"]["Madouqu"]["base_url"] = "http://global-must-not-be-used.invalid"
    seed["common"].update(target_folder="/config/out/control", target_folder_metadata=None,
                          link_mode=0, delete_empty_parent_after_move=False,
                          watcher_enabled=True, watcher_kind=1)
    seed["common"]["watch_dirs"] = [{"path": "/config/watch/avni"}, {"path": "/config/watch/madouni"}]
    (config / "config.json").write_text(json.dumps(seed, ensure_ascii=False))
    fixture, backend = tag + "-fixture", tag + "-backend"
    created = []
    report = {"tag": tag, "root": str(root), "image": MDC_IMAGE, "internal_network": True,
              "production_mounts": [], "published_ports": []}
    opener = build_opener(ProxyHandler({}))

    def api(path, body=None, method=None):
        req = Request(base + path, None if body is None else json.dumps(body).encode(),
                      method=method or ("GET" if body is None else "POST"),
                      headers={"Content-Type": "application/json"})
        try:
            with opener.open(req, timeout=8) as response:
                value = response.read().decode(errors="replace")
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
                return {"status": response.status, "body": value}
        except HTTPError as error:
            return {"status": error.code, "body": error.read().decode(errors="replace")}

    def rows():
        body = api("/api/tasks_full?page=1&page_size=100").get("body", {})
        return body.get("data", []) if isinstance(body, dict) else []

    def wait_for(number, timeout=50):
        deadline = time.monotonic() + timeout
        history = []
        while time.monotonic() < deadline:
            tasks = rows()
            compact = [{k: r.get(k) for k in ["id", "number", "status", "stage", "ts", "ts_id", "trigger"]} for r in tasks]
            if not history or history[-1] != compact:
                history.append(compact)
            found = [r for r in tasks if r.get("number") == number]
            if found and all(r.get("status") not in [0, 1, None] for r in found):
                return {"tasks": tasks, "history": history}
            time.sleep(1)
        return {"tasks": rows(), "history": history, "timed_out": True}

    try:
        run(["docker", "network", "create", "--internal", "--label", LABEL + "=true", tag])
        adapter = json.loads(run(["docker", "inspect", "cnmuse"]).stdout)[0]["Image"]
        run(["docker", "run", "-d", "--name", fixture, "--label", LABEL + "=true", "--network", tag,
             "--network-alias", "fixture", "-v", str(args.bundle_dir) + ":/adapter:ro",
             "-v", str(root / "service-output") + ":/evidence", "-w", "/adapter",
             "-e", "PYTHONPATH=/adapter", "--entrypoint", "python", adapter, "/adapter/serve_frozen.py"])
        created.append(fixture)
        run(["docker", "run", "-d", "--name", backend, "--label", LABEL + "=true", "--network", tag,
             "-v", str(config) + ":/config", "-e", "MDC_CONFIG_PATH=/config/config.json", "--entrypoint", "/bin/sh",
             MDC_IMAGE, "-c", "chmod +x /usr/local/bin/mdc_ng_app; exec /usr/local/bin/mdc_ng_app"])
        created.append(backend)
        inspected = json.loads(run(["docker", "inspect", backend]).stdout)[0]
        base = "http://" + inspected["NetworkSettings"]["Networks"][tag]["IPAddress"] + ":9207"
        for _ in range(30):
            try:
                if api("/api/version")["status"] == 200:
                    break
            except Exception:
                pass
            time.sleep(.5)
        else:
            raise RuntimeError("isolated backend not ready")
        before = api("/api/config/common")
        report["before_put_tasks"] = rows()
        common = before["body"]
        desired_provider = json.loads(json.dumps(seed["provider"]))
        desired_provider["configs"]["Madouqu"]["base_url"] = "http://fixture:8080"
        desired_metadata = dict(seed["metadata"], strict_mode=True, image_strict_mode=True)
        desired_nfo = dict(seed["nfo"], enable_country=False, enable_mpaa=False, enable_customrating=False)
        directory_common = dict(common, target_folder="/config/out/protected", target_folder_metadata=None,
                                link_mode=0, delete_empty_parent_after_move=False,
                                watcher_enabled=False, watch_dirs=[])
        common["watch_dirs"][1]["config_override"] = {
            "common": directory_common, "provider": desired_provider,
            "metadata": desired_metadata, "nfo": desired_nfo,
        }
        common["watcher_enabled"] = True
        report["common_before"] = before
        report["common_put"] = api("/api/config/common", common, "PUT")
        report["common_readback"] = api("/api/config/common")
        report["process_start_unchanged"] = inspected["State"]["StartedAt"] == json.loads(run(["docker", "inspect", backend]).stdout)[0]["State"]["StartedAt"]
        report["status_endpoints"] = {path: api(path) for path in ["/api/watcher/status", "/api/watcher", "/api/monitor/status", "/api/status"]}
        protected = config / "watch/madouni/TX-6085.mp4"
        control = config / "watch/avni/TX-6091.mp4"
        payload = b"CNMUSE_SYNTHETIC_WATCHER_PROBE\n" * 16
        protected.write_bytes(payload)
        report["protected_result"] = wait_for("TX-6085")
        control.write_bytes(payload)
        report["control_result"] = wait_for("TX-6091")
        report["sources"] = {str(p.relative_to(config)): {"exists": p.exists(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None} for p in [protected, control, preexisting]}
        report["all_tasks"] = rows()
        report["task_details"] = [{"id": row["id"], "detail": api("/api/tasks/" + str(row["id"])), "logs": api("/api/tasks/" + str(row["id"]) + "/logs")} for row in rows()]
        report["global_after"] = {section: api("/api/config/" + section) for section in ["provider", "metadata", "nfo"]}
        report["output_files"] = [{"path": str(p.relative_to(config)), "size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(), **({"xml": p.read_text()} if p.suffix == ".nfo" else {})} for p in sorted((config / "out").rglob("*")) if p.is_file()]
        audit = root / "service-output/requests.jsonl"
        report["fixture_requests"] = [json.loads(line) for line in audit.read_text().splitlines()] if audit.exists() else []
    except Exception as error:
        report["error"] = str(error)
        report["traceback"] = traceback.format_exc()
    finally:
        for name in reversed(created):
            logs = run(["docker", "logs", "--tail", "400", name], check=False)
            report.setdefault("logs", {})[name] = logs.stdout + logs.stderr
            report.setdefault("cleanup", {})[name] = run(["docker", "rm", "-f", name], check=False).returncode == 0
        report.setdefault("cleanup", {})[tag] = run(["docker", "network", "rm", tag], check=False).returncode == 0
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

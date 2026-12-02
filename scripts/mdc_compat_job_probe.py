"""Run synthetic MDC-NG compatibility checks inside an isolated Docker network.

Run only on an authorized Docker host. The immutable MDC image is required;
this program does not pull images, publish ports or mount existing media/config.
It creates an empty temporary config/output tree, and removes its own containers
and network in finally. Temporary evidence files may be retained for review.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import traceback
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
import uuid

MDC_IMAGE = "sha256:73ef14dfa135d3a76b5d47e75fa0448cde8bc46b2894ab211ad925215da42b2c"
PYTHON_IMAGE = "sha256:38fd5a425aa93b06d367e2e47e2da6a9bc0cabdaf5788fb1707d143fd1416e97"
LABEL = "cnmuse.mdc-compat-isolated"


def run(argv, *, check=True):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=35)
    if check and result.returncode:
        raise RuntimeError(f"{argv[:3]} failed: {result.stderr[:1000]}")
    return result


def configure(seed):
    seed["common"].update(target_folder="/config/output", target_folder_metadata=None,
                           watcher_enabled=False, watch_dirs=[], file_size_filter=0,
                           delete_by_size=False, delete_by_ext=False, delete_by_name=False,
                           delete_empty_parent_after_move=False)
    seed["watermark"]["enabled"] = False
    seed["metadata"].update(flaresolverr="", strict_mode=True, image_strict_mode=True,
                             use_title_from_sehuatang=False, use_actor_mapping=False,
                             use_tag_mapping=False, auto_translate_title=False,
                             auto_translate_outline=False)
    seed["actress"].update(enabled=False, scrape_info=False, scrape_pics=False)
    seed["actress"]["emby_config"].update(server_address="", api_key="", user_id=None,
                                            scheduled_refresh=False, refresh_after_scrape=False)
    seed["webhook"].update(enabled=False, endpoints=[])
    seed["proxy"].update(proxy="", timeout=4, timeout_trailer=4)
    seed["system"].update(scrape_thread_count=1, scrape_timeout=40,
                           openai_key="", openai_base="")
    seed["naming"]["folder"] = "{number}"
    seed["naming"]["file"] = "{number}"
    seed["download"].update(extra_fanarts=False, trailer=False, crop_poster=False,
                             crop_when_poster_low_res=False, crop_type_cn="None")
    configs = seed["provider"]["configs"]
    for name, config in configs.items():
        config.update(enabled=(name == "Madouqu"), cookies="", proxy="", api_key="",
                      cooldown_seconds=0, retry_times=0, retry_times_override=True)
    configs["Madouqu"]["base_url"] = "http://fixture:8080"
    priorities = seed["provider"]["priorities"]
    for key in list(priorities):
        priorities[key] = {} if isinstance(priorities[key], dict) else ["Madouqu"]
    seed["provider"]["priorities_user_modified"] = True
    seed["provider"]["series_type_keywords"]["cn"] = ["TX"]
    return seed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-dir", required=True, type=Path)
    parser.add_argument("--omit-country-fields", action="store_true")
    parser.add_argument("--seed-file", required=True, type=Path)
    parser.add_argument("--search-redirect", action="store_true")
    parser.add_argument("--image-policy-file", type=Path,
                        help="Copy frozen watermark/download settings into this isolated config only")
    args = parser.parse_args()
    tag = "mdc-compat-" + uuid.uuid4().hex[:10]
    root = Path(tempfile.mkdtemp(prefix=tag + "-"))
    config = root / "config"
    config.mkdir()
    (config / "input").mkdir()
    (config / "output").mkdir()
    seed = configure(json.loads(args.seed_file.read_text()))
    if args.image_policy_file:
        policy = json.loads(args.image_policy_file.read_text())
        seed["watermark"] = policy["watermark"]
        seed["download"] = policy["download"]
    seed['provider']['series_type_keywords_in_path']['cn'] = ['madouni']
    seed['naming']['folder'] = '{category}/{number}'
    desired_provider = json.loads(json.dumps(seed['provider']))
    desired_nfo = dict(seed['nfo'], enable_country=False, enable_mpaa=False, enable_customrating=False)
    desired_metadata = dict(seed['metadata'])
    seed['provider']['configs']['Madouqu']['base_url'] = 'http://global-must-not-be-used.invalid'
    seed['nfo'].update(enable_country=True, enable_mpaa=True, enable_customrating=True)
    private_config = json.loads((args.bundle_dir / 'config.json').read_text())
    mapping_rows = private_config['work_mappings']
    (config / "config.json").write_text(json.dumps(seed, ensure_ascii=False))
    fixture_path = args.bundle_dir
    (root / 'service-output').mkdir()
    (config / 'input' / 'madouni').mkdir()
    report = {"stage_name": tag, "directory": str(root), "image": MDC_IMAGE,
              "internal_network": True, "published_ports": [],
              "mounts": [str(config), str(fixture_path)], "search_redirect": args.search_redirect, "omit_country_fields": args.omit_country_fields}
    fixture_name, backend_name = tag + "-fixture", tag + "-backend"
    created = []
    network_created = False
    opener = build_opener(ProxyHandler({}))

    def api(path, body=None, method=None):
        request = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                          method=method or ("GET" if body is None else "POST"),
                          headers={"Content-Type": "application/json"})
        try:
            with opener.open(request, timeout=8) as response:
                value = response.read().decode(errors="replace")
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
                return {"status": response.status, "body": value}
        except HTTPError as error:
            with error:
                return {"status": error.code, "body": error.read().decode(errors="replace")}

    def task_rows():
        result = api("/api/tasks_full?page=1&page_size=100")
        return result.get("body", {}).get("data", []) if isinstance(result.get("body"), dict) else []

    def wait_terminal(expected_count, *, task_id=None, previous_end=None):
        deadline = time.monotonic() + 35
        snapshots = []
        while time.monotonic() < deadline:
            jobs, tasks = api("/api/manual-jobs?page=1&page_size=100"), task_rows()
            compact = [{"id": row.get("id"), "status": row.get("status"), "error": row.get("error")} for row in tasks]
            if not snapshots or snapshots[-1] != compact:
                snapshots.append(compact)
            # v1.36.0 serializes status as integers; 0/1 are queued/running.
            terminal = len(tasks) >= expected_count and all(row.get("status") not in (0, 1, None) for row in tasks)
            changed = task_id is None or any(row.get("id") == task_id and row.get("end_at") and row.get("end_at") != previous_end for row in tasks)
            if terminal and changed:
                return {"tasks": tasks, "jobs": jobs, "status_snapshots": snapshots}
            time.sleep(1)
        return {"tasks": task_rows(), "jobs": api("/api/manual-jobs?page=1&page_size=100"), "status_snapshots": snapshots, "timed_out": True}

    try:
        run(["docker", "network", "create", "--internal", "--label", LABEL + "=true", tag])
        network_created = True
        adapter_image = json.loads(run(["docker", "inspect", "cnmuse"]).stdout)[0]["Image"]
        report['adapter_image'] = adapter_image
        fixture_cmd = ["docker", "run", "-d", "--name", fixture_name, "--label", LABEL + "=true", "--network", tag,
                       "--network-alias", "fixture", "-v", str(fixture_path) + ":/adapter:ro",
                       "-v", str(root / 'service-output') + ":/evidence", "-w", "/adapter", "-e", "PYTHONPATH=/adapter",
                       "--entrypoint", "python", adapter_image, "/adapter/serve_frozen.py"]
        run(fixture_cmd)
        created.append(fixture_name)
        run(["docker", "run", "-d", "--name", backend_name, "--label", LABEL + "=true", "--network", tag,
             "-v", str(config) + ":/config", "-e", "MDC_CONFIG_PATH=/config/config.json", "--entrypoint", "/bin/sh",
             MDC_IMAGE, "-c", "chmod +x /usr/local/bin/mdc_ng_app; exec /usr/local/bin/mdc_ng_app"])
        created.append(backend_name)
        backend = json.loads(run(["docker", "inspect", backend_name]).stdout)[0]
        ip = backend["NetworkSettings"]["Networks"][tag]["IPAddress"]
        fixture_ip = json.loads(run(["docker", "inspect", fixture_name]).stdout)[0]["NetworkSettings"]["Networks"][tag]["IPAddress"]
        base = "http://" + ip + ":9207"
        report["runtime"] = {"base": base, "image": backend["Image"], "mounts": backend["Mounts"],
                             "ports": backend["NetworkSettings"]["Ports"], "networks": list(backend["NetworkSettings"]["Networks"])}
        for _ in range(25):
            try:
                report["version"] = api("/api/version")
                if report["version"]["status"] == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("isolated backend did not become ready")
        report["common"] = api("/api/config/common")
        report["cases"] = []
        for expected_count, mapping in enumerate(mapping_rows, 1):
            number = mapping["mdc_number"]
            source = config / "input" / "madouni" / (number + ".mp4")
            # A clearly synthetic invalid video: probes fail immediately; no real media involved.
            source.write_bytes(b"CNMUSE_SYNTHETIC_COMPAT_FIXTURE\n" * 16)
            job_body = {"pathes": ["/config/input/madouni/" + source.name], "target_folder": "/config/output",
                        "link_mode": 0, "delete_empty_parent_after_move": False,
                        "ts_id": str(time.time_ns()), "copy_config_from": None}
            ts = job_body['ts_id']
            before_config = api('/api/manual-jobs/' + ts + '/config')
            saved_config = api('/api/manual-jobs/' + ts + '/config', {'provider': desired_provider, 'nfo': desired_nfo, 'metadata': desired_metadata}, method='PUT')
            readback_config = api('/api/manual-jobs/' + ts + '/config')
            if saved_config['status'] != 200:
                report['precreate_failed'] = {'before': before_config, 'saved': saved_config, 'readback': readback_config}
                break
            submitted = api("/api/manual-jobs", job_body)
            case = {"number": number, "ts_id": ts, "before_config": before_config, "saved_config": saved_config, "readback_config": readback_config, "submitted": submitted}
            if submitted["status"] == 200:
                case["result"] = wait_terminal(expected_count)
            report["cases"].append(case)
        report['global_after'] = {'provider': api('/api/config/provider'), 'nfo': api('/api/config/nfo')}
        for row in task_rows():
            identifier = row.get("id")
            report.setdefault("task_details", []).append({"id": identifier, "detail": api(f"/api/tasks/{identifier}"), "logs": api(f"/api/tasks/{identifier}/logs")})
        audit = root / 'service-output' / 'requests.jsonl'
        report['fixture_requests'] = [json.loads(line) for line in audit.read_text().splitlines()] if audit.exists() else []
        report["files"] = []
        for path in sorted(config.rglob("*")):
            if path.is_file() and ("output" in path.parts or path.suffix == ".nfo"):
                content = path.read_bytes()
                item = {"path": str(path.relative_to(config)), "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
                if path.suffix == ".nfo":
                    item["xml"] = content.decode(errors="replace")
                report["files"].append(item)
    except Exception as error:
        report["error"] = str(error)
        report["traceback"] = traceback.format_exc()
    finally:
        for name in reversed(created):
            logs = run(["docker", "logs", "--tail", "280", name], check=False)
            report.setdefault("container_logs", {})[name] = logs.stdout + logs.stderr
            result = run(["docker", "rm", "-f", name], check=False)
            report.setdefault("cleanup", {})[name] = result.returncode == 0
        if network_created:
            result = run(["docker", "network", "rm", tag], check=False)
            report.setdefault("cleanup", {})[tag] = result.returncode == 0
        report["remaining_owned_containers"] = run(["docker", "ps", "-aq", "--filter", "label=" + LABEL + "=true"], check=False).stdout.split()
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

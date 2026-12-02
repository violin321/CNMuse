"""Freeze accepted compat GETs, then derive exact per-work images in isolated MDC.

capture performs GETs and read-only SQLite/config reads only. replay mounts only
its own temporary files in a new Docker --internal network, never media/config
from production, and submits only synthetic inputs to its own MDC instance.
No production task submission, restart or media access is implemented here.
"""
from __future__ import annotations

import argparse
import base64
import copy
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import uuid
import xml.etree.ElementTree as ET


MDC_IMAGE = "sha256:73ef14dfa135d3a76b5d47e75fa0448cde8bc46b2894ab211ad925215da42b2c"
NETWORK = "mdc-ng_mdc-net"
WATCH = "/CloudNAS/CloudDrive/媒体库/ni/madouni"
PUBLIC_BASE = "http://cnmuse-mdc-compat:8080"
EVIDENCE_FIELDS = (
    "source_code", "mdc_number", "detail_url", "post_id", "title_sha256",
    "actor_names", "studio_names", "release", "image_sha256",
    "image_dimensions", "image_bytes", "image_source_url", "parser_version",
)
PARSE_FIELDS = ("category", "id", "serial_name", "serial_number", "extra_meta")
RESOLUTIONS = {None: None, "_480P": (854, 480), "_720P": (1280, 720),
               "_1080P": (1920, 1080), "_4K": (3840, 2160), "_8K": (7680, 4320)}
OPENER = build_opener(ProxyHandler({}))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return sha(canonical(value))


def selected_inputs(args):
    selection = getattr(args, "selection", None)
    if selection is None:
        requested = args.codes.split(",")
        require(len(requested) == len(set(requested)) and all(re.fullmatch(r"[a-z0-9_-]+", c) for c in requested),
                "invalid_or_duplicate_codes")
        return requested, {}, {}
    raw = selection.read_bytes()
    require(sha(raw) == getattr(args, "confirm_selection_hash", None), "reviewed_selection_hash_mismatch")
    value = json.loads(raw)
    require(value.get("schema_version") == 1 and isinstance(value.get("candidates"), list)
            and value["candidates"], "invalid_selection_schema")
    selected = {}
    for row in value["candidates"]:
        code = row.get("code")
        require(isinstance(code, str) and re.fullmatch(r"[a-z0-9_-]+", code) and code not in selected,
                "invalid_or_duplicate_selection_code")
        require(type(row.get("source_task_id")) is int and row["source_task_id"] > 0,
                "invalid_selection_source_task")
        require(isinstance(row.get("source_path_sha256"), str)
                and re.fullmatch(r"[a-f0-9]{64}", row["source_path_sha256"]), "invalid_selection_source_path_hash")
        selected[code] = {key: row[key] for key in ("source_task_id", "source_path_sha256")}
    return list(selected), selected, {"selection_sha256": sha(raw), "selected_count": len(selected)}


def evidence_value(evidence):
    require(all(k in evidence for k in EVIDENCE_FIELDS), "incomplete_source_evidence")
    return {k: evidence[k] for k in EVIDENCE_FIELDS}


def parse_value(parsed):
    require(all(k in parsed for k in PARSE_FIELDS), "incomplete_parse_result")
    return {k: parsed[k] for k in PARSE_FIELDS}


def write_private(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    path.chmod(0o600)


def command(argv, *, check=True, timeout=40):
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode:
        raise RuntimeError("command_failed:" + str(argv[:3]) + ":" + proc.stderr[-1000:])
    return proc


def inspect(name):
    return json.loads(command(["docker", "inspect", name]).stdout)[0]


def get_bytes(url, *, timeout=150, limit=22 * 1024 * 1024):
    try:
        with OPENER.open(url, timeout=timeout) as response:
            require(response.status == 200, "unexpected_http_status")
            data = response.read(limit + 1)
            require(len(data) <= limit, "response_too_large")
            return data, response.headers.get("Content-Type", "application/octet-stream")
    except HTTPError as error:
        try:
            reason = json.loads(error.read(4096)).get("error", "http_error")
        except (ValueError, AttributeError):
            reason = "http_error"
        # Error codes originate from the bounded compat API, not page content.
        require(isinstance(reason, str) and re.fullmatch(r"[a-z0-9_:.-]+", reason), "invalid_compat_error")
        raise ValueError("compat_http_" + str(error.code) + ":" + reason) from None


def api(base, path, body=None, method=None):
    request = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                      method=method or ("GET" if body is None else "POST"),
                      headers={"Content-Type": "application/json"})
    with OPENER.open(request, timeout=20) as response:
        raw = response.read()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode()


def capture(args):
    requested, selection, provenance = selected_inputs(args)
    output = args.output.resolve()
    require(not output.exists(), "capture_output_already_exists")
    output.mkdir(parents=True, mode=0o700)
    mdc = inspect(args.mdc_container)
    require(mdc["Image"] == MDC_IMAGE, "unexpected_production_mdc_image")
    base = "http://" + mdc["NetworkSettings"]["Networks"][NETWORK]["IPAddress"] + ":9207"
    compat = inspect(args.compat_container)
    compat_base = "http://" + compat["NetworkSettings"]["Networks"][NETWORK]["IPAddress"] + ":8080"
    config_root = args.config_root.resolve()
    mapping_raw = (config_root / "config.json").read_bytes()
    confirm_mapping_hash = getattr(args, "confirm_mapping_hash", None)
    if confirm_mapping_hash:
        require(sha(mapping_raw) == confirm_mapping_hash, "reviewed_mapping_hash_mismatch")
    mappings = json.loads(mapping_raw)["work_mappings"]
    selected = {m["source_code"]: m for m in mappings if m["source_code"] in requested}
    require(set(selected) == set(requested), "code_not_explicitly_mapped")
    for code, binding in selection.items():
        require(all(selected[code][key] == value for key, value in binding.items()), "reviewed_selection_mapping_mismatch:" + code)
    health = api(compat_base, "/healthz")
    require(isinstance(health, dict) and health.get("status") == "ready", "compat_not_ready")
    expected_compat_version = getattr(args, "expected_compat_version", None)
    if expected_compat_version:
        require(health.get("version") == expected_compat_version, "unexpected_compat_version")
    provenance.update(mapping_sha256=sha(mapping_raw), compat_version=health.get("version"),
                      expected_parser_version=getattr(args, "expected_parser_version", None))
    # Use live sections, never an old completed-job /config (which may be null).
    seed = json.loads(args.production_config.read_text())
    # Remaining global-only sections have no section GET in this release and
    # are disabled/sanitized before isolated use. Bind live scraping sections.
    for key in ("common", "watermark", "naming", "download", "metadata", "provider", "nfo"):
        seed[key] = api(base, "/api/config/" + key)
    require(all(isinstance(v, dict) for v in seed.values()), "invalid_live_configuration_sections")
    watch = next(v for v in seed["common"]["watch_dirs"] if v["path"] == WATCH)
    override = watch["config_override"]
    policy = {key: copy.deepcopy(override.get(key) if override.get(key) is not None else seed[key])
              for key in ("watermark", "download")}
    policy["download"].update(crop_poster=False, crop_when_poster_low_res=False,
                              crop_type_cn="None", extra_fanarts=False)
    require(policy["watermark"].get("custom_folder") is None, "custom_watermark_requires_frozen_assets")
    # Recovery jobs inherit these full watcher sections; naming is explicitly
    # taken from the live global naming section by the recovery controller.
    for key in ("common", "parser", "metadata", "provider", "nfo"):
        if override.get(key) is not None:
            seed[key] = copy.deepcopy(override[key])
    write_private(output / "seed.json", seed)
    write_private(output / "policy.json", policy)
    fixtures, works, failures = {}, {}, {}
    db = sqlite3.connect(args.mdc_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    for code in requested:
        try:
            mapping = selected[code]
            task = db.execute("SELECT id,source_path,parse_result FROM task WHERE id=?",
                              (mapping["source_task_id"],)).fetchone()
            require(task is not None, "source_task_missing")
            source_path = task["source_path"]
            require(source_path.startswith(WATCH + "/"), "source_outside_reviewed_watch")
            require(sha(source_path.encode()) == mapping["source_path_sha256"], "source_path_binding_mismatch")
            parsed = parse_value(json.loads(task["parse_result"]))
            require(parsed["id"] == mapping["mdc_number"], "source_parse_number_mismatch")
            require(parsed["category"] == "CN", "source_parse_not_cn")
            require(parsed["extra_meta"].get("resolution") in RESOLUTIONS, "unsupported_resolution")
            # Preserve original basename and relative parents for real keyword parsing.
            relative = str(Path(source_path).relative_to(Path(WATCH)))
            require(not any(v in (".", "..") for v in Path(relative).parts), "invalid_source_relative_path")
            search_path = "/?" + urlencode({"s": mapping["mdc_number"]})
            search, _ = get_bytes(compat_base + search_path, limit=2 * 1024 * 1024)
            detail_path = "/video/" + code + "/"
            detail, _ = get_bytes(compat_base + detail_path, limit=2 * 1024 * 1024)
            records = [json.loads(line) for line in (config_root / "evidence/requests.jsonl").read_text().splitlines()]
            evidence = next(v for v in reversed(records)
                            if v.get("source_code") == code and v.get("route") == "detail" and v.get("status") == 200)
            semantic = evidence_value(evidence)
            if provenance["expected_parser_version"]:
                require(semantic["parser_version"] == provenance["expected_parser_version"], "unexpected_source_parser_version")
            require(semantic["mdc_number"] == mapping["mdc_number"], "evidence_number_mismatch")
            cover = re.findall(rb"http://cnmuse-mdc-compat:8080/wp-content/uploads/mdc-compat/[^\s\"'<>]+", detail)
            require(len(set(cover)) == 1, "detail_cover_missing_or_ambiguous")
            cover_url = cover[0].decode()
            cover_path = urlsplit(cover_url).path
            require("/" + evidence["image_sha256"] + "." in cover_path, "detail_cover_revision_mismatch")
            image, content_type = get_bytes(compat_base + cover_path)
            require(sha(image) == evidence["image_sha256"] and len(image) == evidence["image_bytes"],
                    "source_image_bytes_mismatch")
            for path, data, ctype in ((search_path, search, "text/html; charset=utf-8"),
                                      (detail_path, detail, "text/html; charset=utf-8"),
                                      (cover_path, image, content_type)):
                fixtures[path] = {"data_b64": base64.b64encode(data).decode(), "content_type": ctype,
                                  "sha256": sha(data)}
            works[code] = {"source_task_id": task["id"], "source_path_sha256": mapping["source_path_sha256"],
                           "mdc_number": mapping["mdc_number"], "relative_source_path": relative,
                           "source_evidence": semantic, "evidence_sha256": fingerprint(semantic),
                           "source_image_sha256": evidence["image_sha256"], "parse_flags": parsed,
                           "parse_flags_sha256": fingerprint(parsed), "image_policy": policy,
                           "image_policy_sha256": fingerprint(policy)}
        except Exception as error:
            failures[code] = str(error)
        write_private(output / "capture.json", {"schema_version": 1, "mdc_image_id": MDC_IMAGE,
                      "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(), "works": works,
                      "failures": failures, "requested_codes": requested, "provenance": provenance})
        write_private(output / "fixtures.json", fixtures)
    db.close()
    print(json.dumps({"capture_directory": str(output), "captured": len(works), "failures": failures}, ensure_ascii=False))
    return 1 if failures else 0


FIXTURE_SCRIPT = r'''
import base64,hashlib,json
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs,urlencode,urlsplit
from PIL import Image
root=Path('/bundle')
fixtures=json.loads((root/'fixtures.json').read_text())
capture=json.loads((root/'capture.json').read_text())
resolutions={None:None,'_480P':(854,480),'_720P':(1280,720),'_1080P':(1920,1080),'_4K':(3840,2160),'_8K':(7680,4320)}
for code,work in capture['works'].items():
 p=Path('/synthetic/input/madouni')/work['relative_source_path'];p.parent.mkdir(parents=True,exist_ok=True)
 size=resolutions[work['parse_flags']['extra_meta'].get('resolution')]
 if size is None:p.write_bytes(b'CNMUSE_SYNTHETIC_COMPAT_FIXTURE\n'*16)
 else:
  # A synthetic JPEG stream carries dimensions for ffprobe. No real media is read.
  Image.new('RGB',size,(32,64,96)).save(p,format='JPEG',quality=50)
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  parsed=urlsplit(self.path);path=parsed.path
  if path=='/':
   query=parse_qs(parsed.query)
   path='/?'+urlencode({'s':query.get('s',[''])[0]})
  row=fixtures.get(path)
  with Path('/synthetic/fixture-requests.jsonl').open('a') as stream:
   stream.write(json.dumps({'request_path':self.path,'lookup_path':path,'status':200 if row else 404})+'\n')
  if row is None:self.send_error(404);return
  data=base64.b64decode(row['data_b64'])
  if hashlib.sha256(data).hexdigest()!=row['sha256']:self.send_error(500);return
  self.send_response(200);self.send_header('Content-Type',row['content_type']);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
 def log_message(self,*args):pass
Path('/synthetic/synthetic-ready').write_text('ready')
ThreadingHTTPServer(('0.0.0.0',8080),Handler).serve_forever()
'''


def replay(args):
    bundle = args.bundle.resolve()
    captured = json.loads((bundle / "capture.json").read_text())
    require(captured["mdc_image_id"] == MDC_IMAGE, "captured_image_mismatch")
    require(captured["works"], "no_captured_works")
    require(not args.output.exists(), "manifest_already_exists")
    root = Path(tempfile.mkdtemp(prefix="mdc-expected-"))
    root.chmod(0o700)
    config = root / "config"
    (config / "input/madouni").mkdir(parents=True)
    (config / "output").mkdir()
    (root / "fixture.py").write_text(FIXTURE_SCRIPT)
    seed = json.loads((bundle / "seed.json").read_text())
    # Accept earlier capture bundles that retained the global seed: resolve
    # their frozen watcher overrides before any isolation-only changes.
    frozen_watch = next((v for v in seed["common"].get("watch_dirs", []) if v["path"] == WATCH), None)
    if frozen_watch:
        override = frozen_watch.get("config_override") or {}
        for key in ("common", "parser", "metadata", "provider", "nfo"):
            if override.get(key) is not None:
                seed[key] = copy.deepcopy(override[key])
    policy = json.loads((bundle / "policy.json").read_text())
    seed["common"].update(target_folder="/config/output", target_folder_metadata=None,
        watcher_enabled=False, watch_dirs=[], file_size_filter=0, delete_by_size=False,
        delete_by_ext=False, delete_by_name=False, delete_empty_parent_after_move=False,
        target_overwrite_video=False, delete_metadata_folder_when_failed=False)
    seed["watermark"], seed["download"] = policy["watermark"], policy["download"]
    seed["actress"].update(enabled=False, scrape_info=False, scrape_pics=False)
    seed["actress"]["emby_config"].update(server_address="", api_key="", user_id=None,
        scheduled_refresh=False, refresh_after_scrape=False)
    seed["webhook"].update(enabled=False, endpoints=[])
    seed["proxy"].update(proxy="", timeout=6, timeout_trailer=6)
    seed["system"].update(scrape_thread_count=1, scrape_timeout=50, openai_key="", openai_base="")
    seed["naming"].update(folder="{number}", file="{number}")
    seed["metadata"].update(flaresolverr="", strict_mode=True, image_strict_mode=True,
        use_title_from_sehuatang=False, use_actor_mapping=False, use_tag_mapping=False,
        auto_translate_title=False, auto_translate_outline=False)
    seed["nfo"].update(enable_country=False, enable_mpaa=False, enable_customrating=False)
    for provider, value in seed["provider"]["configs"].items():
        value.update(enabled=(provider == "Madouqu"), cookies="", proxy="", api_key="",
                     cooldown_seconds=0, retry_times=0, retry_times_override=True)
    seed["provider"]["configs"]["Madouqu"]["base_url"] = PUBLIC_BASE
    for key, value in seed["provider"]["priorities"].items():
        seed["provider"]["priorities"][key] = {} if isinstance(value, dict) else ["Madouqu"]
    seed["provider"]["priorities_user_modified"] = True
    # Retain source common/parser/category/keyword rules, including user additions.
    write_private(config / "config.json", seed)
    tag = "mdc-expected-" + uuid.uuid4().hex[:10]
    label = "cnmuse.mdc-expected-run=" + tag
    fixture_name, backend_name = tag + "-fixture", tag + "-backend"
    created, network_created = [], False
    manifest = {"schema_version": 1, "mdc_image_id": MDC_IMAGE,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "capture_sha256": sha((bundle / "capture.json").read_bytes()),
                "image_policy_sha256": fingerprint(policy), "works": {},
                "provenance": copy.deepcopy(captured.get("provenance", {})),
                "failures": copy.deepcopy(captured.get("failures", {})),
                "isolation": {"root": str(root), "bundle": str(bundle), "internal_network": True,
                              "published_ports": [], "production_media_mounted": False}, "cleanup": {}}
    private = {"tasks": {}, "logs": {}}
    adapter_image = args.adapter_image or inspect("cnmuse")["Image"]
    try:
        command(["docker", "network", "create", "--internal", "--label", label, tag])
        network_created = True
        command(["docker", "run", "-d", "--name", fixture_name, "--label", label, "--network", tag,
            "--network-alias", "cnmuse-mdc-compat", "-v", str(bundle) + ":/bundle:ro",
            "-v", str(root / "fixture.py") + ":/fixture.py:ro", "-v", str(config) + ":/synthetic",
            "--entrypoint", "python", adapter_image, "/fixture.py"])
        created.append(fixture_name)
        for _ in range(30):
            if (config / "synthetic-ready").exists():
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("synthetic_fixture_not_ready")
        command(["docker", "run", "-d", "--name", backend_name, "--label", label, "--network", tag,
            "-v", str(config) + ":/config", "-e", "MDC_CONFIG_PATH=/config/config.json",
            "--entrypoint", "/bin/sh", MDC_IMAGE,
            "-c", "chmod +x /usr/local/bin/mdc_ng_app; exec /usr/local/bin/mdc_ng_app"])
        created.append(backend_name)
        actual = inspect(backend_name)
        require(actual["Image"] == MDC_IMAGE, "isolated_image_mismatch")
        require(list(actual["NetworkSettings"]["Networks"]) == [tag], "unexpected_isolated_network")
        require(not any(actual["NetworkSettings"]["Ports"].values()), "unexpected_published_ports")
        require(all(v["Source"].startswith(str(root) + "/") for v in actual["Mounts"]),
                "unexpected_isolated_mount")
        base = "http://" + actual["NetworkSettings"]["Networks"][tag]["IPAddress"] + ":9207"
        for _ in range(35):
            try:
                manifest["mdc_version"] = api(base, "/api/version")
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("isolated_mdc_not_ready")
        effective = {k: api(base, "/api/config/" + k) for k in policy}
        require(effective == policy, "isolated_image_policy_changed")
        manifest["configuration_sha256"] = fingerprint(seed)
        for code, work in captured["works"].items():
            try:
                require(work["image_policy"] == policy, "captured_work_policy_changed")
                ts = str(time.time_ns())
                body = {"pathes": ["/config/input/madouni/" + work["relative_source_path"]],
                        "target_folder": "/config/output", "link_mode": 0,
                        "delete_empty_parent_after_move": False, "ts_id": ts, "copy_config_from": None}
                api(base, "/api/manual-jobs", body)
                deadline, task = time.monotonic() + 75, None
                while time.monotonic() < deadline:
                    rows = api(base, "/api/tasks_full?page=1&page_size=100")["data"]
                    task = next((v for v in rows if v["source_path"] == body["pathes"][0]), None)
                    if task and task["status"] in (-1, 2):
                        break
                    time.sleep(0.5)
                require(task is not None, "isolated_task_missing")
                private["tasks"][code] = task
                require(task["status"] == 2 and task["stage"] == 1000,
                        "isolated_task_failed:" + str(task.get("error_message")))
                parsed = parse_value(task["parse_result"])
                require(parsed == work["parse_flags"], "isolated_parse_flags_mismatch")
                row = copy.deepcopy({k: work[k] for k in ("source_task_id", "source_path_sha256",
                    "mdc_number", "evidence_sha256", "source_image_sha256", "parse_flags",
                    "parse_flags_sha256", "image_policy", "image_policy_sha256", "source_evidence")})
                for kind in ("poster", "thumb", "fanart"):
                    path = Path(task["image_result"][kind])
                    require(path.is_relative_to(Path("/config/output")), "image_outside_isolated_output")
                    local = config / path.relative_to("/config")
                    data = local.read_bytes()
                    # Decode through the fixture image's existing Pillow; no dependency install.
                    metadata = json.loads(command(["docker", "exec", fixture_name, "python", "-c",
                        "import json;from PIL import Image;p=Image.open(" + repr("/synthetic/" + str(path.relative_to('/config'))) +
                        ");p.load();print(json.dumps({'dimensions':list(p.size),'format':p.format}))"]).stdout)
                    row[kind] = {"sha256": sha(data), "bytes": len(data), "dimensions": metadata["dimensions"],
                                 "format": metadata["format"], "basename": path.name}
                require(row["fanart"]["sha256"] == work["source_image_sha256"], "fanart_source_mismatch")
                nfo_path = config / Path(task["target_path"]).relative_to("/config").with_suffix(".nfo")
                xml = ET.fromstring(nfo_path.read_bytes())
                require(xml.findtext("num") == work["mdc_number"], "isolated_nfo_identity_mismatch")
                for kind in ("poster", "thumb", "fanart"):
                    require(xml.findtext(kind) == row[kind]["basename"], "isolated_nfo_image_reference_mismatch")
                row["isolated_task_id"], row["isolated_status"], row["isolated_stage"] = task["id"], task["status"], task["stage"]
                manifest["works"][code] = row
            except Exception as error:
                manifest["failures"][code] = str(error)
            write_private(args.output, manifest)
    except Exception as error:
        manifest["fatal_error"] = str(error)
    finally:
        audit = config / "fixture-requests.jsonl"
        if audit.exists():
            private["fixture_requests"] = [json.loads(line) for line in audit.read_text().splitlines()]
        for name in reversed(created):
            logs = command(["docker", "logs", "--tail", "300", name], check=False)
            private["logs"][name] = logs.stdout + logs.stderr
            manifest["cleanup"][name] = command(["docker", "rm", "-f", name], check=False).returncode == 0
        if network_created:
            manifest["cleanup"][tag] = command(["docker", "network", "rm", tag], check=False).returncode == 0
        manifest["remaining_owned_containers"] = command(["docker", "ps", "-aq", "--filter", "label=" + label], check=False).stdout.split()
        write_private(root / "private-results.json", private)
        manifest["private_results_path"] = str(root / "private-results.json")
        write_private(args.output, manifest)
    print(json.dumps({"manifest": str(args.output), "manifest_sha256": sha(args.output.read_bytes()),
                      "accepted_works": len(manifest["works"]), "failures": manifest["failures"],
                      "fatal_error": manifest.get("fatal_error"), "cleanup": manifest["cleanup"],
                      "remaining_owned_containers": manifest["remaining_owned_containers"]}, ensure_ascii=False))
    return int(bool(manifest.get("fatal_error") or manifest["failures"] or manifest["remaining_owned_containers"]
                    or not all(manifest["cleanup"].values())))


def source_task_pair(database, old_id, new_id):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        rows = [db.execute("SELECT id,source_path,parse_result FROM task WHERE id=?", (task_id,)).fetchone()
                for task_id in (old_id, new_id)]
        require(all(row is not None for row in rows), "rebind_source_task_missing")
        tasks = [dict(row) for row in rows]
        latest = db.execute("SELECT max(id) FROM task WHERE source_path=?", (tasks[1]["source_path"],)).fetchone()[0]
        return tasks, latest


def rebind_watch_override(args, base, common):
    receipt_path = getattr(args, "paused_watch_receipt", None)
    if receipt_path is None:
        watches = [row for row in common["watch_dirs"] if row["path"] == WATCH]
        require(len(watches) == 1, "active_watcher_or_reviewed_pause_receipt_required")
        return watches[0]["config_override"], {}
    raw = receipt_path.read_bytes()
    require(sha(raw) == getattr(args, "confirm_paused_watch_receipt_hash", None), "reviewed_pause_receipt_hash_mismatch")
    receipt = json.loads(raw)
    require(receipt.get("schema_version") == 1 and receipt.get("watch_path") == WATCH,
            "invalid_pause_receipt")
    initial = receipt["initial"]
    original = initial["api"]["common"]
    index = receipt["watch_index"]
    require(type(index) is int and 0 <= index < len(original["watch_dirs"]), "invalid_pause_watch_index")
    require(original["watch_dirs"][index] == receipt["original_watch"] and
            sum(row.get("path") == WATCH for row in original["watch_dirs"]) == 1 and
            initial["config_document"]["common"] == original and
            initial["runtime"]["mdc_image"] == MDC_IMAGE, "pause_initial_binding_mismatch")
    paused = copy.deepcopy(original)
    paused["watch_dirs"].pop(index)
    require(receipt["paused_common"] == paused and common == paused and
            fingerprint(paused) == receipt["paused_common_sha256"] and
            fingerprint(original) == receipt["original_common_sha256"], "paused_common_cas_failed")
    result = receipt.get("pause_result", {})
    require(result.get("stage") == "paused" and result.get("readback_verified") is True and
            result.get("automatic_resume") is False, "pause_not_verified")
    protected = copy.deepcopy(receipt["original_watch"])
    override = protected["config_override"]
    require(protected["path"] == WATCH and isinstance(override, dict) and
            override["download"]["crop_poster"] is False, "invalid_original_watch_protection")
    override["common"].update(target_overwrite_video=False, delete_empty_parent_after_move=False,
                              delete_metadata_folder_when_failed=False)
    override["download"].update(crop_when_poster_low_res=False, crop_type_cn="None", extra_fanarts=False)
    require(protected == receipt["protected_watch"], "protected_watch_exceeds_reviewed_six_fields")
    current_global = {key: api(base, "/api/config/" + key) for key in ("watermark", "download")}
    require(all(current_global[key] == initial["api"][key] for key in current_global),
            "pause_global_image_policy_cas_failed")
    return override, {"paused_watch_receipt_sha256": sha(raw), "paused_common_sha256": fingerprint(common),
                      "protected_watch_sha256": fingerprint(protected),
                      "global_image_sections_sha256": fingerprint(current_global)}


def rebind(args):
    """Refresh task-id provenance only after proving every image input unchanged."""
    require(not args.output.exists(), "rebound_manifest_already_exists")
    original = args.manifest.read_bytes()
    confirm_manifest_hash = getattr(args, "confirm_manifest_hash", None)
    if confirm_manifest_hash:
        require(sha(original) == confirm_manifest_hash, "reviewed_rebind_manifest_hash_mismatch")
    manifest = json.loads(original)
    require(manifest["mdc_image_id"] == MDC_IMAGE and not manifest.get("fatal_error"), "invalid_rebind_manifest")
    require(manifest["cleanup"] and all(manifest["cleanup"].values()) and
            not manifest.get("remaining_owned_containers"), "unclean_rebind_manifest")
    codes, selection, provenance = selected_inputs(args)
    require(all(c in manifest["works"] for c in codes), "unknown_rebind_code")
    if selection:
        require(set(selection) == set(manifest["works"]) and not manifest.get("failures"), "rebind_selection_not_entire_accepted_manifest")
    mapping_raw = (args.config_root / "config.json").read_bytes()
    confirm_mapping_hash = getattr(args, "confirm_mapping_hash", None)
    if confirm_mapping_hash:
        require(sha(mapping_raw) == confirm_mapping_hash, "reviewed_mapping_hash_mismatch")
    mapping = {v["source_code"]: v for v in json.loads(mapping_raw)["work_mappings"]}
    for code, binding in selection.items():
        require(all(mapping[code][key] == value for key, value in binding.items()), "reviewed_selection_mapping_mismatch:" + code)
    changed_codes = {code for code in codes if manifest["works"][code]["source_task_id"] != mapping[code]["source_task_id"]}
    if getattr(args, "changed_codes", None):
        require(changed_codes == set(args.changed_codes.split(",")), "reviewed_changed_codes_mismatch")
    mdc, compat = inspect(args.mdc_container), inspect(args.compat_container)
    require(mdc["Image"] == MDC_IMAGE, "rebind_mdc_image_changed")
    base = "http://" + mdc["NetworkSettings"]["Networks"][NETWORK]["IPAddress"] + ":9207"
    compat_base = "http://" + compat["NetworkSettings"]["Networks"][NETWORK]["IPAddress"] + ":8080"
    health = api(compat_base, "/healthz")
    require(isinstance(health, dict) and health.get("status") == "ready", "compat_not_ready")
    if getattr(args, "expected_compat_version", None):
        require(health.get("version") == args.expected_compat_version, "unexpected_compat_version")
    provenance.update(mapping_sha256=sha(mapping_raw), compat_version=health.get("version"),
                      expected_parser_version=getattr(args, "expected_parser_version", None))
    common = api(base, "/api/config/common")
    override, pause_provenance = rebind_watch_override(args, base, common)
    provenance.update(pause_provenance)
    policy = {key: copy.deepcopy(override.get(key) if override.get(key) is not None else api(base, "/api/config/" + key))
              for key in ("watermark", "download")}
    policy["download"].update(crop_poster=False, crop_when_poster_low_res=False, crop_type_cn="None", extra_fanarts=False)
    private_trace, trace, all_checks = {}, [], []
    for code in codes:
        expected, current = manifest["works"][code], mapping[code]
        if not selection:
            require(current["source_task_id"] != expected["source_task_id"], "rebind_task_not_changed")
        require(current["source_path_sha256"] == expected["source_path_sha256"] and
                current["mdc_number"] == expected["mdc_number"], "rebind_mapping_semantics_changed")
        tasks, latest_id = source_task_pair(args.mdc_db, expected["source_task_id"], current["source_task_id"])
        raw_parse_equal = tasks[0]["parse_result"] == tasks[1]["parse_result"]
        raw_parse_sha256 = sha(tasks[0]["parse_result"].encode())
        for task in tasks:
            require(sha(task["source_path"].encode()) == expected["source_path_sha256"], "rebind_source_changed")
            task["parse_result"] = json.loads(task["parse_result"])
            require(parse_value(task["parse_result"]) == expected["parse_flags"], "rebind_parse_flags_changed")
        require(tasks[0]["source_path"] == tasks[1]["source_path"] and
                raw_parse_equal and tasks[0]["parse_result"] == tasks[1]["parse_result"], "rebind_full_parse_changed")
        require(latest_id == tasks[1]["id"], "rebind_not_latest_task")
        require(policy == expected["image_policy"] and fingerprint(policy) == expected["image_policy_sha256"],
                "rebind_effective_image_policy_changed")
        get_bytes(compat_base + "/video/" + code + "/", limit=2 * 1024 * 1024)
        records = [json.loads(v) for v in (args.config_root / "evidence/requests.jsonl").read_text().splitlines()]
        evidence = next(v for v in reversed(records) if v.get("source_code") == code and
                        v.get("route") == "detail" and v.get("status") == 200)
        require(fingerprint(evidence_value(evidence)) == expected["evidence_sha256"], "rebind_source_revision_changed")
        if provenance["expected_parser_version"]:
            require(evidence["parser_version"] == provenance["expected_parser_version"], "unexpected_source_parser_version")
        private_trace[code] = {"before": tasks[0], "after": tasks[1], "fresh_evidence": evidence}
        check = {"code": code, "before_task_id": tasks[0]["id"], "after_task_id": tasks[1]["id"],
                      "source_path_sha256": expected["source_path_sha256"],
                      "full_parse_result_sha256": fingerprint(tasks[0]["parse_result"]),
                      "full_parse_result_raw_sha256": raw_parse_sha256,
                      "parse_flags_sha256": expected["parse_flags_sha256"],
                      "evidence_sha256": expected["evidence_sha256"], "image_policy_sha256": expected["image_policy_sha256"],
                      "all_image_inputs_unchanged": True}
        all_checks.append(check)
        if code in changed_codes:
            trace.append(check)
        expected["source_task_id"] = current["source_task_id"]
    trace_path = args.output.with_suffix(".private-rebind-trace.json")
    write_private(trace_path, private_trace)
    manifest["rebindings"] = trace
    manifest["binding_checks"] = all_checks
    manifest["rebind_provenance"] = provenance
    manifest["rebound_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    manifest["prior_manifest_sha256"] = sha(original)
    manifest["private_rebind_trace_sha256"] = sha(trace_path.read_bytes())
    write_private(args.output, manifest)
    print(json.dumps({"manifest": str(args.output), "manifest_sha256": sha(args.output.read_bytes()),
                      "rebindings": trace, "private_trace": str(trace_path)}, ensure_ascii=False))
    return 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    cap = commands.add_parser("capture", help="GET-only production snapshot; no media reads")
    selection = cap.add_mutually_exclusive_group(required=True)
    selection.add_argument("--codes", help="Explicit comma-separated mapped source codes")
    selection.add_argument("--selection", type=Path, help="Reviewed exact source task/path selection JSON")
    cap.add_argument("--confirm-selection-hash", help="Exact reviewed selection file SHA256")
    cap.add_argument("--confirm-mapping-hash", help="Exact active compatibility config file SHA256")
    cap.add_argument("--expected-compat-version", help="Require this exact running /healthz version")
    cap.add_argument("--expected-parser-version", help="Require this exact source evidence parser version")
    cap.add_argument("--output", required=True, type=Path)
    cap.add_argument("--config-root", type=Path, default=Path("/root/docker/cnmuse/mdc-compat/1.16.19"))
    cap.add_argument("--mdc-db", type=Path, default=Path("/root/docker/mdc-ng/config/data/mdc_ng.db"))
    cap.add_argument("--production-config", type=Path, default=Path("/root/docker/mdc-ng/config/config.json"))
    cap.add_argument("--mdc-container", default="mdc-ng-ovh-candidate")
    cap.add_argument("--compat-container", default="cnmuse-mdc-compat")
    rep = commands.add_parser("replay", help="Synthetic tasks only, new internal network/config/database")
    rep.add_argument("--bundle", required=True, type=Path)
    rep.add_argument("--output", required=True, type=Path)
    rep.add_argument("--adapter-image", help="Existing Python/Pillow image id; defaults to current cnmuse image")
    reb = commands.add_parser("rebind", help="GET/read-only SQL proof of unchanged inputs after reviewed task-id update")
    reb.add_argument("--manifest", required=True, type=Path)
    selection = reb.add_mutually_exclusive_group(required=True)
    selection.add_argument("--codes")
    selection.add_argument("--selection", type=Path)
    reb.add_argument("--confirm-selection-hash")
    reb.add_argument("--confirm-mapping-hash")
    reb.add_argument("--confirm-manifest-hash")
    reb.add_argument("--changed-codes", help="Require the exact reviewed set of changed task-id codes")
    reb.add_argument("--expected-compat-version")
    reb.add_argument("--expected-parser-version")
    reb.add_argument("--paused-watch-receipt", type=Path)
    reb.add_argument("--confirm-paused-watch-receipt-hash")
    reb.add_argument("--output", required=True, type=Path)
    reb.add_argument("--config-root", type=Path, default=Path("/root/docker/cnmuse/mdc-compat/1.16.19"))
    reb.add_argument("--mdc-db", type=Path, default=Path("/root/docker/mdc-ng/config/data/mdc_ng.db"))
    reb.add_argument("--mdc-container", default="mdc-ng-ovh-candidate")
    reb.add_argument("--compat-container", default="cnmuse-mdc-compat")
    args = parser.parse_args()
    return {"capture": capture, "replay": replay, "rebind": rebind}[args.action](args)


if __name__ == "__main__":
    raise SystemExit(main())

"""Receipt-bound NGi native queue client.

The caller owns the durable submission intent.  In particular, an uncertain
enqueue is reconciled with ``find_job``; this module never retries that POST.
The service URL is a private, token-authenticated gateway, not NGi's console.
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import requests

from app.mdc_identity import callback_code, source_path_code

_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")
_SHORT = re.compile(r"^[a-z]{1,12}\d{1,2}$")
_UNCERTAIN_ATTRIBUTES = re.compile(
    r"流出|中字|字幕|破解|无码|無碼|无码流出|分集|第.{0,3}[部集]|合[集辑]|合輯|"
    r"(?:^|[^a-z0-9])(?:cd|disc|disk|part|pt)[ _.-]*\d*|"
    r"(?:^|[^a-z0-9])(?:c|ch|chs|cht|uc|u|sub|subs|subtitle|subtitles|"
    r"uncensored|leak|leaked|crack|cracked|chinese)(?=$|[^a-z0-9])",
    re.IGNORECASE,
)
_METADATA = {key: "" for key in (
    "number", "title", "originaltitle", "director", "studio", "publisher",
    "series", "runtime", "release", "year", "category", "publish_number",
    "series_name", "serial_number",
)}
_METADATA["actors"] = []
_BOUND_FIELDS = (
    "source", "video", "nfo", "mode", "automatic_metadata", "filename_parse",
    "media_probe", "batch_scan", "subtitles", "subtitle_scan", "actions",
)


class NGiError(RuntimeError):
    """A bounded diagnostic that never contains tokens or upstream bodies."""

    def __init__(self, code: str, *, status: int | None = None,
                 uncertain: bool = False):
        self.code = code
        self.status = status
        self.uncertain = uncertain
        super().__init__(code)


def _need(condition: Any, code: str) -> None:
    if not condition:
        raise NGiError(code)


def _path(value: Any, roots: tuple[str, ...]) -> str:
    _need(isinstance(value, str) and 1 < len(value) <= 4096
          and value.startswith("/") and "\0" not in value and "\\" not in value
          and not any(p in {".", ".."} for p in value.split("/")),
          "invalid_native_path")
    normalized = str(PurePosixPath(value))
    _need(normalized == value and any(
        normalized.startswith(root.rstrip("/") + "/") for root in roots
    ), "native_path_outside_owned_root")
    return value


def _url(value: Any, hosts: tuple[str, ...]) -> str:
    _need(isinstance(value, str), "invalid_detail_url")
    try:
        parsed = urlsplit(value)
        decoded = unquote(parsed.path, errors="strict")
        _need(parsed.scheme == "https" and parsed.hostname in hosts
              and parsed.netloc == parsed.hostname and not parsed.query
              and not parsed.fragment and decoded.startswith("/video/")
              and len(decoded.strip("/").split("/")) == 2
              and not any(p in {".", ".."} for p in decoded.split("/"))
              and "\\" not in decoded and "\0" not in decoded,
              "invalid_detail_url")
        return urlunsplit((parsed.scheme, parsed.netloc,
                           quote(decoded.rstrip("/"), safe="/-_"), "", ""))
    except (ValueError, UnicodeError):
        raise NGiError("invalid_detail_url") from None


class NGiClient:
    def __init__(self, base_url: str, token: str, *, source_roots,
                 output_roots, allowed_hosts=("madouqu.com",),
                 expected_mode=2, session=None, timeout=75):
        parsed = urlsplit(base_url)
        _need(parsed.scheme in {"http", "https"} and parsed.hostname
              and not parsed.username and not parsed.password
              and not parsed.query and not parsed.fragment
              and parsed.path in {"", "/"}, "invalid_gateway_url")
        _need(isinstance(token, str) and 32 <= len(token) <= 512
              and not any(c.isspace() for c in token), "invalid_gateway_token")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.source_roots = tuple(str(PurePosixPath(p)) for p in source_roots)
        self.output_roots = tuple(str(PurePosixPath(p)) for p in output_roots)
        _need(self.source_roots and self.output_roots
              and "/" not in self.source_roots + self.output_roots,
              "owned_roots_required")
        self.allowed_hosts = tuple(allowed_hosts)
        self.expected_mode = expected_mode
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.timeout = timeout

    @classmethod
    def from_environment(cls):
        token_path = os.environ.get("CNMUSE_NGI_TOKEN_FILE", "")
        _need(bool(token_path), "gateway_token_file_missing")
        try:
            token = Path(token_path).read_text().strip()
        except OSError:
            raise NGiError("gateway_token_file_unreadable") from None
        source = os.environ.get("CNMUSE_NGI_SOURCE_PREFIX", "")
        _need(source.startswith("/"), "gateway_source_prefix_missing")
        outputs = os.environ.get("CNMUSE_NGI_OUTPUT_ROOTS", "").split(":")
        outputs = [p for p in outputs if p] or [
            "/CloudNAS/CloudDrive/媒体库/sex/madou", "/media/strm/sex/madou",
        ]
        return cls(os.environ.get("CNMUSE_NGI_URL", ""), token,
                   source_roots=[source], output_roots=outputs)

    def _request(self, method, path, body=None, *, expected=(200,)):
        try:
            response = self.session.request(
                method, self.base_url + path, json=body,
                headers={"Authorization": "Bearer " + self._token,
                         "Accept": "application/json"},
                timeout=self.timeout, allow_redirects=False,
            )
        except requests.RequestException:
            raise NGiError("native_transport_error",
                           uncertain=method == "POST" and path.endswith("/jobs/automatic")) from None
        if response.status_code not in expected:
            raise NGiError("native_http_error", status=response.status_code,
                           uncertain=method == "POST" and path.endswith("/jobs/automatic")
                           and response.status_code >= 500)
        _need(len(response.content) <= 24 * 1024 * 1024,
              "native_response_too_large")
        try:
            return response.json()
        except (ValueError, TypeError):
            raise NGiError("native_response_invalid_json",
                           uncertain=method == "POST" and path.endswith("/jobs/automatic")) from None

    def capabilities(self):
        value = self._request("GET", "/api/mdcngi/organize/automatic/queue-capabilities")
        _need(isinstance(value, dict) and value.get("kind") == "automatic_queue"
              and value.get("version") == "organize-automatic-queue-api-v2"
              and value.get("persistent_queue") is True
              and value.get("required_store_version") == 2
              and value.get("legacy_queue_accepts_automatic") is False,
              "native_queue_capability_mismatch")
        return value

    def parse_filename(self, source):
        _path(source, self.source_roots)
        value = self._request("POST", "/api/mdcngi/filename/parse", {"source": source})
        _need(isinstance(value, dict) and value.get("source") == source
              and _ID.fullmatch(str(value.get("parse_id", "")))
              and isinstance(value.get("expires_in_seconds"), (int, float))
              and value["expires_in_seconds"] > 0
              and all(isinstance(value.get(k), str) for k in (
                  "filename", "number", "serial_name", "serial_number", "part",
                  "parser_category", "matched_rule"))
              and value.get("has_subtitle") in (None, True, False)
              and (value.get("mosaic") is None or isinstance(value["mosaic"], str)),
              "filename_receipt_invalid")
        return value

    def probe_media(self, source):
        _path(source, self.source_roots)
        value = self._request("POST", "/api/mdcngi/media/probe", {"source": source})
        _need(isinstance(value, dict) and value.get("source") == source
              and _ID.fullmatch(str(value.get("probe_id", "")))
              and value.get("method") in {"Real", "ByPath", "ByPathFallback", "RealFallback"}
              and value.get("requested_method") in {"Real", "ByPath"}
              and value.get("resolution") in {"720p", "1080p", "4k", "8k"}
              and isinstance(value.get("expires_in_seconds"), (int, float))
              and value["expires_in_seconds"] > 0,
              "media_receipt_invalid")
        return value

    def fetch_metadata(self, number, detail_url):
        expected_code = callback_code(number)
        _need(expected_code, "invalid_work_identity")
        expected_url = _url(detail_url, self.allowed_hosts)
        url_code = callback_code(unquote(urlsplit(expected_url).path.rsplit("/", 1)[-1]))
        _need(url_code == expected_code, "detail_url_identity_mismatch")
        value = self._request("POST", "/api/mdcngi/metadata/automatic/native/fetch", {
            "number": number, "category": "cn", "detail_url": detail_url,
            "initial_dmm_cid": None,
        })
        try:
            receipt, data = value["receipt"], value["data"]
            presentation = data["review"]["presentation"]
            metadata, extra = presentation["metadata"], presentation["extra_metadata"]
            _need(value.get("kind") == "automatic"
                  and _ID.fullmatch(receipt["id"])
                  and _SHA.fullmatch(data["sha256"])
                  and receipt["sha256"] == data["sha256"]
                  and receipt["expires_in_seconds"] > 0
                  and callback_code(metadata["number"]) == expected_code
                  and _url(extra["website"], self.allowed_hosts) == expected_url
                  and _url(data["plan"]["input"]["detail_url"], self.allowed_hosts) == expected_url
                  and callback_code(data["plan"]["input"]["number"]) == expected_code
                  and isinstance(metadata.get("title"), str) and metadata["title"].strip()
                  and isinstance(metadata.get("actors"), list)
                  and all(isinstance(a, str) and a.strip() for a in metadata["actors"])
                  and isinstance(extra.get("cover"), str) and extra["cover"].startswith("https://")
                  and presentation["worker"]["strict_mode"] is True,
                  "automatic_metadata_binding_invalid")
        except (KeyError, TypeError):
            raise NGiError("automatic_metadata_response_invalid") from None
        return value

    def prepare_plan(self, number, detail_url, source, *, file_attributes=None,
                     copy_subtitles=True):
        """Preview only; ``enqueue`` is a separate, one-shot operation.

        A short identifier may be unsupported by NGi's filename parser.  The
        caller can provide explicit, independently established attributes in
        that case.  A parse failure never silently becomes blank attributes.
        """
        _path(source, self.source_roots)
        source_code = source_path_code(source)
        _need(source_code is None or source_code == callback_code(number), "source_identity_mismatch")
        self.capabilities()
        filename = None
        attributes_origin = "explicit" if file_attributes is not None else "native_filename_receipt"
        if file_attributes is None:
            try:
                filename = self.parse_filename(source)
            except NGiError as exc:
                if exc.status != 422:
                    raise
                attrs = self.short_file_attributes(source, number)
                attributes_origin = "conservative_short_filename"
            if filename:
                _need(callback_code(filename["number"]) == callback_code(number),
                      "filename_identity_mismatch")
                attrs = {key: filename[key] for key in
                         ("has_subtitle", "part", "mosaic", "parser_category")}
                attrs["has_subtitle"] = attrs["has_subtitle"] is True
                attrs["mosaic"] = attrs["mosaic"] or ""
                _need(attrs["parser_category"] == "cn", "filename_category_unconfirmed")
        else:
            attrs = copy.deepcopy(file_attributes)
            _need(isinstance(attrs, dict)
                  and set(attrs) == {"has_subtitle", "part", "mosaic", "parser_category"}
                  and type(attrs["has_subtitle"]) is bool
                  and all(isinstance(attrs[k], str) for k in ("part", "mosaic", "parser_category"))
                  and attrs["parser_category"] == "cn", "explicit_file_attributes_invalid")
        media = self.probe_media(source)
        metadata = self.fetch_metadata(number, detail_url)
        cases = self._request("GET", "/api/config/naming/test-cases")
        _need(isinstance(cases, list) and cases and isinstance(cases[0], dict),
              "naming_template_missing")
        test_case = copy.deepcopy(cases[0])
        test_case["metadata"] = copy.deepcopy(_METADATA)
        test_case["metadata"].update(metadata["data"]["review"]["presentation"]["metadata"])
        test_case["derived_inputs"] = dict(attrs, resolution=media["resolution"],
                                           source_path=source,
                                           ext=PurePosixPath(source).suffix.lstrip("."))
        body = {
            "source": source, "test_case": test_case,
            "extra_metadata": metadata["data"]["review"]["presentation"]["extra_metadata"],
            "download_images": True, "automatic_metadata_id": metadata["receipt"]["id"],
            "image_contract": "native-v2", "download_sidecars": False,
            "copy_subtitles": bool(copy_subtitles), "overwrite_subtitles": False,
            "media_probe_id": media["probe_id"],
        }
        if filename:
            body["filename_parse_id"] = filename["parse_id"]
        plan = self._request("POST", "/api/mdcngi/organize/plan", body)
        self.validate_plan(plan, source=source, metadata=metadata)
        _need(isinstance(plan.get("media_probe"), dict)
              and plan["media_probe"].get("source") == source
              and plan["media_probe"].get("resolution") == media["resolution"],
              "plan_media_binding_invalid")
        if filename:
            _need(isinstance(plan.get("filename_parse"), dict)
                  and all(plan["filename_parse"].get(k) == filename.get(k) for k in
                          ("source", "number", "part", "mosaic", "has_subtitle", "parser_category")),
                  "plan_filename_binding_invalid")
        return {"plan": plan, "metadata": metadata, "filename_parse": filename,
                "media_probe": media, "number": number, "detail_url": detail_url,
                "source": source, "file_attributes": attrs,
                "file_attributes_origin": attributes_origin}

    def short_file_attributes(self, source, number):
        """Allow a plain single-video short ID, rejecting attribute-bearing names.

        The orchestrator must already have established exclusive ownership and
        a single physical video.  A bounded bracket/exact identifier within the
        owned staging path is required; title text never establishes identity.
        """
        _path(source, self.source_roots)
        expected = callback_code(number)
        _need(expected and _SHORT.fullmatch(expected), "short_filename_identity_unsupported")
        relative = next(source[len(root.rstrip("/")) + 1:] for root in self.source_roots
                        if source.startswith(root.rstrip("/") + "/"))
        identifiers = []
        for component in PurePosixPath(relative).parts:
            stem = PurePosixPath(component).stem
            if re.fullmatch(r"[A-Za-z]{1,12}-?\d{1,8}(?:-\d{1,3})*", stem):
                identifiers.append(callback_code(stem))
            identifiers.extend(callback_code(code) for code in re.findall(
                r"\[([A-Za-z]{1,12}-?\d{1,8}(?:-\d{1,3})*)\]", component))
        _need(identifiers and all(code == expected for code in identifiers),
              "short_filename_identity_unconfirmed")
        _need(not _UNCERTAIN_ATTRIBUTES.search(relative),
              "short_filename_attributes_require_review")
        # The caller has confirmed a Madouqu CN work.  Preserve the existing
        # production CN policy (Uncensored watermark), rather than inheriting
        # the Japanese-prefix parser's null mosaic. Explicit leak labels remain
        # review-only; they have a different watermark policy.
        return {"has_subtitle": False, "part": "", "mosaic": "uncensored", "parser_category": "cn"}

    def validate_plan(self, plan, *, source=None, metadata=None):
        _need(isinstance(plan, dict) and _ID.fullmatch(str(plan.get("plan_id", "")))
              and plan.get("mode") == self.expected_mode
              and plan.get("source") == (source or plan.get("source")),
              "native_plan_invalid")
        _path(plan["source"], self.source_roots)
        _path(plan.get("video"), self.output_roots)
        _path(plan.get("nfo"), self.output_roots)
        _need(plan["source"] != plan["video"] and isinstance(plan.get("actions"), list)
              and isinstance(plan.get("assets"), list)
              and len(plan["assets"]) == 3
              and {a.get("kind") for a in plan["assets"] if isinstance(a, dict)} ==
              {"poster", "thumb", "fanart"}, "native_plan_outputs_missing")
        media_actions = [a for a in plan["actions"] if isinstance(a, dict)
                         and a.get("kind") in {"copy", "move"}]
        _need(len(media_actions) == 1 and media_actions[0]["kind"] ==
              ({1: "copy", 2: "move"}.get(self.expected_mode)),
              "native_video_action_mismatch")
        for action in plan["actions"]:
            _need(isinstance(action, dict) and action.get("kind") in {
                "copy", "move", "write_nfo", "download_image", "copy_subtitle", "keep_subtitle",
            }, "native_plan_action_unapproved")
            _path(action.get("target"), self.output_roots)
            if action["kind"] in {"copy", "move"}:
                _need(action.get("source") == plan["source"]
                      and action["target"] == plan["video"], "native_video_action_mismatch")
        for asset in plan["assets"]:
            _path(asset.get("target"), self.output_roots)
            _need(asset.get("action") in {"download", "keep"}, "native_asset_action_invalid")
            selection = asset.get("native_selection")
            if selection is not None:
                _need(isinstance(selection, dict)
                      and isinstance(selection.get("candidates"), list),
                      "native_asset_selection_invalid")
                _path(selection.get("base_target"), self.output_roots)
                for candidate in selection["candidates"]:
                    _need(isinstance(candidate, dict), "native_asset_selection_invalid")
                    _path(candidate.get("target"), self.output_roots)
        _need(isinstance(plan.get("subtitles"), list), "native_subtitle_plan_invalid")
        for subtitle in plan["subtitles"]:
            _need(isinstance(subtitle, dict), "native_subtitle_plan_invalid")
            _path(subtitle.get("target"), self.output_roots)
            _path(subtitle.get("source"), self.source_roots)
        binding = plan.get("automatic_metadata")
        _need(isinstance(binding, dict) and binding.get("kind") == "automatic"
              and _ID.fullmatch(str(binding.get("receipt_id", "")))
              and _SHA.fullmatch(str(binding.get("sha256", "")))
              and binding.get("worker", {}).get("strict_mode") is True,
              "native_plan_metadata_missing")
        if metadata:
            _need(binding["receipt_id"] == metadata["receipt"]["id"]
                  and binding["sha256"] == metadata["data"]["sha256"]
                  and binding.get("nativeRating") == metadata["data"].get("nativeRating"),
                  "native_plan_metadata_mismatch")
        return plan

    @staticmethod
    def _unwrap(prepared):
        return prepared.get("plan", prepared)

    def enqueue(self, prepared):
        """One POST only. Caller must persist intent before calling."""
        plan = self._unwrap(prepared)
        self.validate_plan(plan)
        job = self._request("POST", "/api/mdcngi/jobs/automatic",
                            {"plan_id": plan["plan_id"]}, expected=(202,))
        try:
            self.validate_job(job, plan)
            _need(job.get("status") == "queued" and job.get("attempt") == 1
                  and job.get("parent_id") is None and job.get("operation_id") is None
                  and job.get("error") is None and job.get("result") is None,
                  "native_enqueue_receipt_invalid")
        except NGiError as exc:
            raise NGiError(exc.code, uncertain=True) from None
        return job

    def get_job(self, job_id, expected_plan=None):
        _need(isinstance(job_id, str) and _ID.fullmatch(job_id), "native_job_id_invalid")
        job = self._request("GET", "/api/mdcngi/jobs/" + quote(job_id, safe=""))
        _need(isinstance(job, dict) and job.get("id") == job_id, "native_job_id_mismatch")
        if expected_plan is not None:
            self.validate_job(job, self._unwrap(expected_plan))
        return job

    def find_job(self, prepared):
        """Reconcile read-only after timeout/restart. No match is not permission to replay."""
        plan = self._unwrap(prepared)
        self.validate_plan(plan)
        # The queue can retain 200 jobs, but its HTTP list endpoint accepts at
        # most 100 per page (26.5.5 rejects a page_size of 200).
        listing = self._request("GET", "/api/mdcngi/jobs?page=1&page_size=100")
        if isinstance(listing, list):
            rows = listing
        elif isinstance(listing, dict):
            rows = listing.get("jobs", listing.get("items"))
            if "total" in listing:
                _need(type(listing["total"]) is int and 0 <= listing["total"] <= 200
                      and listing.get("page") == 1
                      and isinstance(rows, list)
                      and len(rows) == min(listing["total"], 100),
                      "native_job_list_incomplete")
                if listing["total"] > 100:
                    second = self._request("GET", "/api/mdcngi/jobs?page=2&page_size=100")
                    _need(isinstance(second, dict) and second.get("page") == 2
                          and second.get("total") == listing["total"]
                          and isinstance(second.get("items"), list)
                          and len(second["items"]) == listing["total"] - 100,
                          "native_job_list_incomplete")
                    rows = rows + second["items"]
                _need(all(isinstance(row, dict) and isinstance(row.get("id"), str)
                          for row in rows)
                      and len({row["id"] for row in rows}) == listing["total"],
                      "native_job_list_incomplete")
        else:
            rows = None
        _need(isinstance(rows, list) and len(rows) <= 200, "native_job_list_invalid")
        candidates = []
        for row in rows:
            _need(isinstance(row, dict), "native_job_list_invalid")
            if row.get("source") != plan["source"]:
                continue
            job = self.get_job(row.get("id"))
            self.validate_job(job, plan)
            candidates.append(job)
        _need(len(candidates) <= 1, "native_duplicate_source_jobs")
        return candidates[0] if candidates else None

    def validate_job(self, job, prepared):
        plan = self._unwrap(prepared)
        _need(isinstance(job, dict) and _ID.fullmatch(str(job.get("id", "")))
              and job.get("status") in {"queued", "running", "succeeded", "failed", "cancelled", "interrupted"}
              and job.get("attempt") == 1 and job.get("parent_id") is None
              and all(job.get(k) == plan.get(k) for k in _BOUND_FIELDS),
              "native_job_plan_mismatch")
        if job["status"] == "succeeded":
            result = job.get("result")
            _need(isinstance(result, dict) and isinstance(job.get("operation_id"), str)
                  and _ID.fullmatch(job["operation_id"])
                  and result.get("operation_id") == job["operation_id"]
                  and result.get("status") == "completed"
                  and all(result.get(k) == job.get(k) for k in _BOUND_FIELDS
                          if k != "actions"), "native_job_result_mismatch")
            expected_assets = {a["kind"]: a for a in plan["assets"]}
            actual_assets = result.get("assets")
            _need(isinstance(actual_assets, list) and len(actual_assets) == len(expected_assets),
                  "native_job_result_assets_missing")
            for asset in actual_assets:
                expected = expected_assets.get(asset.get("kind"))
                _need(expected and asset.get("target") == expected["target"]
                      and asset.get("watermarks") == expected.get("watermarks")
                      and (expected.get("action") == "keep" or
                           (isinstance(asset.get("bytes"), int) and asset["bytes"] > 0
                            and isinstance(asset.get("width"), int) and asset["width"] > 0
                            and isinstance(asset.get("height"), int) and asset["height"] > 0)),
                      "native_job_asset_mismatch")
            variants = plan.get("native_nfo_variants")
            if variants:
                key = json.dumps([a["target"] for a in actual_assets],
                                 ensure_ascii=False, separators=(",", ":"))
                _need(isinstance(variants, dict)
                      and result.get("nfo_preview") == variants.get(key)
                      and isinstance(result.get("nfo_preview"), str),
                      "native_job_nfo_preview_mismatch")
            else:
                _need(result.get("nfo_preview") == plan.get("nfo_preview")
                      and isinstance(result.get("nfo_preview"), str),
                      "native_job_nfo_preview_mismatch")
        elif job.get("result") is not None:
            raise NGiError("native_nonterminal_result_present")
        return job

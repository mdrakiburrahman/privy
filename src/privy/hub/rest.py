"""REST routes, the LLM quickstart, and the generated OpenAPI description.

Every ``/v1`` operation takes its arguments as query parameters, a JSON body, or
both. ``POST /v1/jobs`` and ``POST /v1/broadcasts`` also accept the code as the
raw request body when ``target`` (``targets``) is in the query string: the
easiest form to type in a shell. ``format=text`` answers with a plain-text
rendering instead of JSON, and ``stream=true`` streams a job's output live.
The REST-only ``GET /v1/relays`` credentials export is always JSON.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from privy._relay import mint_relay_sas
from privy.hub import dashboard, guide, render
from privy.hub.jobs import HubJob
from privy.hub.mcp import MCP_PATH, SUPPORTED_VERSIONS
from privy.hub.metrics import (
    DEFAULT_RANGE,
    RANGES,
    REPORT_RANGES,
    RESOLUTIONS,
    ReportSelection,
    public_report,
)
from privy.hub.responses import TEXT_TYPE, HttpResponse, error_response
from privy.hub.screens import CONTROL_ACTIONS, ScreenBridge
from privy.hub.service import (
    FORCE_RELEASE_OPERATION,
    INSTRUCTIONS,
    OPERATIONS,
    OPERATIONS_BY_NAME,
    PURPOSE_PARAM,
    SYNC_OPERATION,
    HubError,
    HubService,
    Param,
    _translated_errors,
)
from privy.hub.terminals import TerminalBridge

#: How often a live stream re-checks a job that produces no output.
STREAM_POLL_S = 1.0
#: The one route that is not a service operation: a job's output as a live text stream.
STREAM_JOB = "stream_job"
RELAYS_PATH = "/v1/relays"
RELAYS_OPERATION = "get_relay_credentials"
RELAYS_TITLE = "Get normalized Relay credentials per target (REST only)"
REST_OPERATIONS = {
    **OPERATIONS_BY_NAME,
    SYNC_OPERATION.name: SYNC_OPERATION,
    FORCE_RELEASE_OPERATION.name: FORCE_RELEASE_OPERATION,
}

_PATH_PARAM_RE = re.compile(r"\{(\w+)\}")
_UI_LOG_RE = re.compile(r"/ui/jobs/([^/]+)/log")
_HOST_RE = re.compile(r"[A-Za-z0-9.\-]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?")
_TRUE = ("true", "1", "yes", "on", "")
_FALSE = ("false", "0", "no", "off")


@dataclass(frozen=True)
class Route:
    """A REST endpoint backed by one hub operation."""

    method: str
    path: str
    operation: str
    #: Query argument that, when present, makes the request body the code to run.
    raw_anchor: str | None = None
    #: Whether ``stream=true`` turns the answer into a live stream of the job's output.
    streams: bool = False

    @property
    def path_params(self) -> list[str]:
        return _PATH_PARAM_RE.findall(self.path)

    @property
    def regex(self) -> re.Pattern[str]:
        def group(match: re.Match[str]) -> str:
            name = match.group(1)
            # Target ids contain '/', so {target} swallows the rest of the path.
            return f"(?P<{name}>.+)" if name == "target" else f"(?P<{name}>[^/]+)"

        return re.compile(
            _PATH_PARAM_RE.sub(group, re.escape(self.path).replace(r"\{", "{").replace(r"\}", "}"))
        )


ROUTES: tuple[Route, ...] = (
    Route("POST", "/v1/clients", "register_client"),
    Route("GET", "/v1/clients", "list_clients"),
    Route("GET", "/v1/clients/{client_id}", "get_client"),
    Route("DELETE", "/v1/clients/{client_id}", "delete_client"),
    Route("GET", "/v1/groups", "list_groups"),
    Route("POST", "/v1/leases", "acquire_lease"),
    Route("GET", "/v1/leases", "list_leases"),
    Route("GET", "/v1/leases/{lease_id}", "get_lease"),
    Route("POST", "/v1/leases/{lease_id}/renew", "renew_lease"),
    Route("DELETE", "/v1/leases/{lease_id}", "release_lease"),
    Route("POST", "/v1/leases/{lease_id}/force-release", FORCE_RELEASE_OPERATION.name),
    Route("GET", "/v1/targets", "list_targets"),
    Route("GET", "/v1/purposes", "get_purpose_history"),
    Route("GET", "/v1/targets/{target}", "get_target"),
    Route("POST", "/v1/jobs", "run", raw_anchor="target", streams=True),
    Route("GET", "/v1/jobs", "list_jobs"),
    Route("GET", "/v1/jobs/{job_id}", "get_job", streams=True),
    Route("GET", "/v1/jobs/{job_id}/stream", STREAM_JOB),
    Route("GET", "/v1/jobs/{job_id}/output", "read_job_output"),
    Route("POST", "/v1/jobs/{job_id}/cancel", "cancel_job"),
    Route("POST", "/v1/broadcasts", "broadcast", raw_anchor="targets"),
    Route("GET", "/v1/broadcasts/{broadcast_id}", "get_broadcast"),
    Route("POST", "/v1/files/upload", "upload_file"),
    Route("POST", "/v1/files/download", "download_file"),
    Route("POST", "/v1/files/sync", SYNC_OPERATION.name),
)

_COMPILED = tuple((route, route.regex) for route in ROUTES)
_STREAM_TITLE = "Stream a job's output live"
_STREAM_DESCRIPTION = (
    "Follow a job like a local process: replays its output from the start, streams new stdout and "
    "stderr as they are produced (interleaved, in arrival order), and ends with a "
    "'[privy] job=<id> state=<state> exit=<code> duration=<s>s' line when the job finishes. "
    "Disconnecting does not stop the job."
)


def _invalid(message: str) -> HubError:
    return HubError(message, code="invalid_argument")


def _last(query: Mapping[str, list[str]], name: str, default: str) -> str:
    values = query.get(name)
    return values[-1] if values else default


def _flag(name: str, value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise _invalid(f"{name} must be true or false")


def _is_json(headers: Mapping[str, str]) -> bool:
    content_type = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    return content_type == "application/json" or content_type.endswith("+json")


def _decode_code(body: bytes) -> str:
    """The request body as text: UTF-8 (with or without BOM), or UTF-16 with a BOM."""
    try:
        if body.startswith((b"\xff\xfe", b"\xfe\xff")):
            return body.decode("utf-16")
        return body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _invalid(f"the request body must be UTF-8 text ({exc})") from None


def _json_object(body: bytes) -> dict[str, Any] | None:
    try:
        decoded = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _method_not_allowed(methods: list[str]) -> HttpResponse:
    allowed = sorted(set(methods))
    return error_response(
        405, "method_not_allowed", f"use {' or '.join(allowed)}", {"Allow": ", ".join(allowed)}
    )


def _same_origin_ui(headers: Mapping[str, str]) -> bool:
    origin = headers.get("Origin")
    host = headers.get("Host")
    if not origin or not host:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "http"
        and parsed.netloc.casefold() == host.casefold()
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )


# ---- live streams -------------------------------------------------------------


def _stream_header(job: HubJob) -> str:
    what = f"language={job.spec['language']}" if job.type == "exec" else f"type={job.type}"
    return f"[privy] job={job.id} target={job.target.id} {what}\n"


def _stream_trailer(job: HubJob) -> str:
    summary = job.summary()
    trailer = f"[privy] job={job.id} state={summary['state']}"
    if "exit_code" in summary:
        trailer += f" exit={summary['exit_code']}"
    if "duration_ms" in summary:
        trailer += f" duration={summary['duration_ms'] / 1000:.1f}s"
    if summary.get("error"):
        trailer += f" error={summary['error']}"
    return trailer + "\n"


def write_job_stream(
    job: HubJob,
    write: Callable[[bytes], None],
    *,
    poll_s: float = STREAM_POLL_S,
    usage: dict[str, Any] | None = None,
) -> None:
    """Write a job's output to ``write`` as it arrives, between a header and a trailer line."""
    write(_stream_header(job).encode("utf-8"))
    lease_warning = job.lease_warning if usage is None else usage.get("lease_warning")
    if lease_warning:
        warning = json.dumps(lease_warning, ensure_ascii=True, separators=(",", ":"))
        write(f"[privy] lease_warning={warning}\n".encode("ascii"))
    index = 0
    at_line_start = True
    while True:
        pieces, index, finished = job.next_pieces(index, poll_s)
        for piece in pieces:
            if piece.skipped:
                lost = (
                    "earlier output is"
                    if piece.skipped < 0
                    else f"{piece.skipped} earlier bytes of output are"
                )
                note = f"[privy] {lost} no longer kept by the hub\n"
                write((note if at_line_start else "\n" + note).encode("utf-8"))
                at_line_start = True
            if piece.data:
                write(piece.data)
                at_line_start = piece.data.endswith(b"\n")
        if finished:
            break
    trailer = _stream_trailer(job)
    write((trailer if at_line_start else "\n" + trailer).encode("utf-8", "backslashreplace"))


def _stream_response(job: HubJob, usage: dict[str, Any] | None = None) -> HttpResponse:
    return HttpResponse(
        200,
        headers={"X-Privy-Job-Id": job.id},
        content_type=TEXT_TYPE,
        stream=lambda write: write_job_stream(job, write, usage=usage),
        note=f"stream job={job.id}",
    )


# ---- dispatch -----------------------------------------------------------------


class RestApi:
    """Dispatch ``/``, ``/v1``, and ``/openapi.json`` requests."""

    def __init__(self, service: HubService) -> None:
        self.service = service
        self.terminals = TerminalBridge(service)
        self.screens = ScreenBridge(service)
        self.base_url = "http://127.0.0.1"

    def base_url_for(self, headers: Mapping[str, str]) -> str:
        """The URL the caller used to reach the hub, so examples work as written."""
        host = (headers.get("Host") or "").strip()
        return f"http://{host}" if host and _HOST_RE.fullmatch(host) else self.base_url

    def handle(
        self,
        method: str,
        path: str,
        query: Mapping[str, list[str]],
        headers: Mapping[str, str],
        body: bytes,
    ) -> HttpResponse:
        base_url = self.base_url_for(headers)
        if path == "/v1/relay-sas":
            return self.mint_relay_sas(method, query, headers, body)
        terminal_response = self.terminals.route(method, path, headers, body, query=query)
        if terminal_response is not None:
            return terminal_response
        screen_response = self.screens.route(method, path, headers, body, query=query)
        if screen_response is not None:
            return screen_response
        ui = dashboard.PAGES
        documents: dict[str, Callable[[], HttpResponse]] = {
            "/": lambda: self.home(query, headers, base_url),
            "/favicon.svg": dashboard.favicon_response,
            "/llms.txt": lambda: HttpResponse(200, text=guide.quickstart(self.service, base_url)),
            "/ui/": lambda: dashboard.render(self.service, "overview", query, base_url),
            **{
                path: (lambda page=page: dashboard.render(self.service, page, query, base_url))
                for page, (path, _) in ui.items()
            },
            "/v1/stats": lambda: self.stats(query),
            "/v1": lambda: HttpResponse(200, self.capabilities(base_url)),
            "/v1/": lambda: HttpResponse(200, self.capabilities(base_url)),
            "/openapi.json": lambda: HttpResponse(200, openapi_document(self.service, base_url)),
            RELAYS_PATH: lambda: self.credentials(query),
        }
        if path in documents:
            if method not in ("GET", "HEAD"):
                return _method_not_allowed(["GET", "HEAD"])
            return documents[path]()
        log_match = _UI_LOG_RE.fullmatch(path)
        if log_match is not None:
            if method not in ("GET", "HEAD"):
                return _method_not_allowed(["GET", "HEAD"])
            return dashboard.raw_log(self.service, unquote(log_match.group(1)))

        allowed: list[str] = []
        for route, regex in _COMPILED:
            match = regex.fullmatch(path)
            if match is None:
                continue
            if route.method != method:
                allowed.append(route.method)
                continue
            return self._dispatch(route, match.groupdict(), query, headers, body)
        if allowed:
            return _method_not_allowed(allowed)
        return error_response(404, "not_found", f"no route for {method} {path}; GET / explains the API")

    @staticmethod
    def mint_relay_sas(
        method: str, query: Mapping[str, list[str]], headers: Mapping[str, str], body: bytes
    ) -> HttpResponse:
        if method != "POST":
            return _method_not_allowed(["POST"])
        if headers.get("X-Privy-UI") != "1" or not _same_origin_ui(headers):
            return error_response(
                403, "forbidden_origin", "Use the same-origin dashboard to generate a SAS token."
            )
        if query:
            return error_response(
                400, "invalid_argument", "Send credentials only in the JSON body, not the URL."
            )
        try:
            data = _json_object(body)
            if data is None or set(data) - {"connection_string", "entity_path", "ttl_seconds"}:
                raise ValueError(
                    "Provide connection_string, optional entity_path, and ttl_seconds in a JSON object."
                )
            result = mint_relay_sas(
                data.get("connection_string"),
                data.get("entity_path"),
                data.get("ttl_seconds", 21600),
            )
        except HubError:
            return error_response(400, "invalid_json", "Provide a valid JSON object.")
        except ValueError as exc:
            return error_response(400, "invalid_argument", str(exc))
        return HttpResponse(200, result)

    def home(self, query: Mapping[str, list[str]], headers: Mapping[str, str], base_url: str) -> HttpResponse:
        """The dashboard for browsers, the Markdown quickstart for everything else (curl, LLMs)."""
        if "text/html" in (headers.get("Accept") or "").lower():
            return dashboard.render(self.service, "overview", query, base_url)
        response = HttpResponse(200, text=guide.quickstart(self.service, base_url))
        response.headers["Vary"] = "Accept"
        return response

    def stats(self, query: Mapping[str, list[str]]) -> HttpResponse:
        try:
            if set(query) - {"range", "start", "end", "resolution"}:
                raise ValueError("this endpoint accepts only range, start, end and resolution")
            selection = ReportSelection.parse(query)
        except ValueError as exc:
            return error_response(400, "invalid_argument", str(exc))
        return HttpResponse(200, public_report(dashboard.build_report(self.service, selection=selection)))

    def credentials(self, query: Mapping[str, list[str]]) -> HttpResponse:
        if set(query) - {"format"} or _last(query, "format", "json") != "json":
            return error_response(400, "invalid_argument", "this endpoint accepts only format=json")
        loaded, current = self.service.registry.store.credentials_snapshot()
        if loaded is None:
            return error_response(
                503, "credentials_unavailable", "No valid relays configuration has been loaded"
            )
        targets = []
        for target in loaded.targets:
            credentials = (
                {"token": target.token}
                if target.token is not None
                else {"keyrule": target.keyrule, "key": target.key}
            )
            targets.append(
                {
                    "id": target.id,
                    "relay": target.relay,
                    "namespace": target.namespace,
                    "path": target.path,
                    **credentials,
                }
            )
        stale = not current.file_exists or current.error is not None
        payload: dict[str, Any] = {"targets": targets, "stale": stale}
        if stale:
            payload["warning"] = (
                "The relays file is unavailable or invalid; using the last valid credentials."
            )
        return HttpResponse(200, payload)

    def _dispatch(
        self,
        route: Route,
        path_values: Mapping[str, str],
        query: Mapping[str, list[str]],
        headers: Mapping[str, str],
        body: bytes,
    ) -> HttpResponse:
        text = False
        origin = "ui" if headers.get("X-Privy-UI") == "1" else "rest"
        try:
            output_format = _last(query, "format", "json").strip().lower()
            if output_format not in ("json", "text"):
                raise _invalid("format must be json or text")
            text = output_format == "text"
            stream = route.streams and _flag("stream", _last(query, "stream", "false"))
            args = self._arguments(route, path_values, query, headers, body)
            if (
                origin == "ui"
                and route.operation in {"acquire_lease", "renew_lease"}
                and not _same_origin_ui(headers)
            ):
                return error_response(
                    403, "forbidden_origin", "Manual leases require a same-origin dashboard request"
                )
            if route.operation == STREAM_JOB:
                if set(args) - {"job_id", "lease_id"}:
                    raise _invalid(
                        f"unknown argument(s) for stream_job: {', '.join(sorted(set(args) - {'job_id', 'lease_id'}))}"
                    )
                return _stream_response(
                    *self.service.job_usage(args["job_id"], lease_id=args.get("lease_id"), origin=origin)
                )
            if route.operation == FORCE_RELEASE_OPERATION.name:
                args = FORCE_RELEASE_OPERATION.parse(args)
                if headers.get("X-Privy-UI") != "1" or not _same_origin_ui(headers):
                    return error_response(
                        403,
                        "forbidden_origin",
                        "Force-release requires a same-origin dashboard request with X-Privy-UI: 1",
                    )
                result = self.service._op_force_release_lease(
                    origin="rest",
                    lease_id=args["lease_id"],
                    require_unpinned=args["require_unpinned"],
                )
                if text:
                    return HttpResponse(
                        200,
                        text=render.render(route.operation, result, transport="rest"),
                    )
                return HttpResponse(200, result)
            if route.operation == "list_jobs" and route.method == "GET":
                header_lease = headers.get("X-Privy-Lease")
                if header_lease:
                    with _translated_errors():
                        self.service.leases.touch(header_lease)
            if stream and route.operation == "run":
                return _stream_response(self.service.start_run(args, origin=origin))
            if stream:
                OPERATIONS_BY_NAME[route.operation].parse(args)
                return _stream_response(
                    *self.service.job_usage(args["job_id"], lease_id=args.get("lease_id"), origin=origin)
                )
            if route.operation == SYNC_OPERATION.name:
                result = self.service.start_sync(args, origin=origin)
            else:
                result = self.service.invoke(route.operation, args, origin=origin)
        except HubError as exc:
            error = exc.to_dict()
            if text:
                return HttpResponse(exc.status, text=render.render_error(error), note=exc.code)
            return HttpResponse(exc.status, {"error": error}, note=exc.code)
        if route.operation == SYNC_OPERATION.name:
            status = 202
        elif route.operation in {"register_client", "acquire_lease"} and result.get("created"):
            status = 201
        else:
            status = 200
        response_headers = {"Location": f"/v1/jobs/{result['job_id']}"} if status == 202 else {}
        if text:
            operation = "get_job" if route.operation == SYNC_OPERATION.name else route.operation
            return HttpResponse(
                status, text=render.render(operation, result, transport="rest"), headers=response_headers
            )
        return HttpResponse(status, result, headers=response_headers)

    @staticmethod
    def _arguments(
        route: Route,
        path_values: Mapping[str, str],
        query: Mapping[str, list[str]],
        headers: Mapping[str, str],
        body: bytes,
    ) -> dict[str, Any]:
        operation = REST_OPERATIONS.get(route.operation)
        arrays = {param.name for param in operation.params if param.type == "array"} if operation else set()
        presentation = {"format", "stream"} if route.streams or route.operation == STREAM_JOB else {"format"}
        args: dict[str, Any] = {}
        for name, values in query.items():
            if name not in presentation:
                args[name] = values if name in arrays else values[-1]
        if route.method == "POST" and body.strip():
            decoded = None
            raw = route.raw_anchor is not None and route.raw_anchor in args and not _is_json(headers)
            if raw and body.lstrip().startswith(b"{"):
                # A JSON object carrying the code was clearly not meant to be run as code.
                decoded = _json_object(body)
                raw = decoded is None or "code" not in decoded
            if raw:
                if "code" in args:
                    raise _invalid("send the code as the request body or as the code parameter, not both")
                args["code"] = _decode_code(body)
            else:
                decoded = decoded if decoded is not None else _json_object(body)
                if decoded is None:
                    hint = (
                        f"; to send raw code instead, put {route.raw_anchor} in the query string"
                        if route.raw_anchor
                        else ""
                    )
                    raise HubError(f"the request body must be a JSON object{hint}", code="invalid_json")
                for name, value in decoded.items():
                    if name in args:
                        raise _invalid(f"{name} was sent both in the query string and in the body")
                    args[name] = value
        if route.operation in {
            "run",
            "broadcast",
            STREAM_JOB,
            "get_job",
            "read_job_output",
            "cancel_job",
            "get_broadcast",
            "upload_file",
            "download_file",
            SYNC_OPERATION.name,
        }:
            header_lease = headers.get("X-Privy-Lease")
            if header_lease:
                if "lease_id" in args and args["lease_id"] != header_lease:
                    raise _invalid("lease_id conflicts with X-Privy-Lease")
                args.setdefault("lease_id", header_lease)
        if route.raw_anchor and route.raw_anchor in args and "code" not in args:
            raise _invalid(
                f"send the code to run as the request body ({route.raw_anchor} is in the query string)"
            )
        for name, value in path_values.items():
            if name in args:
                raise _invalid(f"{name} is taken from the URL path; do not repeat it")
            args[name] = unquote(value)
        return args

    def capabilities(self, base_url: str) -> dict[str, Any]:
        return {
            "name": "privy-hub",
            "version": self.service.version,
            "description": "Run PowerShell, Bash, or Python on remote machines (privy listeners behind "
            "Azure Relay) from this computer, with live output.",
            "authentication": "none",
            "quickstart": f"{base_url}/",
            "openapi": f"{base_url}/openapi.json",
            "health": f"{base_url}/healthz",
            "dashboard": f"{base_url}/ui",
            "stats": f"{base_url}/v1/stats",
            "relay_credentials": {
                "endpoint": f"{base_url}{RELAYS_PATH}",
                "method": "GET",
                "description": RELAYS_TITLE,
                "rest_only": True,
            },
            "terminals": {
                "endpoint": f"{base_url}/v1/terminals",
                "protocol_version": 1,
                "shells": ["powershell", "bash"],
                "rest_only": True,
                "requires": "listener capabilities.terminal version 1",
            },
            "screens": {
                "endpoint": f"{base_url}/v1/screens",
                "dashboard": f"{base_url}/ui/screen",
                "protocol_version": 1,
                "rest_only": True,
                "requires": "listener capabilities.screen version 1 (Windows interactive desktop)",
            },
            "mcp": {
                "endpoint": f"{base_url}{MCP_PATH}",
                "transport": "streamable-http",
                "protocol_versions": list(SUPPORTED_VERSIONS),
                "tools": [operation.name for operation in OPERATIONS],
            },
            "operations": [
                {
                    "name": route.operation,
                    "title": _title(route),
                    "method": route.method,
                    "path": route.path,
                    "read_only": route.operation == STREAM_JOB or REST_OPERATIONS[route.operation].read_only,
                }
                for route in ROUTES
            ],
            "instructions": INSTRUCTIONS,
            "status": self.service.summary(),
        }


def _title(route: Route) -> str:
    return _STREAM_TITLE if route.operation == STREAM_JOB else REST_OPERATIONS[route.operation].title


_SCREEN_SETTINGS: dict[str, Any] = {
    "display": {
        "type": ["integer", "null"],
        "minimum": 0,
        "maximum": 64,
        "description": "1-based display index from the listener's layout; 0 is all displays; null is the primary.",
    },
    "view_only": {"type": "boolean", "default": False},
    "quality": {"type": "string", "enum": ["auto", "speed", "quality"], "default": "auto"},
    "max_width": {"type": "integer", "minimum": 64, "maximum": 16384, "default": 1920},
    "max_height": {"type": "integer", "minimum": 64, "maximum": 16384, "default": 1080},
    "fps": {"type": "integer", "minimum": 1, "maximum": 30, "default": 20},
    "clipboard": {
        "type": "boolean",
        "default": True,
        "description": "Send remote clipboard text to the viewer after a remote copy.",
    },
}


def _screen_paths(example: guide.Example) -> dict[str, Any]:
    """OpenAPI paths for the REST-only Screen Control bridge (protocol v1)."""
    owner = {"owner": {"type": "string", "minLength": 16, "maxLength": 128}}
    actions: dict[str, tuple[str, dict[str, Any], list[str], str]] = {
        "open": (
            "Open a Screen Control session",
            {
                **owner,
                "target": {"type": "string"},
                "request_id": {"type": "string", "minLength": 16, "maxLength": 128},
                "purpose": PURPOSE_PARAM.json_schema(),
                "lease_id": {"type": "string", "description": "Lease id for this screen's target."},
                **_SCREEN_SETTINGS,
            },
            ["owner", "target", "request_id"],
            "Opens a Relay WebSocket to a listener that advertises capabilities.screen version 1 and "
            "returns its display layout, the stream size and epoch, and its Downloads folder.",
        ),
        "stream": (
            "Stream a Screen Control session",
            owner,
            ["owner"],
            "Chunked application/octet-stream of messages: a kind byte (1 JSON, 2 binary screen update), a "
            "4-byte big-endian length, then the payload. Opening a new stream replaces the old one and asks "
            "the listener for a full frame.",
        ),
        "input": (
            "Send pointer and keyboard input",
            {
                **owner,
                "seq": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Increasing per session; repeats are ignored.",
                },
                "epoch": {
                    "type": "integer",
                    "description": "Stream epoch the pointer coordinates belong to.",
                },
                "events": {"type": "array", "maxItems": 512, "items": {"type": "object"}},
                "ack": {"type": "integer", "minimum": 0, "description": "Last rendered screen update."},
            },
            ["owner", "seq"],
            "Events: move, down, up, wheel (x, y in stream pixels), key (KeyboardEvent.code, down), text, "
            "locks, and release (lets go of every pressed key and button).",
        ),
        "control": (
            "Change Screen Control settings or the clipboard",
            {
                **owner,
                "action": {"type": "string", "enum": list(CONTROL_ACTIONS)},
                "text": {
                    "type": "string",
                    "description": "Clipboard text for action=clipboard (512 KiB max).",
                },
                **_SCREEN_SETTINGS,
            },
            ["owner", "action"],
            "settings, refresh (full frame), clipboard (set remote text), clipboard_get, pause, resume, presence.",
        ),
        "files": (
            "Upload a dropped file to the remote machine",
            {
                **owner,
                "action": {"type": "string", "enum": ["begin", "chunk", "commit", "cancel"]},
                "name": {"type": "string"},
                "size": {"type": "integer", "minimum": 0},
                "upload_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "data_b64": {"type": "string", "description": "At most 4 MiB per chunk, in order."},
                "directory": {"type": "string", "description": "Absolute Windows folder for commit."},
                "overwrite": {"type": "boolean", "default": False},
            },
            ["owner", "action"],
            "Stages the file on the hub in chunks, then commit starts the verified, resumable upload_file job "
            "and returns its job_id. Existing files are never replaced unless overwrite is true.",
        ),
        "close": ("Close a Screen Control session", owner, ["owner"], "Ends the session and releases input."),
    }
    paths: dict[str, Any] = {}
    for action, (summary, properties, required, description) in actions.items():
        path = "/v1/screens" if action == "open" else f"/v1/screens/{{screen_id}}/{action}"
        spec: dict[str, Any] = {
            "operationId": f"screen_{action}",
            "summary": summary,
            "description": "REST-only Screen Control protocol v1 for the dashboard. " + description,
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "required": required, "properties": properties},
                    }
                },
            },
            "responses": {
                "200": {"description": "OK", "content": {"application/json": {"schema": {"type": "object"}}}},
                **{
                    str(status): {"$ref": "#/components/responses/Error"}
                    for status in (400, 403, 404, 409, 410, 413, 415, 429, 502)
                },
            },
        }
        if action == "open":
            spec["requestBody"]["content"]["application/json"]["example"] = {
                "target": example.target_id,
                "owner": "example-owner-0123456789",
                "request_id": "example-request-0123456789",
                "view_only": True,
                "purpose": guide.EXAMPLE_PURPOSE,
            }
        else:
            spec["parameters"] = [
                {"name": "screen_id", "in": "path", "required": True, "schema": {"type": "string"}}
            ]
        if action == "stream":
            spec["responses"]["200"] = {
                "description": "Live session messages",
                "content": {"application/octet-stream": {}},
            }
        paths[path] = {"post": spec}
    return paths


# ---- OpenAPI ------------------------------------------------------------------

_FORMAT_PARAM: dict[str, Any] = {
    "name": "format",
    "in": "query",
    "required": False,
    "description": "json (default) or text: a compact plain-text answer, like a terminal would show.",
    "schema": {"type": "string", "enum": ["json", "text"], "default": "json"},
}
_STREAM_PARAM: dict[str, Any] = {
    "name": "stream",
    "in": "query",
    "required": False,
    "description": "true streams the job's output live as text/plain, like a local process: a "
    "'[privy] job=<id> ...' line, stdout and stderr as they are produced, then "
    "'[privy] job=<id> state=<state> exit=<code> duration=<s>s'. Use curl -N (no buffering).",
    "schema": {"type": "boolean", "default": False},
}


def _parameter(param: Param, location: str, *, required: bool) -> dict[str, Any]:
    schema = param.json_schema()
    description = schema.pop("description")
    entry: dict[str, Any] = {
        "name": param.name,
        "in": location,
        "required": required,
        "description": description,
        "schema": schema,
    }
    if param.type == "array":
        entry.update(style="form", explode=param.name != "targets")
    return entry


def _response(samples: Mapping[str, Any], *, json_body: bool = True) -> dict[str, Any]:
    content: dict[str, Any] = {}
    if json_body:
        content["application/json"] = {"schema": {"type": "object"}}
        if "response" in samples:
            content["application/json"]["example"] = samples["response"]
    content["text/plain"] = {"schema": {"type": "string"}}
    if "text" in samples:
        content["text/plain"]["example"] = samples["text"]
    return {"description": "Success", "content": content}


def _operation_spec(route: Route, base_url: str, example: guide.Example) -> dict[str, Any]:
    samples = guide.examples(route.operation, base_url, example)
    if route.operation == STREAM_JOB:
        spec: dict[str, Any] = {
            "operationId": STREAM_JOB,
            "summary": _STREAM_TITLE,
            "description": _STREAM_DESCRIPTION,
            "parameters": [
                {
                    "name": "job_id",
                    "in": "path",
                    "required": True,
                    "description": "Job id returned by run.",
                    "schema": {"type": "string"},
                },
                {"name": "lease_id", "in": "query", "required": False, "schema": {"type": "string"}},
                {
                    "name": "X-Privy-Lease",
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string"},
                },
            ],
            "responses": {
                "200": _response(samples, json_body=False),
                "default": {"$ref": "#/components/responses/Error"},
            },
        }
    else:
        operation = REST_OPERATIONS[route.operation]
        path_names = set(route.path_params)
        parameters: list[dict[str, Any]] = []
        for param in operation.params:
            if param.name in path_names:
                entry = _parameter(param, "path", required=True)
                if param.name == "target":
                    entry["description"] += " The '/' of a full id may be sent literally or as %2F."
                parameters.append(entry)
            elif route.method == "GET":
                parameters.append(_parameter(param, "query", required=param.required))
            elif param.name != "code":
                parameters.append(_parameter(param, "query", required=False))
        if route.operation in {
            "run",
            "broadcast",
            "get_job",
            "read_job_output",
            "cancel_job",
            "list_jobs",
            "get_broadcast",
            "upload_file",
            "download_file",
            SYNC_OPERATION.name,
        }:
            parameters.append(
                {
                    "name": "X-Privy-Lease",
                    "in": "header",
                    "required": False,
                    "description": (
                        "Touch/renew this lease while listing jobs; it is not a list filter."
                        if route.operation == "list_jobs"
                        else "Lease id alternative to the lease_id argument."
                    ),
                    "schema": {"type": "string"},
                }
            )
        if route.operation in {FORCE_RELEASE_OPERATION.name, "acquire_lease", "renew_lease"}:
            parameters.extend(
                [
                    {
                        "name": "Origin",
                        "in": "header",
                        "required": route.operation == FORCE_RELEASE_OPERATION.name,
                        "description": "Must match the dashboard origin when X-Privy-UI: 1 is supplied.",
                        "schema": {"type": "string"},
                    },
                    {
                        "name": "X-Privy-UI",
                        "in": "header",
                        "required": route.operation == FORCE_RELEASE_OPERATION.name,
                        "description": "Dashboard manual mode. Requires same-origin Origin.",
                        "schema": {"type": "string", "const": "1"},
                    },
                ]
            )
        parameters.append(_FORMAT_PARAM)
        if route.streams:
            parameters.append(_STREAM_PARAM)
        description = operation.description
        if route.raw_anchor:
            description += (
                f"\n\nSimplest form: put {route.raw_anchor} (and any other argument) in the query string and "
                "send the code as the raw request body. Or send every argument as a JSON object "
                "(Content-Type: application/json)."
            )
        elif route.method == "POST":
            description += "\n\nArguments may be sent as query parameters, as a JSON body, or both."
        spec = {
            "operationId": operation.name,
            "summary": operation.title,
            "description": description,
            "parameters": parameters,
            "responses": {"200": _response(samples), "default": {"$ref": "#/components/responses/Error"}},
        }
        if route.operation in {"list_clients", "list_groups", "list_leases"}:
            spec["responses"]["200"]["content"]["application/json"]["schema"] = {
                "type": "array",
                "items": {"type": "object"},
            }
        if route.operation in {"register_client", "acquire_lease"}:
            spec["responses"]["201"] = {
                **spec["responses"]["200"],
                "description": "Created",
            }
        if route.operation == SYNC_OPERATION.name:
            accepted = spec["responses"].pop("200")
            accepted.update(
                description="Accepted sync job; poll Location for progress or POST Location/cancel",
                headers={
                    "Location": {"schema": {"type": "string"}, "description": "Relative job status URL"}
                },
            )
            accepted["content"]["application/json"]["schema"] = {"$ref": "#/components/schemas/SyncJob"}
            spec["responses"]["202"] = accepted
        body_params = [param for param in operation.params if param.name not in path_names]
        if route.method == "POST" and body_params:
            content: dict[str, Any] = {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {param.name: param.json_schema() for param in body_params},
                        "required": [param.name for param in body_params if param.required],
                        "additionalProperties": False,
                    }
                }
            }
            if "request" in samples:
                content["application/json"]["example"] = samples["request"]
            if route.raw_anchor:
                content["text/plain"] = {
                    "schema": {
                        "type": "string",
                        "description": f"The code to run, when {route.raw_anchor} is in the query string.",
                    }
                }
                if "raw" in samples:
                    content["text/plain"]["example"] = samples["raw"]
            spec["requestBody"] = {"required": route.raw_anchor is not None, "content": content}
    code_samples = guide.code_samples(route.operation, base_url, example)
    if code_samples:
        spec["x-codeSamples"] = code_samples
    return spec


def _info_description(base_url: str, example: guide.Example) -> str:
    return (
        "Run PowerShell, Bash, or Python on remote machines from this computer and watch the output "
        "live, as if the machine were local. No authentication.\n\n"
        "Fastest start (the body is the code; the output streams back as it is produced):\n\n"
        f'    curl.exe -sN "{base_url}/v1/jobs?stream=true&target={example.machine}" '
        f"--data-binary '{example.code}'\n\n"
        f"GET {base_url}/ is a quickstart listing the machines online now. Every operation accepts "
        "format=text for a compact plain-text answer (except /v1/relays, which is JSON-only).\n\n"
        + INSTRUCTIONS
    )


def _document(operation_id: str, summary: str, description: str) -> dict[str, Any]:
    return {
        "get": {
            "operationId": operation_id,
            "summary": summary,
            "description": description,
            "responses": {
                "200": {"description": summary, "content": {"text/plain": {"schema": {"type": "string"}}}}
            },
        }
    }


def openapi_document(service: HubService, base_url: str) -> dict[str, Any]:
    """OpenAPI 3.1 description generated from the operation declarations, with live examples."""
    example = guide.example_for(service)
    paths: dict[str, dict[str, Any]] = {
        "/": _document(
            "quickstart",
            "Quickstart",
            "Markdown guide: the machines online now and copy-paste examples. Start here. "
            "Browsers (Accept: text/html) get the HTML dashboard instead.",
        ),
        "/llms.txt": _document("llms_txt", "Quickstart (llms.txt)", "The same guide as GET /."),
    }
    for route in ROUTES:
        paths.setdefault(route.path, {})[route.method.lower()] = _operation_spec(route, base_url, example)
    paths["/ui"] = {
        "get": {
            "operationId": "dashboard",
            "summary": "Control-plane dashboard (HTML)",
            "description": "Overview, per-HYCO usage with sparklines, jobs, and terminal-style logs. "
            "Sub-pages: /ui/hycos, /ui/jobs, /ui/logs, /ui/jobs/{job_id}/log (plain text). "
            "All data is held in the hub's memory.",
            "parameters": [
                {
                    "name": "range",
                    "in": "query",
                    "schema": {"type": "string", "enum": list(RANGES), "default": DEFAULT_RANGE},
                }
            ],
            "responses": {"200": {"description": "HTML page", "content": {"text/html": {}}}},
        }
    }
    paths["/v1/stats"] = {
        "get": {
            "operationId": "stats",
            "summary": "Hub usage metrics",
            "description": "Lifetime in-memory telemetry; request/probe samples reset on restart. "
            "Requested resolution is coarsened when necessary to stay within 1000 buckets; "
            "bucket_s reports the actual resolution and resolution_adjusted indicates coarsening.",
            "parameters": [
                {
                    "name": "range",
                    "in": "query",
                    "schema": {"type": "string", "enum": list(REPORT_RANGES), "default": DEFAULT_RANGE},
                },
                {
                    "name": "resolution",
                    "in": "query",
                    "schema": {"type": "string", "enum": list(RESOLUTIONS), "default": "auto"},
                },
                {
                    "name": "start",
                    "in": "query",
                    "description": "Inclusive ISO timestamp with timezone; required for range=custom.",
                    "schema": {"type": "string", "format": "date-time"},
                },
                {
                    "name": "end",
                    "in": "query",
                    "description": "Exclusive ISO timestamp with timezone; required for range=custom.",
                    "schema": {"type": "string", "format": "date-time"},
                },
            ],
            "responses": {
                "200": {"description": "Metrics report", "content": {"application/json": {}}},
                "400": {"$ref": "#/components/responses/Error"},
            },
        }
    }
    paths["/ui"]["get"]["parameters"] = paths["/v1/stats"]["get"]["parameters"]
    paths["/v1/relay-sas"] = {
        "post": {
            "operationId": "mint_relay_sas",
            "summary": "Generate an entity-scoped Relay SAS (dashboard only)",
            "description": "Signs locally using transient key-based connection-string input. Requires a "
            "same-origin Origin and X-Privy-UI: 1. No query parameters or storage. Inherits policy rights.",
            "parameters": [
                {"name": "Origin", "in": "header", "required": True, "schema": {"type": "string"}},
                {"name": "X-Privy-UI", "in": "header", "required": True, "schema": {"const": "1"}},
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["connection_string"],
                            "properties": {
                                "connection_string": {"type": "string", "writeOnly": True},
                                "entity_path": {"type": ["string", "null"]},
                                "ttl_seconds": {"type": "integer", "minimum": 1, "default": 21600},
                            },
                        }
                    }
                },
            },
            "responses": {
                "200": {
                    "description": "Bearer token, HTTPS sender URL, entity endpoint, and UTC expiry; never cache"
                },
                "400": {"$ref": "#/components/responses/Error"},
                "403": {"$ref": "#/components/responses/Error"},
            },
        }
    }
    paths["/v1"] = {
        "get": {
            "operationId": "capabilities",
            "summary": "Describe the hub",
            "description": "Endpoints, MCP details, usage instructions, and current status as JSON.",
            "responses": {"200": {"description": "Capabilities document"}},
        }
    }
    paths[RELAYS_PATH] = {
        "get": {
            "operationId": RELAYS_OPERATION,
            "summary": RELAYS_TITLE,
            "description": "Exports long-lived keys or pre-minted tokens from the configured relays file. "
            "Inherits namespace credentials and applies per-connection overrides. Does not probe listeners. "
            "On reload failure, serves the last valid credentials with stale=true and a warning. "
            "JSON-only; not exposed as an MCP tool. Local Host and same-origin browser checks apply.",
            "parameters": [
                {
                    **_FORMAT_PARAM,
                    "description": "Only JSON is supported for credential export.",
                    "schema": {"type": "string", "enum": ["json"], "default": "json"},
                }
            ],
            "responses": {
                "200": {
                    "description": "Normalized credentials; sensitive, never cache",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["targets", "stale"],
                                "properties": {
                                    "stale": {"type": "boolean"},
                                    "warning": {"type": "string"},
                                    "targets": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "required": ["id", "relay", "namespace", "path"],
                                            "properties": {
                                                name: {"type": "string"}
                                                for name in (
                                                    "id",
                                                    "relay",
                                                    "namespace",
                                                    "path",
                                                    "keyrule",
                                                    "key",
                                                    "token",
                                                )
                                            },
                                            "oneOf": [
                                                {
                                                    "required": ["keyrule", "key"],
                                                    "not": {"required": ["token"]},
                                                },
                                                {
                                                    "required": ["token"],
                                                    "not": {
                                                        "anyOf": [
                                                            {"required": ["keyrule"]},
                                                            {"required": ["key"]},
                                                        ]
                                                    },
                                                },
                                            ],
                                        },
                                    },
                                },
                            }
                        }
                    },
                },
                "403": {"$ref": "#/components/responses/Error"},
                "503": {"$ref": "#/components/responses/Error"},
                "default": {"$ref": "#/components/responses/Error"},
            },
        }
    }
    for action in ("open", "read", "write", "resize", "close"):
        path = "/v1/terminals" if action == "open" else f"/v1/terminals/{{session_id}}/{action}"
        properties: dict[str, Any] = {"owner": {"type": "string", "minLength": 16, "maxLength": 128}}
        required = ["owner"]
        if action == "open":
            properties.update(
                {
                    "target": {"type": "string"},
                    "shell": {"type": "string", "enum": ["powershell", "bash"]},
                    "request_id": {"type": "string", "minLength": 16, "maxLength": 128},
                    "purpose": PURPOSE_PARAM.json_schema(),
                    "lease_id": {"type": "string", "description": "Lease id for this terminal's target."},
                }
            )
            required += ["target", "shell", "request_id"]
        if action in ("open", "resize"):
            properties.update(
                {
                    "cols": {"type": "integer", "minimum": 2, "maximum": 500, "default": 80},
                    "rows": {"type": "integer", "minimum": 2, "maximum": 300, "default": 24},
                }
            )
        if action == "read":
            properties.update(
                {
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "wait_s": {"type": "number", "minimum": 0, "maximum": 2, "default": 1},
                    "max_bytes": {"type": "integer", "minimum": 1, "maximum": 32768, "default": 32768},
                }
            )
        if action == "write":
            properties.update(
                {
                    "seq": {"type": "integer", "minimum": 0},
                    "data_b64": {"type": "string", "maxLength": 43692},
                    "user_input": {"type": "boolean", "default": True},
                }
            )
            required += ["seq", "data_b64"]
        if action == "close":
            properties["target"] = {"type": "string", "description": "Required if closing a pending creation"}
        spec = {
            "operationId": f"terminal_{action}",
            "summary": f"{action.title()} a native interactive terminal",
            "description": "REST-only, owner-scoped terminal protocol v1. Requires an explicitly capable listener. "
            "Uses real PowerShell/Bash PTY sessions, not one-shot jobs. Local Host and same-origin checks apply.",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "required": required, "properties": properties},
                    }
                },
            },
            "responses": {
                "200": {
                    "description": "Terminal state, output watermark, input acknowledgement, and idle time",
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                **{
                    str(status): {"$ref": "#/components/responses/Error"}
                    for status in (400, 403, 404, 409, 410, 415, 429, 502)
                },
            },
        }
        if action == "open":
            spec["parameters"] = [
                {"name": "lease_id", "in": "query", "required": False, "schema": {"type": "string"}},
                {
                    "name": "X-Privy-Lease",
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string"},
                },
            ]
        if action != "open":
            spec["parameters"] = [
                {"name": "session_id", "in": "path", "required": True, "schema": {"type": "string"}}
            ]
        else:
            spec["requestBody"]["content"]["application/json"]["example"] = {
                "target": example.target_id,
                "shell": "powershell" if example.language == "powershell" else "bash",
                "owner": "example-owner-0123456789",
                "request_id": "example-request-0123456789",
                "purpose": guide.EXAMPLE_PURPOSE,
            }
            spec["description"] += " Optional purpose is hub-only metadata; history resets on hub restart."
        paths[path] = {"post": spec}
    paths.update(_screen_paths(example))
    paths["/healthz"] = {
        "get": {
            "operationId": "health",
            "summary": "Liveness check",
            "responses": {"200": {"description": "The hub is running"}},
        }
    }
    paths[MCP_PATH] = {
        "post": {
            "operationId": "mcp",
            "summary": "Model Context Protocol endpoint (Streamable HTTP)",
            "description": "JSON-RPC 2.0. Exposes every operation as an MCP tool. Tool calls that send a "
            "progressToken and accept text/event-stream get live progress notifications.",
            "responses": {"200": {"description": "JSON-RPC response"}, "202": {"description": "Accepted"}},
        }
    }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "privy hub",
            "version": service.version,
            "description": _info_description(base_url, example),
        },
        "servers": [{"url": base_url}],
        "components": {
            "schemas": {
                "SyncProgress": {
                    "type": "object",
                    "required": ["phase"],
                    "properties": {
                        "phase": {
                            "type": "string",
                            "enum": ["queued", "scanning", "preparing", "uploading", "completed"],
                        },
                        "current_path": {"type": ["string", "null"]},
                        **{
                            name: {"type": "integer", "minimum": 0}
                            for name in (
                                "files_total",
                                "files_done",
                                "files_copied",
                                "files_skipped",
                                "directories_total",
                                "bytes_total",
                                "bytes_done",
                                "bytes_copied",
                            )
                        },
                    },
                },
                "SyncJob": {
                    "type": "object",
                    "required": [
                        "job_id",
                        "target",
                        "type",
                        "state",
                        "done",
                        "local_path",
                        "remote_path",
                        "destination_type",
                        "progress",
                    ],
                    "properties": {
                        "job_id": {"type": "string"},
                        "target": {"type": "string"},
                        "type": {"const": "sync"},
                        "state": {
                            "type": "string",
                            "enum": ["queued", "running", "succeeded", "failed", "cancelled", "error"],
                        },
                        "done": {"type": "boolean"},
                        "local_path": {"type": "string"},
                        "remote_path": {"type": "string"},
                        "destination_type": {"type": "string", "enum": ["directory", "file"]},
                        "progress": {"$ref": "#/components/schemas/SyncProgress"},
                        "result": {"$ref": "#/components/schemas/SyncProgress"},
                        "error": {"type": "string"},
                        "exit_code": {"type": "integer"},
                        "duration_ms": {"type": "integer"},
                        "next_step": {"type": "string"},
                    },
                },
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {
                            "type": "object",
                            "properties": {
                                "code": {"type": "string"},
                                "message": {"type": "string"},
                                "details": {},
                            },
                            "required": ["code", "message"],
                        }
                    },
                    "required": ["error"],
                },
            },
            "responses": {
                "Error": {
                    "description": "Error: JSON, or text with format=text",
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Error"}},
                        "text/plain": {"schema": {"type": "string"}},
                    },
                }
            },
        },
        "paths": paths,
    }

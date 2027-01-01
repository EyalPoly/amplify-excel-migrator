"""Review of the pipeline's proposals in the app's Import review page.

The page runs in the person's browser and talks to a server that only this computer can reach. Every request needs
the secret of the printed link, so another website or program can neither read the workbook's values nor answer.
"""

import json
import math
import secrets
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from amplify_excel_migrator.agent.models import (
    AgentEvent,
    ApprovalResult,
    ChangeProposal,
    ColumnRenameProposal,
    GroupSplitProposal,
    NewRecordDecision,
    NewRecordProposal,
    ValueMappingProposal,
)

_MAX_BODY = 1_000_000
_UNANSWERED = object()


def app_origin(app_url: str) -> str:
    """The origin a browser sends for the app; ValueError when its pages could not be trusted with the workbook."""
    parts = urlsplit(app_url)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise ValueError(f"The app address must start with https:// (or http://localhost): {app_url}")
    return f"{parts.scheme}://{parts.netloc}".lower()


def plain(value: Any) -> Any:
    """Cell values as JSON can hold them: a browser rejects NaN, and dates and numpy numbers have no JSON form."""
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if value is None or isinstance(value, (str, bool, int, float)) else str(value)


class WebApprovalHandler:
    def __init__(self, app_url: str, backend: str, dry_run: bool = False):
        self._origin = app_origin(app_url)
        self._app_url = app_url.split("#")[0].rstrip("/")
        self._backend = backend
        self._dry_run = dry_run
        self._token = secrets.token_urlsafe(24)
        # (model, name) of the records confirmed in a list, so that adding them does not ask again.
        self.confirmed_records: Set[Tuple[str, str]] = set()

        self._changed = threading.Condition()
        self._last_id = 0
        self._request: Optional[Dict[str, Any]] = None
        self._read: Callable[[Dict[str, Any]], Any] = lambda body: None
        self._answer: Any = _UNANSWERED
        self._links: List[Dict[str, Any]] = []
        self._result: Optional[Dict[str, Any]] = None
        self._result_seen = threading.Event()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def link(self) -> str:
        # After the `#`, so the browser never sends it to the app's server.
        return f"{self._app_url}/#/import-review?connect={self.port}.{self._token}"

    # --- the pipeline's side

    def review_changes(self, proposal: ChangeProposal) -> ApprovalResult:
        return self._approve(
            proposal.summary,
            [
                {
                    "id": c.id,
                    "where": f"{c.sheet_name}.{c.column}, row {c.row}",
                    "before": c.current_value,
                    "after": c.proposed_value,
                    "rows": 1,
                }
                for c in proposal.changes
            ],
        )

    def review_renames(self, proposal: ColumnRenameProposal) -> ApprovalResult:
        return self._approve(
            proposal.summary,
            [
                {
                    "id": r.id,
                    "where": f"Column in {r.sheet_name}",
                    "before": r.current_name,
                    "after": r.new_name,
                    "rows": None,
                }
                for r in proposal.renames
            ],
        )

    def review_value_mappings(self, proposal: ValueMappingProposal) -> ApprovalResult:
        return self._approve(
            proposal.summary,
            [
                {
                    "id": m.id,
                    "where": f"{m.sheet_name}.{m.column}",
                    "before": m.from_value,
                    "after": m.to_value,
                    "rows": m.rows,
                }
                for m in proposal.mappings
            ],
        )

    def review_upload(self, plan_summary: Dict[str, int]) -> Set[str]:
        if self._dry_run:
            return set()

        def read(body: Dict[str, Any]) -> Set[str]:
            return set(_known_ids(body["sheets"], list(plan_summary)))

        sheets = [{"name": name, "records": count} for name, count in plan_summary.items()]
        selected: Set[str] = self._ask("upload", {"sheets": sheets, "links": self._links}, read)
        return selected

    def answer(self, question: str, choices: Optional[List[str]] = None) -> str:
        answer: str = self._ask(
            "question", {"question": question, "choices": choices or []}, lambda body: _text(body["text"]).strip()
        )
        return answer

    def split_groups(self, proposal: GroupSplitProposal) -> Optional[List[Dict[str, Any]]]:
        def read(body: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
            groups = body["groups"]
            if groups is not None and not (isinstance(groups, list) and all(isinstance(g, dict) for g in groups)):
                raise ValueError("groups")
            return groups

        saved: Optional[List[Dict[str, Any]]] = self._ask("groups", {"proposal": asdict(proposal)}, read)
        return saved

    def review_new_records(self, proposal: NewRecordProposal) -> Dict[str, NewRecordDecision]:
        records = {record.id: record for record in proposal.records}

        def read(body: Dict[str, Any]) -> Dict[str, NewRecordDecision]:
            decisions = {}
            for record_id in _known_ids(list(body["decisions"]), list(records)):
                given = body["decisions"][record_id]
                action = given["action"]
                if action not in ("add", "use", "skip"):
                    raise ValueError("action")
                decisions[record_id] = NewRecordDecision(action, _text(given["name"]) if action == "use" else None)
            return decisions

        decisions: Dict[str, NewRecordDecision] = self._ask("new_records", {"proposal": asdict(proposal)}, read)
        self.confirmed_records |= {
            (records[key].model, records[key].name) for key, decision in decisions.items() if decision.action == "add"
        }
        return decisions

    def confirm(self, question: str) -> bool:
        def read(body: Dict[str, Any]) -> bool:
            if not isinstance(body["yes"], bool):
                raise ValueError("yes")
            return body["yes"]

        yes: bool = self._ask("confirm", {"question": question}, read)
        return yes

    def on_event(self, event: AgentEvent) -> None:
        if event.kind == "fk_links":
            self._links = [
                {
                    "where": f"{sheet_name}.{link['column']}",
                    "before": link["value"],
                    "after": link["record_name"],
                    "rows": link["rows"],
                }
                for sheet_name, links in event.payload["sheets"].items()
                for link in links
            ]

    def finish(self, result: Dict[str, Any], wait: float = 5.0) -> None:
        """Leave the page a moment to collect the result before the program ends and the server with it."""
        with self._changed:
            self._request = None
            self._result = plain(result)
        self._result_seen.wait(wait)
        self._server.shutdown()
        self._server.server_close()

    def _approve(self, summary: str, items: List[Dict[str, Any]]) -> ApprovalResult:
        ids = [item["id"] for item in items]
        approved: List[str] = self._ask(
            "approve", {"summary": summary, "items": items}, lambda body: _known_ids(body["approved"], ids)
        )
        return ApprovalResult(approved_ids=approved, rejected_ids=[i for i in ids if i not in approved])

    def _ask(self, kind: str, payload: Dict[str, Any], read: Callable[[Dict[str, Any]], Any]) -> Any:
        with self._changed:
            self._last_id += 1
            self._read = read
            self._answer = _UNANSWERED
            self._request = {"id": self._last_id, "kind": kind, **plain(payload)}
            while self._answer is _UNANSWERED:
                # An endless wait would hold back Ctrl+C on Windows.
                self._changed.wait(0.5)
            return self._answer

    # --- the page's side, called from the server's threads

    def allows(self, host: Optional[str], origin: Optional[str]) -> bool:
        # The host check stops a website that points its own name at this computer.
        return host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}") and origin == self._origin

    def knows(self, authorization: Optional[str]) -> bool:
        return secrets.compare_digest((authorization or "").encode(), f"Bearer {self._token}".encode())

    def state(self) -> Dict[str, Any]:
        with self._changed:
            return {
                "backend": self._backend,
                "dry_run": self._dry_run,
                "request": self._request,
                "result": self._result,
            }

    def result_delivered(self) -> None:
        self._result_seen.set()

    def submit(self, request_id: Any, body: Any) -> int:
        """The HTTP status: 204 taken, 400 unreadable (still waiting), 409 no longer the open question."""
        with self._changed:
            if self._request is None or self._request["id"] != request_id:
                return 409
            try:
                self._answer = self._read(body)
            except (KeyError, TypeError, ValueError, AttributeError):
                return 400
            self._request = None
            self._changed.notify_all()
            return 204


def _known_ids(given: Any, known: List[str]) -> List[str]:
    if not isinstance(given, list) or any(item not in known for item in given):
        raise ValueError("unknown id")
    return given


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("not text")
    return value


def _handler_for(review: WebApprovalHandler) -> type:
    class Handler(BaseHTTPRequestHandler):
        def do_OPTIONS(self) -> None:
            self._reply(204 if self._from_app() else 403)

        def do_GET(self) -> None:
            if not self._admitted():
                return
            if self.path != "/state":
                self._reply(404)
                return
            state = review.state()
            self._reply(200, state)
            if state["result"] is not None:
                review.result_delivered()

        def do_POST(self) -> None:
            if not self._admitted():
                return
            if self.path != "/answer":
                self._reply(404)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= _MAX_BODY:
                    raise ValueError("length")
                message = json.loads(self.rfile.read(length))
                request_id, answer = message["id"], message["answer"]
            except (KeyError, TypeError, ValueError):
                self._reply(400)
                return
            self._reply(review.submit(request_id, answer))

        def _from_app(self) -> bool:
            return review.allows(self.headers.get("Host"), self.headers.get("Origin"))

        def _admitted(self) -> bool:
            if not self._from_app():
                self._reply(403)
            elif not review.knows(self.headers.get("Authorization")):
                self._reply(401)
            else:
                return True
            return False

        def _reply(self, status: int, body: Any = None) -> None:
            data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            if self._from_app():
                self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST")
                # Chrome asks for this when a public site calls the person's own computer.
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Cache-Control", "no-store")
            if status != 204:
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler

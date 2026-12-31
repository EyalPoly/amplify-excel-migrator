"""The `prepare` command from its arguments to the backend. Only the sign-in, the Amplify client and the model
are faked: the pipeline, resolvers, orchestrator, transformer and uploader are the real ones."""

import json
import logging
import sys
import threading
import time
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.cli import prepare
from amplify_excel_migrator.cli.commands import main
from amplify_excel_migrator.core import ConfigManager

QUIETED_LOGGERS = ("amplify_excel_migrator", "amplify_excel_migrator.data.transformer", "httpx", "openai")


def _scalar(name, type_name, required=True):
    base = {"kind": "SCALAR", "name": type_name}
    return {"name": name, "type": {"kind": "NON_NULL", "ofType": base} if required else base}


MODELS = {
    "Observation": {
        "name": "Observation",
        "kind": "OBJECT",
        "fields": [
            _scalar("code", "String"),
            _scalar("count", "Int"),
            _scalar("reporterId", "ID"),
            {"name": "reporter", "type": {"kind": "OBJECT", "name": "Reporter"}},
        ],
    },
    "Reporter": {"name": "Reporter", "kind": "OBJECT", "fields": [_scalar("name", "String")]},
}


class FakeBackend:
    def __init__(self):
        self.reporters = {"Dana Levi": "r-1", "Noa Cohen": "r-2"}
        self.uploads = []
        self.upload_error = None

    def client(self, **_):
        return self

    def get_model_structure(self, model):
        return MODELS.get(model, {})

    def get_all_enums(self):
        return {}

    def get_primary_field_name(self, model, parsed):
        return ("name" if model == "Reporter" else "code"), False, "String"

    def build_model_lookup(self, model, parsed):
        return {"lookup": dict(self.reporters), "primary_field": "name"}

    def build_foreign_key_lookups(self, df, parsed):
        return {"Reporter": self.build_model_lookup("Reporter", None)} if "reporter" in df.columns else {}

    def is_team_scoped(self, model, parsed):
        return False

    def forget_records(self, model):
        pass

    def upload(self, records, model, parsed):
        if isinstance(self.upload_error, BaseException):
            raise self.upload_error
        if self.upload_error:
            failed = [
                {"primary_field": "code", "primary_field_value": r["code"], "error": self.upload_error, "record": r}
                for r in records
            ]
            return 0, len(records), failed
        self.uploads.append((model, records))
        if model == "Reporter":
            self.reporters.update({r["name"]: f"new-{r['name']}" for r in records})
        return len(records), 0, []


class FakeModel:
    """Answers each resolver's tool from the text of its prompt."""

    def __init__(self):
        self.fk = {"action": "map", "to_value": "Dana Levi"}
        self.error = None

    def generate(self, system, messages, tools):
        if self.error:
            raise self.error
        name = tools[0].name
        arguments = {
            "submit_header_mapping": {"field": "count"},
            "submit_fk_resolution": self.fk,
            "submit_missing_required": {"action": "default", "value": "1"},
            "submit_value_resolution": {"action": "ask_human", "to_value": None},
        }[name]
        return AssistantTurn(text="", tool_calls=[ToolCall(id="1", name=name, arguments=arguments)], raw=None)


@pytest.fixture
def cli(tmp_path):
    """Runs `amplify-migrator prepare` with typed answers; an unexpected question fails the test."""
    config_path = tmp_path / "config.json"
    source = tmp_path / "data.xlsx"
    config = {
        "excel_path": str(source),
        "api_endpoint": "https://example.test/graphql",
        "region": "us-east-1",
        "user_pool_id": "pool",
        "client_id": "client",
        "username": "admin",
    }
    config_path.write_text(json.dumps(config))

    def init(self, path=None):
        self.config_path = config_path
        self._config = {}

    run = SimpleNamespace(
        backend=FakeBackend(), model=FakeModel(), source=source, prepared=tmp_path / "data_prepared.xlsx", asked=[]
    )

    def write(sheets):
        with pd.ExcelWriter(source, engine="openpyxl") as writer:
            for name, df in sheets.items():
                df.to_excel(writer, sheet_name=name, index=False)

    def call(*args, answers=(), signed_in=True):
        remaining = list(answers)

        def typed(prompt=""):
            run.asked.append(prompt)
            assert remaining, f"unexpected question: {prompt}"
            answer = remaining.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with (
            patch.object(sys, "argv", ["amplify-migrator", "prepare", *args]),
            patch.object(ConfigManager, "__init__", init),
            patch.object(prepare, "AmplifyClient", run.backend.client),
            patch.object(prepare, "CognitoAuthProvider") as auth,
            patch.object(prepare, "build_provider", lambda model, base_url: run.model),
            patch("amplify_excel_migrator.core.config.getpass", return_value="secret"),
            patch("builtins.input", typed),
        ):
            auth.return_value.authenticate.return_value = signed_in
            main()
        assert not remaining, f"answers never asked for: {remaining}"

    run.write, run.call = write, call
    loggers = [logging.getLogger(name) for name in QUIETED_LOGGERS]
    levels = [logger.level for logger in loggers]
    write(
        {"Observation": pd.DataFrame({"code": ["a", "b"], "How many": [3, 4], "reporter": ["Dana Levy", "Noa Cohen"]})}
    )
    return run


def test_approved_fixes_are_uploaded_and_saved_to_a_new_file(cli):
    before = cli.source.read_bytes()

    cli.call(answers=["all", "all", "yes"])

    assert cli.backend.uploads == [
        (
            "Observation",
            [{"code": "a", "count": 3, "reporterId": "r-1"}, {"code": "b", "count": 4, "reporterId": "r-2"}],
        )
    ]
    saved = pd.read_excel(cli.prepared)
    assert saved.columns.tolist() == ["code", "count", "reporter"]
    assert saved["reporter"].tolist() == ["Dana Levi", "Noa Cohen"]
    assert cli.source.read_bytes() == before


def test_the_backend_is_named_before_anything_is_written(cli, capsys):
    cli.model.fk = {"action": "create", "to_value": None}

    cli.call(answers=["all", "1", "yes", "no"])

    assert "Backend: https://example.test/graphql" in capsys.readouterr().out
    assert "https://example.test/graphql" in cli.asked[2]
    assert "https://example.test/graphql" in cli.asked[3]


def test_enter_at_every_question_uploads_and_saves_nothing(cli, capsys):
    # The rename, the name mapping, and the pick that follows its rejection.
    cli.call(answers=["", "", ""])

    assert cli.backend.uploads == []
    assert not cli.prepared.exists()
    out = capsys.readouterr().out
    assert "no file was saved" in out
    assert "Rows that still need a fix: 2" in out


def test_declining_the_upload_keeps_the_fixed_file(cli):
    cli.call(answers=["all", "all", "no"])

    assert cli.backend.uploads == []
    assert cli.prepared.exists()


def test_dry_run_writes_nothing_even_when_a_new_record_is_picked(cli, capsys):
    cli.model.fk = {"action": "create", "to_value": None}

    cli.call("--dry-run", answers=["all", "1"])

    assert cli.backend.uploads == []
    out = capsys.readouterr().out
    assert "was not added as a new Reporter" in out
    assert "Nothing is uploaded" in out
    assert cli.prepared.exists()


def test_a_new_record_needs_its_own_yes(cli):
    cli.model.fk = {"action": "create", "to_value": None}

    cli.call(answers=["all", "1", "yes", "no"])

    assert cli.backend.uploads == [("Reporter", [{"name": "Dana Levy"}])]
    assert "It stays even if you skip the upload" in cli.asked[2]


def test_a_declined_new_record_is_not_added(cli, capsys):
    cli.model.fk = {"action": "create", "to_value": None}

    cli.call(answers=["all", "1", "", "no"])

    assert cli.backend.uploads == []
    assert "you chose not to add it" in capsys.readouterr().out


def _two_new_reporters(cli):
    cli.model.fk = {"action": "create", "to_value": None}
    cli.write(
        {"Observation": pd.DataFrame({"code": ["a", "b"], "count": [3, 4], "reporter": ["Dana Levy", "Noa Coen"]})}
    )


def test_a_list_of_new_records_needs_one_yes(cli):
    _two_new_reporters(cli)

    cli.call(answers=["all", "yes", "no"])

    assert cli.backend.uploads == [("Reporter", [{"name": "Dana Levy"}]), ("Reporter", [{"name": "Noa Coen"}])]
    assert "https://example.test/graphql" in cli.asked[1]


def test_a_new_record_can_be_corrected_in_the_list(cli):
    _two_new_reporters(cli)

    cli.call(answers=["1", "yes", "Noa Cohen", "yes"])

    (_, reporters), (_, observations) = cli.backend.uploads
    assert reporters == [{"name": "Dana Levy"}]
    assert [o["reporterId"] for o in observations] == ["new-Dana Levy", "r-2"]


def test_dry_run_adds_none_of_a_list(cli, capsys):
    _two_new_reporters(cli)

    cli.call("--dry-run", answers=["all"])

    assert cli.backend.uploads == []
    assert capsys.readouterr().out.count("was not added as a new Reporter") == 2


@pytest.mark.parametrize("stop, code", [(KeyboardInterrupt(), 130), (EOFError(), 130)])
def test_stopping_saves_the_fixes_approved_so_far(cli, stop, code):
    with pytest.raises(SystemExit) as exit_info:
        cli.call(answers=["all", stop])

    assert exit_info.value.code == code
    assert cli.backend.uploads == []
    assert "count" in pd.read_excel(cli.prepared).columns


def test_a_model_failure_is_reported_without_an_upload(cli, capsys):
    cli.model.error = RuntimeError("model not found")

    with pytest.raises(SystemExit) as exit_info:
        cli.call()

    assert exit_info.value.code == 1
    assert "model not found" in capsys.readouterr().out
    assert cli.backend.uploads == []


def test_a_failure_during_the_upload_says_records_may_exist(cli, capsys):
    cli.backend.upload_error = ConnectionError("lost")

    with pytest.raises(SystemExit):
        cli.call(answers=["all", "all", "yes"])

    assert "some records may be in Amplify" in capsys.readouterr().out
    assert cli.prepared.exists()


def test_rejected_records_are_listed(cli, capsys):
    cli.backend.upload_error = "not allowed"

    cli.call(answers=["all", "all", "yes"])

    out = capsys.readouterr().out
    assert "Observation 'a': not allowed" in out
    assert "Uploaded records: 0" in out


def test_a_sheet_without_a_model_is_skipped_and_kept_in_the_file(cli, capsys):
    sheets = pd.read_excel(cli.source, sheet_name=None)
    cli.write({"Notes": pd.DataFrame({"text": ["keep me"]}), **sheets})

    cli.call(answers=["all", "all", "yes"])

    assert "Skipping sheet 'Notes'" in capsys.readouterr().out
    saved = pd.read_excel(cli.prepared, sheet_name=None)
    assert list(saved) == ["Notes", "Observation"]
    assert saved["Notes"]["text"].tolist() == ["keep me"]


def test_no_matching_sheet_stops(cli):
    cli.write({"Notes": pd.DataFrame({"text": ["x"]})})

    with pytest.raises(SystemExit, match="No sheet matches"):
        cli.call()


def test_failed_sign_in_stops(cli):
    with pytest.raises(SystemExit) as exit_info:
        cli.call(signed_in=False)

    assert exit_info.value.code == 1


def test_missing_workbook_stops_before_the_password(cli, tmp_path):
    with pytest.raises(SystemExit, match="Cannot read the workbook"):
        cli.call(str(tmp_path / "absent.xlsx"))


def test_the_original_is_never_the_output(cli):
    with pytest.raises(SystemExit, match="is the original workbook"):
        cli.call("--output", str(cli.source))


@pytest.mark.parametrize("output, message", [("out.csv", "must end in .xlsx"), ("absent/out.xlsx", "does not exist")])
def test_unusable_output_is_refused(cli, tmp_path, output, message):
    with pytest.raises(SystemExit, match=message):
        cli.call("--output", str(tmp_path / output))


def test_an_existing_output_is_overwritten_only_on_yes(cli):
    cli.prepared.write_text("mine")

    with pytest.raises(SystemExit):
        cli.call(answers=[""])
    assert cli.prepared.read_text() == "mine"

    cli.call(answers=["yes", "all", "all", "no"])
    assert pd.read_excel(cli.prepared)["reporter"].tolist() == ["Dana Levi", "Noa Cohen"]


def test_a_locked_output_is_saved_under_another_name(cli, tmp_path, capsys):
    save = prepare.WorkbookEditor.save

    def locked(self, path):
        if path == cli.prepared:
            raise PermissionError("in use")
        save(self, path)

    with patch.object(prepare.WorkbookEditor, "save", locked):
        cli.call(answers=["all", "all", "no"])

    assert len(list(tmp_path.glob("data_prepared-*.xlsx"))) == 1
    assert "in use" in capsys.readouterr().out


class _OpenAIError(Exception):
    pass


class _ConnectionFailed(_OpenAIError):
    pass


def _fake_openai(error=None):
    seen = {}

    def list_models():
        if error:
            raise error

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(models=SimpleNamespace(list=list_models))

    return SimpleNamespace(OpenAI=create, APIConnectionError=_ConnectionFailed, OpenAIError=_OpenAIError), seen


def test_an_unreachable_model_server_stops():
    module, _ = _fake_openai(_ConnectionFailed())
    with patch.dict(sys.modules, {"openai": module}), pytest.raises(SystemExit, match="Cannot reach the model server"):
        prepare.build_provider("m", "http://localhost:1/v1")


def test_a_server_that_does_not_list_models_is_accepted():
    module, _ = _fake_openai(_OpenAIError())
    with patch.dict(sys.modules, {"openai": module}):
        assert prepare.build_provider("m", "http://localhost:1/v1") is not None


def test_the_openai_key_is_never_sent_to_the_model_server(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "real-key")
    monkeypatch.delenv(prepare.API_KEY_VARIABLE, raising=False)
    module, seen = _fake_openai()
    with patch.dict(sys.modules, {"openai": module}):
        prepare.build_provider("m", "http://localhost:1/v1")
        assert seen["api_key"] == "ollama"
        monkeypatch.setenv(prepare.API_KEY_VARIABLE, "mine")
        prepare.build_provider("m", "http://localhost:1/v1")
    assert seen["api_key"] == "mine"


def test_missing_agent_extra_says_what_to_install():
    with (
        patch.dict(sys.modules, {"openai": None}),
        pytest.raises(SystemExit, match="amplify-excel-migrator\\[agent\\]"),
    ):
        prepare.build_provider("m", "http://localhost:1/v1")


def test_jebadiah_is_checked_first():
    with (
        patch.object(prepare.JebadiahClient, "check", side_effect=prepare.JebadiahUnavailable("no Ollama")),
        pytest.raises(SystemExit, match="no Ollama"),
    ):
        prepare.build_fk_resolver("jebadiah", provider=None)


class _Page(threading.Thread):
    """Answers the review server by kind of question, until the run ends."""

    def __init__(self, link, answers):
        super().__init__(daemon=True)
        port, _, self.token = link.partition("connect=")[2].partition(".")
        self.url, self.answers = f"http://127.0.0.1:{port}", answers
        self.seen, self.result = [], None
        self.start()

    def _send(self, path, body=None):
        headers = {"Origin": "https://app.test", "Authorization": f"Bearer {self.token}"}
        data = json.dumps(body).encode() if body else None
        with urllib.request.urlopen(urllib.request.Request(self.url + path, data, headers), timeout=5) as response:
            text = response.read()
        return json.loads(text) if text else None

    def run(self):
        while self.result is None:
            state = self._send("/state")
            self.result = state["result"]
            if request := state["request"]:
                self.seen.append(request)
                self._send("/answer", {"id": request["id"], "answer": self.answers[request["kind"]](request)})
            time.sleep(0.01)


APPROVE_ALL = {
    "approve": lambda r: {"approved": [item["id"] for item in r["items"]]},
    "upload": lambda r: {"sheets": [sheet["name"] for sheet in r["sheets"]]},
    "new_records": lambda r: {
        "decisions": {record["id"]: {"action": "add", "name": None} for record in r["proposal"]["records"]}
    },
}


@pytest.fixture
def web(cli):
    """Runs `prepare --web` with a page that answers; anything asked in the terminal must be in `typed`."""

    def call(*args, answers=APPROVE_ALL, typed=("https://app.test",)):
        pages = []

        class Handler(prepare.WebApprovalHandler):
            def __init__(self, *handler_args, **kwargs):
                super().__init__(*handler_args, **kwargs)
                pages.append(_Page(self.link, answers))

        with patch.object(prepare, "WebApprovalHandler", Handler):
            cli.call("--web", *args, answers=typed)
        pages[0].join(5)
        return pages[0]

    return call


def test_web_review_uploads_the_approved_fixes_and_reports_back(cli, web):
    page = web()

    [(model, records)] = cli.backend.uploads
    assert (model, [r["reporterId"] for r in records]) == ("Observation", ["r-1", "r-2"])
    assert [r["kind"] for r in page.seen] == ["approve", "approve", "upload"]
    assert page.result == {
        "error": None,
        "uploaded": 2,
        "failing_rows": 0,
        "unresolved": [],
        "saved_to": str(cli.prepared),
    }


def test_the_app_address_is_asked_once(web):
    web()
    web(typed=("yes",))  # only the overwrite question


def test_web_review_adds_a_list_of_new_records_without_a_second_question(cli, web):
    _two_new_reporters(cli)
    page = web(answers={**APPROVE_ALL, "upload": lambda r: {"sheets": []}})

    assert [model for model, _ in cli.backend.uploads] == ["Reporter", "Reporter"]
    assert [r["kind"] for r in page.seen] == ["new_records", "upload"]


def test_web_dry_run_writes_nothing(cli, web):
    _two_new_reporters(cli)
    page = web("--dry-run")

    assert cli.backend.uploads == []
    assert [r["kind"] for r in page.seen] == ["new_records"]


def test_a_failed_run_is_reported_to_the_page(cli, web, capsys):
    cli.model.error = RuntimeError("model not found")
    pages = []
    original = _Page.__init__

    def remember(self, *args):
        pages.append(self)
        original(self, *args)

    with patch.object(_Page, "__init__", remember), pytest.raises(SystemExit):
        web()
    pages[0].join(5)
    assert "model not found" in pages[0].result["error"]
    assert "No sheet was uploaded" in pages[0].result["error"]


def test_an_unsafe_app_address_stops_before_the_run(cli):
    with pytest.raises(SystemExit, match="must start with https"):
        cli.call("--web", answers=["http://app.test"])

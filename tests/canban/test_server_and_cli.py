import json
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner
from websockets.sync.client import connect

from canban.backend.cli import app
from canban.backend.kernel import CreateCardOp
from canban.backend.server import create_app
from canban.backend.store import CanbanStore


def test_rest_wrappers_and_tagged_ops_share_history(board_path: Path) -> None:
    with TestClient(create_app(board_path, cors_origins=["http://localhost:3000"])) as api:
        assert api.get("/api/v1/health").json()["status"] == "ok"
        body = {"title": "task", "payload": {"count": 1}, "op_id": "a"}
        created = api.post("/api/v1/cards", json=body).json()
        key = created["card"]["key"].lower()
        url = f"/api/v1/cards/{key}"
        assert api.get(url).json() == created["event"]["card"]
        assert api.post("/api/v1/ops", json={"op": "create_card", **body}).json() == created | {"deduplicated": True}
        assert api.post("/api/v1/cards", json={"title": "generated id"}).json()["event"]["op_id"]
        moved = api.post(
            url + "/move", json={"op_id": "m", "target_stage_id": "review", "expected_envelope_rev": 1}
        ).json()
        assert moved["card"]["envelope_rev"] == 2
        stale = api.post(
            "/api/v1/ops",
            json={
                "op": "move_card",
                "op_id": "late",
                "card_ref": key,
                "target_stage_id": "done",
                "expected_envelope_rev": 1,
            },
        )
        assert stale.status_code == 409
        assert stale.json()["code"] == "envelope_rev_conflict"
        assert stale.json()["details"] == {"current_card": moved["card"], "latest_seq": 3}
        edit = api.patch(url + "/content", json={"base_content_rev": 1, "set_keys": {"count": 2}}).json()
        overlap = api.post(
            "/api/v1/ops",
            json={
                "op": "patch_content",
                "op_id": "overlap",
                "card_ref": key,
                "base_content_rev": 1,
                "unset_keys": ["count"],
            },
        )
        assert overlap.status_code == 409
        assert overlap.json()["details"] == {
            "conflicting_keys": ["count"],
            "current_card": edit["card"],
            "latest_seq": 4,
        }
        archived = api.post(url + "/archive", json={"expected_envelope_rev": 2}).json()
        assert archived["card"]["archived"]
        snap = api.get("/api/v1/board?include_archived=true", headers={"Origin": "http://localhost:3000"})
        assert snap.headers["access-control-allow-origin"] == "http://localhost:3000"
        board = snap.json()
        assert board["latest_seq"] == 5 and board["config"]["board"]["card_prefix"] == "CAN"
        assert [(s["id"], s["active_count"], s["wip_limit"]) for s in board["stages"]] == [
            ("waiting", 1, 0),
            ("in_progress", 0, 0),
            ("review", 0, 0),
            ("done", 0, 0),
        ]
        assert len(board["cards"]) == 2 and len(api.get("/api/v1/board").json()["cards"]) == 1
        restored = api.post(url + "/unarchive", json={"expected_envelope_rev": 3, "target_stage_id": "done"}).json()
        assert not restored["card"]["archived"] and restored["card"]["stage_id"] == "done"
        events = api.get("/api/v1/events?after_seq=2&limit=2").json()
        assert events == [moved["event"], edit["event"]]
        assert api.get("/api/v1/cards/no-such-card").json()["code"] == "card_not_found"


def test_rest_validation_and_idempotency_conflict(board_path: Path) -> None:
    with TestClient(create_app(board_path)) as api:
        for bad in [
            {"op": "create_card", "title": "needs id"},
            {"op": "nonexistent", "op_id": "X"},
            {"op": "create_card", "op_id": "x", "title": "t", "payload": []},
            {"op": "create_card", "op_id": "x", "title": "t", "typo": True},
        ]:
            assert api.post("/api/v1/ops", json=bad).status_code == 422
        for endpoint in ["move", "archive", "unarchive"]:
            assert api.post(f"/api/v1/cards/CAN-1/{endpoint}", json={"target_stage_id": "done"}).status_code == 422
        assert api.patch("/api/v1/cards/CAN-1/content", json={"title": "no base"}).status_code == 422
        assert api.post("/api/v1/ops", json={"op": "create_card", "op_id": "x", "title": "ok"}).status_code == 200
        response = api.post("/api/v1/cards", json={"op_id": "x", "title": "changed"})
        assert response.status_code == 409 and response.json()["code"] == "idempotency_conflict"
        response = api.patch(
            "/api/v1/cards/CAN-1/content", json={"base_content_rev": 1, "set_keys": {"x": None}, "unset_keys": ["x"]}
        )
        assert response.status_code == 422 and response.json()["code"] == "invalid_operation"
        for endpoint in ["archive_card", "unarchive_card"]:
            rev = 1 if endpoint == "archive_card" else 2
            result = api.post(
                "/api/v1/ops",
                json={"op": endpoint, "op_id": endpoint, "card_ref": "CAN-1", "expected_envelope_rev": rev},
            )
            assert result.status_code == 200 and result.json()["card"]["envelope_rev"] == rev + 1


def test_plugin_assets_are_confined_to_ui_directory(board_path: Path) -> None:
    ui = board_path / "ui"
    (ui / "plugins").mkdir(parents=True)
    (ui / "plugins" / "cards.js").write_text("export default {};")
    (ui / "escaped.js").symlink_to(board_path / "canban.db")
    (ui / "escape").symlink_to(board_path, target_is_directory=True)
    with TestClient(create_app(board_path)) as api:
        base = "/api/v1/ui-assets/"
        assert api.get(base + "plugins/cards.js").text == "export default {};"
        for ref in ["%2e%2e%2fcanban.db", "escaped.js", "escape/canban.db", "missing.js"]:
            assert api.get(base + ref).status_code in {403, 404}
        ui.rename(board_path / "original-ui")
        ui.symlink_to(board_path, target_is_directory=True)
        assert api.get(base + "canban.db").status_code in {403, 404}


@contextmanager
def running_server(path: Path, *, poll_interval: float) -> Generator[str, None, None]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(create_app(path, poll_interval_seconds=poll_interval), log_level="error")
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "Server failed to start"
                time.sleep(0.01)
            yield f"127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_ws_http_wakes_all_subscribers_before_next_poll(board_path: Path) -> None:
    with (
        running_server(board_path, poll_interval=60) as address,
        httpx.Client(base_url=f"http://{address}", trust_env=False) as api,
    ):
        initial = api.post("/api/v1/cards", json={"title": "initial"}).json()["event"]
        with (
            connect(f"ws://{address}/api/v1/ws?after_seq=0") as left,
            connect(f"ws://{address}/api/v1/ws?after_seq=1") as right,
        ):
            assert json.loads(left.recv(timeout=3)) == initial
            body = {"op": "create_card", "op_id": "once", "title": "live"}
            live = api.post("/api/v1/ops", json=body).json()["event"]
            assert json.loads(left.recv(timeout=3)) == json.loads(right.recv(timeout=3)) == live
            assert api.post("/api/v1/ops", json=body).json()["deduplicated"]
            last = api.post("/api/v1/cards", json={"title": "last"}).json()["event"]
            assert json.loads(left.recv(timeout=3)) == json.loads(right.recv(timeout=3)) == last


def test_ws_multipage_catchup_and_external_cli_or_store_writes(board_path: Path) -> None:
    with CanbanStore(board_path) as external:
        for i in range(505):
            external.apply_op(CreateCardOp(str(i), str(i)))
        with (
            running_server(board_path, poll_interval=0.02) as address,
            connect(f"ws://{address}/api/v1/ws?after_seq=2") as ws,
        ):
            # A write during replay must follow the entire backlog, including its second page.
            event = external.apply_op(CreateCardOp("during", "during replay")).event
            assert event is not None
            assert [json.loads(ws.recv(timeout=3))["seq"] for _ in range(503)] == list(range(3, 506))
            assert json.loads(ws.recv(timeout=3))["seq"] == event.seq
            result = subprocess.run(
                [
                    str(Path(sys.executable).with_name("peanuts-canban")),
                    "add",
                    "external CLI",
                    "-p",
                    str(board_path),
                    "--json",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert json.loads(ws.recv(timeout=3)) == json.loads(result.stdout)["event"]


def test_cli_json_workflow_and_conflicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    monkeypatch.setenv("CANBAN_PATH", str(tmp_path))

    def run(*args: str) -> Any:
        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    assert run("init", "--preset", "design")["db_path"] == str(tmp_path / "canban.db")
    assert [s["id"] for s in run("stages")] == ["waiting", "consulting", "designing", "implementing", "done"]
    create_args = [
        "add",
        "Test",
        "--stage",
        "consulting",
        "--type",
        "calendar",
        "--payload",
        '{"date":1}',
        "--op-id",
        "create",
    ]
    created = run(*create_args)["card"]
    assert run(*create_args)["deduplicated"]
    key = created["key"]
    assert key == "CAN-1" and created["card_type"] == "calendar"
    assert run("show", key.lower()) == created
    assert run("move", key, "designing", "--expected-rev", "1")["card"]["envelope_rev"] == 2
    assert run("move", key, "done")["card"]["envelope_rev"] == 3
    conflict = runner.invoke(app, ["move", key, "waiting", "--expected-rev", "1", "--json"])
    assert conflict.exit_code == 1 and json.loads(conflict.stderr)["code"] == "envelope_rev_conflict"
    patch = run(
        "patch",
        key,
        "--base-rev",
        "1",
        "--title",
        "Updated",
        "--type",
        "custom",
        "--merge-json",
        '{"first":4}',
        "--set",
        "label=free text",
        "--set",
        'nested={"x":true}',
        "--unset",
        "date",
    )["card"]
    assert patch["title"] == "Updated" and patch["card_type"] == "custom"
    assert patch["payload"] == {"first": 4, "label": "free text", "nested": {"x": True}}
    assert run("list", "--stage", "done") == [patch]
    assert run("archive", key)["card"]["archived"]
    assert run("list") == []
    assert run("list", "--include-archived")[0]["archived"]
    restored = run("unarchive", key, "--stage", "waiting", "--expected-rev", "4")["card"]
    assert run("show", created["id"]) == restored
    assert [e["type"] for e in run("events", "--after-seq", "2", "--limit", "2")] == [
        "card_moved",
        "card_content_patched",
    ]
    assert run("migrate-stage", "--from", "waiting", "--to", "designing") == {"migrated": 1}
    assert run("show", key)["stage_id"] == "designing"
    for args in [
        ["add", "bad", "--payload", "[]"],
        ["patch", key, "--set", "oops"],
        ["patch", key, "--merge-json", "{"],
    ]:
        failed = runner.invoke(app, [*args, "--json"])
        assert failed.exit_code == 1 and json.loads(failed.stderr)["code"] == "invalid_operation"


def test_spa_serving_and_deep_links(board_path: Path) -> None:
    with TestClient(create_app(board_path)) as api:
        root = api.get("/")
        assert root.status_code == 200 and '<div id="root">' in root.text
        deep = api.get("/cards/CAN-1")
        assert deep.status_code == 200 and '<div id="root">' in deep.text
        missing_api = api.get("/api/v1/does-not-exist")
        assert missing_api.status_code == 404

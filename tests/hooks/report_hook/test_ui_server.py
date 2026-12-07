"""Tests for TOML round-trip serialization and the PoC local HTML UI HTTP API."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from hooks.report_hook.config import config_to_dict, dump_config_toml, load_config
from hooks.report_hook.ui_server import create_ui_server


def _http_json(url: str, *, payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    with urllib.request.urlopen(req, timeout=5) as resp:
        status_code = int(resp.status)
        raw: object = json.loads(resp.read().decode("utf-8"))
        assert isinstance(raw, dict)
        clean: dict[str, object] = {str(k): v for k, v in raw.items()}
        return status_code, clean


def test_ui_server_html_and_full_api_flow(tmp_path: Path) -> None:
    cfg_path = tmp_path / "report-hook.toml"
    server = create_ui_server(cfg_path, host="127.0.0.1", port=0)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. GET / serves HTML UI
        with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "Report Hook Tuner" in html
            assert "プリンターテスト" in html

        # 2. GET /api/config returns default unsaved config
        status, cfg_res = _http_json(f"{base_url}/api/config")
        assert status == 200
        assert cfg_res["exists_on_disk"] is False
        cfg_dict = cfg_res["config"]
        assert isinstance(cfg_dict, dict)

        raw_trigger = cfg_dict["trigger"]
        raw_prompt = cfg_dict["prompt"]
        raw_state = cfg_dict["state"]
        assert isinstance(raw_trigger, dict)
        assert isinstance(raw_prompt, dict)
        assert isinstance(raw_state, dict)

        # 3. POST /api/config saves tuned TOML to disk and round-trips cleanly
        trigger_dict: dict[str, object] = {str(k): v for k, v in raw_trigger.items()}
        trigger_dict["min_duration_seconds"] = 480
        trigger_dict["min_tool_calls"] = 12
        prompt_dict: dict[str, object] = {str(k): v for k, v in raw_prompt.items()}
        prompt_dict["skill_name"] = "my-report-skill"
        state_dict: dict[str, object] = {str(k): v for k, v in raw_state.items()}
        state_dict["state_dir"] = str(tmp_path / "ui-state")

        updated_cfg: dict[str, object] = {
            "enabled": True,
            "trigger": trigger_dict,
            "prompt": prompt_dict,
            "state": state_dict,
        }
        status, save_res = _http_json(f"{base_url}/api/config", payload={"config": updated_cfg, "save": True})
        assert status == 200
        assert save_res["saved"] is True
        assert cfg_path.is_file()

        reloaded = load_config(cfg_path)
        assert reloaded.trigger.min_duration_seconds == 480.0
        assert reloaded.trigger.min_tool_calls == 12
        assert reloaded.prompt.skill_name == "my-report-skill"
        assert dump_config_toml(reloaded) == save_res["toml"]
        assert config_to_dict(reloaded)["prompt"] == {
            "skill_name": "my-report-skill",
            "template": reloaded.prompt.template,
        }

        # 4. POST /api/simulate fires when above threshold and passes when below
        status, sim_fire = _http_json(
            f"{base_url}/api/simulate",
            payload={"config": updated_cfg, "metrics": {"duration_seconds": 600, "tool_calls": 3}},
        )
        assert status == 200
        assert sim_fire["should_fire"] is True
        responses = sim_fire["responses"]
        assert isinstance(responses, dict)
        agy_resp = responses["agy"]
        claude_resp = responses["claude"]
        assert isinstance(agy_resp, dict)
        assert isinstance(claude_resp, dict)
        assert agy_resp["decision"] == "continue"
        assert claude_resp["decision"] == "block"

        status, sim_pass = _http_json(
            f"{base_url}/api/simulate",
            payload={"config": updated_cfg, "metrics": {"duration_seconds": 30, "tool_calls": 1}},
        )
        assert status == 200
        assert sim_pass["should_fire"] is False

        # 5. POST /api/guide returns version-pinned uvx Markdown for selected providers
        status, guide_res = _http_json(
            f"{base_url}/api/guide",
            payload={"config": updated_cfg, "providers": ["agy", "claude"], "scope": "global", "ref": "v0.1.0"},
        )
        assert status == 200
        md = str(guide_res["markdown"])
        assert "~/.gemini/config/hooks.json" in md
        assert "~/.claude/settings.json" in md
        assert "~/.codex/hooks.json" not in md
        assert "uvx --from git+https://github.com/Kololu777/peanuts@v0.1.0 peanuts-tool-report-hook" in md
        assert "my-report-skill" in md

        # 6. POST /api/test-fire runs offline printer tests cleanly
        status, tf_res = _http_json(
            f"{base_url}/api/test-fire",
            payload={"config": updated_cfg, "providers": ["agy", "claude", "codex"]},
        )
        assert status == 200
        assert tf_res["all_passed"] is True
        checks = tf_res["checks"]
        assert isinstance(checks, list)
        assert len(checks) == 18

        # 7. POST /api/test-arm + GET /api/test-status
        status, arm_res = _http_json(f"{base_url}/api/test-arm", payload={"config": updated_cfg, "provider": "agy"})
        assert status == 200
        test_id = arm_res["test_id"]

        status, st_res = _http_json(f"{base_url}/api/test-status")
        assert status == 200
        armed = st_res["armed"]
        assert isinstance(armed, dict)
        assert armed["test_id"] == test_id
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

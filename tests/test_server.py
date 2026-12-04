from pathlib import Path

import pytest

from k8s_coding_agent import server


@pytest.mark.parametrize(
    "args",
    [
        ["run"],
        ["serve"],
        ["validate"],
        ["render-sandbox"],
        ["advisory"],
        ["--task", "Fix bug"],
        ["--task-file", "task.txt"],
        ["--json"],
    ],
)
def test_task_cli_is_removed(args):
    with pytest.raises(SystemExit) as exc:
        server.parser().parse_args(args)
    assert exc.value.code == 2


def test_launcher_starts_a2a_with_reachable_default_url(config, monkeypatch):
    monkeypatch.setattr("sys.argv", ["k8s-coding-agent", "--config", "test.yaml"])
    monkeypatch.setattr(
        server, "load_config", lambda path: config if path == Path("test.yaml") else None
    )
    apps = []
    runs = []
    monkeypatch.setattr(server, "create_a2a_app", lambda cfg, **kwargs: apps.append((cfg, kwargs)))
    monkeypatch.setattr(server.uvicorn, "run", lambda app, **kwargs: runs.append(kwargs))
    server.main()
    assert apps == [(config, {"public_url": "http://localhost:8080", "auth_token_env": None})]
    assert runs == [{"host": "0.0.0.0", "port": 8080, "timeout_graceful_shutdown": 5}]

import pytest

from k8s_coding_agent.config import Config


@pytest.fixture
def config(tmp_path):
    return Config.model_validate(
        {
            "model": {"model": "test-model", "api_key_env": None},
            "repository": {"url": "https://github.com/example/project.git"},
            "workflow": {"verification_commands": ["pytest -q"], "output_dir": str(tmp_path)},
        }
    )

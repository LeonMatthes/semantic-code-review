from __future__ import annotations

import pytest
from typer import testing

from semantic_code_review import backends, cli, config
from semantic_code_review.augment import agents
from semantic_code_review.cli import _shared, pr, review


@pytest.fixture(params=["review", "pr"])
def command(request, monkeypatch):
    configurations = []

    def capture_run(options, **kwargs):
        configurations.append(options.config)
        return 0

    if request.param == "review":
        monkeypatch.setattr(review.runner, "run_review", capture_run)
        arguments = ["review", "HEAD~1..HEAD"]
    else:
        monkeypatch.setattr(pr, "run_pr_flow", capture_run)
        arguments = ["pr", "owner/repo", "123"]
    return arguments, configurations


@pytest.mark.parametrize("selected_backend", ["claude-cli", "claude-api"])
@pytest.mark.parametrize(
    ("flags", "backend_model", "expected_model"),
    [
        ([], "configured-sonnet", "configured-sonnet"),
        (["--backend", "auto"], "configured-sonnet", "configured-sonnet"),
        (["--model", "explicit-model"], "configured-sonnet", "explicit-model"),
        ([], None, "global-model"),
    ],
)
def test_auto_uses_the_selected_backends_model(
    command, monkeypatch, selected_backend, flags, backend_model, expected_model
):
    configuration = config.ScrConfig(
        backends={
            name: config.BackendDef(type=backend_type, default_model=backend_model)
            for name, backend_type in [
                ("claude-cli", config.BackendType.CLAUDE_CLI),
                ("claude-api", config.BackendType.ANTHROPIC_SDK),
            ]
        },
        model_default="global-model",
    )
    monkeypatch.setattr(_shared, "_CONFIG_CACHE", configuration)

    class RecordingBackend(backends.Backend):
        auto_priority = 0

        def supports_auto(self):
            return self.name == selected_backend

        def resolve(self, *, model):
            assert self.name == selected_backend
            return agents.Client(model=model)

    for backend_type in (config.BackendType.CLAUDE_CLI, config.BackendType.ANTHROPIC_SDK):
        monkeypatch.setitem(backends._HANDLERS, backend_type, RecordingBackend)

    arguments, configurations = command
    result = testing.CliRunner().invoke(cli.app, [*arguments, *flags])

    assert result.exit_code == 0, result.output
    assert len(configurations) == 1
    assert configurations[0].model == expected_model
    assert configurations[0].client.model == expected_model


def test_no_augment_does_not_resolve_auto(command, monkeypatch):
    monkeypatch.setattr(_shared, "_CONFIG_CACHE", config.ScrConfig())

    def unexpected_auto(**kwargs):
        pytest.fail("--no-augment must not resolve an AI backend")

    monkeypatch.setattr(backends, "resolve_auto", unexpected_auto)
    arguments, configurations = command
    result = testing.CliRunner().invoke(cli.app, [*arguments, "--no-augment"])

    assert result.exit_code == 0, result.output
    assert len(configurations) == 1
    assert configurations[0].client is None

from __future__ import annotations

import pytest

from brain import cli


def test_cli_parser_has_generic_subcommands() -> None:
    parser = cli.build_parser()
    assert parser.prog == "wa-agent-bridge"

    for argv, expected in [
        (["status"], "status"),
        (["qr"], "qr"),
        (["send", "hello"], "send"),
        (["notify", "--kind", "money_reply", "--summary", "paid"], "notify"),
        (["test-reply", "hi"], "test-reply"),
        (["jobs"], "jobs"),
        (["test-agent", "check tests"], "test-agent"),
        (["serve"], "serve"),
    ]:
        args = parser.parse_args(argv)
        assert args.command == expected

    with pytest.raises(SystemExit):
        parser.parse_args(["mute-alerts"])


def test_cli_env_urls(monkeypatch) -> None:
    monkeypatch.delenv("WA_BRIDGE_URL", raising=False)
    monkeypatch.setenv("WA_BRIDGE_LISTEN", "0.0.0.0:9900")
    monkeypatch.setenv("WA_BRAIN_URL", "http://10.0.0.2:9901/")
    assert cli.bridge_url() == "http://127.0.0.1:9900"
    assert cli.brain_url() == "http://10.0.0.2:9901"

    monkeypatch.setenv("WA_BRIDGE_URL", "http://bridge:8831/")
    assert cli.bridge_url() == "http://bridge:8831"

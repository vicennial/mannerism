"""setup must never treat an existing but broken config.toml as a first run (overwriting it and
re-enabling sources the user switched off)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from transcripts import HUMAN, write_claude

from mannerism import cli, config, mcp_server, store

BROKEN = (b'[sources.claude_code]\nenabled = false\npaths = []\n\n[[exclude]]\nsource = "claude_code"\n\n'
          b'[me\nnames = ["Jo"]\n')  # unterminated table header


@pytest.fixture
def broken_world(iso):
    home = Path(iso["HOME"])
    write_claude(home / ".claude", "-home-jo-app", "aaaaaaaa-0000-0000-0000-000000000001", HUMAN[:4],
                 "/home/jo/app", start=datetime(2026, 1, 5, 9, tzinfo=UTC))
    config.ensure_home()
    config.config_path().write_bytes(BROKEN)
    return config.config_path()


def _nothing_ingested():
    con = store.connect()
    try:
        assert con.execute("SELECT count(*) FROM units").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM cursors").fetchone()[0] == 0
    finally:
        con.close()


def test_strict_loader_distinguishes_missing_from_broken(home, tmp_path):
    assert config.load_config_strict(tmp_path / "missing.toml").sources == {}
    bad = tmp_path / "bad.toml"
    bad.write_text("this is [not toml")
    with pytest.raises(config.ConfigError, match="not valid TOML"):
        config.load_config_strict(bad)
    bad.write_bytes(b'a = "\xff"\n')
    with pytest.raises(config.ConfigError, match="UTF-8"):
        config.load_config_strict(bad)
    with pytest.raises(config.ConfigError, match="cannot read"):
        config.load_config_strict(tmp_path)  # a directory: read error, not first run


def test_cli_init_refuses_broken_config(broken_world, capsys):
    code = cli.main(["init"])
    err = capsys.readouterr().err
    assert code != 0 and "not valid TOML" in err
    assert broken_world.read_bytes() == BROKEN
    _nothing_ingested()


def test_mcp_voice_setup_refuses_broken_config(broken_world):
    res = asyncio.run(mcp_server.mcp.call_tool("voice_setup", {}))
    res = res[1] if isinstance(res, tuple) else res
    assert res["ok"] is False and "not valid TOML" in res["error"]
    assert broken_world.read_bytes() == BROKEN
    _nothing_ingested()


def test_cli_sources_disable_refuses_broken_config(broken_world, capsys):
    assert cli.main(["sources", "disable", "claude_code"]) != 0
    assert broken_world.read_bytes() == BROKEN


def test_missing_config_still_runs_first_setup(iso):
    home = Path(iso["HOME"])
    write_claude(home / ".claude", "-home-jo-app", "aaaaaaaa-0000-0000-0000-000000000001", HUMAN[:4],
                 "/home/jo/app", start=datetime(2026, 1, 5, 9, tzinfo=UTC))
    from mannerism import api
    res = api.setup()
    assert res["ok"]
    assert config.load_config().sources["claude_code"]["enabled"] is True


def _units() -> int:
    con = store.connect()
    try:
        return con.execute("SELECT count(*) FROM units").fetchone()[0]
    finally:
        con.close()


@pytest.mark.parametrize("kwargs", [{"source": "claude_code"}, {"all": True}])
def test_forget_refuses_broken_config(iso, kwargs):
    home = Path(iso["HOME"])
    write_claude(home / ".claude", "-home-jo-app", "aaaaaaaa-0000-0000-0000-000000000001", HUMAN[:4],
                 "/home/jo/app", start=datetime(2026, 1, 5, 9, tzinfo=UTC))
    from mannerism import api
    assert api.setup()["ok"]
    before = _units()
    assert before > 0
    config.config_path().write_bytes(BROKEN)
    res = api.forget(**kwargs)
    assert res["ok"] is False and "not valid TOML" in res["error"]
    assert config.config_path().read_bytes() == BROKEN
    assert _units() == before  # refused before deleting anything
    con = store.connect()
    try:
        assert store.get_meta(con, "forget_all_at") is None
    finally:
        con.close()
    # the drafts-only branch never writes config, so it still works
    assert api.forget(drafts=True)["ok"]
    assert config.config_path().read_bytes() == BROKEN

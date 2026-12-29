"""The setup wizard: Google is optional, a workspace can run on Reddit alone."""

import builtins
import os
import stat

import pytest
import yaml

from adloop import cli


def test_reddit_only_setup_skips_every_google_step(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_ADLOOP_DIR", tmp_path)
    monkeypatch.setattr(cli, "_CONFIG_PATH", tmp_path / "config.yaml")
    asked = []

    def prompt_bool(label, default=True):
        asked.append(label)
        return False if label == "Set up Google?" else default

    monkeypatch.setattr(cli, "_prompt_bool", prompt_bool)
    monkeypatch.setattr(cli, "_prompt", lambda label, default="", required=True: default)
    monkeypatch.setattr(cli, "_prompt_toolsets", lambda: None)

    def no_input(prompt=""):
        if "completed the steps above" in prompt:
            raise AssertionError("the Google Cloud instructions must not be shown")
        return ""

    monkeypatch.setattr(builtins, "input", no_input)
    seen = {}

    def reddit_step(_existing, required=False):
        seen["required"] = required
        return {"client_id": "app", "client_secret": "secret", "ad_account_id": "a2_acct", "username": "shop"}

    monkeypatch.setattr(cli, "_wizard_reddit_step", reddit_step)
    monkeypatch.setattr(cli, "_wizard_google_discovery", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no Google sign-in")))

    cli.run_init_wizard()

    assert seen["required"] is True
    assert not any("Tag Manager container" in label for label in asked)
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert config["reddit"]["client_id"] == "app" and config["reddit"]["ad_account_id"] == "a2_acct"
    assert not config["google"].get("credentials_path")
    assert not config["ads"].get("customer_id")


def test_google_setup_still_runs_its_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_ADLOOP_DIR", tmp_path)
    monkeypatch.setattr(cli, "_CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(cli, "_prompt_bool", lambda label, default=True: True if label == "Set up Google?" else default)
    answers = {"Google Cloud Project ID": "my-project"}
    monkeypatch.setattr(cli, "_prompt", lambda label, default="", required=True: answers.get(label, default))
    monkeypatch.setattr(cli, "_prompt_credentials_path", lambda default="": str(tmp_path / "credentials.json"))
    monkeypatch.setattr(cli, "_prompt_customer_id", lambda label, default="", required=True: "")
    monkeypatch.setattr(cli, "_prompt_toolsets", lambda: None)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "")
    monkeypatch.setattr(cli, "_wizard_google_discovery", lambda step, _e: (True, "properties/42", "1234567890", step + 1))
    monkeypatch.setattr(cli, "_wizard_gtm_step", lambda ok, _e: ("", ""))
    monkeypatch.setattr(cli, "_wizard_gsc_step", lambda ok, _e: "")
    seen = {}

    def reddit_step(_existing, required=False):
        seen["required"] = required
        return {"client_id": "", "client_secret": "", "ad_account_id": "", "username": ""}

    monkeypatch.setattr(cli, "_wizard_reddit_step", reddit_step)

    cli.run_init_wizard()

    assert seen["required"] is False
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert config["google"]["project_id"] == "my-project"
    assert config["ads"]["customer_id"] == "1234567890"
    assert config["ga4"]["property_id"] == "properties/42"


def test_tests_never_see_the_real_home(isolated_home):
    """conftest gives every test its own home (#113): the wizard once installed
    the rules into the developer's real ~/.claude/CLAUDE.md."""
    from pathlib import Path

    assert Path.home() == isolated_home
    assert cli._ADLOOP_DIR == isolated_home / ".adloop"


def test_the_wizard_installs_lazy_rules_by_default(isolated_home, monkeypatch):
    (isolated_home / ".claude").mkdir()
    monkeypatch.setattr(cli, "_prompt_bool", lambda label, default=True: default)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "")

    cli._maybe_offer_global_rules_install()

    block = (isolated_home / ".claude" / "CLAUDE.md").read_text()
    assert "~/.adloop/rules/adloop.md" in block and len(block) < 2000
    assert (isolated_home / ".adloop" / "rules" / "adloop.md").exists()
    assert not (isolated_home / ".claude" / "rules").exists()


posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def permissive_umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


def _answer_reddit_only(monkeypatch, secret="new-secret"):
    """Accept every default, except: overwrite an existing config, no Google."""
    answers = {"Set up Google?": False, "Overwrite existing configuration?": True}
    monkeypatch.setattr(cli, "_prompt_bool", lambda label, default=True: answers.get(label, default))
    monkeypatch.setattr(cli, "_prompt", lambda label, default="", required=True: default)
    monkeypatch.setattr(cli, "_prompt_toolsets", lambda: None)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "")
    monkeypatch.setattr(cli, "_wizard_reddit_step", lambda _e, required=False: {
        "client_id": "app", "client_secret": secret, "ad_account_id": "a2_acct", "username": "shop",
    })


@posix_only
def test_the_wizard_writes_an_owner_only_config(isolated_home, monkeypatch, permissive_umask):
    _answer_reddit_only(monkeypatch)
    cli.run_init_wizard()
    home = isolated_home / ".adloop"
    assert "new-secret" in (home / "config.yaml").read_text()
    assert _mode(home / "config.yaml") == 0o600
    assert _mode(home) == 0o700


@posix_only
def test_a_second_run_closes_a_config_others_could_read(isolated_home, monkeypatch, permissive_umask):
    home = isolated_home / ".adloop"
    home.mkdir()
    (home / "config.yaml").write_text("microsoft_ads:\n  developer_token: kept-token\n")
    assert _mode(home / "config.yaml") == 0o644
    _answer_reddit_only(monkeypatch)
    cli.run_init_wizard()
    assert "kept-token" in (home / "config.yaml").read_text()
    assert _mode(home / "config.yaml") == 0o600
    assert _mode(home) == 0o700


@posix_only
def test_a_cancelled_wizard_restores_the_old_config_owner_only(isolated_home, monkeypatch, permissive_umask):
    home = isolated_home / ".adloop"
    home.mkdir()
    (home / "config.yaml").write_text("reddit:\n  client_secret: old-secret\n")
    _answer_reddit_only(monkeypatch)
    seen = {}

    def cancel(**kwargs):
        seen["while_running"] = _mode(home / "config.yaml")
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run_wizard_post_config", cancel)
    with pytest.raises(KeyboardInterrupt):
        cli.run_init_wizard()
    assert seen["while_running"] == 0o600
    assert (home / "config.yaml").read_text() == "reddit:\n  client_secret: old-secret\n"
    assert _mode(home / "config.yaml") == 0o600


@posix_only
def test_a_linked_config_stays_a_link(isolated_home, tmp_path, monkeypatch, permissive_umask):
    kept = tmp_path / "dotfiles" / "adloop.yaml"
    kept.parent.mkdir()
    kept.write_text("{}")
    home = isolated_home / ".adloop"
    home.mkdir()
    (home / "config.yaml").symlink_to(kept)
    _answer_reddit_only(monkeypatch)
    cli.run_init_wizard()
    assert (home / "config.yaml").is_symlink()
    assert "new-secret" in kept.read_text()
    assert _mode(kept) == 0o600


@posix_only
def test_the_wizards_copy_of_the_google_credentials_is_owner_only(isolated_home, tmp_path, monkeypatch, permissive_umask):
    source = tmp_path / "client_secret_123.json"
    source.write_text('{"installed": {"client_secret": "s"}}')
    source.chmod(0o644)
    monkeypatch.setattr(cli, "_prompt_bool", lambda label, default=True: label.startswith("Copy "))

    class Stop(Exception):
        pass

    def stop(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(cli, "_wizard_google_discovery", stop)
    with pytest.raises(Stop):
        cli._run_wizard_post_config(
            credentials_path=str(source), project_id="", developer_token="", login_customer_id="",
            step_num=1, _existing=lambda section, key, fallback="": fallback, use_google=True,
        )
    copy = isolated_home / ".adloop" / "credentials.json"
    assert copy.read_text() == source.read_text()
    assert _mode(copy) == 0o600

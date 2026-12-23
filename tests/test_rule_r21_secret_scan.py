from __future__ import annotations

from pathlib import Path

import pytest

from policy_check import config as cfg
from policy_check.rules import registry
from policy_check.rules.base import RuleContext, Status


def make_ctx(
    repo_root: Path,
    labels: list[str] | None = None,
    repo_visibility: str | None = None,
) -> RuleContext:
    return RuleContext(
        repo_root=repo_root,
        profile="flat",
        policy_version="1.0.3",
        config=cfg.load(repo_root),
        pr_labels=labels or [],
        repo_visibility=repo_visibility,
    )


def get_rule():
    loaded = {rule.rule_id: rule for rule in registry.load_all()}
    assert "R-21" in loaded, "R-21 is not registered"
    return loaded["R-21"]


def _git_init(path: Path) -> None:
    # _iter_text_files 走 git ls-files；tmp repo 的檔案需先被 git 追蹤才會被掃描
    import subprocess

    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)


def test_r21_pass_when_shareable_clean(fixture_repo):
    repo = fixture_repo("secret-scan/shareable-clean")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.PASS
    assert "No R-21 confidentiality hits" in result.message


def test_r21_fail_when_shareable_has_marker(fixture_repo):
    repo = fixture_repo("secret-scan/shareable-leak")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.FAIL
    assert "shareable" in result.message
    assert any(line.endswith("platform.py:1 marker") for line in result.detail.splitlines())


def test_r21_warn_when_work_tier_has_marker(fixture_repo):
    repo = fixture_repo("secret-scan/work-leak")
    result = get_rule().check(make_ctx(repo, repo_visibility="public"))
    assert result.status == Status.WARN
    assert "visibility='public'" in result.message
    assert "marker:1" in result.message
    assert "BGW720" not in result.detail


def test_r21_fail_when_public_work_has_credential(tmp_path):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: work\n", encoding="utf-8"
    )
    (tmp_path / "token.txt").write_text("AKIA1234567890ABCDEF", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path, repo_visibility="public"))
    assert result.status == Status.FAIL
    assert "credential:1" in result.message
    assert "AKIA" not in result.detail


def test_r21_fail_when_unknown_work_has_credential(tmp_path):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: work\n", encoding="utf-8"
    )
    (tmp_path / "token.txt").write_text("github_pat_ABCDEF1234567890ABCDEF", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path))
    assert result.status == Status.FAIL
    assert "visibility='unknown'" in result.message
    assert "github_pat" not in result.detail


def test_r21_redacts_and_caps_detail_while_counting_all_hits(tmp_path):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: work\n", encoding="utf-8"
    )
    (tmp_path / "tokens.txt").write_text(
        "\n".join("AKIA1234567890ABCDEF" for _ in range(25)),
        encoding="utf-8",
    )
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path, repo_visibility="public"))
    assert result.status == Status.FAIL
    assert "credential:25" in result.message
    assert len(result.detail.splitlines()) == 20
    assert "AKIA" not in result.detail


def test_r21_warn_when_private_work_has_marker(fixture_repo):
    repo = fixture_repo("secret-scan/work-leak")
    result = get_rule().check(make_ctx(repo, repo_visibility="private"))
    assert result.status == Status.WARN
    assert "marker:1" in result.message


def test_r21_warn_when_private_work_has_credential(tmp_path):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: work\n", encoding="utf-8"
    )
    (tmp_path / "token.txt").write_text("AKIA1234567890ABCDEF", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path, repo_visibility="private"))
    assert result.status == Status.WARN
    assert "credential:1" in result.message
    assert "AKIA" not in result.detail


def test_r21_skip_with_exemption_label(fixture_repo):
    repo = fixture_repo("secret-scan/shareable-leak")
    result = get_rule().check(
        make_ctx(repo, labels=["policy-exempt:secret-scan"])
    )
    assert result.status == Status.SKIP
    assert result.exempt_label == "policy-exempt:secret-scan"


def test_r21_respects_config_allowlist(fixture_repo):
    repo = fixture_repo("secret-scan/shareable-allowlisted")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.PASS


def test_r21_exempts_own_rule_file(tmp_path):
    # 模擬 repo 內含本規則檔（其 denylist 字串不應觸發）
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n",
        encoding="utf-8",
    )
    rules_dir = tmp_path / "policy_check" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "r21_secret_scan.py").write_text(
        'MARKERS = "brcm broadcom BGW720"\n', encoding="utf-8"
    )
    from policy_check import config as cfg

    ctx = RuleContext(
        repo_root=tmp_path, profile="flat", policy_version="1.0.3",
        config=cfg.load(tmp_path),
        repo_visibility="public",
    )
    assert get_rule().check(ctx).status == Status.PASS


def test_r21_skips_gitignored_files(tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n",
        encoding="utf-8",
    )
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    (tmp_path / "clean.py").write_text("x = 1\n", encoding="utf-8")
    build = tmp_path / "build"
    build.mkdir()
    (build / "artifact.txt").write_text("leaked BGW720 marker\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    from policy_check import config as cfg

    ctx = RuleContext(
        repo_root=tmp_path, profile="flat", policy_version="1.0.3",
        config=cfg.load(tmp_path),
        repo_visibility="public",
    )
    # build/ is gitignored → its marker file is untracked → R-21 must not scan it
    assert get_rule().check(ctx).status == Status.PASS


def test_structural_detectors_always_on(tmp_path):
    # 結構偵測器（/home/<user>/ 絕對路徑）恆開，不受 markers 設定影響
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n"
        "secret_scan:\n  public_names: [bgw720, build20]\n", encoding="utf-8")
    (tmp_path / "f.txt").write_text("see /home/paul_chen/secret\n", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path, repo_visibility="unknown"))
    assert result.status == Status.FAIL
    assert result.detail.startswith("f.txt:1 structural")


def test_structural_path_detector_is_case_insensitive(tmp_path):
    # 個人絕對路徑須不分大小寫命中（大寫 username）
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n", encoding="utf-8")
    (tmp_path / "f.txt").write_text("path /home/Paul/secret\n", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path, repo_visibility="unknown"))
    assert result.status == Status.FAIL


def test_public_vendor_name_not_flagged(tmp_path):
    # 廠商／OS 名（baseline public_names）已減敏，不再觸發
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text("supports broadcom brcm prplOS marvell\n", encoding="utf-8")
    _git_init(tmp_path)
    assert get_rule().check(make_ctx(tmp_path)).status == Status.PASS


def test_marker_token_still_flagged(tmp_path):
    # 內部代號（baseline markers）仍觸發
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text("verify on BGW720 board\n", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path))
    assert result.status == Status.FAIL
    assert "marker" in result.detail


def test_repo_can_extend_markers(tmp_path):
    # 每 repo 的 secret_scan.markers 會「疊加」到 baseline，新代號也應觸發
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n"
        "secret_scan:\n  markers: [\"acme9000\"]\n", encoding="utf-8")
    (tmp_path / "x.md").write_text("internal acme9000 board\n", encoding="utf-8")
    _git_init(tmp_path)
    assert get_rule().check(make_ctx(tmp_path)).status == Status.FAIL


def test_repo_public_names_suppresses(tmp_path):
    # 每 repo 的 secret_scan.public_names 會抑制對應代號（即使屬 baseline markers）
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n"
        "secret_scan:\n  public_names: [\"bgw720\"]\n", encoding="utf-8")
    (tmp_path / "x.md").write_text("legacy BGW720 note\n", encoding="utf-8")
    _git_init(tmp_path)
    assert get_rule().check(make_ctx(tmp_path)).status == Status.PASS


def test_repo_public_names_cannot_suppress_credentials(tmp_path):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: work\n"
        "secret_scan:\n  public_names: [\"akia1234567890abcdef\"]\n",
        encoding="utf-8",
    )
    (tmp_path / "token.txt").write_text("AKIA1234567890ABCDEF", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path, repo_visibility="public"))
    assert result.status == Status.FAIL
    assert "credential:1" in result.message


@pytest.mark.parametrize("secret, detector", [
    ("AKIA1234567890ABCDEF", "credential"), ("ghp_" + "A1" * 18, "credential"),
    ("BGW720", "marker"), ("某廠", "marker"), ("2024某廠5G", "marker"),
], ids=["aws", "github", "ascii-marker", "cjk-marker", "cjk-marker-in-ascii"])
def test_r21_finds_a_token_written_next_to_chinese_text(tmp_path, secret, detector):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n"
        "secret_scan:\n  markers: ['某廠']\n  allow: [.paul-project.yml]\n", encoding="utf-8"
    )
    (tmp_path / "a.md").write_text(f"請登入{secret}主機後再執行。\n", encoding="utf-8")
    _git_init(tmp_path)
    result = get_rule().check(make_ctx(tmp_path))
    assert result.status == Status.FAIL
    assert result.detail == f"a.md:1 {detector}"


@pytest.mark.parametrize("text", [
    "xAKIA1234567890ABCDEF", "AKIA1234567890ABCDEF0", "_AKIA1234567890ABCDEF",
    "BGW7200", "myBGW720", "BGW720_x",
])
def test_r21_still_ignores_a_token_inside_a_longer_ascii_word(tmp_path, text):
    (tmp_path / ".paul-project.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.3\ntier: shareable\n", encoding="utf-8"
    )
    (tmp_path / "a.md").write_text(f"{text}\n", encoding="utf-8")
    _git_init(tmp_path)
    assert get_rule().check(make_ctx(tmp_path)).status == Status.PASS

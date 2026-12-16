"""홈페이지 배포 보호: 임시 복사본과 명령 대역만 사용하며 운영에는 접속하지 않는다."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


REPO = Path(__file__).resolve().parents[1]
MISMATCH = (
    "레포 homepage/ 가 origin/main 과 다릅니다(오래된 브랜치이거나 미커밋 변경). "
    "홈페이지 배포를 중단합니다"
)
EXCLUDES = {
    "tools/", "tests/", "docs/", "README*", ".gitignore", "*.py", "*.md",
    ".DS_Store", "__pycache__",
}


@pytest.fixture
def deployment(tmp_path):
    root = tmp_path / "repo with spaces"
    (root / "scripts").mkdir(parents=True)
    (root / "homepage").mkdir()
    (root / "app").mkdir()
    (root / "requirements.lock").write_text("example==1\n")
    for name in ("deploy.sh", "deploy_prune_remote.sh"):
        shutil.copyfile(REPO / "scripts" / name, root / "scripts" / name)
    key = tmp_path / "test.pem"
    key.touch()
    caller = tmp_path / "unrelated cwd"
    caller.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "commands.jsonl"
    stub = f"#!{sys.executable}\n" + r'''
import json
import os
from pathlib import Path
import sys

name, args = Path(sys.argv[0]).name, sys.argv[1:]
record = {"name": name, "args": args}
if name == "ssh":
    record["stdin"] = sys.stdin.read()  # heredoc을 실행하지 않고 기록만 한다.
with open(os.environ["DEPLOY_TEST_LOG"], "a") as stream:
    stream.write(json.dumps(record) + "\n")
if name == "git":
    if args[:2] != ["-C", os.environ["DEPLOY_TEST_ROOT"]]:
        sys.exit(90)
    command = args[2:]
    if command == ["fetch", "origin"]:
        sys.exit(int(os.environ.get("DEPLOY_TEST_FETCH_EXIT", "0")))
    if command == ["diff", "--quiet", "origin/main", "--", "homepage"]:
        sys.exit(int(os.environ.get("DEPLOY_TEST_DIFF_EXIT", "0")))
    if command == ["status", "--porcelain", "--untracked-files=all", "--", "homepage"]:
        print(os.environ.get("DEPLOY_TEST_STATUS", ""), end="")
        sys.exit(int(os.environ.get("DEPLOY_TEST_STATUS_EXIT", "0")))
    sys.exit(91)
if name == "curl":
    print("200", end="")
'''
    for name in ("git", "ssh", "rsync", "curl"):
        executable = bindir / name
        executable.write_text(stub)
        executable.chmod(0o700)
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("GLHAC_", "DEPLOY_TEST_", "BASH_FUNC_"))
        and name not in ("BASH_ENV", "ENV")
    }
    env.update({
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "GLHAC_SSH_KEY": str(key),
        "GLHAC_SSH_HOST": "deploy-test.invalid",
        "DEPLOY_TEST_LOG": str(log),
        "DEPLOY_TEST_ROOT": str(root),
    })

    def run(*args, **overrides):
        log.unlink(missing_ok=True)
        result = subprocess.run(
            ["bash", str(root / "scripts/deploy.sh"), *args],
            cwd=caller, env={**env, **overrides}, input="", text=True,
            capture_output=True, timeout=15,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, calls

    return root, caller, run


def test_default_source_uses_script_repository_from_another_cwd(deployment):
    root, _, run = deployment
    result, calls = run("--home-only", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert f"{root}/homepage → /var/www/glhac-home" in result.stdout
    assert "기본: 레포 homepage/" in result.stdout
    assert [call["args"][2] for call in calls] == ["fetch", "diff", "status"]
    assert all(call["name"] == "git" for call in calls)


@pytest.mark.parametrize("change", [
    {"DEPLOY_TEST_DIFF_EXIT": "1"},  # origin/main과 다른 브랜치/추적 파일
    {"DEPLOY_TEST_STATUS": " M homepage/index.html\n"},
    {"DEPLOY_TEST_STATUS": "M  homepage/index.html\n"},
    {"DEPLOY_TEST_STATUS": "?? homepage/new.html\n"},
    {"DEPLOY_TEST_DIFF_EXIT": "128"},
    {"DEPLOY_TEST_STATUS_EXIT": "128"},
])
@pytest.mark.parametrize("options", [(), ("--home-only",), ("--check-deps",), ("--dry-run",)])
def test_changed_or_unverifiable_homepage_stops_before_remote_commands(deployment, change, options):
    root, _, run = deployment
    result, calls = run(*options, **change)
    assert result.returncode == 1
    assert MISMATCH in result.stdout
    assert calls[0]["args"][2:] == ["fetch", "origin"]
    assert all(call["name"] == "git" for call in calls)
    assert not (root / "app/VERSION").exists()


def test_failed_fetch_stops_before_diff_and_dependency_ssh(deployment):
    _, _, run = deployment
    result, calls = run("--check-deps", DEPLOY_TEST_FETCH_EXIT="128")
    assert result.returncode == 1
    assert "git fetch origin 실패" in result.stdout
    assert len(calls) == 1 and calls[0]["args"][2:] == ["fetch", "origin"]


@pytest.mark.parametrize("alias", ["trailing-slash", "relative", "symlink"])
def test_repository_directory_aliases_still_require_origin_match(deployment, alias):
    root, caller, run = deployment
    if alias == "trailing-slash":
        source = str(root / "homepage") + "/"
    elif alias == "relative":
        source = os.path.relpath(root / "homepage", caller)
    else:
        link = caller / "home link"
        link.symlink_to(root / "homepage", target_is_directory=True)
        source = str(link)
    result, calls = run("--home-only", "--dry-run", GLHAC_HOME_SRC=source, DEPLOY_TEST_DIFF_EXIT="1")
    assert result.returncode == 1 and MISMATCH in result.stdout
    assert all(call["name"] == "git" for call in calls)


@pytest.mark.parametrize("bypass", ["app-only", "rollback", "external-source", "allow-diff"])
def test_guard_only_applies_to_repository_homepage_deployments(deployment, bypass):
    root, caller, run = deployment
    options, overrides = ["--home-only", "--dry-run"], {"DEPLOY_TEST_FETCH_EXIT": "128"}
    if bypass == "app-only":
        options = ["--app-only", "--dry-run"]
        (root / "homepage").rmdir()
    elif bypass == "rollback":
        options = ["--rollback"]
        (root / "homepage").rmdir()
    elif bypass == "external-source":
        external = caller / "external homepage"
        external.mkdir()
        overrides["GLHAC_HOME_SRC"] = str(external)
    else:
        overrides["GLHAC_HOME_ALLOW_DIFF"] = "1"
    result, calls = run(*options, **overrides)
    assert result.returncode == 0, result.stderr
    assert not any(call["name"] == "git" for call in calls)
    if bypass == "external-source":
        assert f"{external} → /var/www/glhac-home" in result.stdout
    elif bypass == "allow-diff":
        assert "GLHAC_HOME_ALLOW_DIFF=1" in result.stdout


@pytest.mark.parametrize("value", ["", "0", "true", "yes", "2"])
def test_only_exact_one_allows_homepage_difference(deployment, value):
    _, _, run = deployment
    result, calls = run("--home-only", "--dry-run", GLHAC_HOME_ALLOW_DIFF=value, DEPLOY_TEST_DIFF_EXIT="1")
    assert result.returncode == 1 and MISMATCH in result.stdout
    assert all(call["name"] == "git" for call in calls)


def test_missing_source_stops_before_dependency_ssh(deployment):
    root, _, run = deployment
    (root / "homepage").rmdir()
    result, calls = run("--check-deps")
    assert result.returncode == 1
    assert "홈페이지 소스가 없습니다" in result.stdout
    assert calls == []


def test_help_describes_repository_default_and_escape_hatch(deployment):
    _, _, run = deployment
    result, calls = run("--help")
    assert result.returncode == 0 and not calls
    assert "GLHAC_HOME_SRC: 스크립트가 있는 레포의 homepage/ 절대경로" in result.stdout
    assert "GLHAC_HOME_ALLOW_DIFF=1" in result.stdout


def test_homepage_upload_filters_keep_runtime_assets_and_server_only_files(deployment, tmp_path):
    root, _, run = deployment
    result, calls = run("--home-only")
    assert result.returncode == 0, result.stderr
    assert [call["name"] for call in calls[:3]] == ["git"] * 3
    uploads = [call["args"] for call in calls if call["name"] == "rsync"]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload[-2] == f"{root}/homepage/"
    assert upload[-1].startswith("deploy-test.invalid:/tmp/dep-home-")
    filters = [upload[index + 1] for index, arg in enumerate(upload) if arg == "--exclude"]
    assert set(filters) == EXCLUDES
    assert not any(arg.startswith("--delete") for arg in upload)

    # 전달된 rsync 인자를 그대로 로컬 디렉터리 복사에 재사용해 실제 필터 동작도 확인한다.
    rsync = shutil.which("rsync")
    if rsync is None:
        pytest.skip("실제 rsync 필터 검증에는 rsync가 필요합니다")
    included = {"index.html", "assets/main.js", "assets/main.css", "data/cakupan.json", "intro/movie.mp4"}
    excluded = {
        "tools/build.sh", "tests/fixture.html", "docs/example.html", "README", "README.txt",
        ".gitignore", "make_poster.py", "notes.md", ".DS_Store", "__pycache__/cache.pyc",
        "assets/notes.md", "assets/.DS_Store", "assets/__pycache__/cache.pyc",
    }
    for name in included | excluded:
        target = root / "homepage" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(name)
    destination = tmp_path / "local server"
    destination.mkdir()
    (destination / "server-only.txt").write_text("keep")
    copied = subprocess.run(
        [rsync, *upload[:-2], f"{root}/homepage/", f"{destination}/"],
        text=True, capture_output=True, timeout=15,
    )
    assert copied.returncode == 0, copied.stderr
    assert {str(item.relative_to(destination)) for item in destination.rglob("*") if item.is_file()} == included | {"server-only.txt"}

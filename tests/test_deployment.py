import fcntl
import io
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.database.migrate import upgrade_database
from scripts.deployment_data import (
    TOKEN_VAR, USERS_VAR, DeploymentDataError, backup, configure, restore, verify,
)

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/deployment_data.py"
DEPLOY = ROOT / "scripts/deploy.sh"


@pytest.fixture
def local_deployment(tmp_path):
    db = tmp_path / "panel.sqlite3"
    key = tmp_path / "panel.key"
    env = tmp_path / "runtime.env"
    upgrade_database(db)
    original_key = Fernet.generate_key()
    key.write_bytes(original_key + b"\n")
    key.chmod(0o600)
    configure(env, {TOKEN_VAR: "1234:mock-token", USERS_VAR: "۱۲۳,456,۱۲۳"})
    cipher = Fernet(original_key)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "INSERT INTO panels (name, panel_type, panel_version, base_url, encrypted_username, encrypted_password, "
            "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "Before", "sanaei", "2.9.4", "https://panel.example/",
                cipher.encrypt(b"example-user"), cipher.encrypt(b"example-secret"),
                "online", "2026-12-10 10:00:00", "2026-12-10 10:00:00",
            ),
        )
    return db, key, env


def test_backup_has_consistent_sqlite_data_including_uncheckpointed_wal_and_restores_credentials(local_deployment, tmp_path):
    db, key, env = local_deployment
    saved_key = key.read_bytes()
    archive = tmp_path / "snapshot.tar.gz"
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        with connection:
            connection.execute("UPDATE panels SET name = 'From WAL'")
        assert db.with_name(db.name + "-wal").exists()
        backup(db, key, env, archive)
    verify(archive)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        backup(db, key, env, archive)

    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE panels SET name = 'After backup'")
    key.write_bytes(Fernet.generate_key())
    configure(env, {TOKEN_VAR: "9999:temporary-token"})
    restore(archive, db, key, env, uid=os.geteuid(), gid=os.getegid())
    assert key.read_bytes() == saved_key
    assert "1234:mock-token" in env.read_text()
    assert "VPN_PANEL_AUTHORIZED_USER_IDS=123,456" in env.read_text()
    with closing(sqlite3.connect(db)) as connection:
        name, password = connection.execute("SELECT name, encrypted_password FROM panels").fetchone()
        assert name == "From WAL"
        assert Fernet(saved_key.strip()).decrypt(password) == b"example-secret"
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (db, key, env))


def test_restore_rejects_traversal_and_invalid_key_before_replacing_files(local_deployment, tmp_path):
    db, key, env = local_deployment
    original = [path.read_bytes() for path in local_deployment]
    archive = tmp_path / "unsafe.tar.gz"
    with tarfile.open(archive, "w:gz") as package:
        entry = tarfile.TarInfo("../outside.txt")
        entry.size = 3
        package.addfile(entry, io.BytesIO(b"bad"))
    with pytest.raises(DeploymentDataError):
        restore(archive, db, key, env, uid=os.geteuid(), gid=os.getegid())
    assert not (tmp_path / "outside.txt").exists()
    wrong_key = tmp_path / "wrong.key"
    wrong_key.write_bytes(Fernet.generate_key())
    with tarfile.open(archive, "w:gz") as package:
        for path, name in ((db, "database.sqlite3"), (wrong_key, "panel.key"), (env, "runtime.env")):
            package.add(path, arcname=name)
    with pytest.raises(DeploymentDataError):
        restore(archive, db, key, env, uid=os.geteuid(), gid=os.getegid())
    assert original == [path.read_bytes() for path in local_deployment]


def test_atomic_credential_edit_validates_and_preserves_other_config(local_deployment):
    _, _, env = local_deployment
    original = env.read_bytes()
    with pytest.raises(DeploymentDataError):
        configure(env, {TOKEN_VAR: "9999:token\nINJECTED=yes"})
    assert env.read_bytes() == original
    with env.open("a") as stream:
        stream.write("VPN_PANEL_DISPLAY_TIMEZONE=Asia/Tehran\n")
    configure(env, {USERS_VAR: "۵, 7"})
    assert "VPN_PANEL_AUTHORIZED_USER_IDS=5,7" in env.read_text()
    assert "VPN_PANEL_BOT_TOKEN=1234:mock-token" in env.read_text()
    assert "VPN_PANEL_DISPLAY_TIMEZONE=Asia/Tehran" in env.read_text()


def shell_management(tmp_path, local_deployment, script):
    test_env = os.environ | {
        "TEMP_DEPLOY": str(tmp_path),
        "DEPLOY_LIBRARY": str(DEPLOY),
        "DEPLOY_PYTHON": sys.executable,
        "DEPLOY_HELPER": str(HELPER),
        "TEST_DATABASE": str(local_deployment[0]),
        "TEST_KEY": str(local_deployment[1]),
        "TEST_CONFIG": str(local_deployment[2]),
    }
    bash = """
set -Eeuo pipefail
source "$DEPLOY_LIBRARY"
SERVICE_USER=$(id -un)
SYSTEM_PYTHON=$DEPLOY_PYTHON
DATA_TOOL=$DEPLOY_HELPER
INSTALL_ROOT=$TEMP_DEPLOY
BACKUP_DIR=$TEMP_DEPLOY/backups
CURRENT=$TEMP_DEPLOY/current
DATABASE=$TEST_DATABASE
KEY=$TEST_KEY
ENV_FILE=$TEST_CONFIG
old=$TEMP_DEPLOY/old
target=$TEMP_DEPLOY/new
mkdir -p "$old" "$target" "$BACKUP_DIR"
ln -s "$old" "$CURRENT"
touch "$TEMP_DEPLOY/active"
systemctl() {
    case "$1" in
      is-active) [[ -f "$TEMP_DEPLOY/active" ]] ;;
      stop) rm -f "$TEMP_DEPLOY/active" ;;
      *) return 2 ;;
    esac
}
start_checked() { touch "$TEMP_DEPLOY/active"; }
"""
    return subprocess.run(["bash", "-c", bash + script], env=test_env, text=True, capture_output=True)


@pytest.mark.parametrize("failure", ["migration", "start"])
def test_failed_update_rolls_back_migrated_data_and_active_version(local_deployment, tmp_path, failure):
    script = """
app_command() {
    [[ "$1" == "$target" && "$2" == --migrate ]]
    "$SYSTEM_PYTHON" -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("UPDATE panels SET name=\'"'"'Changed\'"'"'"); c.commit()' "$DATABASE"
    if [[ FAILURE == migration ]]; then return 1; fi
}
start_checked() {
    if [[ FAILURE == start && "$(readlink "$CURRENT")" == "$target" ]]; then return 1; fi
    touch "$TEMP_DEPLOY/active"
}
apply_with_rollback "$target" '' preserve
""".replace("FAILURE", failure)
    result = shell_management(tmp_path, local_deployment, script)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "The previous data and settings were restored." in result.stderr
    assert (tmp_path / "current").resolve() == tmp_path / "old"
    assert (tmp_path / "active").is_file()
    assert len(list((tmp_path / "backups").glob("*.tar.gz"))) == 1
    with closing(sqlite3.connect(local_deployment[0])) as connection:
        assert connection.execute("SELECT name FROM panels").fetchone() == ("Before",)


def test_confirmed_restore_can_recover_a_corrupt_local_database(local_deployment, tmp_path):
    db, key, env = local_deployment
    archive = tmp_path / "valid.tar.gz"
    backup(db, key, env, archive)
    db.write_bytes(b"corrupt")
    result = shell_management(tmp_path, local_deployment, """
app_command() { [[ "$2" == --migrate ]]; }
apply_with_rollback "$old" "$TEMP_DEPLOY/valid.tar.gz" preserve
""")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert (tmp_path / "active").is_file()
    (raw,) = (tmp_path / "backups").glob("before-restore.*")
    assert (raw / "database").read_bytes() == b"corrupt"
    assert stat.S_IMODE(raw.stat().st_mode) == 0o700
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT name FROM panels").fetchone() == ("Before",)


def test_supported_linux_releases_and_non_mutating_help():
    script = """
source "$1"
for release in 'ubuntu 22.04' 'ubuntu 24.04' 'debian 12'; do
    read -r distribution version <<<"$release"
    check_platform "$distribution" "$version" amd64 || exit 1
    check_platform "$distribution" "$version" arm64 || exit 1
done
if check_platform ubuntu 20.04 amd64 || check_platform debian 12 i386; then exit 1; fi
"""
    subprocess.run(["bash", "-c", script, "bash", str(DEPLOY)], check=True, capture_output=True)
    for name in ("install.sh", "manage.sh"):
        subprocess.run(["bash", "-n", str(ROOT / name)], check=True)
        result = subprocess.run([str(ROOT / name), "--help"], check=True, text=True, capture_output=True)
        assert result.stdout.startswith("Usage: ")
    subprocess.run(["bash", "-n", str(DEPLOY)], check=True)


@pytest.mark.parametrize(
    ("curl_status", "has_git"),
    [(0, False), (0, True), (22, False)],
)
def test_readme_install_command_bootstraps_git_and_runs_the_installer_in_one_command(tmp_path, curl_status, has_git):
    command = next(
        line for line in (ROOT / "README.md").read_text().splitlines()
        if line.startswith("bash <(curl ")
    )
    commands = tmp_path / "commands"
    commands.mkdir()
    for executable in ("bash", "mktemp", "rm"):
        (commands / executable).symlink_to(Path("/usr/bin") / executable)

    def stub(path, code):
        path.write_text("#!/bin/bash\nset -eu\n" + code)
        path.chmod(0o755)

    stub(commands / "sudo", '[[ "$1" == -- ]]\nshift\nexec "$@"\n')
    stub(commands / "curl", """
printf 'curl %s\\n' "$*" >>"$COMMAND_LOG"
if [[ "$CURL_STATUS" != 0 ]]; then exit "$CURL_STATUS"; fi
/usr/bin/cat "$INSTALL_SOURCE"
""")
    git = tmp_path / "git-stub"
    stub(git, """
printf 'git %s\\n' "$*" >>"$COMMAND_LOG"
checkout=${@: -1}
printf '%s\\n' "$checkout" >>"$CHECKOUT_LOG"
printf '%s\\n' '#!/bin/bash' 'printf "installer ran\\n" >>"$COMMAND_LOG"' >"$checkout/install.sh"
""")
    stub(commands / "apt-get", """
printf 'apt-get %s\\n' "$*" >>"$COMMAND_LOG"
if [[ "$1" == install ]]; then /usr/bin/cp "$GIT_STUB" "$MOCK_BIN/git"; fi
""")
    if has_git:
        (commands / "git").symlink_to(git)
    log = tmp_path / "commands.log"
    path_log = tmp_path / "checkout.log"
    env = os.environ | {
        "PATH": str(commands), "COMMAND_LOG": str(log), "CHECKOUT_LOG": str(path_log),
        "GIT_STUB": str(git), "MOCK_BIN": str(commands), "INSTALL_SOURCE": str(ROOT / "install.sh"),
        "CURL_STATUS": str(curl_status),
    }
    run = subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env, capture_output=True, text=True)
    lines = log.read_text().splitlines()
    url = "https://raw.githubusercontent.com/Parsakhanmohamadi/vpn-panel-manager/HEAD/install.sh"
    assert lines[0] == f"curl -fsSL {url}"
    if curl_status:
        assert run.returncode != 0 and len(lines) == 1
        assert not path_log.exists()
        return
    assert run.returncode == 0, run.stderr
    if not has_git:
        assert lines[1:3] == ["apt-get update", "apt-get install -y --no-install-recommends git ca-certificates"]
    else:
        assert not any(line.startswith("apt-get ") for line in lines)
    assert lines[-2].startswith("git clone --depth 1 https://github.com/Parsakhanmohamadi/vpn-panel-manager.git ")
    assert lines[-1] == "installer ran"
    assert not Path(path_log.read_text().strip()).exists()


def test_unit_uses_nonroot_service_and_separate_persistent_paths():
    from configparser import ConfigParser

    unit = ConfigParser(interpolation=None)
    unit.read(ROOT / "scripts/vpn-panel-manager.service")
    service = unit["Service"]
    assert service["User"] == service["Group"] == "vpn-panel-manager"
    assert service["NoNewPrivileges"] == "yes"
    assert service["EnvironmentFile"] == "/etc/vpn-panel-manager/runtime.env"
    assert service["ReadWritePaths"] == "/var/lib/vpn-panel-manager/data"
    assert "/opt/vpn-panel-manager/current/.venv/bin/python -m app.main --run" in service["ExecStart"]
    assert unit["Install"]["WantedBy"] == "multi-user.target"


@pytest.mark.parametrize("shallow", [True, False])
def test_installer_copies_checkout_commit_into_local_store(tmp_path, shallow):
    def git(*args):
        return subprocess.run(
            ["git", *map(str, args)], check=True, capture_output=True, text=True,
        ).stdout.strip()

    upstream = tmp_path / "upstream"
    checkout = tmp_path / "deployment checkout"
    store = tmp_path / "source.git"
    git("init", "--initial-branch=main", upstream)
    (upstream / "example").write_text("first version\n")
    git("-C", upstream, "add", "example")
    identity = ["-C", upstream, "-c", "user.name=Test", "-c", "user.email=test@example.com"]
    git(*identity, "commit", "-m", "first version")
    (upstream / "example").write_text("second version\n")
    git(*identity, "commit", "-am", "second version")

    depth = ["--depth=1"] if shallow else []
    git("clone", *depth, upstream.as_uri(), checkout)
    expected = git("-C", checkout, "rev-parse", "HEAD")
    assert git("-C", checkout, "rev-parse", "--is-shallow-repository") == str(shallow).lower()
    git("init", "--bare", store)
    result = subprocess.run(
        ["bash", "-ec", 'source "$1"; fetch_install_commit "$2" "$3"', "_", str(DEPLOY), str(checkout), str(store)],
        check=True, capture_output=True, text=True,
    )
    assert result.stdout.strip() == expected
    assert git(f"--git-dir={store}", "show", f"{expected}:example") == "second version"

    (upstream / "example").write_text("next update\n")
    git(*identity, "commit", "-am", "next update")
    git(f"--git-dir={store}", "fetch", "--no-tags", upstream, "refs/heads/main")
    assert git(f"--git-dir={store}", "show", "FETCH_HEAD:example") == "next update"


def test_deployment_uv_ignores_root_working_directory_and_uses_managed_python(tmp_path):
    caller = tmp_path / "root"
    data = tmp_path / "data"
    caller.mkdir()
    data.mkdir()
    uv = tmp_path / "uv"
    uv.write_text(
        '#!/bin/bash\n'
        '[[ "$PWD" == "$EXPECTED_DATA_ROOT" ]] || exit 13\n'
        '[[ "$UV_CACHE_DIR" == "$EXPECTED_DATA_ROOT/cache" ]] || exit 2\n'
        '[[ "$UV_PYTHON_INSTALL_DIR" == "$EXPECTED_DATA_ROOT/python" ]] || exit 3\n'
        'printf "%s\\n" "$*"\n'
    )
    uv.chmod(0o755)
    cmd = """
source "$1"
DATA_ROOT=$2
UV_CACHE=$DATA_ROOT/cache
PYTHON_RUNTIME=$DATA_ROOT/python
UV=$3
export EXPECTED_DATA_ROOT=$DATA_ROOT
runuser() {
    [[ "$1" == -u && "$2" == "$SERVICE_USER" && "$3" == -- && "$4" == env && "$5" == -i ]]
    shift 5
    env -i EXPECTED_DATA_ROOT="$DATA_ROOT" "$@"
}
find_python
deployment_uv python install --no-bin "$PYTHON_VERSION"
deployment_uv venv --python /example/python /example/venv
deployment_uv pip sync --require-hashes /example/requirements.txt
"""
    result = subprocess.run(
        ["bash", "-ec", cmd, "_", str(DEPLOY), str(data), str(uv)],
        cwd=caller, check=True, capture_output=True, text=True,
    )
    assert result.stdout.splitlines() == [
        "--no-config python find --no-project --system --managed-python 3.12.14",
        "--no-config python install --no-bin 3.12.14",
        "--no-config venv --python /example/python /example/venv",
        "--no-config pip sync --require-hashes /example/requirements.txt",
    ]

def test_contended_deployment_lock_fails_immediately_and_allows_retry(tmp_path):
    lock = tmp_path / "vpn-panel-manager.lock"
    operation = tmp_path / "operation-started"
    command = [
        "bash", "-ec",
        'source "$1"; DEPLOYMENT_LOCK=$2; lock_deployment && touch "$3"',
        "_", str(DEPLOY), str(lock), str(operation),
    ]
    with lock.open("w") as existing:
        fcntl.flock(existing, fcntl.LOCK_EX)
        result = subprocess.run(command, capture_output=True, text=True, timeout=2)
        assert result.returncode == 1
        assert "Another VPN Panel Manager installation or management command is running." in result.stderr
        assert not operation.exists()

    subprocess.run(command, check=True, timeout=2)
    assert operation.is_file()

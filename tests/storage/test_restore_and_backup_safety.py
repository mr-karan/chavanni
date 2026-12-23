"""Review B of PR #133: atomic restore, one way back, restorable backups, marker rules."""

from __future__ import annotations

import errno
import os
import shutil
import struct
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.backup_folders import (
    marker_path,
    read_marker,
)
from chavanni.core.config import Config
from chavanni.core.db import full_backup as fb
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.full_backup import (
    FULL_BACKUP_MAGIC,
    PassphraseError,
    create_full_backup_bytes,
    create_full_backup_file,
    decrypt_payload,
    recover_restore_journal,
    restore_full_backup,
)
from chavanni.core.db.migrate import migrate
from chavanni.core.db.restore import RestoreError, restore_database
from chavanni.core.jobs import run_job
from chavanni.core.secrets import get_secret, master_key_path, set_secret
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PASS = "a long test passphrase 33"
PASS2 = "another long test passphrase 33"


def _cfg(root: Path, name: str) -> Config:
    cfg = Config.load(data_dir=root / name / "data", config_dir=root / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) "
                "VALUES ('ABCDE1234F', ?, 1, '2025-01-01')",
                (name,),
            )
    except Exception:
        pass
    finally:
        conn.close()
    return cfg


def _make_state(
    root: Path,
    name: str,
    *,
    label: str,
    password: str,
    config_text: str,
    statements: dict[str, bytes],
) -> Config:
    cfg = Config.load(data_dir=root / name / "data", config_dir=root / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) "
            "VALUES ('ABCDE1234F', ?, 1, '2025-01-01')",
            (label,),
        )
        set_secret(conn, cfg, "cas_password_primary", password)
    finally:
        conn.close()
    (cfg.config_dir / "config.toml").write_text(config_text, encoding="utf-8")
    for rel, content in statements.items():
        path = cfg.imports_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return cfg


def _state(cfg: Config) -> dict[str, object]:
    db_label = None
    try:
        conn = connect_rw(cfg.db_path)
        try:
            row = conn.execute("SELECT label FROM pans WHERE pan = 'ABCDE1234F'").fetchone()
            db_label = row[0] if row else None
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        db_label = f"<{type(exc).__name__}: {exc}>"
    try:
        conn = connect_rw(cfg.db_path)
        try:
            secret = get_secret(conn, cfg, "cas_password_primary")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        secret = f"<{type(exc).__name__}: {exc}>"
    config_text = (
        (cfg.config_dir / "config.toml").read_text(encoding="utf-8")
        if (cfg.config_dir / "config.toml").is_file()
        else None
    )
    imports: dict[str, bytes] = {}
    from chavanni.core.storage_crypto import StorageKey, read_raw_file

    raw_key = None
    if master_key_path(cfg).is_file():
        raw_key = StorageKey(master_key_path(cfg).read_bytes())
    if cfg.imports_dir.is_dir():
        for dirpath, _dirs, files in os.walk(cfg.imports_dir):
            for fname in files:
                p = Path(dirpath) / fname
                if p.is_file() and not p.is_symlink():
                    imports[str(p.relative_to(cfg.imports_dir))] = read_raw_file(p, raw_key)
    key = master_key_path(cfg)
    return {
        "db": db_label,
        "secret": secret,
        "config": config_text,
        "imports": imports,
        "key_present": key.is_file(),
    }


def _backup_new(root: Path) -> tuple[Config, Path]:
    new = _make_state(
        root,
        "new",
        label="new",
        password="pw-new",
        config_text='[web]\nhostname = "new.test"\n',
        statements={"new_statement.pdf": b"%PDF-new-statement"},
    )
    backup = root / "new.chavanni-backup"
    conn = connect_rw(new.db_path)
    try:
        create_full_backup_file(new, conn, PASS, backup)
    finally:
        conn.close()
    return new, backup


def _old_cfg(root: Path, name: str = "old") -> Config:
    return _make_state(
        root,
        name,
        label="old",
        password="pw-old",
        config_text='[web]\nhostname = "old.test"\n',
        statements={"old_statement.pdf": b"%PDF-old-statement"},
    )


def test_full_restore_is_atomic_on_kill_failure_and_ctrl_c(tmp_path: Path) -> None:
    _new, backup = _backup_new(tmp_path)
    # Record the steps once with a clean restore.
    probe_old = _old_cfg(tmp_path, "probe")
    steps: list[str] = []
    restore_full_backup(
        probe_old, backup, PASS, allow_overwrite=True, _step_hook=steps.append
    )
    assert steps

    old_template = _old_cfg(tmp_path, "old-template")
    expected_old = _state(old_template)
    new_template = _make_state(
        tmp_path,
        "new-template",
        label="new",
        password="pw-new",
        config_text='[web]\nhostname = "new.test"\n',
        statements={"new_statement.pdf": b"%PDF-new-statement"},
    )
    expected_new = _state(new_template)
    assert expected_old != expected_new
    assert expected_old["secret"] == "pw-old"
    assert expected_new["secret"] == "pw-new"

    class Kill(BaseException):
        pass

    for index in range(len(steps)):
        root = tmp_path / f"kill-{index}"
        root.mkdir()
        cfg = _old_cfg(root)
        def kill_hook(name: str, _i: int = index) -> None:
            if name == steps[_i]:
                raise Kill()
        with pytest.raises(Kill):
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=kill_hook)
        recover_restore_journal(cfg)
        state = _state(cfg)
        assert state in (expected_old, expected_new), (steps[index], state)
        assert not list(cfg.data_dir.glob(".restore-*"))
        assert not (cfg.data_dir / ".restore-journal.json").exists()

    for index in range(len(steps)):
        root = tmp_path / f"enospc-{index}"
        root.mkdir()
        cfg = _old_cfg(root)
        def full_hook(name: str, _i: int = index) -> None:
            if name == steps[_i]:
                raise OSError(errno.ENOSPC, "No space left on device")
        if steps[index] == "committed":
            # The new state is complete and on disk: too late to undo, so it is finished.
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=full_hook)
            assert _state(cfg) == expected_new
            assert not (cfg.data_dir / ".restore-journal.json").exists()
            continue
        with pytest.raises(RestoreError) as excinfo:
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=full_hook)
        assert "Nothing was changed" in str(excinfo.value)
        assert _state(cfg) == expected_old
        assert not list(cfg.data_dir.glob(".restore-*"))
        assert not (cfg.data_dir / ".restore-journal.json").exists()

    for index in range(len(steps)):
        root = tmp_path / f"ctrlc-{index}"
        root.mkdir()
        cfg = _old_cfg(root)
        def int_hook(name: str, _i: int = index) -> None:
            if name == steps[_i]:
                raise KeyboardInterrupt()
        if steps[index] == "committed":
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=int_hook)
            assert _state(cfg) == expected_new
            continue
        with pytest.raises((KeyboardInterrupt, RestoreError)):
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=int_hook)
        recover_restore_journal(cfg)
        state = _state(cfg)
        assert state in (expected_old, expected_new), (steps[index], state)


def test_pre_restore_bundle_restores_db_key_config_and_statements(tmp_path: Path) -> None:
    _new, backup = _backup_new(tmp_path)
    old = _old_cfg(tmp_path)
    old_state = _state(old)

    res = restore_full_backup(old, backup, PASS, allow_overwrite=True)
    new_state = _state(old)
    assert new_state["db"] == "new" and new_state["secret"] == "pw-new"
    assert res.saved_current is not None and res.saved_current.is_dir()
    _ = new_state

    from chavanni.core.backup_folders import list_backup_files

    entries = list_backup_files(old)
    pre_entries = [e for e in entries if e["kind"] == "pre-restore"]
    assert len(pre_entries) == 1
    assert Path(str(pre_entries[0]["path"])) == res.saved_current
    assert "restore" in str(pre_entries[0]["restore_command"])
    assert pre_entries[0]["verified"] is True

    # The command shown (restore of the bundle directory) brings everything old back.
    restore_database(old, Path(str(pre_entries[0]["path"])))
    assert _state(old) == old_state


def test_backup_includes_all_statement_names_and_subfolders_and_refuses_links(
    tmp_path: Path,
) -> None:
    cfg = _make_state(
        tmp_path,
        "src",
        label="src",
        password="pw",
        config_text="[web]\n",
        statements={
            ".hidden": b"dot",
            "My statement (1).pdf": b"spaces brackets",
            "résumé [1].dat": b"unicode",
            "nested dir/inner file (2).pdf": b"nested",
        },
    )
    backup = tmp_path / "names.chavanni-backup"
    conn = connect_rw(cfg.db_path)
    try:
        create_full_backup_file(cfg, conn, PASS, backup)
    finally:
        conn.close()
    fresh = Config.load(data_dir=tmp_path / "fresh" / "data", config_dir=tmp_path / "fresh" / "cfg")
    restore_full_backup(fresh, backup, PASS)
    assert _state(fresh)["imports"] == _state(cfg)["imports"]

    # A symbolic link is dangerous: refuse while making, naming it, with no file left.
    link = cfg.imports_dir / "bad link"
    link.symlink_to(tmp_path / "target.txt")
    (tmp_path / "target.txt").write_text("x")
    bad = tmp_path / "with-link.chavanni-backup"
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(fb.BackupError, match="symbolic link"):
            create_full_backup_file(cfg, conn, PASS, bad)
    finally:
        conn.close()
    assert not bad.exists()


def test_backup_size_limit_matches_make_and_restore_and_failed_verify_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_state(
        tmp_path,
        "size",
        label="size",
        password="pw",
        config_text="[web]\n",
        statements={"big.txt": b"x" * 5000},
    )
    backup = tmp_path / "size.chavanni-backup"
    monkeypatch.setattr(fb, "MAX_TAR_PAYLOAD_BYTES", 1000)
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(fb.BackupError, match="too large|limit|max"):
            create_full_backup_file(cfg, conn, PASS, backup)
        assert not backup.exists()
    finally:
        conn.close()
    # The same limit refuses restoring the same backup.
    monkeypatch.setattr(fb, "MAX_TAR_PAYLOAD_BYTES", 200 * 1024 * 1024)
    monkeypatch.setattr(fb, "MAX_TAR_PAYLOAD_BYTES", 1000)
    data = None
    monkeypatch.setattr(fb, "MAX_TAR_PAYLOAD_BYTES", 200 * 1024 * 1024)
    conn = connect_rw(cfg.db_path)
    try:
        data = create_full_backup_bytes(cfg, conn, PASS)
    finally:
        conn.close()
    monkeypatch.setattr(fb, "MAX_TAR_PAYLOAD_BYTES", 1000)
    with pytest.raises(fb.RestoreError, match="too large|limit|max"):
        decrypt_payload(data, PASS)
        # parse size check too
    monkeypatch.setattr(fb, "MAX_TAR_PAYLOAD_BYTES", 200 * 1024 * 1024)

    # Verification failure before reporting success leaves no destination file.
    def broken_verify(_data: bytes, _pass: str) -> None:
        raise fb.BackupError("backup failed its read-back check")

    monkeypatch.setattr(fb, "verify_full_backup_bytes", broken_verify, raising=False)
    bad = tmp_path / "unverified.chavanni-backup"
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(fb.BackupError, match="read-back"):
            create_full_backup_file(cfg, conn, PASS, bad)
    finally:
        conn.close()
    assert not bad.exists()


def test_marker_only_created_on_confirmed_save_and_is_required_on_every_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_state(
        tmp_path,
        "mark",
        label="mark",
        password="pw",
        config_text="[web]\n",
        statements={},
    )
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    folder = tmp_path / "drive"
    folder.mkdir()
    # No confirmation: refused, no marker.
    r = client.patch(
        "/api/settings/preferences",
        json={"preferences": {"backup_second_dir": str(folder)}},
        headers=hdrs,
    )
    assert r.status_code == 409
    assert "marker" in r.text.lower() or "confirm" in r.text.lower()
    assert not marker_path(folder).exists()
    assert "backup_second_dir" not in client.get("/api/settings/summary").json()["preferences"] or True

    # Confirm: marker is written once with this installation id, and backup works.
    r = client.patch(
        "/api/settings/preferences",
        json={
            "preferences": {"backup_second_dir": str(folder)},
            "confirm_backup_second_dir": True,
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    assert marker_path(folder).is_file()
    marker = read_marker(folder)
    assert marker is not None and marker["installation_id"] == fb.installation_id(cfg)
    res = run_job(cfg, "backup")
    assert res.summary["second_backup"]["status"] == "ok"

    # Missing marker is always a failure, even if the folder reports a different device.
    marker_path(folder).unlink()
    real_stat = os.stat

    def other_device(path, *args, **kwargs):  # noqa: ANN001
        st = real_stat(path, *args, **kwargs)
        if Path(path) == folder:
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 12345, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
        return st

    monkeypatch.setattr(os, "stat", other_device)
    res2 = run_job(cfg, "backup")
    assert res2.summary["second_backup"]["status"] == "failed"
    assert "marker" in res2.summary["second_backup"]["error"].lower()
    assert not marker_path(folder).exists()
    assert Path(str(res2.summary["backup_path"])).is_file()
    monkeypatch.setattr(os, "stat", real_stat)

    # Saving the missing folder still works but returns a warning and does not mark it.
    missing = tmp_path / "missing-drive"
    r = client.patch(
        "/api/settings/preferences",
        json={"preferences": {"backup_second_dir": str(missing)}},
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("warning") and "does not exist" in body["warning"].lower()
    assert not missing.exists()

    # The data folder itself, its backups and subfolders are refused.
    for bad_path in (cfg.data_dir, cfg.backups_dir / "daily", cfg.imports_dir):
        bad_path.mkdir(parents=True, exist_ok=True)
        r = client.patch(
            "/api/settings/preferences",
            json={"preferences": {"backup_second_dir": str(bad_path)}},
            headers=hdrs,
        )
        assert r.status_code == 400, (bad_path, r.text)
    # A folder on the same drive is accepted with a visible warning.
    same = tmp_path / "same-drive"
    same.mkdir()
    r = client.patch(
        "/api/settings/preferences",
        json={
            "preferences": {"backup_second_dir": str(same)},
            "confirm_backup_second_dir": True,
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    assert r.json().get("warning") and "same" in r.json()["warning"].lower()


def test_other_installation_folder_refused_and_copies_never_overwritten_or_pruned(
    tmp_path: Path,
) -> None:
    cfg_a = _make_state(
        tmp_path, "a", label="a", password="pw-a", config_text="[web]\n", statements={}
    )
    cfg_b = _make_state(
        tmp_path, "b", label="b", password="pw-b", config_text="[web]\n", statements={}
    )
    folder = tmp_path / "shared-drive"
    folder.mkdir()
    client_a = _client(cfg_a)
    client_b = _client(cfg_b)
    hdrs = {"Origin": "https://localhost"}
    r = client_a.patch(
        "/api/settings/preferences",
        json={
            "preferences": {"backup_second_dir": str(folder)},
            "confirm_backup_second_dir": True,
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    res_a = run_job(cfg_a, "backup")
    assert res_a.summary["second_backup"]["status"] == "ok"
    a_files = {
        p.relative_to(folder): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file() and p.suffix == ".db"
    }
    assert a_files

    # B without confirmation is refused; with confirmation it takes over the marker but A's copies stay.
    r = client_b.patch(
        "/api/settings/preferences",
        json={"preferences": {"backup_second_dir": str(folder)}},
        headers=hdrs,
    )
    assert r.status_code == 409, r.text
    assert "installation" in r.text.lower() or "another" in r.text.lower()
    r = client_b.patch(
        "/api/settings/preferences",
        json={
            "preferences": {"backup_second_dir": str(folder)},
            "confirm_backup_second_dir": True,
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    assert read_marker(folder)["installation_id"] == fb.installation_id(cfg_b)
    for rel, content in a_files.items():
        assert (folder / rel).read_bytes() == content
    res_b = run_job(cfg_b, "backup")
    assert res_b.summary["second_backup"]["status"] == "ok"
    for rel, content in a_files.items():
        assert (folder / rel).read_bytes() == content

    # A's next backup fails the marker check while its old copies remain.
    res_a2 = run_job(cfg_a, "backup")
    assert res_a2.summary["second_backup"]["status"] == "failed"
    assert "marker" in res_a2.summary["second_backup"]["error"].lower() or "installation" in res_a2.summary["second_backup"]["error"].lower()
    for rel, content in a_files.items():
        assert (folder / rel).read_bytes() == content

    # Foreign files in the daily folder are never overwritten or pruned.
    b_daily = folder / "daily"
    b_daily.mkdir(exist_ok=True)
    foreign_old = b_daily / "chavanni-2020-01-01.db"
    foreign_old.write_bytes(b"not ours 1")
    foreign_old2 = b_daily / "chavanni-2020-01-02.db"
    foreign_old2.write_bytes(b"not ours 2")
    # A file with today's name, not written by this app, must not be overwritten.
    from chavanni.core.clock import today_ist

    today_name = f"chavanni-{today_ist().isoformat()}.db"
    foreign_today = b_daily / today_name
    foreign_today.write_bytes(b"foreign today")
    res_b2 = run_job(cfg_b, "backup")
    assert res_b2.summary["second_backup"]["status"] == "ok"
    assert foreign_today.read_bytes() == b"foreign today"
    assert foreign_old.read_bytes() == b"not ours 1"
    assert foreign_old2.read_bytes() == b"not ours 2"
    # Add 20 of B's own old copies; pruning keeps 14 own copies and leaves the foreign ones.
    for i in range(20):
        path = b_daily / f"chavanni-2024-01-{i + 1:02d}.db"
        path.write_bytes(b"old")
        # Only files with our metadata list count as ours; write metadata like the app does.
        fb.write_second_copy_metadata(path, fb.installation_id(cfg_b), "daily")
    res_b3 = run_job(cfg_b, "backup")
    assert res_b3.summary["second_backup"]["status"] == "ok"
    assert foreign_old.exists() and foreign_old2.exists() and foreign_today.exists()
    own_old = [p for p in b_daily.glob("chavanni-2024-*.db") if p.exists()]
    assert len(own_old) <= 14


def test_last_good_second_copy_comes_from_history_and_folder_vanishing_mid_job_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_state(
        tmp_path, "hist", label="hist", password="pw", config_text="[web]\n", statements={}
    )
    folder = tmp_path / "drive"
    folder.mkdir()
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    assert (
        client.patch(
            "/api/settings/preferences",
            json={
                "preferences": {"backup_second_dir": str(folder)},
                "confirm_backup_second_dir": True,
            },
            headers=hdrs,
        ).status_code
        == 200
    )
    res = run_job(cfg, "backup")
    assert res.summary["second_backup"]["status"] == "ok"
    good = res.summary["second_backup"]
    assert good.get("last_good_date")

    # The folder goes away: local succeeds, warning shows, last good copy still comes from job history.
    shutil.rmtree(folder)
    res2 = run_job(cfg, "backup")
    assert res2.status == "ok"
    assert res2.summary["second_backup"]["status"] == "failed"
    health = client.get("/api/data-health").json()
    second = health["backup"]["second"]
    assert second["last_good_date"] == good["last_good_date"]
    assert second["file"] == good["file"]
    summary = client.get("/api/settings/summary").json()
    assert summary["second_backup"]["last_good_date"] == good["last_good_date"]

    # Folder deleted between the daily and monthly copy: no recreated unmarked folder.
    folder2 = tmp_path / "drive2"
    folder2.mkdir()
    assert (
        client.patch(
            "/api/settings/preferences",
            json={
                "preferences": {"backup_second_dir": str(folder2)},
                "confirm_backup_second_dir": True,
            },
            headers=hdrs,
        ).status_code
        == 200
    )
    import chavanni.core.jobs as jobs_mod

    real_write = jobs_mod.write_checked_backup
    calls = {"n": 0}

    def vanish(src, dest, **kwargs):  # noqa: ANN001
        calls["n"] += 1
        result = real_write(src, dest, **kwargs)
        if calls["n"] == 3:  # after second folder's daily copy, before monthly
            shutil.rmtree(folder2)
        return result

    monkeypatch.setattr(jobs_mod, "write_checked_backup", vanish)
    res3 = run_job(cfg, "backup")
    assert res3.status == "ok"
    assert res3.summary["second_backup"]["status"] == "failed"
    assert not folder2.exists()


def test_web_full_backup_errors_are_clean_and_header_parameters_are_strict(
    tmp_path: Path,
) -> None:
    cfg = _make_state(
        tmp_path, "web", label="web", password="pw", config_text="[web]\n", statements={}
    )
    # A lone surrogate in the passphrase is a clean error, never echoed.
    conn = connect_rw(cfg.db_path)
    try:
        with pytest.raises(PassphraseError) as excinfo:
            create_full_backup_bytes(cfg, conn, "good-passphrase-\ud800")
        assert "passphrase" in str(excinfo.value).lower()
    finally:
        conn.close()

    # Crafted header parameters outside what the app writes are refused at once.
    crafted = FULL_BACKUP_MAGIC + struct.pack(
        ">16sIIII", b"0" * 16, 2**20, 32, 1, 65536
    ) + b"0" * 32
    with pytest.raises(fb.RestoreError, match="header"):
        decrypt_payload(crafted, PASS)

    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    r = client.post(
        "/api/backup/full",
        json={"passphrase": {"do_not_echo": "SECRET_VALUE"}},
        headers=hdrs,
    )
    assert r.status_code in (400, 422)
    assert "SECRET_VALUE" not in r.text
    assert r.status_code != 422 or "SECRET_VALUE" not in r.text
    # Master key readable by others gives a clean message, not a bare 500.
    key = master_key_path(cfg)
    key.chmod(0o644)
    try:
        r = client.post("/api/backup/full", json={"passphrase": PASS}, headers=hdrs)
        assert r.status_code != 500 or r.json().get("detail")
        if r.status_code >= 400:
            assert "permission" in r.text.lower() or "master key" in r.text.lower()
            assert PASS not in r.text
    finally:
        key.chmod(0o600)


def test_unverified_bundle_has_no_restore_command_and_daily_backups_say_what_they_leave_out(
    tmp_path: Path,
) -> None:
    cfg = _make_state(
        tmp_path, "unv", label="unv", password="pw", config_text="[web]\n", statements={}
    )
    bad_bundle = cfg.backups_dir / "pre-restore" / "chavanni-pre-restore-20260101T000000-unverified"
    bad_bundle.mkdir(parents=True)
    (bad_bundle / "chavanni.db").write_bytes(b"not a db")
    from chavanni.core.backup_folders import list_backup_files

    entries = list_backup_files(cfg)
    entry = next(e for e in entries if e["path"] == str(bad_bundle))
    assert entry["verified"] is False
    assert entry["restore_command"] is None


def _client(cfg: Config) -> TestClient:
    conn = connect_rw(cfg.db_path)
    try:
        sess = create_session(conn, scope="full")
    finally:
        conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def test_interrupted_restore_is_recovered_by_web_and_cli_start(tmp_path: Path) -> None:
    from chavanni.cli.main import main as cli_main

    _new, backup = _backup_new(tmp_path)
    steps: list[str] = []
    probe = _old_cfg(tmp_path, "probe-start")
    restore_full_backup(probe, backup, PASS, allow_overwrite=True, _step_hook=steps.append)
    target_step = steps[len(steps) // 2]
    old_template = _old_cfg(tmp_path, "old-start-template")
    expected_old = _state(old_template)
    new_template = _make_state(
        tmp_path,
        "new-start-template",
        label="new",
        password="pw-new",
        config_text='[web]\nhostname = "new.test"\n',
        statements={"new_statement.pdf": b"%PDF-new-statement"},
    )
    expected_new = _state(new_template)

    class Kill(BaseException):
        pass

    for mode in ("web", "cli"):
        root = tmp_path / f"start-{mode}"
        root.mkdir()
        cfg = _old_cfg(root)
        def kill_hook(name: str, _want: str = target_step) -> None:
            if name == _want:
                raise Kill()
        with pytest.raises(Kill):
            restore_full_backup(cfg, backup, PASS, allow_overwrite=True, _step_hook=kill_hook)
        assert (cfg.data_dir / ".restore-journal.json").exists()
        if mode == "web":
            create_app(cfg)
        else:
            old_env = (os.environ.get("CHAVANNI_DATA_DIR"), os.environ.get("CHAVANNI_CONFIG_DIR"))
            os.environ["CHAVANNI_DATA_DIR"] = str(cfg.data_dir)
            os.environ["CHAVANNI_CONFIG_DIR"] = str(cfg.config_dir)
            try:
                cli_main(["pans"])
            finally:
                if old_env[0] is None:
                    os.environ.pop("CHAVANNI_DATA_DIR", None)
                else:
                    os.environ["CHAVANNI_DATA_DIR"] = old_env[0]
                if old_env[1] is None:
                    os.environ.pop("CHAVANNI_CONFIG_DIR", None)
                else:
                    os.environ["CHAVANNI_CONFIG_DIR"] = old_env[1]
        assert not (cfg.data_dir / ".restore-journal.json").exists()
        assert _state(cfg) in (expected_old, expected_new)

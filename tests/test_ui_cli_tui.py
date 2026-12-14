"""Tests for Ergora brand assets, dual-tier character animations, GIF/pet importer, TUI, and UI API."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import random
import re
import secrets
import socket
import ssl
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures.agents_support import create_agent_project

from ergora.agents import runs as agent_runs
from ergora.autopilot import engine, handoff, profiles
from ergora.evidence import agent_sources
from ergora.interfaces import animation_importer, animations, brand, cli, keybindings, tui, ui_cli
from ergora.storage.state import State

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def test_convergent_prism_brand_assets_and_palette():
    favicon = brand.favicon_svg()
    animated = brand.animated_brand_svg()
    assert "<svg" in favicon and "#0D0F12" in favicon and "#F8FAFC" in favicon
    assert "<svg" in animated and "prefers-reduced-motion: reduce" in animated and "#F8FAFC" in animated
    for neon in ("#5B9CF6", "#3FB978", "#9E7BFF"):
        assert neon not in favicon
        assert neon not in animated
    payload = brand.brand_payload()
    assert payload["concept"] == "convergent-prism"
    assert payload["default_theme"] == "obsidian"
    assert payload["palette"]["bg_canvas"] == "#0D0F12"
    assert payload["palette"]["status_goal"] == "#9E7BFF"
    assert payload["assets"]["favicon_url"] == "/assets/favicon.svg"
    assert payload["assets"]["animated_icon_url"] == "/assets/brand-animated.svg"
    assert not _ANSI_RE.search(payload["glyphs"]["compact_ascii"])


def test_builtin_animations_schema_ci_safety_and_duration_budget():
    items = animations.catalog()
    geometry = [item for item in items if item["category"] == "geometry"]
    easter_eggs = [item for item in items if item["category"] == "easter_egg"]
    assert len(geometry) >= 10
    assert len(easter_eggs) >= 8
    ids = {item["id"] for item in items}
    assert "convergent-prism" in ids
    assert {"chibi-bowl-startup", "chibi-bowl-lock", "meme-67-seal", "terminal-crab", "pixel-frog"} <= ids

    for pack in items:
        validated = animations.validate_animation_pack(pack)
        assert validated["frames_ansi"] and validated["frames_plain"]
        assert len(validated["frames_ansi"]) == len(validated["frames_plain"])
        assert not animations.has_unsafe_control_chars(validated["reduced_motion_frame"])
        for frame in validated["frames_plain"]:
            assert not animations.has_unsafe_control_chars(frame)
        for frame in validated["frames_ansi"]:
            assert not animations.has_unsafe_ansi_escapes(frame)
        if validated["scene"] == "startup":
            assert validated["duration_ms"] <= animations.MAX_STARTUP_DURATION_MS


def test_animation_pack_validation_rejects_osc_injection_nonfinite_and_reserved_names():
    base = dict(animations.catalog()[0])
    # OSC clipboard escape injection rejected in both plain and ANSI frames
    osc_plain = {**base, "frames_plain": ["\x1b]52;c;ZGF0YQ==\x07ok"] * len(base["frames_plain"])}
    with pytest.raises(ValueError, match="control characters"):
        animations.validate_animation_pack(osc_plain)

    osc_ansi = {**base, "frames_ansi": ["\x1b]52;c;ZGF0YQ==\x07ok"] * len(base["frames_ansi"])}
    with pytest.raises(ValueError, match="safe SGR"):
        animations.validate_animation_pack(osc_ansi)

    # Non-finite fps/weight, missing title/cols/rows, trailing newline, Windows reserved names
    for mutated in (
        {**base, "fps": float("inf")},
        {**base, "weight": float("nan")},
        {**base, "title": ""},
        {**base, "cols": 0},
        {**base, "rows": -1},
        {**base, "id": "valid-id\n"},
        {**base, "id": "con"},
        {**base, "id": "nul.json"},
    ):
        with pytest.raises(ValueError):
            animations.validate_animation_pack(mutated)


def test_animation_selection_90_10_distribution_and_ci_guards(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ERGORA_EASTER_EGG_RATE", raising=False)
    rng = random.Random(42)
    draws = [animations.select_animation("startup", mode="default", rng=rng) for _ in range(1000)]
    egg_ratio = sum(1 for item in draws if item and item["category"] == "easter_egg") / len(draws)
    assert 0.06 <= egg_ratio <= 0.14

    minimal_draws = [
        animations.select_animation("startup", mode="minimal", rng=random.Random(i))
        for i in range(50)
    ]
    assert all(item and item["category"] == "geometry" for item in minimal_draws)
    assert animations.select_animation("startup", mode="off") is None

    monkeypatch.setenv("ERGORA_EASTER_EGG_RATE", "1.0")
    forced_egg = animations.select_animation("startup", mode="default", rng=random.Random(1))
    assert forced_egg is not None and forced_egg["category"] == "easter_egg"
    monkeypatch.delenv("ERGORA_EASTER_EGG_RATE", raising=False)

    assert animations.should_animate(is_tty=True, env={}) is True
    assert animations.should_animate(is_tty=False, env={}) is False
    assert animations.should_animate(is_tty=True, json_mode=True, env={}) is False
    assert animations.should_animate(is_tty=True, env={"CI": "true"}) is False
    assert animations.should_animate(is_tty=True, env={"ERGORA_NO_ANIMATION": "1"}) is False

    ci_banner = animations.render_ci_banner("startup", seed=7)
    assert ci_banner and not animations.has_unsafe_control_chars(ci_banner)


def test_rgba_converter_local_pack_roundtrip_single_frame_and_slug_validation(tmp_path: Path):
    grid_a = [
        [(0, 0, 0, 0), (91, 156, 246, 255), (91, 156, 246, 255), (0, 0, 0, 0)],
        [(63, 185, 120, 255), (230, 233, 239, 255), (230, 233, 239, 255), (158, 123, 255, 255)],
        [(0, 0, 0, 0), (196, 204, 216, 255), (196, 204, 216, 255), (0, 0, 0, 0)],
        [(0, 0, 0, 0), (91, 156, 246, 128), (158, 123, 255, 128), (0, 0, 0, 0)],
    ]
    grid_b = [list(reversed(row)) for row in grid_a]
    pack = animation_importer.rgba_frames_to_pack(
        [grid_a, grid_b],
        animation_importer.PackBuildOptions(
            anim_id="Custom Bowl Sprite!",
            title="Custom Bowl Sprite",
            scene="startup",
            fps=2.0,
            attribution={"author": "tester", "license": "CC BY-NC 4.0", "source": "local"},
        ),
    )
    assert pack["id"] == "custom-bowl-sprite"
    assert pack["duration_ms"] <= animations.MAX_STARTUP_DURATION_MS
    assert any("▀" in f or "▄" in f for f in pack["frames_ansi"])
    assert all(not animations.has_unsafe_control_chars(f) for f in pack["frames_plain"])

    # Single-frame high-fps import clamps duration_ms >= 50 instead of failing validation
    single = animation_importer.rgba_frames_to_pack(
        [grid_a],
        animation_importer.PackBuildOptions(anim_id="single-hi-fps", title="Single", scene="idle", fps=30.0),
    )
    assert single["duration_ms"] >= animations.MIN_DURATION_MS

    # Windows reserved names get sanitized away from reserved device names
    assert not animations.is_windows_reserved_name(animation_importer.sanitize_animation_id("CON"))

    saved = animation_importer.write_animation_pack(tmp_path, pack)
    assert saved.is_file()
    loaded = animations.load_local_packs(tmp_path)
    assert [item["id"] for item in loaded] == ["custom-bowl-sprite"]
    assert any(item["id"] == "custom-bowl-sprite" for item in animations.catalog(tmp_path, scene="startup"))

    slugs = {item["slug"] for item in animation_importer.curated_pet_catalog()}
    assert {"riceball-maid--qishichuan", "deepseek-whalechan--qimi", "clawd--godxxy1229", "codex-orb--legeling"} <= slugs

    assert animation_importer.parse_codex_pet_slug("awesome-codex-pet/riceball-maid--qishichuan") == "riceball-maid--qishichuan"
    for bad in ("../escape", "a/b/c", "", "..", "bad slug!", "valid-slug\n", "con", "nul", "com1"):
        with pytest.raises(ValueError):
            animation_importer.parse_codex_pet_slug(bad)


def test_importer_ssrf_redirects_timeout_bounds_and_symlink_guards(tmp_path: Path):
    # SSRF / non-allowlisted host / non-HTTPS / query / credentials rejected before network
    for bad_url in (
        "https://evil.example/pets/a/pet.json",
        "https://127.0.0.1/pets/a/pet.json",
        "http://raw.githubusercontent.com/legeling/awesome-codex-pet/main/pets/a/pet.json",
        "https://user:pass@raw.githubusercontent.com/legeling/awesome-codex-pet/main/pets/a/pet.json",
        "https://raw.githubusercontent.com:8443/legeling/awesome-codex-pet/main/pets/a/pet.json",
        "https://raw.githubusercontent.com/legeling/awesome-codex-pet/main/pets/a/pet.json?x=1",
    ):
        with pytest.raises(ValueError):
            animation_importer.validate_remote_pet_url(bad_url)

    # Redirects explicitly blocked
    handler = animation_importer._NoRedirectHandler()
    with pytest.raises(ValueError, match="redirects are disabled"):
        handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1/")  # type: ignore[arg-type]

    # Timeout bounds enforced (1..60)
    for bad_timeout in (0, -1, 61, True):
        with pytest.raises(ValueError, match="Timeout"):
            animation_importer.validate_timeout(bad_timeout)  # type: ignore[arg-type]

    # Pillow image bomb dimension checks
    with pytest.raises(ValueError, match="safety limit"):
        animation_importer._check_image_bounds(SimpleNamespace(size=(5000, 100)))
    with pytest.raises(ValueError, match="safety limit"):
        animation_importer._check_image_bounds(SimpleNamespace(size=(2500, 2500)))

    # spritesheetPath cannot overwrite pet.json or use non-image suffixes / newlines
    for bad_sheet in ("pet.json", "sheet.png\n", "../sheet.png", "CON.png", "readme.txt"):
        with pytest.raises(ValueError, match="spritesheetPath"):
            animation_importer._validate_spritesheet_filename(bad_sheet)

    # Symlinked animations parent directory rejected on write
    if os.name != "nt":
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        home_with_link = tmp_path / "linked-home"
        home_with_link.mkdir()
        (home_with_link / "animations").symlink_to(real_dir)
        sample = dict(animations.catalog()[0])
        with pytest.raises(ValueError, match="symlinked"):
            animation_importer.write_animation_pack(home_with_link, sample)


@pytest.mark.parametrize(("response", "error"), [
    (b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\npet\n", None),
    (b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\npets\n", "Downloaded asset exceeds 4 bytes"),
    (b"HTTP/1.1 302 Found\r\nLocation: /other.json\r\n\r\n", "redirects are disabled"),
    (b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n", r"Failed to download .*\(HTTP 404\)"),
    (None, r"Network error downloading .*fixture certificate mismatch"),
])
def test_pet_download_pins_approved_addresses_without_changing_tls_host(monkeypatch, response, error):
    host = "raw.githubusercontent.com"
    address = ("1.1.1.1", 443)
    lookups, connections, tls_hosts, timeouts = [], [], [], []
    request = bytearray()

    def resolve(server, port, *, type):
        lookups.append((server, port))
        return [(socket.AF_INET, type, socket.IPPROTO_TCP, "", address)]

    class SocketFixture:
        def settimeout(self, timeout):
            timeouts.append(timeout)

        def connect(self, peer):
            connections.append(peer)

        def sendall(self, data):
            request.extend(data)

        def makefile(self, *_args):
            return io.BytesIO(response)

        def close(self):
            pass

    def wrap_socket(context, stream, *, server_hostname):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        tls_hosts.append(server_hostname)
        if response is None:
            raise ssl.SSLCertVerificationError("fixture certificate mismatch")
        return stream

    monkeypatch.setenv("https_proxy", "http://proxy.invalid:8080")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "socket", lambda *_args: SocketFixture())
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    url = f"https://{host}/pets/preview/pet.json"
    if error is None:
        assert animation_importer._download_https_bytes(url, timeout=7, max_bytes=4) == b"pet\n"
    else:
        with pytest.raises(ValueError, match=error):
            animation_importer._download_https_bytes(url, timeout=7, max_bytes=4)

    assert lookups == [(host, 443)] and connections == [address]
    assert tls_hosts == [host] and timeouts == [7]
    if response is None:
        assert not request
    else:
        assert request.startswith(b"GET /pets/preview/pet.json HTTP/")
        assert f"Host: {host}\r\n".encode() in request


def test_pet_download_refuses_mixed_dns_answers_before_connecting(monkeypatch):
    def resolve(_host, port, *, type):
        return [(socket.AF_INET, type, socket.IPPROTO_TCP, "", (ip, port))
                for ip in ("1.1.1.1", "192.0.2.17")]

    def forbid_socket(*_args):
        pytest.fail("A non-public DNS answer must prevent all network attempts")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "socket", forbid_socket)
    with pytest.raises(ValueError, match="Refusing non-public IP"):
        animation_importer._download_https_bytes(
            "https://raw.githubusercontent.com/pets/preview/pet.json", timeout=7, max_bytes=4,
        )


def test_validate_remote_pet_url_rejects_control_chars_and_non_public_ips(monkeypatch):
    def forbid_dns(*_args, **_kwargs):
        pytest.fail("DNS must not be queried for URLs containing control characters or whitespace")

    monkeypatch.setattr(socket, "getaddrinfo", forbid_dns)
    for bad_url in (
        "https://raw.githubusercontent.com/foo/bar\r\nX-Inject: 1",
        "https://raw.githubusercontent.com/foo/bar\npet.json",
        "https://raw.githubusercontent.com/foo/bar\tpet.json",
        "https://raw.githubusercontent.com/foo/bar pet.json",
        " https://raw.githubusercontent.com/foo/bar/pet.json",
        "https://raw.githubusercontent.com/foo/bar\x00pet.json",
        "https://raw.githubusercontent.com/foo/bar\x7fpet.json",
        "https://raw.githubusercontent.com/foo/bar\x80pet.json",
        "https://raw.githubusercontent.com/foo/bar\x9fpet.json",
        "https://raw.githubusercontent.com/org/repo/main/pets/a;../secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/..;foo/secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/pet.json;foo=bar",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/pet.json;",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/%2e%2e/secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/%252e%252e/secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/..\\secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/..%5csecret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/%3bfoo/secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/./secret",
        "https://raw.githubusercontent.com/org/repo/main/pets/a/%2e/secret",
        "https://@raw.githubusercontent.com/org/repo/main/pets/a/pet.json",
        "https://:@raw.githubusercontent.com/org/repo/main/pets/a/pet.json",
    ):
        with pytest.raises(ValueError, match="Remote pet download URL"):
            animation_importer.validate_remote_pet_url(bad_url)

    valid_url = "https://raw.githubusercontent.com/legeling/awesome-codex-pet/main/pets/a/pet.json"
    for rejected_ip in (
        "224.0.0.1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:224.0.0.1",
        "2002:7f00:0001::1",
        "64:ff9b::7f00:1",
        "fe80::1%eth0",
        "fec0::1",
        "fec0:0:0:ffff::1",
        "feff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
    ):
        family = socket.AF_INET6 if ":" in rejected_ip else socket.AF_INET
        sockaddr = (rejected_ip, 443, 0, 0) if family == socket.AF_INET6 else (rejected_ip, 443)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda _h, _p, *, _f=family, _sa=sockaddr, **_kw: [(_f, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", _sa)],
        )
        with pytest.raises(ValueError, match="Refusing non-public IP"):
            animation_importer.validate_remote_pet_url(valid_url)

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, _p, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (None, 443))],
    )
    with pytest.raises(ValueError, match="Refusing non-public IP"):
        animation_importer.validate_remote_pet_url(valid_url)

    for allowed_ip in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
        family = socket.AF_INET6 if ":" in allowed_ip else socket.AF_INET
        sockaddr = (allowed_ip, 443, 0, 0) if family == socket.AF_INET6 else (allowed_ip, 443)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda _h, _p, *, _f=family, _sa=sockaddr, **_kw: [(_f, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", _sa)],
        )
        parsed = animation_importer.validate_remote_pet_url(valid_url)
        assert parsed.hostname == "raw.githubusercontent.com"


def test_gif_and_codex_pet_directory_import(tmp_path: Path):
    if importlib.util.find_spec("PIL") is None:
        dummy = tmp_path / "sample.gif"
        dummy.write_bytes(b"GIF89a")
        with pytest.raises(ValueError, match="Pillow"):
            animation_importer.import_gif(dummy, tmp_path)
        return

    from PIL import Image  # pyright: ignore[reportMissingImports]

    gif_path = tmp_path / "mini.gif"
    frame1 = Image.new("RGBA", (8, 8), (91, 156, 246, 255))
    frame2 = Image.new("RGBA", (8, 8), (158, 123, 255, 255))
    frame1.save(gif_path, save_all=True, append_images=[frame2], duration=100, loop=0)
    imported = animation_importer.import_gif(
        gif_path,
        tmp_path,
        animation_importer.GifImportOptions(scene="startup", anim_id="mini-gif", cols=8),
    )
    assert imported["pack"]["id"] == "mini-gif"
    assert Path(imported["path"]).is_file()

    pet_dir = tmp_path / "riceball-maid--qishichuan"
    pet_dir.mkdir()
    (pet_dir / "pet.json").write_text(
        json.dumps({"id": "riceball-maid--qishichuan", "name": "Steel-Bowl Maid", "spriteVersionNumber": 2, "spritesheetPath": "sheet.png"}),
        encoding="utf-8",
    )
    (pet_dir / "submission.json").write_text(
        json.dumps({"author": "qishichuan", "license": "CC BY-NC 4.0"}),
        encoding="utf-8",
    )
    sheet = Image.new("RGBA", (64, 88), (63, 185, 120, 255))
    sheet.save(pet_dir / "sheet.png")
    pet_result = animation_importer.import_codex_pet_directory(
        pet_dir,
        tmp_path,
        animation_importer.PetInstallOptions(cols=8, scenes=["startup", "goal_lock"]),
    )
    assert pet_result["slug"] == "riceball-maid--qishichuan"
    assert pet_result["attribution"]["author"] == "qishichuan"
    assert len(pet_result["installed"]) == 2


def test_keybindings_defaults_override_corrupt_error_and_reset(tmp_path: Path):
    defaults = keybindings.load_keybindings(tmp_path)
    by_action = {item["action"]: item for item in defaults}
    assert by_action["mode.cycle"]["keys"] == "Shift+Tab"
    assert by_action["command.palette"]["keys"] == "Ctrl+P"
    assert by_action["session.rewind"]["keys"] == "Esc Esc"

    saved_path = keybindings.save_keybindings(tmp_path, {"mode.cycle": "Alt+M"})
    assert saved_path == tmp_path / "keybindings.json"
    updated = {item["action"]: item for item in keybindings.load_keybindings(tmp_path)}
    assert updated["mode.cycle"]["keys"] == "Alt+M"
    assert updated["mode.cycle"]["source"] == "user"

    with pytest.raises(ValueError, match="Unknown keybinding action"):
        keybindings.save_keybindings(tmp_path, {"not.an.action": "Ctrl+X"})

    # Corrupt keybindings.json must fail loudly instead of silently wiping config on --set
    saved_path.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupt keybindings file"):
        keybindings.load_keybindings(tmp_path)

    assert keybindings.reset_keybindings(tmp_path) is True
    restored = {item["action"]: item for item in keybindings.load_keybindings(tmp_path)}
    assert restored["mode.cycle"]["keys"] == "Shift+Tab"
    assert restored["mode.cycle"]["source"] == "default"


def test_tui_session_prefixes_honest_goal_state_machine_and_shell_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state = State(tmp_path)
    session = tui.TuiSession(state, tui.TuiLaunchConfig(animation_mode="default"), color=False)

    # Shift+Tab cycles view mode without mutating Goal Lock state
    assert session.mode == "guided"
    assert session.cycle_mode() == "goal_lock"
    assert session.goal_state.status == "inactive"
    assert session.cycle_mode() == "plan"
    assert session.cycle_mode() == "guided"

    # Pause & resume fail cleanly when no locked/paused Goal Lock exists
    assert session.handle_line("/goal pause").status == "error"
    assert session.handle_line("/goal resume").status == "error"

    # Five composer prefixes: #, @, !, ?, /
    note_res = session.handle_line("#Never edit vendor lockfiles")
    assert "Pinned constraint #1" in note_res.output
    assert session.constraints == ["Never edit vendor lockfiles"]

    ref_res = session.handle_line("@src/ergora/interfaces/cli.py inspect parser")
    assert "src/ergora/interfaces/cli.py" in session.pinned_refs and "Attached context reference" in ref_res.output

    shell_res = session.handle_line("!git status")
    assert "[preview cwd=" in shell_res.output

    help_res = session.handle_line("?")
    assert "Shift+Tab" in help_res.output

    # Two-step Goal Lock — persisted to the Autopilot Supervisor session on confirm
    draft_res = session.handle_line("/goal Ship clean v0.2 TUI without breaking CLI")
    assert session.goal_state.status == "draft"
    assert session.goal_state.enforcement == "inactive"
    assert "Autopilot Supervisor" in draft_res.output
    assert session.goal_state.draft is not None
    assert session.goal_state.draft.non_negotiables == ("Never edit vendor lockfiles",)

    confirm_res = session.handle_line("/goal confirm")
    assert session.goal_state.status == "locked"
    assert session.goal_state.enforcement == "supervisor_persisted"
    assert session.mode == "goal_lock"
    assert "GOAL LOCKED (rev.1" in confirm_res.output
    assert "Autopilot Supervisor" in confirm_res.output
    assert "[supervisor]" in session.hud_line()

    # Exit is blocked while local Goal Lock is active
    blocked_exit = session.handle_line("/exit")
    assert blocked_exit.should_exit is False
    assert blocked_exit.status == "blocked"

    # Amend preserves active locked status & /exit guard until confirmed or cancelled
    amend_draft = session.handle_line("/goal amend Ship clean v0.2 TUI and pass all governance checks")
    assert "rev.2" in amend_draft.output
    assert session.goal_state.status == "locked"
    assert session.handle_line("/exit").status == "blocked"
    session.handle_line("/approve")
    assert session.goal_state.active is not None
    assert session.goal_state.active.contract_revision == 2

    # Pause -> cancel nonexistent/pending draft stays paused (never silently re-locks!) -> resume
    session.handle_line("/goal pause")
    assert session.goal_state.status == "paused"
    session.handle_line("/goal amend draft while paused")
    session.handle_line("/goal cancel")
    assert session.goal_state.status == "paused"
    session.handle_line("/goal resume")
    assert session.goal_state.status == "locked"

    # Claude Code / Codex aligned slash commands
    assert "preserved 1 #constraints" in session.handle_line("/compact").output
    assert "Session model preference" in session.handle_line("/model claude-opus").output
    assert "claude-opus" in session.handle_line("/status").output
    assert "obsidian" in session.handle_line("/config").output
    assert "Ergora Quick Init" in session.handle_line("/init").output
    assert "Shift+Tab" in session.handle_line("/shortcuts").output
    assert "active local Goal Lock preserved" in session.handle_line("/clear").output
    panel_res = session.handle_line("/autopilot panel")
    assert panel_res.status == "ok" and not _ANSI_RE.search(panel_res.output)

    # Stop clears active goal so /goal resume cannot resurrect a stopped goal
    stop_res = session.handle_line("/goal stop completed verification")
    assert session.goal_state.status == "stopped"
    assert session.goal_state.active is None
    assert session.goal_state.enforcement == "inactive"
    assert "completed verification" in stop_res.output
    assert session.handle_line("/goal resume").status == "error"
    assert session.cycle_mode() == "goal_lock"
    assert session.goal_state.status == "stopped"

    # !command timeout handling and output truncation
    shell_session = tui.TuiSession(state, tui.TuiLaunchConfig(allow_shell=True), color=False)

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["sleep"], timeout=30)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    timeout_res = shell_session.handle_line("!sleep 60")
    assert timeout_res.status == "error" and "timed out" in timeout_res.output
    assert len(tui._truncate_output("x" * 10_000, limit=100)) < 160

    assert session.handle_line("/exit").should_exit is True


def test_run_tui_non_tty_scripted_loop_and_ci_banner(tmp_path: Path):
    state = State(tmp_path)
    inp = io.StringIO("/goal status\n/theme minimal\n/exit\n")
    out = io.StringIO()
    code = tui.run_tui(
        state,
        tui.TuiLaunchConfig(goal="Verify CI safety", auto_confirm=True, banner=True),
        stdin=inp,
        stdout=out,
    )
    assert code == 0
    rendered = out.getvalue()
    assert not animations.has_unsafe_control_chars(rendered)
    assert "GOAL LOCKED" in rendered
    assert "Animation mode set to 'minimal'" in rendered
    assert "Local Goal Lock is active" in rendered


def test_cli_theme_pet_and_ergonomic_commands_json_cleanliness(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    assert cli.main(["--home", str(tmp_path), "ui", "theme", "show", "--json"]) == 0
    show_raw = capsys.readouterr().out
    assert not _ANSI_RE.search(show_raw)
    assert json.loads(show_raw)["concept"] == "convergent-prism"

    assert cli.main(["--home", str(tmp_path), "ui", "theme", "animations", "--scene", "startup", "--json"]) == 0
    anim_raw = capsys.readouterr().out
    assert not _ANSI_RE.search(anim_raw)
    assert json.loads(anim_raw)["counts"]["total"] >= 6

    # Non-TTY banner stays ANSI-free even if --color is passed
    assert cli.main(["--home", str(tmp_path), "ui", "theme", "banner", "--seed", "3", "--color"]) == 0
    banner_raw = capsys.readouterr().out
    assert banner_raw.strip() and not animations.has_unsafe_control_chars(banner_raw)

    assert cli.main(["--home", str(tmp_path), "ui", "theme", "keymap", "--set", "mode.cycle=Alt+M"]) == 0
    keymap_doc = json.loads(capsys.readouterr().out)
    assert any(b["action"] == "mode.cycle" and b["keys"] == "Alt+M" for b in keymap_doc["bindings"])

    assert cli.main(["--home", str(tmp_path), "ui", "pet", "catalog", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] >= 15

    # Claude Code / Codex aligned top-level commands
    assert cli.main(["--home", str(tmp_path), "doctor", "--json"]) == 0
    doctor_raw = capsys.readouterr().out
    assert not _ANSI_RE.search(doctor_raw)
    assert json.loads(doctor_raw)["projects_count"] == 0

    assert cli.main(["--home", str(tmp_path), "ui", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["theme"] == "obsidian"

    assert cli.main(["--home", str(tmp_path), "ui", "resume", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"] == []

    assert cli.main(["--home", str(tmp_path), "ui", "keymap", "--json"]) == 0
    top_keymap = json.loads(capsys.readouterr().out)
    assert any(b["action"] == "mode.cycle" and b["keys"] == "Alt+M" for b in top_keymap["bindings"])

    assert cli.main(["--home", str(tmp_path), "ui", "terminal", "--mode", "plan", "--model", "codex-max", "-p", "/status"]) == 0
    tui_one_shot = capsys.readouterr().out
    assert not animations.has_unsafe_control_chars(tui_one_shot)
    assert "mode=PLAN" in tui_one_shot and "codex-max" in tui_one_shot

    with pytest.raises(SystemExit) as exc_info:
        cli.main([])
    assert exc_info.value.code == 2


@pytest.fixture
def multi_leaf_autopilot_run():
    context = "Check the training input and record whether the baseline is reproducible.\n" * 90
    source = "def estimate_rate(samples):\n    return sum(samples) / len(samples)\n" * 80
    evidence = "Échantillon: baseline=410.2 ms, candidate=396.8 ms, samples=64\n" * 80
    excerpt = "Step metrics shifted after warmup. Compare steady-state medians and variance.\n" * 95
    paths = [f"root/specialist-{index}/review" for index in range(12)]
    return {
        "run_id": "0123456789abcdef",
        "project": "demo",
        "workflow": {"preset": "evidence-report", "id": "review", "version": "1"},
        "round": 1,
        "status": "awaiting_acceptance",
        "fencing_epoch": 12,
        "leaves": [{"path": path} for path in paths],
        "initial_context": {
            "goal": "Compare training latency",
            "context_files": [{"source": "review.md", "text": context}],
            "source_excerpts": [{
                "path": "measure.py", "start_line": 1, "end_line": 160,
                "source_commit": "a" * 40, "file_sha256": "b" * 64, "text": source,
            }],
            "evidence_files": [{"name": "trials.log", "size": len(evidence.encode()), "sha256": "c" * 64, "text": evidence}],
        },
        "node_states": {
            path: {
                "status": "completed", "last_run_id": f"leaf-{index}", "output_sha256": "d" * 64,
                "response_excerpt": f"Révision du spécialiste {index}\n{excerpt}",
            }
            for index, path in enumerate(paths)
        },
    }


@pytest.mark.parametrize(("operation", "entry_point", "arguments"), [
    ("start", "start_run", ["--profile", "demo"]),
    ("status", "inspect_run", ["0123456789abcdef"]),
    ("advance", "advance_run", ["0123456789abcdef"]),
    ("decide", "decide_run", ["0123456789abcdef", "approve"]),
])
def test_autopilot_compact_stdout_bytes(
    operation, entry_point, arguments, multi_leaf_autopilot_run, monkeypatch, tmp_path, capsys, record_property,
):
    run = multi_leaf_autopilot_run
    State(tmp_path)
    monkeypatch.setattr(engine, entry_point, lambda *args, **kwargs: run)
    argv = ["--home", str(tmp_path), "workflow", "autopilot", operation, *arguments]
    expected_full = json.dumps(run, ensure_ascii=False, indent=2) + "\n"
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == expected_full
    assert cli.main([*argv, "--format", "json", "--compact"]) == 0
    compact_text = capsys.readouterr().out
    full_bytes, compact_bytes = len(expected_full.encode("utf-8")), len(compact_text.encode("utf-8"))
    record_property("full_json_bytes", full_bytes)
    record_property("compact_json_bytes", compact_bytes)
    assert compact_bytes < full_bytes / 4
    _assert_compact_run_handles(run, json.loads(compact_text))
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == expected_full


def _assert_compact_run_handles(run, compact):
    assert compact.keys() == run.keys()
    assert compact["fencing_epoch"] == run["fencing_epoch"]
    context = compact["initial_context"]
    original = run["initial_context"]
    assert context["goal"] == original["goal"]
    for field in ("context_files", "source_excerpts", "evidence_files"):
        full = original[field][0]
        handle = context[field][0]
        assert handle["omitted"] is True and handle["identity_kind"] == "frozen_input"
        assert "text" not in handle
        assert {key: handle[key] for key in full if key != "text"} == {
            key: value for key, value in full.items() if key != "text"
        }
        size = handle["size"] if field == "evidence_files" else handle["text_bytes"]
        assert size == len(full["text"].encode("utf-8"))
    for path, node in compact["node_states"].items():
        original = run["node_states"][path]
        assert node["response_excerpt"] == {
            "omitted": True, "identity_kind": "display_excerpt",
            "excerpt_bytes": len(original["response_excerpt"].encode("utf-8")),
            "last_run_id": original["last_run_id"], "output_sha256": original["output_sha256"],
        }


def test_autopilot_full_decision_id_and_human_mutation_output(multi_leaf_autopilot_run, monkeypatch, tmp_path, capsys):
    decision_id = "12345678abcdef00"
    decision = {
        "decision_id": decision_id, "short_node": "final_accept", "phase": "after", "summary": "Review result",
        "options": ["approve", "revise", "abort"],
    }
    run = {**multi_leaf_autopilot_run, "pending_decision": decision}
    assert f"decision={decision_id}" in engine.format_event_line({
        "event": "decision_required", "details": {"decision_id": decision_id},
    })
    snapshot = {
        "run_id": run["run_id"], "workflow": "evidence-report", "phase": run["status"],
        "round": 1, "max_rounds": 1, "mode": "text-only", "max_concurrency": 1, "completed_leaves": 12,
        "total_leaves": 12, "elapsed_seconds": 1.0, "pending_checkpoint": decision,
    }
    assert f"decision={decision_id}" in tui._format_autopilot_panel_text(snapshot)

    def decide(_state, _run_id, _action, options, **_kwargs):
        assert options.expected_decision_id == decision_id
        return run

    monkeypatch.setattr(engine, "decide_run", decide)
    monkeypatch.setattr(engine, "stop_run", lambda *args, **kwargs: {**run, "status": "stopped"})
    prefix = ["--home", str(tmp_path), "workflow", "autopilot"]
    decide_args = [*prefix, "decide", run["run_id"], "approve", "--decision-id", decision_id, "--format", "human"]
    assert cli.main(decide_args) == 0
    assert f"Decision ID: {decision_id}" in capsys.readouterr().out
    assert cli.main([*decide_args, "--compact"]) == 2
    assert "--compact requires --format json" in capsys.readouterr().err
    assert cli.main([*prefix, "stop", run["run_id"], "--format", "human"]) == 0
    assert "status=stopped" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["status", "a" * 16], ["runs"], ["events", "a" * 16], ["handoff", "list", "a" * 16]])
def test_autopilot_reads_leave_missing_home_untouched(tmp_path, capsys, args):
    home = tmp_path / "missing-home"
    assert cli.main(["--home", str(home), "workflow", "autopilot", *args]) == 2
    assert capsys.readouterr().err
    assert not home.exists()


def test_autopilot_init_valid_yaml_exclusive_output_and_no_state(tmp_path, capsys):
    home = tmp_path / "unused-home"
    prefix = ["--home", str(home), "workflow", "autopilot", "init"]
    assert cli.main(prefix) == 0
    stdout = capsys.readouterr().out
    config = profiles.parse_config_bytes(stdout.encode(), ".yaml", require_goal=True)
    assert config["workflow"] == "training-optimization-loop"

    path = tmp_path / "starter.yaml"
    command = [*prefix, "--workflow", "engineering-review", "--out", str(path)]
    assert cli.main(command) == 0
    assert capsys.readouterr().out == ""
    created = path.read_bytes()
    assert profiles.load_config_file(path, require_goal=True)["workflow"] == "engineering-review"
    assert cli.main(command) == 2
    assert "Refusing to overwrite existing config" in capsys.readouterr().err
    assert path.read_bytes() == created
    assert cli.main([*prefix, "--workflow", "unknown-preset"]) == 2
    assert "Unknown workflow preset" in capsys.readouterr().err
    assert set(tmp_path.iterdir()) == {path}


@pytest.mark.parametrize(("operation", "entry_point", "tail", "expected"), [
    ("export", "export_execution_handoff", ["--kind", "training-experiment"], "Handoff ho-sample"),
    ("list", "list_handoffs", [], "Recorded handoffs: 1"),
    ("inspect", "inspect_handoff", ["ho-sample"], "Handoff ho-sample"),
    ("attach-evidence", "attach_execution_evidence",
     ["ho-sample", "--correctness", "failed", "--evidence-file", "evidence.log"], "Recorded evidence sample"),
    ("verify", "verify_evidence_packet", [], "Attested Autopilot JSON evidence sample: failed (0/1 files verified)"),
])
def test_autopilot_handoff_human_format_and_default_json(
    operation, entry_point, tail, expected, monkeypatch, tmp_path, capsys,
):
    State(tmp_path)
    record = {
        "handoff_id": "ho-sample", "handoff_kind": "training-experiment", "evidence_id": "sample",
        "path": "record.json", "evidence_files": ["evidence.log"], "verified": False,
        "status": "failed", "verified_files": 0, "file_count": 1,
    }
    result = [record] if operation == "list" else record
    monkeypatch.setattr(handoff, entry_point, lambda *args, **kwargs: result)
    target = "packet.json" if operation == "verify" else "0123456789abcdef"
    argv = ["--home", str(tmp_path), "workflow", "autopilot", "handoff", operation, target, *tail]
    code = int(operation == "verify")
    expected_json = {"schema_version": 1, "handoffs": result} if operation == "list" else result
    if operation == "verify":
        expected_json = {**record, "handoff_format": "attested-autopilot-json"}
    assert cli.main(argv) == code
    assert capsys.readouterr().out == json.dumps(expected_json, ensure_ascii=False, indent=2) + "\n"
    assert cli.main([*argv, "--format", "human"]) == code
    assert expected in capsys.readouterr().out


def test_session_observation_distinguishes_missing_records_from_turn_limit(tmp_path, monkeypatch):
    state, _ = create_agent_project(tmp_path)
    with pytest.raises(agent_sources.RunNotFound):
        agent_runs.output(state, "demo", "missing")
    with pytest.raises(agent_sources.RunNotFound):
        agent_runs.inspect_session(state, "demo", "missing")

    monkeypatch.setattr(agent_runs, "_MAX_SESSION_TURNS", 1)
    for ident in ("first", "second"):
        agent_runs._store(state, {"id": ident, "project": "demo", "session": {"id": "first"}})
    with pytest.raises(agent_runs.ObservationLimitError, match="1-turn observation limit"):
        agent_runs.inspect_session(state, "demo", "first")


def test_ui_resume_uses_the_original_native_session_id(
    native_session_case,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    state, _, config, runs = native_session_case
    started = runs.run_agent(
        state, "demo", "implementer", "Save a session to display",
        timeout=10, session_intent="ui-resume-test", expected_revision=state.project("demo")["revision"],
        codex_config=config,
    )
    assert started["status"] == "succeeded"
    session_id = started["id"]
    assert runs.sessions(state, "demo")["sessions"][0]["id"] == session_id

    argv = ["--home", str(state.root), "ui"]
    assert cli.main([*argv, "resume", "--project", "demo"]) == 0
    displayed = capsys.readouterr().out
    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo"), color=False)
    terminal_list = session.handle_line("/resume")

    launches: list[tui.TuiLaunchConfig] = []

    def capture_launch(_state, launch):
        launches.append(launch)
        return 0

    monkeypatch.setattr(ui_cli, "run_tui", capture_launch)
    assert cli.main([*argv, "terminal", "--project", "demo", "--continue"]) == 0
    assert [launch.resume_session for launch in launches] == [session_id]
    assert f"  - {session_id} (succeeded)" in displayed
    assert f"  - {session_id} (succeeded)" in terminal_list.output


def test_web_ui_metadata_brand_assets_and_auth_boundaries(tmp_path: Path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from ergora.interfaces.web import create_app

    token = secrets.token_hex(16)
    client = TestClient(create_app(tmp_path, auth_token=token), base_url="http://127.0.0.1")

    # Unauthenticated /api/ui/* returns 401; Bearer token succeeds; cross-site Origin returns 403
    assert client.get("/api/ui/brand").status_code == 401
    assert client.get("/api/ui/animations").status_code == 401
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/ui/brand", headers={**auth, "Origin": "https://evil.example"}).status_code == 403

    fav = client.get("/assets/favicon.svg")
    assert fav.status_code == 200 and "#0D0F12" in fav.text and "#F8FAFC" in fav.text

    anim_svg = client.get("/assets/brand-animated.svg")
    assert anim_svg.status_code == 200 and "prefers-reduced-motion: reduce" in anim_svg.text

    brand_resp = client.get("/api/ui/brand", headers=auth)
    assert brand_resp.status_code == 200
    assert brand_resp.json()["concept"] == "convergent-prism"

    anims_resp = client.get("/api/ui/animations", params={"scene": "startup"}, headers=auth)
    assert anims_resp.status_code == 200
    assert anims_resp.json()["counts"]["total"] >= 6

    sel_resp = client.get("/api/ui/animations/select", params={"scene": "startup", "mode": "minimal", "seed": 5}, headers=auth)
    assert sel_resp.status_code == 200
    assert sel_resp.json()["animation"]["category"] == "geometry"

    assert client.get("/api/ui/animations", params={"scene": "invalid-scene"}, headers=auth).status_code == 400

    pets_resp = client.get("/api/ui/pets/catalog", headers=auth)
    assert pets_resp.status_code == 200
    assert any(p["slug"] == "riceball-maid--qishichuan" for p in pets_resp.json()["pets"])

    keys_resp = client.get("/api/ui/keybindings", headers=auth)
    assert keys_resp.status_code == 200
    assert any(b["action"] == "mode.cycle" for b in keys_resp.json()["bindings"])

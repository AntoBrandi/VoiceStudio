"""Claude connector: secret-path gate, Drive delivery, Funnel ports, MCP tools.

The connector publishes VoiceStudio's MCP tools to claude.ai through a public
tunnel, so these pin the security boundary (only ``/c/<token>/mcp`` reaches
MCP, credentials never pass, the caller is always the ``claude-ai`` client),
the Drive confinement (an agent picks one episode folder and one file name,
nothing else), and Funnel never taking over another app's port.
"""
import asyncio
import io
import json
import os
import subprocess
import wave
from unittest.mock import MagicMock, patch

os.environ.setdefault("OMNIVOICE_MODEL", "test")
os.environ.setdefault("OMNIVOICE_DISABLE_FILE_LOG", "1")

import pytest

from services import claude_connector, drive_upload
from services import tailscale as ts

TOKEN = "t" * 43


# ── the gate ────────────────────────────────────────────────────────────────


class _Recorder:
    def __init__(self):
        self.scopes = []

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _call(gate, path, *, headers=(), query=b""):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "method": "POST", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": query, "headers": list(headers),
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 3960), "scheme": "http",
    }
    asyncio.run(gate(scope, receive, send))
    return sent[0]["status"]


def _gate(token=TOKEN):
    inner = _Recorder()
    holder = {"token": token}
    return claude_connector.ConnectorGate(inner, lambda: holder["token"], 3900), inner, holder


@pytest.mark.parametrize("path", [
    "/", "/mcp", "/mcp/", "/c/", f"/c/{TOKEN}", f"/c/{TOKEN}/", f"/c/{TOKEN}/api/profiles",
    f"/c/{TOKEN}/mcpx", f"/c/{TOKEN[:-1]}/mcp", f"/c/{TOKEN}x/mcp", "/c/wrong/mcp",
    "/api/profiles", "/system/set-env",
])
def test_gate_refuses_everything_but_the_secret_mcp_path(path):
    gate, inner, _ = _gate()
    assert _call(gate, path) == 404
    assert inner.scopes == []


@pytest.mark.parametrize("suffix,expected", [("/mcp", "/"), ("/mcp/", "/"), ("/mcp/x", "/x")])
def test_gate_forwards_the_secret_path_to_the_mcp_app_root(suffix, expected):
    gate, inner, _ = _gate()
    assert _call(gate, f"/c/{TOKEN}{suffix}") == 200
    assert inner.scopes[0]["path"] == expected
    assert inner.scopes[0]["root_path"] == ""


def test_gate_strips_credentials_and_pins_the_client_identity():
    gate, inner, _ = _gate()
    headers = [
        (b"authorization", b"Bearer master"), (b"cookie", b"ov_session=abc"),
        (b"x-omnivoice-pin", b"123456"), (b"origin", b"https://claude.ai"),
        (b"host", b"box.ts.net"), (b"x-forwarded-for", b"203.0.113.9"),
        (b"x-omnivoice-client-id", b"someone-else"), (b"x-omnivoice-delegated", b"0"),
        (b"content-type", b"application/json"), (b"mcp-session-id", b"s1"),
    ]
    _call(gate, f"/c/{TOKEN}/mcp", headers=headers, query=b"api_key=master&pin=1&keep=1")
    forwarded = inner.scopes[0]
    names = [k for k, _ in forwarded["headers"]]
    for dropped in (b"authorization", b"cookie", b"x-omnivoice-pin", b"origin",
                    b"x-forwarded-for", b"x-omnivoice-delegated"):
        assert dropped not in names
    values = dict(forwarded["headers"])
    assert values[b"host"] == b"127.0.0.1:3900"
    assert values[b"x-omnivoice-client-id"] == b"claude-ai"
    assert names.count(b"host") == 1 and names.count(b"x-omnivoice-client-id") == 1
    assert values[b"content-type"] == b"application/json"
    assert values[b"mcp-session-id"] == b"s1"
    assert forwarded["query_string"] == b"keep=1"


def test_gate_follows_token_rotation_and_refuses_without_a_token():
    gate, inner, holder = _gate()
    holder["token"] = "n" * 43
    assert _call(gate, f"/c/{TOKEN}/mcp") == 404
    assert _call(gate, f"/c/{'n' * 43}/mcp") == 200
    holder["token"] = None
    assert _call(gate, f"/c/{'n' * 43}/mcp") == 404


def test_tokens_persist_and_rotate():
    first = claude_connector.ensure_token()
    assert claude_connector.ensure_token() == first
    assert len(first) >= 32
    second = claude_connector.rotate_token()
    assert second != first and claude_connector.current_token() == second


def test_listener_refuses_without_the_mcp_app():
    app = MagicMock()
    app.state.mcp_asgi_app = None
    with pytest.raises(RuntimeError, match="MCP server is not running"):
        asyncio.run(claude_connector._start_listener(app))


# ── Drive confinement ───────────────────────────────────────────────────────


@pytest.mark.parametrize("root,expected", [
    ("GDrive:LearnByDoing/Audio", "GDrive:LearnByDoing/Audio"),
    ("  GDrive:Audio/ ", "GDrive:Audio"),
    ("GDrive:", "GDrive:"),
    ("my remote:Folder With Spaces", "my remote:Folder With Spaces"),
])
def test_valid_roots(root, expected):
    assert drive_upload.validate_root(root) == expected


@pytest.mark.parametrize("root", [
    "", "NoColon", "-flag:x", ":nope", "GDrive:a/../b", "GDrive:./x", "/abs/path", "G\x00:x", None, 5,
])
def test_invalid_roots(root):
    with pytest.raises(ValueError):
        drive_upload.validate_root(root)


@pytest.mark.parametrize("value", ["EP-012", "OR-003", "03_antonio_hook.wav", "Take (2)"])
def test_valid_segments(value):
    assert drive_upload.safe_segment(value, "episode") == value


@pytest.mark.parametrize("value", [
    "", "..", "../EP", "EP/012", "a\\b", "-rf", ".hidden", "x..y", "trailing.", "x" * 101, None,
])
def test_invalid_segments(value):
    with pytest.raises(ValueError):
        drive_upload.safe_segment(value, "episode")


def test_env_root_wins_and_invalid_values_mean_off(monkeypatch):
    monkeypatch.delenv(drive_upload.ENV_ROOT, raising=False)
    drive_upload.set_root("GDrive:FromSettings")
    assert drive_upload.configured_root() == "GDrive:FromSettings"
    monkeypatch.setenv(drive_upload.ENV_ROOT, "GDrive:FromEnv")
    assert drive_upload.configured_root() == "GDrive:FromEnv"
    monkeypatch.setenv(drive_upload.ENV_ROOT, "../../etc")
    assert drive_upload.configured_root() is None
    monkeypatch.delenv(drive_upload.ENV_ROOT)
    drive_upload.set_root("")
    assert drive_upload.configured_root() is None


class _FakeRclone:
    def __init__(self, listing=(), list_rc=0, copy_rc=0):
        self.calls = []
        self.listing = [{"Name": n, "Size": 10, "ModTime": "2026-11-29T10:00:00Z"} for n in listing]
        self.list_rc, self.copy_rc = list_rc, copy_rc

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        if args[1] == "lsjson":
            return subprocess.CompletedProcess(args, self.list_rc, json.dumps(self.listing), "not found")
        return subprocess.CompletedProcess(args, self.copy_rc, "", "quota exceeded" if self.copy_rc else "")


@pytest.fixture
def drive(monkeypatch, tmp_path):
    monkeypatch.setenv(drive_upload.ENV_ROOT, "GDrive:Studio/Audio")
    binary = tmp_path / "rclone"
    binary.write_text("")
    monkeypatch.setenv(drive_upload.ENV_RCLONE, str(binary))

    def install(fake):
        monkeypatch.setattr(drive_upload.subprocess, "run", fake)
        return fake

    return install


def test_upload_copies_into_root_episode_file(drive, tmp_path):
    fake = drive(_FakeRclone())
    local = tmp_path / "x.wav"
    local.write_bytes(b"RIFF")
    result = asyncio.run(drive_upload.upload(str(local), "EP-012", "03_hook.wav"))
    assert result["drive_path"] == "GDrive:Studio/Audio/EP-012/03_hook.wav"
    assert fake.calls[-1][1:] == ["copyto", "--", str(local), "GDrive:Studio/Audio/EP-012/03_hook.wav"]


def test_upload_refuses_to_clobber_without_overwrite(drive, tmp_path):
    fake = drive(_FakeRclone(listing=["03_hook.wav"]))
    with pytest.raises(drive_upload.DriveError, match="already exists"):
        asyncio.run(drive_upload.upload(str(tmp_path / "x.wav"), "EP-012", "03_hook.wav"))
    assert all(call[1] != "copyto" for call in fake.calls)
    asyncio.run(drive_upload.upload(str(tmp_path / "x.wav"), "EP-012", "03_hook.wav", overwrite=True))
    assert fake.calls[-1][1] == "copyto"


def test_upload_reports_rclone_failures(drive, tmp_path):
    drive(_FakeRclone(copy_rc=1))
    with pytest.raises(drive_upload.DriveError, match="quota exceeded"):
        asyncio.run(drive_upload.upload(str(tmp_path / "x.wav"), "EP-012", "a.wav"))


def test_missing_episode_folder_lists_empty(drive):
    drive(_FakeRclone(list_rc=3))
    assert asyncio.run(drive_upload.list_entries("EP-999")) == []


def test_drive_off_is_a_clear_error(monkeypatch):
    monkeypatch.delenv(drive_upload.ENV_ROOT, raising=False)
    drive_upload.set_root("")
    with pytest.raises(drive_upload.DriveError, match="Drive delivery is off"):
        drive_upload.require_ready()


# ── Funnel ──────────────────────────────────────────────────────────────────

_RUNNING = {"BackendState": "Running", "Self": {"DNSName": "box.tail1.ts.net."}, "CertDomains": ["box.tail1.ts.net"]}


def _ts_runner(serve_config, calls, funnel_rc=0, funnel_output=""):
    def run(args, **kwargs):
        calls.append(args)
        if args[1:3] == ["serve", "status"]:
            return MagicMock(returncode=0, stdout=json.dumps(serve_config), stderr="")
        if args[1] == "status":
            return MagicMock(returncode=0, stdout=json.dumps(_RUNNING), stderr="")
        return MagicMock(returncode=funnel_rc, stdout=funnel_output, stderr="")

    return run


def _web(port, target):
    return {f"box.tail1.ts.net:{port}": {"Handlers": {"/": {"Proxy": target}}}}


def test_funnel_skips_ports_that_serve_other_apps():
    calls = []
    config = {"Web": {**_web(443, "http://127.0.0.1:3900")}, "TCP": {"443": {"HTTPS": True}}}
    with patch("services.tailscale.shutil.which", return_value="/usr/bin/tailscale"), \
         patch("services.tailscale.subprocess.run", side_effect=_ts_runner(config, calls)):
        result = ts.funnel_enable(3960)
    assert result == {"ok": True, "url": "https://box.tail1.ts.net:8443", "port": 8443}
    assert ["/usr/bin/tailscale", "funnel", "--bg", "--https=8443", "http://127.0.0.1:3960"] in calls


def test_funnel_refuses_when_every_port_is_taken():
    calls = []
    web = {}
    for port in ts.FUNNEL_PORTS:
        web.update(_web(port, "http://127.0.0.1:8080"))
    with patch("services.tailscale.shutil.which", return_value="/usr/bin/tailscale"), \
         patch("services.tailscale.subprocess.run", side_effect=_ts_runner({"Web": web}, calls)):
        result = ts.funnel_enable(3960)
    assert result["ok"] is False and "left them unchanged" in result["error"]
    assert not any("funnel" in call for call in calls)


def test_funnel_surfaces_the_tailscale_approval_link():
    calls = []
    output = "Funnel is not enabled on your tailnet.\nTo enable, visit:\n\n  https://login.tailscale.com/f/funnel?node=abc\n"
    with patch("services.tailscale.shutil.which", return_value="/usr/bin/tailscale"), \
         patch("services.tailscale.subprocess.run", side_effect=_ts_runner({}, calls, 1, output)):
        result = ts.funnel_enable(3960)
    assert result["ok"] is False
    assert result["action_url"] == "https://login.tailscale.com/f/funnel?node=abc"


def test_funnel_disable_only_touches_the_connector_port():
    calls = []
    config = {"Web": {**_web(443, "http://127.0.0.1:3900"), **_web(8443, "http://127.0.0.1:3960")}}
    with patch("services.tailscale.shutil.which", return_value="/usr/bin/tailscale"), \
         patch("services.tailscale.subprocess.run", side_effect=_ts_runner(config, calls)):
        assert ts.funnel_disable(3960) == {"ok": True}
    offs = [call for call in calls if call[-1] == "off"]
    assert offs == [["/usr/bin/tailscale", "funnel", "--https=8443", "off"]]


def test_funnel_status_requires_allow_funnel():
    calls = []
    config = {"Web": _web(443, "http://127.0.0.1:3960")}
    with patch("services.tailscale.shutil.which", return_value="/usr/bin/tailscale"), \
         patch("services.tailscale.subprocess.run", side_effect=_ts_runner(config, calls)):
        assert ts.funnel_status(3960)["active"] is False
    config["AllowFunnel"] = {"box.tail1.ts.net:443": True}
    with patch("services.tailscale.shutil.which", return_value="/usr/bin/tailscale"), \
         patch("services.tailscale.subprocess.run", side_effect=_ts_runner(config, calls)):
        assert ts.funnel_status(3960) == {"active": True, "url": "https://box.tail1.ts.net", "port": 443}


# ── MCP tools ───────────────────────────────────────────────────────────────

mcp_pkg = pytest.importorskip("mcp")


def _wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x00\x00" * 2400)
    return buf.getvalue()


@pytest.fixture
def speech_server(monkeypatch):
    from fastapi import FastAPI, Request, Response
    from mcp_server import create_mcp_server

    app = FastAPI()
    generated = []

    @app.post("/generate")
    async def generate(request: Request):
        form = await request.form()
        generated.append(dict(form))
        return Response(_wav_bytes(), media_type="audio/wav", headers={
            "X-Audio-Id": "abc123", "X-Gen-Time": "1.5", "X-Audio-Duration": "0.1",
            "X-Seed": "2147483647",
        })

    monkeypatch.delenv("OMNIVOICE_API_URL", raising=False)
    return create_mcp_server(app=app), generated


def _text(result):
    content = result[0] if isinstance(result, tuple) else result
    return content[0].text


def test_drive_tools_are_registered(speech_server):
    server, _ = speech_server
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert {"generate_speech_to_drive", "list_drive_audio"} <= names


def test_generate_speech_to_drive_renders_then_uploads(speech_server, monkeypatch):
    server, generated = speech_server
    monkeypatch.setattr(drive_upload, "require_ready", lambda: ("GDrive:Studio", "rclone"))
    uploads = []

    async def fake_upload(local, episode, filename, *, overwrite=False):
        with open(local, "rb") as handle:
            uploads.append((handle.read(), episode, filename, overwrite))
        return {"drive_path": f"GDrive:Studio/{episode}/{filename}", "episode": episode, "filename": filename}

    monkeypatch.setattr(drive_upload, "upload", fake_upload)
    result = json.loads(_text(asyncio.run(server.call_tool("generate_speech_to_drive", {
        "text": "Hello lab", "episode": "EP-012", "filename": "03_hook", "profile_id": "voice-1",
    }))))
    assert result["drive_path"] == "GDrive:Studio/EP-012/03_hook.wav"
    assert result["size_bytes"] == len(_wav_bytes()) and result["audio_id"] == "abc123"
    assert uploads == [(_wav_bytes(), "EP-012", "03_hook.wav", False)]
    assert generated[0]["text"] == "Hello lab" and generated[0]["num_step"] == "32"
    assert "wav_base64" not in result


def test_emotion_engine_and_seed_reach_the_backend(speech_server, monkeypatch):
    server, generated = speech_server
    monkeypatch.setattr(drive_upload, "require_ready", lambda: ("GDrive:Studio", "rclone"))

    async def fake_upload(local, episode, filename, *, overwrite=False):
        return {"drive_path": f"GDrive:Studio/{episode}/{filename}"}

    monkeypatch.setattr(drive_upload, "upload", fake_upload)
    direction = {"emotion": " terrified, trembling ", "engine": "voxcpm2", "seed": 0}
    result = json.loads(_text(asyncio.run(server.call_tool("generate_speech_to_drive", {
        "text": "Hi", "episode": "EP-1", "filename": "a", "profile_id": "v", **direction,
    }))))
    asyncio.run(server.call_tool("generate_speech", {"text": "Hi", "profile_id": "v", **direction}))
    for form in generated:
        assert form["emotion"] == "terrified, trembling" and form["engine"] == "voxcpm2"
        # Never ``seed``: on a design profile that asks for a different voice.
        assert form["take_seed"] == "0" and "seed" not in form and "instruct" not in form
    assert len(generated) == 2
    assert result["seed"] == 2147483647


def test_plain_calls_send_no_direction_fields(speech_server):
    server, generated = speech_server
    asyncio.run(server.call_tool("generate_speech", {"text": "Hi"}))
    assert not {"emotion", "engine", "take_seed", "seed"} & set(generated[0])


def test_generate_speech_to_drive_checks_drive_before_rendering(speech_server, monkeypatch):
    server, generated = speech_server
    monkeypatch.delenv(drive_upload.ENV_ROOT, raising=False)
    drive_upload.set_root("")
    with pytest.raises(Exception, match="Drive delivery is off"):
        asyncio.run(server.call_tool("generate_speech_to_drive", {
            "text": "Hello", "episode": "EP-012", "filename": "a",
        }))
    assert generated == []


@pytest.mark.parametrize("args,needle", [
    ({"episode": "../x", "filename": "a"}, "episode"),
    ({"episode": "EP-1", "filename": "a/b"}, "filename"),
    ({"episode": "EP-1", "filename": "a.ogg"}, "does not match format"),
])
def test_generate_speech_to_drive_validates_names_before_rendering(speech_server, monkeypatch, args, needle):
    server, generated = speech_server
    monkeypatch.setattr(drive_upload, "require_ready", lambda: ("GDrive:Studio", "rclone"))
    with pytest.raises(Exception, match=needle):
        asyncio.run(server.call_tool("generate_speech_to_drive", {"text": "Hi", **args}))
    assert generated == []


def test_listener_serves_a_real_mcp_session_through_the_secret_path(monkeypatch):
    """End to end: uvicorn listener → gate → mounted MCP app → in-process API.

    Sends the MCP handshake and a tools/call with a public tunnel's Host and a
    claude.ai Origin, as Funnel would deliver them. Proves the DNS-rebinding
    guard accepts the gated request, the tool reaches the backend as the
    ``claude-ai`` consumer, and a wrong token never reaches MCP.
    """
    import httpx
    from fastapi import FastAPI, Request
    from mcp_server import mount_mcp

    monkeypatch.delenv("OMNIVOICE_API_URL", raising=False)
    monkeypatch.setenv("OMNIVOICE_CONNECTOR_PORT", "39860")
    app = FastAPI()
    seen = []

    @app.get("/profiles")
    async def profiles(request: Request):
        seen.append(request.headers.get("x-omnivoice-delegated"))
        return [{"id": "voice-1", "name": "Antonio"}]

    assert mount_mcp(app)
    headers = {
        "Host": "box.tail1.ts.net", "Origin": "https://claude.ai",
        "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
    }

    def rpc(method, params, rid):
        return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}

    async def scenario():
        async with app.state.mcp_session_manager.run():
            port = await claude_connector._start_listener(app)
            token = claude_connector.current_token()
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=20) as c:
                    wrong = await c.post("/c/nope/mcp", headers=headers, json=rpc("initialize", {}, 1))
                    assert wrong.status_code == 404
                    init = await c.post(f"/c/{token}/mcp", headers=headers, json=rpc("initialize", {
                        "protocolVersion": "2025-03-26", "capabilities": {},
                        "clientInfo": {"name": "claude-ai", "version": "1"},
                    }, 1))
                    assert init.status_code == 200, init.text
                    session = {"Mcp-Session-Id": init.headers["mcp-session-id"]} if "mcp-session-id" in init.headers else {}
                    await c.post(f"/c/{token}/mcp", headers={**headers, **session},
                                 json={"jsonrpc": "2.0", "method": "notifications/initialized"})
                    call = await c.post(f"/c/{token}/mcp/", headers={**headers, **session},
                                        json=rpc("tools/call", {"name": "list_voices", "arguments": {}}, 2))
                    assert call.status_code == 200, call.text
                    return call.text
            finally:
                await claude_connector._stop_listener()

    body = asyncio.run(scenario())
    assert "Antonio" in body
    assert seen == ["1"]  # reached the API as a delegated consumer, never an admin

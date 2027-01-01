"""Display behaviour of the coordinator, with Home Assistant stubbed out."""

import asyncio
import importlib
import io
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from PIL import Image

COMPONENT = Path(__file__).parent.parent / "custom_components" / "idotmatrix"


class _Coordinator:
    def __init__(self, hass, *args, **kwargs):
        self.hass = hass
        self.data = None

    def async_set_updated_data(self, data):
        self.data = data


def _load_coordinator():
    for name in [
        "aiohttp",
        "bleak",
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.camera",
        "homeassistant.config_entries",
        "homeassistant.core",
        "homeassistant.helpers",
        "homeassistant.helpers.aiohttp_client",
        "homeassistant.helpers.event",
        "homeassistant.helpers.storage",
        "homeassistant.helpers.update_coordinator",
        "homeassistant.util",
    ]:
        sys.modules.setdefault(name, MagicMock())
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = _Coordinator
    package = types.ModuleType("idm")
    package.__path__ = [str(COMPONENT)]
    sys.modules["idm"] = package
    return importlib.import_module("idm.coordinator")


module = _load_coordinator()


def _coordinator(tmp_path):
    async def run_in_executor(func, *args):
        return func(*args)

    hass = MagicMock()
    hass.async_add_executor_job = run_in_executor
    hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator = module.IDotMatrixCoordinator(hass, MagicMock())
    coordinator._store = MagicMock(async_save=AsyncMock())
    coordinator.uploads = []

    async def upload(path):
        coordinator.uploads.append(Path(path).read_bytes())
        return True

    coordinator._upload_gif = upload
    return coordinator


def _session(status, body=b""):
    """A stand-in for Home Assistant's aiohttp session."""
    response = MagicMock(status=status, read=AsyncMock(return_value=body))
    context = MagicMock(
        __aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False)
    )
    sys.modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = lambda hass: (
        MagicMock(get=MagicMock(return_value=context))
    )


def _png(colour):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(buf, format="PNG")
    return buf.getvalue()


def test_failed_artwork_fetch_is_not_cached(tmp_path):
    coordinator = _coordinator(tmp_path)
    state = MagicMock(attributes={"media_title": "Song", "entity_picture": "/art.png"})
    coordinator.hass.states.get = lambda entity_id: state

    async def run():
        _session(500)
        await coordinator.do_display_now_playing("media_player.x")
        _session(200, _png((255, 0, 0)))
        await coordinator.do_display_now_playing("media_player.x")

    asyncio.run(run())

    first, second = coordinator.uploads
    assert first != second, "the black placeholder was served from the cache"


def test_default_image_keeps_its_captions(tmp_path):
    coordinator = _coordinator(tmp_path)
    source = tmp_path / "picture.png"
    source.write_bytes(_png((0, 0, 255)))

    async def run():
        await coordinator.do_display_image(path=str(source), line1="HELLO")
        await coordinator._replay_default()

    asyncio.run(run())

    shown, replayed = coordinator.uploads
    assert shown == replayed, "the caption was lost on replay"


def test_cache_leaves_no_temporary_files(tmp_path):
    coordinator = _coordinator(tmp_path)
    state = MagicMock(attributes={"media_title": "Song", "entity_picture": "/art.png"})
    coordinator.hass.states.get = lambda entity_id: state
    _session(500)

    asyncio.run(coordinator.do_display_now_playing("media_player.x"))

    cache = coordinator._gif_cache_dir()
    assert not os.path.isdir(cache) or os.listdir(cache) == []


def test_default_moon_keeps_its_tint(tmp_path):
    coordinator = _coordinator(tmp_path)
    coordinator.hass.config.latitude = 51.5
    coordinator.hass.config.longitude = 0.0
    coordinator.hass.config.elevation = 0

    async def run():
        await coordinator.do_display_moon(tint=(255, 180, 0))
        await coordinator._replay_default()

    asyncio.run(run())

    shown, replayed = (
        Image.open(io.BytesIO(data)).convert("RGB").getpixel((32, 32))
        for data in coordinator.uploads
    )
    assert shown == replayed, "the tint was lost on replay"


class _Connection:
    """Records the chunks that reach the device."""

    def __init__(self):
        self.sent = []

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def send(self, data, response=False):
        self.sent.append(bytes(data))
        await asyncio.sleep(0.01)
        return True


def _real_uploads(coordinator, monkeypatch):
    """Send uploads through the real GIF client to a recording connection."""
    connection = _Connection()
    gif = importlib.import_module("idm.client.modules.gif")
    monkeypatch.setattr(gif, "ConnectionManager", lambda: connection)
    manager = importlib.import_module("idm.client.connectionManager")
    monkeypatch.setattr(manager, "ConnectionManager", lambda: connection)
    del coordinator._upload_gif
    return connection


def _start_stream(coordinator):
    camera = sys.modules["homeassistant.components.camera"]
    camera.async_get_image = AsyncMock(return_value=MagicMock(content=_png((0, 255, 0))))
    coordinator.hass.async_create_task = asyncio.get_running_loop().create_task
    return coordinator.do_display_stream("camera.x", 60)


def test_stream_stops_in_the_middle_of_an_upload(tmp_path, monkeypatch):
    async def run():
        coordinator = _coordinator(tmp_path)
        connection = _real_uploads(coordinator, monkeypatch)
        await _start_stream(coordinator)
        while not connection.sent:
            await asyncio.sleep(0.001)
        task = coordinator._stream_task
        coordinator.cancel_stream()
        await asyncio.wait([task], timeout=0.5)
        assert task.done(), "the stream went on after it was cancelled"
        assert len(connection.sent) == 1, "the old frame was sent again"

    asyncio.run(run())


def test_uploads_do_not_mix(tmp_path, monkeypatch):
    async def run():
        coordinator = _coordinator(tmp_path)
        connection = _real_uploads(coordinator, monkeypatch)
        paths = []
        for name in (b"a", b"b"):
            path = tmp_path / name.decode()
            path.write_bytes(name * 9000)
            paths.append(str(path))
        await asyncio.gather(*(coordinator._upload_gif(path) for path in paths))
        order = b"".join(chunk[-1:] for chunk in connection.sent)
        assert order == b"aaabbb"

    asyncio.run(run())


def test_screen_stays_off(tmp_path, monkeypatch):
    """A stream or a timed display must not mark the screen as on again."""

    async def run():
        coordinator = _coordinator(tmp_path)
        _real_uploads(coordinator, monkeypatch)
        common = MagicMock(Common=lambda: MagicMock(screenOff=AsyncMock()))
        monkeypatch.setitem(sys.modules, "idm.client.modules.common", common)
        await _start_stream(coordinator)
        stream = coordinator._stream_task
        cancel_timer = coordinator._revert_unsub = MagicMock()
        await coordinator.do_screen_off()
        await asyncio.wait([stream], timeout=0.5)
        assert stream.done()
        cancel_timer.assert_called_once()
        assert coordinator.screen_on is False

    asyncio.run(run())

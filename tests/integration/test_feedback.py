"""Replay VELUX rain feedback through a real WebSocket and HA's entity platforms."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.velux_active.api import APIConnectionError, RateLimitError, VeluxActiveAPI
from custom_components.velux_active.velux_active_client.feedback import decode_feedback
from tests.integration.test_quality import loaded as loaded
from tests.lab.cloud import GATEWAY, HOME, PASSWORD, USERNAME, Cloud


def packet(*modules, home=HOME, encoded=False, timestamp=None):
    event = {"home": {"id": home, "modules": list(modules)}}
    if timestamp is not None:
        event["timestamp"] = timestamp
    return {"push_type": "embedded_json", "extra_params": json.dumps(event) if encoded else event}


def window(seen, current, target):
    return {
        "id": "lab-window",
        "type": "NXO",
        "current_position": current,
        "target_position": target,
        "last_seen": seen,
        "reachable": True,
    }


def gateway(seen, rain):
    return {"id": GATEWAY, "type": "NXG", "is_raining": rain, "last_seen": seen}


@pytest.mark.parametrize(
    "frame",
    [
        "invalid JSON",
        "null",
        "[]",
        "{}",
        '{"push_type":"embedded_json","extra_params":"{"}',
        '{"push_type":"embedded_json","extra_params":null}',
        '{"push_type":"embedded_json","extra_params":{}}',
        json.dumps({"push_type": "embedded_json", "extra_params": {"home": {"id": HOME}}}),
        json.dumps(packet(None, {}, window(True, 7, 7), window(0, 7, 7), gateway(10, "false"))),
        json.dumps(packet(window(10, None, 7), window(10, 7, True), window(10, -1, 101))),
        json.dumps(packet(window(10, 7, 7) | {"reachable": False})),
    ],
)
def test_invalid_or_partial_frame_never_fabricates_position_feedback(frame):
    assert decode_feedback(frame) == []


async def test_live_feedback_retry_inputs_poll_race_and_disconnect(
    hass, aiohttp_server, socket_enabled
):
    cloud = Cloud()
    app = cloud.app()
    subscriptions = asyncio.Queue()
    disconnections = asyncio.Queue()

    async def stream(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        subscription = await ws.receive_json()
        assert subscription == {
            "action": "Subscribe",
            "filter": "silent",
            "access_token": next(iter(cloud.access)),
            "app_type": "app_velux",
            "platform": "Android",
            "version": "791304000",
        }
        subscriptions.put_nowait(ws)
        await ws.receive()
        disconnections.put_nowait(True)
        return ws

    app.router.add_get("/ws/", stream)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        api = VeluxActiveAPI(session, base_url=str(server.make_url("")))
        entry = MockConfigEntry(
            domain="velux_active", data={"username": USERNAME, "password": PASSWORD}
        )
        entry.add_to_hass(hass)
        with patch("custom_components.velux_active.coordinator.VeluxActiveAPI", return_value=api):
            assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = entry.runtime_data
        ws = await asyncio.wait_for(subscriptions.get(), 3)
        registry = er.async_get(hass)
        rain = registry.async_get_entity_id(
            "binary_sensor", "velux_active", GATEWAY + "_is_raining"
        )
        cover = registry.async_get_entity_id("cover", "velux_active", "lab-window")
        target = registry.async_get_entity_id(
            "sensor", "velux_active", "lab-window_target_position"
        )
        changed = asyncio.Event()
        entry.async_on_unload(coordinator.async_add_listener(changed.set))

        async def send(frame):
            changed.clear()
            await ws.send_json(frame)
            await asyncio.wait_for(changed.wait(), 3)

        polls = cloud.counts["homestatus"]
        await ws.send_bytes(b"ignored")
        await ws.send_str("{}")
        await send(packet(gateway(100, True), window(100, 7, 100), encoded=True))
        assert api.feedback_connected and coordinator.feedback_observed_at is not None
        assert hass.states.get(rain).state == "on"
        # A command echo has the new target but the old device timestamp.
        await send(packet(window(100, 7, 50), timestamp=103))
        # A late echo for the same device time must not replace the newer target.
        await ws.send_json(packet(window(100, 7, 100), timestamp=101))
        await send(packet(gateway(101, True)))
        assert hass.states.get(target).state == "50"
        assert hass.states.get(cover).attributes["current_position"] == 7

        # Return a pre-command poll only after receiving the consumed-command event.
        polled = asyncio.Event()
        release = asyncio.Event()
        cloud.state["status_payload"] = {
            "body": {"home": {"modules": [gateway(99, False), window(99, 7, 100)]}}
        }
        original = api.get_home_statuses

        async def delayed(home):
            modules = await original(home)
            polled.set()
            await release.wait()
            return modules

        with patch.object(api, "get_home_statuses", side_effect=delayed):
            poll = asyncio.create_task(coordinator.async_refresh())
            await asyncio.wait_for(polled.wait(), 3)
            await send(packet(window(103, 7, 7), window(99, 7, 50)))
            assert hass.states.get(cover).attributes["current_position"] == 7
            assert hass.states.get(target).state == "7"
            for entity_id in (target, cover):
                assert hass.states.get(entity_id).attributes["last_seen"] == 103
            release.set()
            await poll
        assert hass.states.get(target).state == "7" and hass.states.get(rain).state == "on"

        # Old, foreign-home and wrong-kind frames cannot undo or initiate movement.
        await ws.send_json(packet(window(101, 100, 100)))
        await ws.send_json(packet(window(999, 100, 100), home="another-home"))
        await ws.send_json(packet(gateway(999, False) | {"id": "lab-window"}))
        await send(packet(window(104, 7, 50)))  # next command's pending target
        await send(packet(window(135, 50, 50)))
        assert hass.states.get(cover).attributes["current_position"] == 50
        assert cloud.counts["homestatus"] == polls + 1
        assert all(path != "/syncapi/v1/setstate" for path, _ in cloud.requests)

        await ws.close()
        await asyncio.wait_for(disconnections.get(), 3)
        cloud.state["status_payload"]["body"]["home"]["modules"] = [
            gateway(200, False),
            window(200, 7, 7),
        ]
        changed.clear()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=65))
        await asyncio.wait_for(changed.wait(), 3)
        assert hass.states.get(rain).state == "off"
        assert hass.states.get(cover).attributes["current_position"] == 7
        # The entry reconnects without a reload. Unloading closes the active subscription.
        ws = await asyncio.wait_for(subscriptions.get(), 10)
        await send(packet(gateway(201, True)))
        assert hass.states.get(rain).state == "on"
        assert await hass.config_entries.async_unload(entry.entry_id)
        await asyncio.wait_for(disconnections.get(), 3)
        assert not api.feedback_connected


async def test_event_handshake_respects_shared_retry_after(cloud, aiohttp_server):
    simulator, api = cloud
    await api.authenticate(USERNAME, PASSWORD)
    requests = []

    async def throttle(request):
        requests.append(request.path)
        raise web.HTTPTooManyRequests(headers={"Retry-After": "17"})

    app = web.Application()
    app.router.add_get("/ws/", throttle)
    server = await aiohttp_server(app)
    api._base_url = str(server.make_url("")).rstrip("/")
    for _ in range(2):
        with pytest.raises(RateLimitError) as raised:
            await anext(api.feedback_stream())
        assert raised.value.retry_after == 17
    assert requests == ["/ws/"]
    await server.close()
    api._rate_limit.deadline = 0
    with pytest.raises(APIConnectionError):
        await anext(api.feedback_stream())


async def test_poll_controls_missing_data_and_recovery(hass, loaded):
    entry, cloud, _ = loaded
    coordinator = entry.runtime_data

    def push(*modules):
        coordinator._apply_feedback(decode_feedback(json.dumps(packet(*modules))))

    def state(domain, unique_id):
        entity_id = er.async_get(hass).async_get_entity_id(domain, "velux_active", unique_id)
        return hass.states.get(entity_id)

    push(gateway(105, True), window(105, 50, 50))
    cloud.state["status_payload"] = {
        "body": {"home": {"modules": [gateway(104, None), window(104, 7, None)]}}
    }
    await coordinator.async_refresh()
    assert state("binary_sensor", GATEWAY + "_is_raining").state == "unknown"
    assert state("sensor", "lab-window_target_position").state == "unknown"

    cloud.state["outage"] = 503
    await coordinator.async_refresh()
    push(gateway(106, True), window(106, 50, 50))
    assert state("cover", "lab-window").state == "unavailable"
    cloud.state["outage"] = 0
    cloud.state["status_payload"]["body"]["home"]["modules"] = [
        gateway(107, False),
        window(107, 7, 7) | {"reachable": False},
    ]
    await coordinator.async_refresh()
    push(gateway(100, True), window(108, 50, 50))
    assert state("binary_sensor", GATEWAY + "_is_raining").state == "off"
    assert state("cover", "lab-window").state == "unavailable"

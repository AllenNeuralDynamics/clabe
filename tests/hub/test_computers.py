"""The hub names rigs from a computer directory (comp_id, rig_id by hostname), fetched once a day; optional."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from clabe.hub import EnrollBody, Fleet, HubSettings, create_hub_app
from clabe.hub._computers import Directory, parse_directory

_HUB = {"Authorization": "Bearer hub-secret"}
_URL = "http://computers/v2.0"
_LISTING = {
    "comp_ids": {
        "FRG.12-B": {"hostname": "DT300085", "rig_id": "FRG.12"},
        "FRG.0-A": {"hostname": "W10DT714679", "rig_id": "FRG.0"},
        "NOHOST": {"rig_id": "X"},
    },
    "rig_ids": {},
}


def _directory(handler, interval: float = 86400.0) -> Directory:
    return Directory(_URL, interval, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _serving(listing: object = _LISTING, calls: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        return httpx.Response(200, json=listing)

    return handler


def test_the_directory_is_parsed_by_hostname_skipping_entries_without_one():
    computers = parse_directory(_LISTING)
    assert set(computers) == {"dt300085", "w10dt714679"}
    assert computers["dt300085"].comp_id == "FRG.12-B" and computers["dt300085"].rig_id == "FRG.12"
    with pytest.raises(TypeError):
        parse_directory({"something": "else"})


def test_a_lookup_ignores_case_and_misses_unlisted_hosts():
    directory = _directory(_serving())
    assert directory.lookup("DT300085") is None  # not fetched yet
    asyncio.run(directory.refresh())
    assert directory.lookup("dt300085").comp_id == "FRG.12-B"
    assert directory.lookup("unknown-pc") is None and directory.lookup(None) is None
    status = directory.status()
    assert (status.computers, status.error) == (2, None) and status.fetched_at is not None


def test_it_is_fetched_once_per_interval():
    calls: list[str] = []
    directory = _directory(_serving(calls=calls))

    async def twice():
        await directory.refresh_if_due()
        await directory.refresh_if_due()

    asyncio.run(twice())
    assert calls == ["/v2.0"]


def test_a_failed_fetch_keeps_the_names_fetched_before():
    up = {"ok": True}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_LISTING) if up["ok"] else httpx.Response(503)

    directory = _directory(handler)
    asyncio.run(directory.refresh())
    up["ok"] = False
    status = asyncio.run(directory.refresh())
    assert status.error and status.computers == 2  # the names fetched before stay
    assert directory.lookup("DT300085").rig_id == "FRG.12"


def test_without_a_directory_nothing_is_fetched_and_rigs_have_no_names():
    directory = Directory(None, 86400.0)
    assert asyncio.run(directory.refresh()).url is None
    assert directory.lookup("DT300085") is None


def test_an_unreachable_directory_leaves_rigs_known_by_their_hostnames():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    status = asyncio.run(_directory(down).refresh())
    assert status.error and status.computers == 0 and status.fetched_at is None


def _rig(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"hostname": "DT300085", "clabe_version": "0", "status": "idle"})


def test_the_hub_names_each_rig_from_the_directory():
    fleet = Fleet(HubSettings(), directory=_directory(_serving()))
    fleet._client = httpx.AsyncClient(transport=httpx.MockTransport(_rig))
    fleet.enroll(EnrollBody(id="DT300085", host="10.128.133.51", port=24070))
    status = fleet.statuses()[0]
    assert (status.comp_id, status.rig_id) == (None, None)  # not fetched yet
    asyncio.run(fleet.directory.refresh())
    status = fleet.statuses()[0]  # offline: named by the host it enrolled with...
    assert status.comp_id is None  # ...an IP here, which the directory does not list
    asyncio.run(fleet.poll_once())
    status = fleet.statuses()[0]  # polled: named by the hostname it reports
    assert (status.comp_id, status.rig_id) == ("FRG.12-B", "FRG.12")


def test_the_directory_can_be_read_and_fetched_through_the_api():
    calls: list[str] = []
    fleet = Fleet(HubSettings(), directory=_directory(_serving(calls=calls)))
    client = TestClient(create_hub_app(fleet, token="hub-secret", static_dir=None, poll=False))
    assert client.get("/api/hub/computers").status_code == 401
    assert client.get("/api/hub/computers", headers=_HUB).json()["computers"] == 0
    fetched = client.post("/api/hub/computers/refresh", headers=_HUB).json()
    assert (fetched["url"], fetched["computers"], fetched["error"]) == (_URL, 2, None)
    assert calls == ["/v2.0"]


def test_an_empty_setting_turns_the_directory_off():
    assert Fleet(HubSettings(computers_url="")).directory.url is None

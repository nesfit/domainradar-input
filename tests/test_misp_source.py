import sys

import pytest

from feta_prefilter.Sources.MISPSource import MISPSource

# the package re-exports the class under the module's name, so reach the module itself
misp_module = sys.modules["feta_prefilter.Sources.MISPSource"]


class FakeMISP:
    """Stands in for PyMISP: returns the attribute records for one window."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def search(self, **kwargs):
        self.calls.append(kwargs)
        page = kwargs.get("page", 1)
        if page > len(self.pages):
            return {"response": []}
        return {"response": self.pages[page - 1]}


def build_source(monkeypatch, pages, origin=None):
    monkeypatch.setattr(misp_module, "misp_client", lambda *a, **kw: FakeMISP(pages))
    monkeypatch.setattr(misp_module, "PAGE_SIZE", 2)
    source = MISPSource(
        misp_url="https://misp.example",
        misp_key="key",
        misp_feed_eventids=[],
    )
    source.origin = origin
    return source


ATTRIBUTE = {
    "uuid": "attr-uuid",
    "type": "url",
    "value": "http://user@evil.example:8080/login",
    "category": "Payload delivery",
    "to_ids": True,
    "first_seen": "2025-10-13 08:00:00",
    "Tag": [{"name": "ClearFake"}],
    "comment": "ClearFake payload delivery domain (confidence level: 100%)",
}
EVENT = {
    "id": "3",
    "uuid": "event-uuid",
    "info": "OpenPhish",
    "Orgc": {"name": "CESNET"},
}


def test_collect_with_origin_records_the_feed_declaration_and_the_evidence(monkeypatch):
    source = build_source(
        monkeypatch,
        [[{"Attribute": ATTRIBUTE, "Event": EVENT}]],
        origin={
            "sourceType": "misp",
            "sourceId": "misp:thinfra",
            "class": "malicious",
            "feeds": {"3": {"name": "openphish", "threatType": "phishing"}},
        },
    )

    pairs = list(source.collect_with_origin())

    assert pairs == [
        (
            "evil.example",
            {
                "sourceType": "misp",
                "sourceId": "misp:thinfra/openphish",
                "sourceUrl": "https://misp.example",
                "originUrl": "http://user@evil.example:8080/login",
                "externalId": "attr-uuid",
                "declaredClass": "malicious",
                "declaredThreatType": "phishing",
                "context": {
                    "eventId": "3",
                    "eventUuid": "event-uuid",
                    "eventInfo": "OpenPhish",
                    "eventOrg": "CESNET",
                    "category": "Payload delivery",
                    "attributeType": "url",
                    "toIds": True,
                    "sourceFirstSeen": "2025-10-13 08:00:00",
                    "comment": "ClearFake payload delivery domain (confidence level: 100%)",
                    "tags": ["ClearFake"],
                },
            },
        )
    ]


def test_tags_and_comment_are_not_resolved_into_a_threat_type(monkeypatch):
    source = build_source(
        monkeypatch,
        [[{"Attribute": ATTRIBUTE, "Event": EVENT}]],
        origin={"sourceId": "misp:thinfra", "feeds": {"3": {"name": "openphish"}}},
    )

    (_domain, origin), = list(source.collect_with_origin())

    assert origin is not None
    assert origin["declaredThreatType"] is None
    assert origin["context"]["tags"] == ["ClearFake"]


def test_a_feed_can_override_the_source_class(monkeypatch):
    source = build_source(
        monkeypatch,
        [[{"Attribute": ATTRIBUTE, "Event": EVENT}]],
        origin={
            "sourceId": "misp:thinfra",
            "class": "malicious",
            "feeds": {"3": {"name": "openphish", "class": "benign"}},
        },
    )

    (_domain, origin), = list(source.collect_with_origin())

    assert origin is not None
    assert origin["declaredClass"] == "benign"


def test_a_derived_feed_name_gets_the_source_declaration(monkeypatch):
    event = {"id": "2009", "Orgc": {"name": "abuse.ch"}, "info": "ThreatFox IOCs for 2025-10-13"}
    source = build_source(
        monkeypatch,
        [[{"Attribute": {**ATTRIBUTE, "Tag": [{"name": "c2"}]}, "Event": event}]],
        origin={"sourceId": "misp:thinfra", "class": "malicious"},
    )

    (_domain, origin), = list(source.collect_with_origin())

    assert origin is not None
    assert origin["sourceId"] == "misp:thinfra/threatfox"
    assert origin["declaredClass"] == "malicious"
    assert origin["declaredThreatType"] is None
    assert origin["context"]["tags"] == ["c2"]


def test_a_pinned_feed_needs_no_event_map(monkeypatch):
    source = build_source(
        monkeypatch,
        [[{"Attribute": ATTRIBUTE, "Event": {}}]],
        origin={"sourceId": "misp:thinfra", "feed": "openphish", "threatType": "phishing"},
    )

    (_domain, origin), = list(source.collect_with_origin())

    assert origin is not None
    assert origin["sourceId"] == "misp:thinfra/openphish"
    assert origin["declaredThreatType"] == "phishing"


def test_misp_source_identity_defaults_to_the_instance_host(monkeypatch):
    source = build_source(
        monkeypatch,
        [[{"Attribute": {**ATTRIBUTE, "type": "domain", "value": "Bad.Example."}, "Event": {}}]],
    )

    (domain, origin), = list(source.collect_with_origin())

    assert domain == "Bad.Example."
    assert origin is not None
    assert origin["sourceId"] == "misp:misp.example/unknown"
    assert origin["originUrl"] is None
    assert origin["declaredClass"] == "unlabeled"


def test_pages_are_followed_until_a_short_page(monkeypatch):
    pages = [
        [{"Attribute": {**ATTRIBUTE, "uuid": f"a{i}"}, "Event": EVENT} for i in range(2)],
        [{"Attribute": {**ATTRIBUTE, "uuid": "b0"}, "Event": EVENT}],
    ]
    source = build_source(monkeypatch, pages)

    assert len(list(source.collect_with_origin())) == 3
    assert len(source.misp.calls) == 2
    assert source.misp.calls[0]["includeContext"] == 1


def test_a_window_is_not_queried_twice(monkeypatch):
    source = build_source(monkeypatch, [[{"Attribute": ATTRIBUTE, "Event": EVENT}]])

    assert list(source.collect_with_origin())
    assert list(source.collect_with_origin()) == []
    assert len(source.misp.calls) == 1


def test_a_failed_query_keeps_the_window_open(monkeypatch):
    class FailingMISP:
        def search(self, **kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(misp_module, "misp_client", lambda *a, **kw: FailingMISP())
    source = MISPSource(misp_url="https://misp.example", misp_key="key", misp_feed_eventids=[])
    window_start = source.last_timestamp

    with pytest.raises(RuntimeError):
        list(source.collect_with_origin())

    assert source.last_timestamp == window_start
    assert source._next_poll > 0


def test_both_response_shapes_are_understood(monkeypatch):
    source = build_source(monkeypatch, [[{"Attribute": [ATTRIBUTE]}]])

    (domain, origin), = list(source.collect_with_origin())

    assert domain == "evil.example"
    assert origin is not None
    assert origin["externalId"] == "attr-uuid"


def test_full_page_cap_keeps_window_open_and_backs_off(monkeypatch):
    pages = [[{"Attribute": {**ATTRIBUTE, "uuid": f"a{i}"}, "Event": EVENT}
              for i in range(2)]]
    source = build_source(monkeypatch, pages)
    monkeypatch.setattr(misp_module, "MAX_PAGES", 1)
    window_start = source.last_timestamp

    with pytest.raises(RuntimeError, match="watermark retained"):
        list(source.collect_with_origin())

    assert source.last_timestamp == window_start
    assert len(source.misp.calls) == 1
    assert list(source.collect_with_origin()) == []
    assert len(source.misp.calls) == 1


def test_pymisp_http_error_on_later_page_keeps_watermark_for_successful_retry(monkeypatch, caplog):
    import logging

    from pymisp import PyMISP
    from requests import Response

    # Exercise the actual installed PyMISP response decoder without a connection.
    response = Response()
    response.status_code = 429
    response._content = b'{"message":"fixture-private-response-body"}'
    with caplog.at_level(logging.CRITICAL, logger="pymisp"):
        error = PyMISP.__new__(PyMISP)._check_json_response(response)
    assert error == {"errors": (429, {"message": "fixture-private-response-body"})}

    page_one = [{"Attribute": {**ATTRIBUTE, "uuid": f"a{i}"}, "Event": EVENT}
                for i in range(2)]
    source = build_source(monkeypatch, [page_one])
    calls = []

    def search(**kwargs):
        calls.append((kwargs["page"], kwargs["timestamp"]))
        if kwargs["page"] == 1:
            return page_one
        return error if len(calls) == 2 else {"Attribute": []}

    source.misp.search = search
    start = source.last_timestamp
    with pytest.raises(RuntimeError, match=r"MISP attribute search failed \(HTTP 429\)") as caught:
        list(source.collect_with_origin())
    assert "fixture-private-response-body" not in str(caught.value)
    assert source.last_timestamp == start
    assert source._next_poll > misp_module.time.monotonic()
    assert list(source.collect_with_origin()) == []  # Backoff suppresses an immediate retry.
    assert calls == [(1, start), (2, start)]

    source._next_poll = 0  # Simulate the end of the backoff.
    records = list(source.collect_with_origin())
    assert [origin["externalId"] for _, origin in records] == ["a0", "a1"]
    assert calls == [(1, start), (2, start), (1, start), (2, start)]
    assert source.last_timestamp > start  # A genuinely empty final page succeeds.


def test_wrapped_misp_error_without_status_keeps_watermark(monkeypatch):
    source = build_source(monkeypatch, [])
    source.misp.search = lambda **_: {"response": {"errors": "fixture-private-response-body"}}
    start = source.last_timestamp
    with pytest.raises(RuntimeError, match=r"^MISP attribute search failed$"):
        list(source.collect_with_origin())
    assert source.last_timestamp == start


@pytest.mark.parametrize("wrapped, org_key", [(False, "Orgc"), (True, "Org")])
def test_nested_event_with_attribute_event_id_selects_configured_feed(
    monkeypatch, wrapped, org_key,
):
    attribute = {
        **ATTRIBUTE,
        "event_id": "51",
        "Event": {"info": "Sample event", org_key: {"name": "Fixture org"}},
    }
    payload = {"Attribute": [attribute]}
    if wrapped:
        payload = {"response": payload}
    source = build_source(monkeypatch, [], origin={
        "sourceId": "misp:fixture",
        "class": "unlabeled",
        "feeds": {"51": {"name": "configured-feed", "class": "malicious"}},
    })
    source.misp.search = lambda **_: payload

    (_domain, origin), = list(source.collect_with_origin())
    assert origin["sourceId"] == "misp:fixture/configured-feed"
    assert origin["declaredClass"] == "malicious"
    assert origin["context"]["eventId"] == "51"
    assert origin["context"]["eventInfo"] == "Sample event"
    assert origin["context"]["eventOrg"] == "Fixture org"
    assert "id" not in attribute["Event"]


def test_sibling_event_id_still_takes_precedence_over_attribute_fallback(monkeypatch):
    attribute = {**ATTRIBUTE, "event_id": "51", "Event": {"id": "91"}}
    event = {**EVENT, "id": "83"}
    source = build_source(monkeypatch, [[{"Attribute": attribute, "Event": event}]],
                          origin={"sourceId": "misp:fixture", "feeds": {"83": "sibling-feed"}})

    (_domain, origin), = list(source.collect_with_origin())
    assert origin["sourceId"] == "misp:fixture/sibling-feed"
    assert origin["context"]["eventId"] == "83"
    assert origin["context"]["eventInfo"] == EVENT["info"]

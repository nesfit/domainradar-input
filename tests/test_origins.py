from feta_prefilter.origins import (
    event_feed,
    normalize_declared_class,
    normalize_origin,
    normalize_tags,
    normalize_threat_type,
    origin_key,
)


def test_declared_threat_type_is_a_lowercase_slug():
    assert normalize_threat_type("Phishing") == "phishing"
    assert normalize_threat_type("botnet_cnc") == "botnet_cnc"
    assert normalize_threat_type("malware:Remcos") == "malware:remcos"
    assert normalize_threat_type("not a type!") is None
    assert normalize_threat_type("") is None
    assert normalize_threat_type(None) is None


def test_declared_class_defaults_to_unlabeled():
    assert normalize_declared_class("Malicious") == "malicious"
    assert normalize_declared_class("benign") == "benign"
    assert normalize_declared_class("something") == "unlabeled"
    assert normalize_declared_class(None) == "unlabeled"


def test_attribute_tags_are_deduplicated_and_bounded():
    assert normalize_tags([{"name": "c2"}, {"name": "C2"}, "Remcos", "", None]) == [
        "c2",
        "Remcos",
    ]
    assert normalize_tags(None) == []
    assert len(normalize_tags([{"name": f"t{i}"} for i in range(100)])) == 50


def test_origin_without_a_source_id_is_dropped():
    assert normalize_origin(None) is None
    assert normalize_origin({"sourceType": "misp"}) is None
    assert normalize_origin({"sourceId": "  "}) is None


def test_origin_keeps_the_declaration_and_the_evidence():
    origin = normalize_origin(
        {
            "sourceType": "MISP",
            "sourceId": "misp:thinfra/phishtank",
            "sourceUrl": " https://misp.example ",
            "declaredClass": "malicious",
            "declaredThreatType": "phishing",
            "externalId": "abc",
            "context": {"eventId": 1, "tags": ["ClearFake", "c2"]},
            "unknownField": "dropped",
        }
    )
    assert origin is not None
    assert origin["sourceType"] == "misp"
    assert origin["sourceUrl"] == "https://misp.example"
    assert origin["externalId"] == "abc"
    assert origin["declaredClass"] == "malicious"
    assert origin["declaredThreatType"] == "phishing"
    assert origin["context"]["tags"] == ["ClearFake", "c2"]
    assert "unknownField" not in origin
    assert origin_key(origin) == ("misp:thinfra/phishtank", "abc")


def test_origin_accepts_a_source_level_declaration():
    origin = normalize_origin(
        {
            "sourceType": "elk",
            "sourceId": "elk:cesnet-dns",
            "class": "benign",
            "threatType": "spam",
        }
    )
    assert origin is not None
    assert origin["declaredClass"] == "benign"
    assert origin["declaredThreatType"] == "spam"


def test_origin_with_an_unknown_source_type_keeps_its_record():
    origin = normalize_origin({"sourceType": "carrier-pigeon", "sourceId": "x"})
    assert origin is not None
    assert origin["sourceType"] == "unknown"
    assert origin["declaredClass"] == "unlabeled"
    assert origin["context"] is None


def test_feed_from_the_declared_event_map():
    assert event_feed({"id": "3"}, {"3": "openphish"}) == "openphish"


def test_threatfox_daily_events_are_recognized_by_owner_and_title():
    event = {"id": "2009", "Orgc": {"name": "abuse.ch"}, "info": "ThreatFox IOCs for 2025-10-13"}
    assert event_feed(event, {}) == "threatfox"


def test_event_without_a_mapping_is_unknown():
    assert event_feed({"id": "42", "Orgc": {"name": "CESNET"}, "info": "x"}, {}) == "unknown"
    assert event_feed(None, {}) == "unknown"

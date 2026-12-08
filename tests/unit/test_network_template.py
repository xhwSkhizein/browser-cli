from __future__ import annotations

import json

import pytest

from browser_cli.errors import InvalidInputError, OperationFailedError
from browser_cli.network import NetworkRecordStore
from browser_cli.network_template import TemplateSelection


def test_request_templates_save_only_selected_literals_and_typed_placeholders():
    spec = TemplateSelection.from_dict(
        {
            "query": {"format": "keep", "access_token": {"parameter": "token"}},
            "body": {
                "/operation": "keep",
                "/params/0/limit": {"parameter": "limit"},
                "/params/0/note": {"parameter": "note"},
            },
        }
    )
    record = {
        "method": "POST",
        "url": "https://fixture.test/query?format=json&access_token=private-token&unused=private-query",
        "request_post_data": json.dumps(
            {
                "operation": "search",
                "params": [{"limit": 10, "note": None, "password": "private-password"}],
            }
        ),
        "request_headers": {"Cookie": "private-cookie", "Authorization": "private-header"},
        "body": {"text": "private-response"},
    }
    template = spec.build(record)
    assert template == {
        "version": 1,
        "method": "POST",
        "origin": "https://fixture.test",
        "path": "/query",
        "query": {"format": {"value": "json"}, "access_token": {"parameter": "token"}},
        "parameters": {"token": "string", "limit": "number", "note": "null"},
        "content_type": "application/json",
        "body_fields": {
            "/operation": {"value": "search"},
            "/params/0/limit": {"parameter": "limit"},
            "/params/0/note": {"parameter": "note"},
        },
    }
    assert "private-" not in json.dumps(template)


@pytest.mark.parametrize(
    "spec",
    [
        {"query": {"access_token": "keep"}},
        {"body": {"/params": "keep"}},
        {"body": {"/missing": "keep"}},
        {"body": {"/params": "keep", "/params/0": {"parameter": "part"}}},
    ],
)
def test_request_template_validation_rejects_unsafe_or_ambiguous_selections(spec):
    record = {
        "method": "POST",
        "url": "https://fixture.test/query?access_token=private-token",
        "request_post_data": '{"params":[{"password":"private-password"}]}',
    }
    with pytest.raises(InvalidInputError) as error:
        TemplateSelection.from_dict(spec).build(record)
    assert "private-" not in str(error.value)


def test_template_rejects_url_credentials_and_keeps_requested_get_queries():
    selection = TemplateSelection.from_dict({"query": {"name": {"parameter": "name"}}})
    with pytest.raises(OperationFailedError, match="unsupported"):
        selection.build({"method": "GET", "url": "https://name:password@fixture.test/query?name=n"})
    result = selection.build(
        {"method": "GET", "url": "https://fixture.test/query?X-Amz-Signature=secret&name=A&name=B"}
    )
    assert result["query"] == {"name": {"parameter": "name"}}
    assert result["parameters"] == {"name": "array"}
    assert "body_fields" not in result


def test_request_lookup_survives_capture_clear_until_the_record_ages_out():
    from browser_cli.network import NetworkRecordFilter

    store = NetworkRecordStore(recent_limit=1, capture_limit=1)
    store.start_capture()
    store.add_record(
        {"request_id": "prior", "url": "https://fixture.test", "method": "POST", "body": "secret"}
    )
    store.get_captured_records(record_filter=NetworkRecordFilter(), clear=True)
    assert store.find_request("prior") == {
        "url": "https://fixture.test",
        "method": "POST",
        "request_post_data": None,
    }
    store.add_record({"request_id": "next"})
    assert store.find_request("prior") is None

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from API_RAG_NEW import collection_service as service


@pytest.mark.parametrize(
    ("documents", "expected"),
    [
        ([None, "current", None, None], ["legacy", "current", "", ""]),
        (None, ["legacy", "older", "", ""]),
    ],
)
def test_legacy_chunks_keep_their_record_positions(monkeypatch, documents, expected):
    ids = ["a", "b", "c", "d"]
    metadata = [{"chunk": "legacy"}, {"chunk": "older"}, None, {"chunk": None}]
    collection = Mock()
    collection.name = "records"
    collection.metadata = {}
    collection.get.return_value = {
        "ids": ids, "metadatas": metadata, "documents": documents
    }
    collection.count.return_value = 14
    runtime = SimpleNamespace(provider=service.LOCAL_EMBEDDING_PROVIDER)
    monkeypatch.setattr(service, "_runtime_for_provider", lambda provider: runtime)
    monkeypatch.setattr(service, "_get_collection_or_404", lambda *_: collection)
    monkeypatch.setattr(service, "_validate_collection_embedding_metadata", lambda *_: None)

    page = service.get_collection_records("records", limit=4, offset=10)

    assert page.count == 14 and page.offset == 10
    assert page.ids == ids
    assert page.metadatas == metadata
    assert page.documents == expected

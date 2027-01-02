import logging
from unittest.mock import MagicMock, patch

import pytest

from services.silo_service import SiloService


@pytest.fixture
def vector_store():
    store = MagicMock()
    store.update_documents_metadata.return_value = 4
    with patch("services.silo_service._get_vector_store", return_value=store):
        yield store


@pytest.fixture
def cache_invalidate():
    with patch("services.metadata_values_cache_service.MetadataValuesCacheService.invalidate") as invalidate:
        yield invalidate


def _patch_silo(exists=True, silo=None):
    return (
        patch("services.silo_service.SiloService.check_silo_collection_exists", return_value=exists),
        patch("services.silo_service.SiloRepository.get_by_id", return_value=silo),
    )


class TestUpdateDocsMetadata:
    def test_updates_the_collection_and_invalidates_the_values_cache(self, vector_store, cache_invalidate):
        exists, get_by_id = _patch_silo(silo=MagicMock())
        with exists, get_by_id:
            updated = SiloService.update_docs_metadata(
                silo_id=7, filter_metadata={"empresa": "OLD"}, metadata_updates={"empresa": "NEW"},
                db=MagicMock(), replace=True,
            )

        assert updated == 4
        vector_store.update_documents_metadata.assert_called_once_with(
            "silo_7", filter_metadata={"empresa": "OLD"}, metadata_updates={"empresa": "NEW"}, replace=True,
        )
        cache_invalidate.assert_called_once_with(7)

    def test_missing_collection_updates_nothing(self, vector_store, cache_invalidate):
        exists, get_by_id = _patch_silo(exists=False, silo=MagicMock())
        with exists, get_by_id:
            updated = SiloService.update_docs_metadata(
                silo_id=7, filter_metadata={"a": 1}, metadata_updates={"a": 2}, db=MagicMock(),
            )

        assert updated == 0
        vector_store.update_documents_metadata.assert_not_called()
        cache_invalidate.assert_not_called()

    def test_missing_silo_updates_nothing(self, vector_store, cache_invalidate):
        exists, get_by_id = _patch_silo(silo=None)
        with exists, get_by_id:
            updated = SiloService.update_docs_metadata(
                silo_id=7, filter_metadata={"a": 1}, metadata_updates={"a": 2}, db=MagicMock(),
            )

        assert updated == 0
        vector_store.update_documents_metadata.assert_not_called()

    def test_cache_invalidation_failure_does_not_fail_the_update(self, vector_store, cache_invalidate):
        cache_invalidate.side_effect = RuntimeError("cache down")
        exists, get_by_id = _patch_silo(silo=MagicMock())
        with exists, get_by_id:
            updated = SiloService.update_docs_metadata(
                silo_id=7, filter_metadata={"a": 1}, metadata_updates={"a": 2}, db=MagicMock(),
            )

        assert updated == 4


class TestGetMetadataFieldValuesValidation:
    @pytest.mark.parametrize("field", ["", "empresa; DROP TABLE", "a b", "x'y"])
    def test_rejects_unsafe_field_names_before_touching_the_store(self, field):
        db = MagicMock()
        with patch("services.silo_service.SiloRepository.get_by_id") as get_by_id:
            with pytest.raises(ValueError, match="Invalid metadata field name"):
                SiloService.get_metadata_field_values(silo_id=7, field=field, db=db)

        get_by_id.assert_not_called()


class TestFilterValuesAreNotLogged:
    FILTER = {"empresa": {"$eq": "secret-value"}, "year": {"$gt": 1987, "$ne": 1999}, "plain": "secret-too"}
    SHAPE = "'empresa' $eq, 'year' $gt,$ne, 'plain' $eq"

    @pytest.fixture
    def logs(self, caplog, monkeypatch):
        from services import silo_service

        monkeypatch.setattr(silo_service.logger, "propagate", True)
        with caplog.at_level(logging.DEBUG, logger=silo_service.logger.name):
            yield caplog

    def _assert_shape_only(self, logs):
        assert self.SHAPE in logs.text
        assert not any(value in logs.text for value in ("secret", "1987", "1999"))

    def test_updating_by_metadata(self, vector_store, cache_invalidate, logs):
        exists, get_by_id = _patch_silo(silo=MagicMock())
        with exists, get_by_id:
            SiloService.update_docs_metadata(
                silo_id=7, filter_metadata=self.FILTER, metadata_updates={"empresa": "NEW"}, db=MagicMock(),
            )

        self._assert_shape_only(logs)

    def test_deleting_by_metadata(self, vector_store, cache_invalidate, logs):
        vector_store.count_documents.return_value = 2
        _, get_by_id = _patch_silo(silo=MagicMock())
        with patch("services.silo_service.SiloService._has_collection", return_value=True), get_by_id:
            assert SiloService.delete_docs_by_metadata(7, self.FILTER, db=MagicMock()) == 2

        self._assert_shape_only(logs)

    def test_getting_a_retriever(self, vector_store, logs):
        with patch("services.silo_service.SessionLocal"), \
             patch("services.silo_service.SiloService.get_silo", return_value=MagicMock()), \
             patch("services.silo_service._ensure_embedding_active"):
            SiloService.get_silo_retriever(7, {"k": 5, "filter": self.FILTER})

        self._assert_shape_only(logs)

"""CreateUpdateAgentSchema allows conversational agents without media embeddings."""

from schemas.agent_schemas import CreateUpdateAgentSchema


def test_conversational_agent_without_embedding_service_is_valid():
    schema = CreateUpdateAgentSchema(name="a", has_memory=True)
    assert schema.media_embedding_service_id is None


def test_conversational_agent_with_embedding_service_is_valid():
    schema = CreateUpdateAgentSchema(name="a", has_memory=True, media_embedding_service_id=3)
    assert schema.media_embedding_service_id == 3


def test_non_conversational_agent_without_embedding_service_is_valid():
    assert CreateUpdateAgentSchema(name="a", has_memory=False).media_embedding_service_id is None


def test_ocr_agent_without_embedding_service_is_valid():
    assert CreateUpdateAgentSchema(name="a", type="ocr_agent", has_memory=True).media_embedding_service_id is None

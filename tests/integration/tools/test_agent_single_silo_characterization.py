"""AC-14: what an agent with ONE silo offers the model and sends to the store.

Recorded before the agent could search several silos; none of these values may change.
"""

import pytest
from models.folder import Folder
from models.repository import Repository
from models.resource import Resource

from tests.integration.tools._agent_silo_support import (
    build,
    document,
    make_agent,
    make_silo,
    runtime,
    search,
)

pytestmark = pytest.mark.integration

FIXED = [{"field": "region", "op": "$eq", "value": "eu"}]
RAG = dict(rag_k=7, rag_search_type="similarity_score_threshold", rag_score_threshold=0.4,
           rag_fixed_filters=FIXED, rag_max_retrieval_calls=3)
TUNING = {"k": 7, "search_type": "similarity_score_threshold", "score_threshold": 0.4}

SEARCH_DESCRIPTION = (
    "Search for relevant documents in the document repository. Use this tool to find specific files, passages, "
    "or structured data.\n\n"
    "Filterable metadata fields:\n"
    "- region (str): the region. Example values: eu, us.\n"
    "- year (int): the year. Example values: 2023.\n\n"
    "When to filter: apply a metadata filter only when the user's question explicitly mentions a value for that "
    "field. If a filtered search returns zero results, retry without filters and show the available field values "
    "to help the user refine their query."
)
POLICY = "Only use this filter if the user's question explicitly mentions it; never invent a value."
SEARCH_ARGS = {
    "query": {
        "description": "Semantic search query over the document content. Express what you are looking for in "
                       "natural language; the system will retrieve the most relevant passages.",
        "title": "Query", "type": "string",
    },
    "region": {
        "anyOf": [{"enum": ["eu", "us"], "type": "string"}, {"type": "null"}], "default": None,
        "description": f"the region Type: str. {POLICY}", "title": "Region",
    },
    "year": {
        "anyOf": [{"type": "integer"}, {"type": "null"}], "default": None,
        "description": f"the year Type: int. Example values: 2023. {POLICY}", "title": "Year",
    },
}
FILE_DESCRIPTION = (
    "Fetch a whole file from the document repository behind your knowledge base and return its text. Use it when "
    "you need an entire document rather than search passages, e.g. a template to fill in. Identify the file by "
    "the `ref` or `name` in the search results' metadata, or by its name. By default the copy is for you only "
    "(input/<name>, also available to the code interpreter); use destination='output' only when the user should "
    "be able to download the file itself."
)


@pytest.fixture
def one_silo(db, fake_app):
    silo = make_silo(db, fake_app, "Manuals", {"region": "str", "year": "int"})
    agent = make_agent(db, fake_app, "Solo", silo, is_tool=True, exposed_chat_filters=["year"], **RAG)
    boss = make_agent(db, fake_app, "Boss", tools=[agent], exposed_chat_filters=["year"])
    return silo.silo_id, agent.agent_id, boss.agent_id


async def test_names_descriptions_and_arguments(db, one_silo, tmp_path):
    silo_id, agent_id, _ = one_silo
    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id, working_dir=str(tmp_path))

    assert [t.name for t in tools] == [
        "download_url_to_workspace", f"search_manuals_{silo_id}", "get_repository_file",
    ]
    _, search_tool, file_tool = tools
    assert search_tool.description == SEARCH_DESCRIPTION
    assert search_tool.args_schema.model_json_schema()["properties"] == SEARCH_ARGS
    assert search_tool.response_format == "content_and_artifact"
    assert file_tool.description == FILE_DESCRIPTION
    assert list(file_tool.args_schema.model_json_schema()["properties"]) == ["file", "destination"]


async def test_search_parameters_filters_and_output(db, one_silo):
    silo_id, agent_id, _ = one_silo
    with runtime(db) as rt:
        rt.store.docs[silo_id] = [document("chunk", name="a.pdf", region="eu")]
        (tools,) = await build(db, rt, agent_id)
        (tool,) = tools
        plain = await search(tool)
        await search(tool, year=2023)
        await search(tool, region="us")
        refused = await search(tool)

    assert rt.store.calls == [
        (silo_id, {**TUNING, "filter": {"region": {"$eq": "eu"}}}),
        (silo_id, {**TUNING, "filter": {"region": {"$eq": "eu"}, "year": {"$eq": 2023}}}),
        (silo_id, {**TUNING, "filter": {"region": {"$eq": "eu"}}}),  # the fixed filter wins
    ]
    assert plain == (
        "1 results with filter {'region': {'$eq': 'eu'}}\n\n"
        'Content: chunk\nMetadata: {"name": "a.pdf", "region": "eu"}',
        rt.store.docs[silo_id],
    )
    assert refused == (
        "Search limit reached — answer with the information you already have or state what is missing.", [],
    )


async def test_chat_filter_of_the_request(db, one_silo):
    silo_id, agent_id, _ = one_silo
    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id, search_params={"filter": {"year": 2023}, "k": 2})
        await search(tools[0])

    assert rt.store.calls == [
        (silo_id, {**TUNING, "k": 2, "filter": {"region": {"$eq": "eu"}, "year": {"$eq": 2023}}}),
    ]


async def test_as_a_tool_of_another_agent(db, one_silo):
    silo_id, _, boss_id = one_silo
    with runtime(db) as rt:
        sub_tools, boss_tools = await build(db, rt, boss_id, search_params={"filter": {"year": 2023}})
        assert [t.name for t in boss_tools] == ["Solo"]
        assert [t.name for t in sub_tools] == ["fetch_file_in_base64", f"search_manuals_{silo_id}"]
        assert sub_tools[1].description == SEARCH_DESCRIPTION
        await search(sub_tools[1])

    assert rt.store.calls == [(silo_id, {**TUNING, "filter": {"region": {"$eq": "eu"}, "year": {"$eq": 2023}}})]


async def test_file_tool_output(db, one_silo, tmp_path, monkeypatch):
    silo_id, agent_id, _ = one_silo
    repository = db.query(Repository).filter(Repository.silo_id == silo_id).one()
    repository_id = repository.repository_id
    base = tmp_path / "repos"
    for folder_name in ("a", "b"):
        folder = Folder(name=folder_name, repository_id=repository_id)
        db.add(folder)
        db.flush()
        db.add(Resource(name="dup.txt", uri="dup.txt", repository_id=repository_id, folder_id=folder.folder_id))
        (base / str(repository_id) / folder_name).mkdir(parents=True)
        (base / str(repository_id) / folder_name / "dup.txt").write_text(folder_name, encoding="utf-8")
    monkeypatch.setattr("services.repository_service.REPO_BASE_FOLDER", str(base))
    work = tmp_path / "work"
    work.mkdir()

    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id, working_dir=str(work))
        file_tool = tools[-1]
        fetched = file_tool.invoke({"file": f"{repository_id}/a/dup.txt"})
        ambiguous = file_tool.invoke({"file": "dup.txt"})
        unknown = file_tool.invoke({"file": "nope.pdf"})

    assert fetched == (
        "Repository file 'a/dup.txt'. Copied to input/dup.txt (working copy, not shown to the user).\n\n"
        "--- Content of dup.txt ---\na\n--- End of dup.txt ---"
    )
    assert ambiguous == (
        "[Error] 'dup.txt' matches several files; ask again with the full path. Candidates: a/dup.txt, b/dup.txt"
    )
    assert unknown == "[Error] No file 'nope.pdf' in the repository. Available files: a/dup.txt, b/dup.txt"

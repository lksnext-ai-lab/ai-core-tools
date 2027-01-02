# Silos, Repositories, Domains, and RAG

## What is a Silo?

A **Silo** is a knowledge base. It stores documents and web content as vector embeddings so that agents can search it semantically — finding relevant information even when the user's question doesn't match exact keywords.

When an agent has a linked Silo, it automatically retrieves relevant content from the Silo before answering. This technique is called **RAG** (Retrieval-Augmented Generation).

## Creating a Silo

1. Open your App and go to **Silos**.
2. Click **New Silo**.
3. Give it a name (e.g. "Product Documentation").
4. Select an **Embedding Service** — this determines how documents are vectorized.
5. Save.

The Silo is now empty. You need to populate it with content via Repositories or Domains.

## Repositories — Uploading Files

A **Repository** is a collection of uploaded files inside a Silo.

**To add a Repository:**
1. Open a Silo and click **New Repository**.
2. Give it a name.
3. Upload documents (PDF, Word, TXT, Markdown). Video and audio are added as media, and YouTube links work too.

Uploaded files are automatically processed and indexed into the Silo's vector store. Large documents are chunked automatically.

**Supported file types:**

| Type | Processing |
|------|-----------|
| PDF, DOCX, TXT, MD | Text extraction |
| Video and audio (MP4, MP3, WAV and others) | Transcription |

**Files and folders**

- Uploading a file with a name that is already there does **not** replace it. You get a copy, for example `report-2.pdf`, and a notice with the new name.
- You can rename, move and delete folders. Their files go with them.
- You cannot move a video or audio file, or rename or move its folder, while it is being processed. Wait, or delete it.
- Deleting removes the content from the search too. If it fails, what could not be deleted stays in the list. Try again later.
- A failed folder deletion may have deleted part of the folder.
- If you see that the repository is busy, or that there are too many uploads or deletions, wait a moment and try again.
- Downloading a file always saves it to your computer; it is not opened in the browser.

**Files saved by agents**

Agents can add files to a repository if an editor [allows it](kb-agents.md#saving-files-to-a-repository). They appear in the `agent-output` folder. The list shows a status when a document is not searchable:

| Status | Meaning | What to do |
|--------|---------|------------|
| **Not indexed** | This file type is stored but cannot be searched | Nothing. It cannot be re-indexed |
| **Indexing pending** | Indexing has not finished | Reload after a few minutes. If it does not change, for example after a server restart, re-index the file |
| **Indexing failed** | Indexing gave an error | Read the message, fix the cause and re-index |

## Domains — Web Crawling

A **Domain** is a web source whose pages are crawled and indexed into a Silo.

**To add a Domain:**
1. Open a Silo and click **New Domain**.
2. Enter the base URL (e.g. `https://docs.yourcompany.com`).
3. Configure the crawl depth and any URL filters.
4. Start the crawl.

Pages discovered during the crawl are vectorized and stored in the Silo. You can re-crawl a Domain to pick up updated content.

## Linking Silos to an Agent

Open the agent's **Knowledge** tab, add one or more Silos and save. The agent will search them when answering questions. See [Agents](kb-agents.md#linking-a-knowledge-base-rag) for the settings.

## RAG in Practice

When a user sends a message to an agent with a linked Silo:

1. The platform searches the Silo for document chunks semantically similar to the user's message.
2. The relevant chunks are injected into the agent's context alongside the user's message.
3. The agent uses that context to give a grounded, accurate answer.

The agent can tell the user which document a piece of information came from if the system prompt instructs it to do so.

## Tips

- **Keep documents clean**: Remove headers/footers, page numbers, and boilerplate before uploading for better retrieval quality.
- **Chunk size matters**: Very long documents may need to be split manually if retrieval quality is poor.
- **Re-index after updates**: If you update a document, delete the old version and then upload the new one. Uploading alone keeps both.
- **Test retrieval**: Use the agent's Playground to ask questions and check whether it retrieves the right content.

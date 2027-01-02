# Changelog

All notable changes to the Mattin AI project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

**Before you upgrade:** this release changes the agent API (`silo_id` is now `silo_ids`) and the database. Read [Agents can have several silos](#agents-can-have-several-silos-silo_id-is-now-silo_ids) and [Upgrading and rolling back the database](#upgrading-and-rolling-back-the-database).

### Breaking Changes

#### Agents can have several silos: `silo_id` is now `silo_ids`

This affects the agent endpoints of the public and internal API. The silo, repository and App Chat endpoints keep their own `silo_id`.

Old request:

```http
PUT /public/v1/app/1/agents/10
X-API-KEY: <key>

{ "name": "Support bot", "service_id": 1, "silo_id": 2 }
```

New request:

```http
PUT /public/v1/app/1/agents/10
X-API-KEY: <key>

{ "name": "Support bot", "service_id": 1, "silo_ids": [2, 5] }
```

Response of `GET` and of create and update (other fields not shown):

```jsonc
// before
{ "agent": { "agent_id": 10, "name": "Support bot", "silo_id": 2 } }
// now
{ "agent": { "agent_id": 10, "name": "Support bot", "silo_ids": [2, 5] } }
```

| `silo_ids` in a create or update | Result |
|----------------------------------|--------|
| `[2, 5]` | Exactly these silos, in this order |
| `[]` | Detaches all silos |
| Omitted | Silos do not change (a new agent gets none) |
| `null`, or a repeated id | `422` |

- **Leaving the field out no longer detaches the silo**: before, an update without `silo_id`, or with `silo_id: null`, removed it. To detach all silos now, send `"silo_ids": []`.
- **Sending `silo_id` fails**: any create or update with the key `silo_id`, even `null` or next to `silo_ids`, answers `422` (`silo_id is no longer accepted: use silo_ids (a list of silo ids)`). OCR agents answer `OCR agents have no silos: remove silo_id`.
- **Reading `silo_id` does not fail**: agent responses no longer have it. A client that only reads it gets no error, just a missing value, so search your integrations for `silo_id`.
- **A public update still resets other omitted fields**, as before: `name` is required, and `description`, `system_prompt`, `service_id`, `output_parser_id`, `temperature`, `is_tool` and `has_memory` go back to empty or their default if you leave them out. Send the whole agent.
- **Internal API**: the agent detail returns `silo_ids` and `attached_silos` and no longer returns `silo` or `silo_id`; the agent list returns `silo_ids`; `available-chat-filter-fields` takes a repeated `silo_ids` parameter instead of `silo_id`. The import preview returns `silos[]` and no longer returns `silo`, `silo_embedding_service` or `silo_output_parser`. Details: [Internal API](docs/api/internal-api.md#agents).

#### Fixed filters are applied completely or not at all

**Review agents that have fixed filters after the upgrade.** Before, a condition that could not be applied was ignored. Now the agent's search in that silo returns no documents, and the backend logs a `WARNING` with the agent, silo and field names.

- A filter cannot be applied to a silo when: the silo does not declare the field; a range operator (`$gt`, `$gte`, `$lt`, `$lte`) has neither a number nor an ISO 8601 date on a field that can take it; a number with decimals is used on an `int` field; or there are two different values for one field and operator.
- Saving such a filter, or attaching a silo that cannot apply a stored one, is now rejected and names the silo and the field.
- Filters on boolean fields must now be written as `true` or `false`.
- The values offered for chat filters now respect the fixed filters.
- The internal API keeps the stored filters when `rag_fixed_filters` is omitted (before, that cleared them). Changing them on an existing agent needs `silo_ids` in the same request (`409` otherwise).

#### Metadata filters mean the same in PGVector and Qdrant

- `$ne` never matches documents without the field, nor lists that contain the value. This applies to search, count, and update and delete by metadata.
- Date ranges now work in the public update and delete by metadata on PGVector. Before, they answered an error; now they change or remove documents.

#### Upgrading and rolling back the database

The migrations `agsilo001` and `agsilo002` move each agent's silo to the new table `agent_silos` and drop the column `Agent.silo_id`. `agsilo003` then adds the column `agent_silos.can_save_files`, off for every row, so nobody gets write access by upgrading. The backend runs them when it starts.

**To upgrade:**

1. **Back up the database** (use your `DATABASE_USER` and `DATABASE_NAME`):

   ```bash
   docker compose exec -T postgres pg_dump -U mattin -d mattin_ai -Fc > backup.dump
   ```

2. If you have your own views or reports that use `Agent.silo_id`, change them to use `agent_silos` first.
3. **Stop every backend process, then start the new version.** Do not do a rolling update: the old code fails once the column is gone.
   - Docker Compose: set `IMAGE_TAG` in `.env` to the new version, then `docker compose pull backend frontend && docker compose stop backend && docker compose up -d`. If you build from source, use `docker compose build backend frontend` instead of `pull`.
   - Kubernetes: scale the backend to 0, change the image, start one replica, wait until it is ready, then scale up. See the [Deployment Guide](docs/guides/deployment.md#backend-deployment).

**If the migration stops:**

- **Lock timeout** (`canceling statement due to lock timeout`): close the other sessions that use the database and start again, or raise `ALEMBIC_LOCK_TIMEOUT` (default `5s`, for example `60s`).
- **It lists agents** whose `silo_id` is not one of their attached silos (only possible if the database already ran a development build): nothing was changed by this step. Open `psql`:

  ```bash
  docker compose exec postgres psql -U mattin -d mattin_ai   # use your DATABASE_USER and DATABASE_NAME
  ```

  For each listed agent run **one** of these, then start the backend again:

  ```sql
  -- Keep only the silos already attached
  UPDATE "Agent" SET silo_id = NULL WHERE agent_id = <agent_id>;

  -- Or attach silo_id too. The agent can then also get that silo's repository files.
  INSERT INTO agent_silos (agent_id, silo_id, position)
  SELECT <agent_id>, <silo_id>, max(position) + 1 FROM agent_silos WHERE agent_id = <agent_id>;
  ```

- If you apply a script made with `alembic ... --sql`, run it with `psql -v ON_ERROR_STOP=1`.

**To roll back:** the old image does not start on the new database, so downgrade the database **with the new image** first.

1. Back up the database, and export the attachments:

   ```bash
   docker compose exec -T postgres psql -U mattin -d mattin_ai \
     -c '\copy agent_silos TO STDOUT CSV HEADER' > agent_silos.csv
   ```

2. Stop the backend: `docker compose stop backend`.
3. With the new image still configured, run **both** commands, in this order, and keep the output:

   ```bash
   docker compose run --rm --no-deps -T -w / backend alembic downgrade siloidx001 2>&1 | tee downgrade.log
   docker compose run --rm --no-deps -T -w / backend alembic downgrade collabuni001@-1 2>&1 | tee -a downgrade.log
   ```

   Both are needed to reach the database of v0.6.1: after the first one alone, one later migration is still applied and v0.6.1 does not start. The downgrade prints the attachments it cannot keep.

4. Check that the output ends without errors. Only then set the old image (`IMAGE_TAG=0.6.1`, without `v`) and run `docker compose up -d`.

On Kubernetes: scale the backend to 0, run the same `alembic downgrade` commands from `/` in a one-off pod with the **new** image and the backend's environment variables, then deploy the old image.

This rollback loses every silo after the first, the "get files" and "save files" settings, **all API keys** (they are deactivated and must be issued again), the A2A client connections and the admin action log. **Blocked Apps become usable again**, because v0.6.1 cannot block Apps: write down which ones are blocked before you start.

If you come from a development build made just before this change, run `alembic downgrade apikeyhash002` instead of both. You then lose only the silos after the first and the "get files" and "save files" settings.

**Files that agents saved without indexing** have the status `not_indexed`. An older image does not know that status: if you re-index such a file there, its status changes for good. Do not re-index those files after a rollback. The `agsilo003` downgrade prints the agents and silos that had "save files" on.

#### Database connections when agents save files

Files that agents save are indexed by background threads, on top of the uploads that people and API clients make. Both use the database pool. The estimated worst case with the default settings is 28 connections per backend process, out of a pool of 30 (`DB_POOL_SIZE` 20 + `DB_MAX_OVERFLOW` 10). **This has not been measured.** If you enable saving for busy agents, watch the pool, and raise `DB_MAX_OVERFLOW` or lower `REPOSITORY_UPLOAD_MAX_CONCURRENCY` if needed.

#### Files left as "Indexing has not finished"

A file saved by an agent shows this message until it is indexed. Files still waiting when the backend restarts keep it for good. An editor must open the repository and re-index each of them.

#### Repository and silo content

- **Uploading a name again no longer replaces the file**: a document whose name is already used in that folder is stored as a copy (`report-2.pdf`, `report-3.pdf`, ...), and both stay searchable. Very long names are shortened. API clients that upload a name again to replace a file must delete the old document first, and must read the stored name from `created_resources[].uri` (new: `original_filename` is the name that was sent). Moving a document onto a used name adds a suffix too.
- **Deletions fail while the vector store is down**: deleting a document, media item, folder or repository now answers `500` and keeps what could not be removed from search. Before, it reported success and the content could still be found. Repeat the deletion when the store is back. Deleting an app that has repositories, or a user together with such an app, answers `500` too; part of the app, such as its agents, may already be deleted, and repeating the deletion finishes it. Deleting a conversation still removes its files. Silos, conversations, domains and SharePoint sources work as before: their deletion can leave content in the store.
- **Deleting silo content fails while the vector store is down**: deleting silo documents by id, by metadata, or all of them now answers an error (`400` in the public API, `500` in the internal one). Before, it could answer `200` while the content could still be found.
- **Deleting or updating silo documents by metadata refuses incomplete filters**: an unknown operator, an empty condition (also inside a native Qdrant filter), an empty `$in` or an operator with `null` or a list as its value answers `400`. Before, that condition was ignored, so more documents than requested could be deleted or changed. Supported operators: `$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`. Deleting by metadata also works now in a silo that has lost its embedding service.
- **One reindex per document at a time**: reindexing a document that is already being reindexed answers `409`. Before, two at once could leave the document without searchable content.
- **New error answers** on repository operations:

| Answer | When | What a client should do |
|--------|------|-------------------------|
| `503` with `Retry-After` | No free slot for a document upload, or for a document, media or folder deletion (also public silo media deletion) | Wait the `Retry-After` seconds and send the request again |
| `409` repository busy | Another file operation holds the repository: document upload, move and delete; media move, delete and YouTube add; folder create, rename, move and delete; repository, app and user deletion; conversation delete and reset. A media file upload lists the file in `failed_files` instead | Retry after a few seconds |
| `409` name in use | The folder name is already used there (create, rename, move), or the target directory exists on disk (rename, move) | Use another name or destination |
| `409` media processing | Moving a video or audio item, or renaming or moving its folder, before processing ends. An item whose processing was cut off, for example by a restart, blocks this for up to 12 hours | Retry when it has finished, or delete the item |
| `409` folder being deleted | Moving a folder, document or media item out of a folder that is being deleted | Retry when the deletion has ended. If the backend was killed, this lasts up to 10 minutes |
| `409` folder deletion stopped | Files were added meanwhile, or one item took about 10 minutes or more | Repeat the deletion. What was already deleted stays deleted |
| `409` folder inside another | Another folder keeps its files inside this one (names with `/` from older versions) | Rename that folder first, or delete it if it is empty |
| `500` deletion failed | The content could not be removed, for example because the vector store is down | Repeat the deletion later |
| `400` name too long | The folder name is longer than 255 bytes (create, rename), or a rename or move would make the path of a video or audio file too long | Use shorter folder names |

  After a `409` or `500` on a deletion, an item can still be listed but no longer be searchable. Repeat the deletion.

- **Not repaired by this upgrade**:
  - Files replaced, lost or misplaced by earlier versions are not recovered. Their entries can still be deleted, moved and renamed.
  - Videos and audio of folders deleted by earlier versions are not removed from search or disk. They no longer appear in the interface, so the only way to remove them is to delete the whole repository. If it shares its silo, delete the silo too.
  - Folders renamed with an earlier version still have the old directory name on disk, so their documents cannot be downloaded. Renaming the folder back in the interface answers `409`. Fix it by hand, see below.

**Repairing a folder renamed with an earlier version.** Back up `REPO_BASE_FOLDER` first. Do it right after upgrading, before anyone renames, moves or deletes folders or files in that repository. The directory is `REPO_BASE_FOLDER/<repository_id>/<parent folders>/`.

First check in the interface whether another folder now has the old name. If so, both folders share the old directory: use step 2, and move only the files that the interface lists in the renamed folder and its subfolders. Leave the rest. A file listed in both folders belongs to the folder that now has the old name: leave it there, and upload the other one again.

1. If no other folder has the old name, every file in the old directory is listed in the renamed folder or its subfolders, the old directory and its subdirectories contain no video or audio files, and there is no directory with the new name: rename the old directory to the new name.
2. Otherwise, create the directory with the new name if it is missing and move only the documents (`.pdf`, `.docx`, `.txt`, `.md`, in upper or lower case) into it, keeping the subfolders. Do not overwrite existing files (`mv -n`); a file that stays behind because its name is taken must be uploaded again under another name. Leave video and audio files where they are: their location is saved in the database.

Search results show the old folder name until the folder is renamed again in the interface.

### Added

- **Agents can save files to a repository** (`save_file_to_repository`): an editor can allow it for each attached silo that belongs to a repository ("Save files to the repository", off by default). The agent can then save a file the user uploaded or the agent generated into `agent-output/<agent id>-<agent name>/`. It never replaces a file. **Anyone who can use the agent can then add files to that repository**, including marketplace users, API clients and external channels. Read [the risks](docs/guides/chat-bot/kb-agents.md#saving-files-to-a-repository) before you turn it on.
  - Code scripts (`.py`, `.php`, `.rb` and similar) are allowed. Somebody could download a harmful one from the repository and run it.
  - Executables, installers, disk images, shell and Windows scripts, documents with macros, HTML, SVG, XML, JavaScript and files without an extension are refused.
- **"Not indexed" documents**: a file saved by an agent whose type cannot be indexed (for example `.xlsx`, `.csv`, `.png`, `.mp4`) is stored with the status `not_indexed`. It can be downloaded, moved and deleted, but not searched or re-indexed. Uploads by people and API clients accept the same types as before.
- **The repository page shows the indexing status** of documents: not indexed, pending or failed.
- **Several silos per agent**: an agent searches each attached silo with its own search tool. The search limit per turn (`rag_max_retrieval_calls`) is shared by all of them. "Get files from the repository" can be turned on or off per silo (on by default, also for existing agents).
- **Knowledge tab** in the agent form: silos and their order, search settings, fixed filters and chat filters.
- **Import and export of several silos**, with a way to choose a silo for each one the App does not have. See [App Export and Import](docs/guides/app-export-import.md#agent-export-and-import).
- **Limits for concurrent document uploads and for deletions**, per backend process: `REPOSITORY_UPLOAD_MAX_CONCURRENCY` (4), `REPOSITORY_UPLOAD_MAX_CONCURRENCY_PER_APP` (2), `REPOSITORY_UPLOAD_MAX_WAITING` (32), `REPOSITORY_UPLOAD_WAIT_SECONDS` (30, also used by deletions) and `REPOSITORY_DELETE_MAX_CONCURRENCY` (4).

### Changed

- **Metadata filters compare values, not JSON types**: public `$eq` and `$in` now also match elements of list fields in PGVector, and the same value stored with another JSON type (`5`, `5.0` and `"5"`; `true` and `"true"`). This applies to searching, counting and deleting by metadata, so a request can select more documents than before. It also applies to updating by metadata and listing field values. On Qdrant, an empty `$in` matches nothing, and long lists may not find whole numbers stored as decimals.
- **`get_repository_file` covers every attached repository** that has "get files" on. Fixed filters limit searches, not which files can be fetched.
- **Imports of agents carry on after a silo fails**: silos that cannot be found or created are reported and the others are attached. An override import keeps the agent's fixed filters and attaches no silo if they cannot be applied to all the silos of the file. A full App import with errors keeps the App and what was imported.
- **`langchain-postgres` is pinned to `0.0.17`**.
- **Repository downloads are always attachments**: the internal and public download endpoints answer `Content-Type: application/octet-stream`, `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`. Before, the public API guessed the content type from the file. API clients that rely on that type must use the file name.
- **Some agent names are reserved**: an agent cannot be created as, or renamed to, the name of a platform tool (such as `save_file_to_repository`, `get_repository_file`, `download_url_to_workspace`, `Read`, `Write` or `Bash`) or a name ending in `_repl`. Existing agents keep their name. An import renames such an agent and warns; importing the same file again, also with override, creates another copy.
- **`download_url_to_workspace` never replaces a file**: a used name gets a number.
- **Approval pauses deliver files**: files produced before a run pauses for approval are added to the conversation. In streaming they are listed in `done.files`.
- **Uploads of a first message are kept while an approval is pending**, for agents that can save files.
- **A cancelled agent stream gets time to clean up**: on a disconnect or a run timeout, the request waits up to 30 s.

### Security

- **Storage of files attached to a chat**: each upload without a conversation is stored in a folder of its own, and the server only uses stored files that belong to the same session. Update as soon as you can. Stop every process of the old version before you start the new one. No migration and no configuration change; files already attached keep working.
- **`conversation_id` in the public file API**: for agents without memory it can have up to 128 letters, digits and `_ . : @ -`; anything else answers `404`.
- **Repository folder and file names can no longer leave their repository**: unsafe folder and file names could make an operation act on files outside the repository. Such names are now rejected: HTTP 400 for folders; for uploads the file is listed in `failed_files` and the request still returns success, so API clients that send a path as the file name must check that list. Upgrading is recommended. Names already stored are never followed outside the repository: a badly named folder can be renamed or deleted, but files uploaded into it earlier stay on disk.
- **API keys are stored hashed**: `APIKey` now keeps a SHA-256 digest and the first 8 characters of each key instead of the key itself (migration `apikeyhash002`). Existing keys keep working and nothing changes for API clients. **Rolling back invalidates every API key**: the digests cannot be reversed, so the downgrade deactivates all keys and they must be issued again. Database backups taken before the upgrade still contain the original keys.
- **Stored provider keys stay with their provider and URL**: AI, embedding and sandbox services (app and system) only reuse the stored API key, when testing the connection or saving, if the provider and base URL are the saved ones. If either changes, the key must be typed again. Importing a service in override mode with another provider or URL removes the stored key.

### Fixed

- **Reindexing a document in a Qdrant silo no longer removes it from search**: since v0.5.0, the new chunks were deleted together with the old ones. Documents reindexed in Qdrant silos with an affected version need to be reindexed again. PGVector silos were not affected.
- **OpenAI-compatible API**: requests without streaming failed for every agent. Files sent in a request are now removed when it ends.
- **"Test against agent"** now shows up in the silo playground.
- **Saving an agent in the form keeps fixed filters that someone else changed in the meantime**, unless you changed the filters too. An incomplete fixed filter is now an error instead of being dropped.
- **"Test connection" no longer blocks the backend** for other users while the provider answers.
- **Repository files are no longer overwritten or deleted by mistake**: uploads, moves, deletions and the clean-up after a failed upload only touch their own file.
- **Folder rename and move keep files reachable**: documents, videos and audio follow the folder. A folder rename updates the search metadata before it answers, so a large folder takes longer.
- **Deleted content is no longer searchable**: deleting a folder now also removes its videos and audio from search and disk. Deleting a repository removes its content from search first, and keeps the repository if that fails. Content is also removed from silos that have lost their embedding service, and deleting a repository that shares its silo with another one keeps the other's content. A document or media item deleted while it is being processed leaves nothing behind.
- **Abandoned temporary upload files** (`.upload-*.tmp`) older than a day are removed from repository storage by the file clean-up worker.

## [0.6.1] - 2026-11-30

### Added

- **`get_repository_file` agent tool**: agents whose silo is backed by a repository can fetch a whole file from it (by the `ref` or `name` in the search metadata, its path or its file name) instead of search passages only, e.g. a template the agent must fill in, so users no longer upload it every time. The tool returns the file's text (same extraction as chat uploads) and copies the file to the turn's `input/` folder, hidden from the user and also available to the code interpreter, or with `destination="output"` to the files panel for download. Scope is the repository of the agent's own silo; not offered in the App Chat. Note: it is on for every agent with a repository-backed silo, on every channel (marketplace, public API, MCP, A2A), so users of such an agent can get any file of that repository in full. No size limit yet. See `docs/ai/agent-system.md`.

### Changed

- **Marketplace chat uses the full width**: messages and the input box were capped at 760/808px while the streaming answer used the whole column; they now span the column and the streaming answer lines up with the saved messages.
- **Text extraction for uploads** (PDF, `.docx`, txt/md/json/csv) now goes through a single helper shared with the new tool; upload behaviour is unchanged.

### Fixed

- **Login throttling**: during the last second of each minute a blocked login could get `Retry-After: 0` (an immediate retry); it is now rounded up, with a minimum of 1 second.

## [0.6.0] - 2026-11-27

### Breaking Changes

- **OpenSandbox needs an API key**: with the docker `opensandbox` profile, `OPENSANDBOX_API_KEY` (at least 32 characters) is mandatory and `OPENSANDBOX_INSECURE_SERVER=YES` alone no longer starts the server (the dev escape also needs `OPENSANDBOX_ALLOW_INSECURE_DEV=1`). Existing deployments: define the key, drop `OPENSANDBOX_INSECURE_SERVER`, then `docker compose --profile opensandbox down` and `up -d` (the control network is recreated and live sandboxes are lost).
- **Rolling back the App Chat migrations deletes Chat data**: the `ichat001` downgrade removes conversations, files and defaults of the Chat and purges its temporary repositories, silos, vectors and checkpoints. Roll back by downgrading first and then switching to the old image. See `docs/ai/app-chat.md`.
- **Frontend library mode removed** (see Removed): client projects that consumed `@lksnext/ai-core-tools-base` must migrate to deploying the application image.

### Added

- **Per-silo indexing settings**: every silo (and its repository, from the repository form) chooses its chunk size and overlap (200–8000 characters, overlap at most half; applied to every file type and to raw/crawled content) and its PDF loader with that loader's options. Loaders: `pymupdf` (fast, plain page text, ~0.01 s/page — the pre-0.5.1 behaviour) and `pymupdf4llm` (structured: Markdown in layout mode, reading order across columns, headings, tables, page headers/footers removed; chunks split by section with their section path as prefix and `page`/`total_pages`/`section` metadata; ~0.5 s/page; options `section_prefix` and `remove_headers_footers`). New silos default to 2000/400 with `pymupdf`; existing silos keep 1000/200 with `pymupdf` (migration `siloidx001`). Settings are part of silo create/update (internal and public API), silo/repository detail (with the loader catalog in `indexing_options`) and silo export/import (an unknown loader in an export falls back to defaults with a warning). Changing them only affects content indexed afterwards. New loaders are registered in `backend/tools/document_loaders/`.
- **App Chat**: a "Chat" entry per App (minimum role VIEWER) with ChatGPT-style conversations where each user picks, per message, the AI service, knowledge source (silo, repository, SharePoint, domain), skills and MCP configs. It runs on a hidden internal agent per App that is never exposed in lists, export, marketplace, MCP, A2A or the public API; conversations, files and defaults are private to each user. One turn at a time per conversation (`409 CONVERSATION_BUSY`), attachments indexed into hidden temporary silos with the App's default embedding service (or sent whole), step limit (`AICT_CHAT_RECURSION_LIMIT`, `AICT_AGENT_RECURSION_LIMIT`; `422 STEP_LIMIT_REACHED`) and at most `CHAT_MAX_FILES_PER_TURN` files per message. New tables and migrations `ichat001` to `ichat004`. See `docs/ai/app-chat.md` and `docs/guides/chat-bot/app-chat.md`.
- **Code interpreter in the App Chat** (opt-in per App, `App.chat_code_interpreter_enabled`, changed by administrators): one sandbox per conversation, per-user and per-App sandbox caps, bounded executions per turn and bounded output files (`SANDBOX_*` variables).
- **App images and user profile pictures**: normalised 256x256 WebP pictures stored in the database (`app_image` and `user_avatar` tables, migrations `appimage001` and `useravatar001`), managed from the App settings and the profile page.
- **Basque (`eu`) locale** with the full interface translated (pending native review), next to English and Spanish; a parity test keeps the three locales in sync.
- **Interface redesign**: new app shell and design system (side panels for forms and details, breadcrumbs, badges, alerts, dark theme, Storybook 10).
- **Smaller interface improvements**: initials avatar on the user's chat messages (App Chat, playground, marketplace), identifier computed from the name on the My Apps cards, wider chat layout, playground conversation actions in the page header, and a General entry in the App settings submenu.

### Changed

- **Structure-aware PDF loader of 0.5.1 replaced** by the `pymupdf4llm` loader above; it produced chunks without overlap, up to several times the chunk size, and wrong section labels. If the layout parser fails on a PDF, that PDF is indexed with `pymupdf`; a missing `pymupdf4llm` install fails the indexing instead. Markdown table rows (also in `.md` files) are no longer dropped by the garbage-line filter.
- **Dependencies**: PyMuPDF 1.27 → 2.1 (exact pin, together with the new `pymupdf4llm` 2.1); `onnxruntime` is pulled in for the layout model, which makes the backend image larger. PDF extraction still runs synchronously in the indexing request.
- **Docs and agents**: the `.claude` agents and `CLAUDE.md` now require translations in `en`, `es` and `eu`.

### Fixed

- **Editing a silo no longer changes its type**: the silo form always sent `type: CUSTOM`, so saving a domain, SharePoint or repository silo from the silos list silently turned it into a custom silo. The form now omits the type on update and the stored one is kept.
- **Silo playground "neighbouring chunks"** always came back empty: the id from the query string was compared as a string against the integer `resource_id`/`media_id` stored on each chunk. A non-integer `source_id` now returns 400. Moving a file or media between folders in a Qdrant silo now also updates its chunks' folder metadata (same mismatch; PGVector was not affected).
- **Session expiry during streaming**: chat, playground and approval streams now renew an expired session and retry once instead of failing with "Authentication failed".
- **Generated images with streaming**: images produced by a model (OpenAI image generation, Gemini) are saved to the conversation output folder and shown in the answer also when the response is streamed.

### Security

- **Dependencies**: upgraded packages with open MEDIUM CVEs (backend and frontend), including Storybook 10.6.7, `follow-redirects` 1.16.3 and overrides for `glob` and `minimatch` in dev-only chains.

### Removed

- **Library / client-project mode**: the frontend is no longer packaged or published as the `@lksnext/ai-core-tools-base` npm library. Removed `deploy/` (client-project scripts and template), the `build:lib` / `publish:npm` scripts and the library Vite/TypeScript build, `src/index.ts`, and the client-setup and plugin-development guides. The last published npm version (0.3.0) is left untouched. The frontend app shell `ExtensibleBaseApp` is now `AppRoot` and `LibraryConfig` is `AppConfig`; the extra-routes and navigation-merging extension points (`extraRoutes`, `NavigationMerger`) were removed.

## [0.5.1] - 2026-11-18

### Breaking Changes

- **Public API `/call` with human approval**: agents with a human-approval middleware no longer return `409` from `/chat/{agent_id}/call`; the response carries `status: "requires_approval"` and a `pending_approval` to answer through the new `/approvals/{approval_id}/decisions` endpoints. `/call` responses now always include `status`.
- **Internal resume endpoint replaced**: `POST /internal/apps/{app}/agents/{agent}/chat/resume` is replaced by `POST /internal/approvals/{approval_id}/decisions/stream` (JSON decisions addressed by `action_id`) and `POST /internal/approvals/{approval_id}/cancel`.

### Added

- **Service end of service**: AI, embedding and sandbox services accept an optional `end_of_service_at` date and `deprecation_notice`. Status (active / deprecated / retired) is computed at read time; retired services are blocked with `409 SERVICE_RETIRED` (a retired sandbox service disables the code interpreter for the turn instead). New "Used by" endpoints, bulk move of agents between AI services, `lifecycle_warnings` on agents/silos/repositories/scheduled tasks, setting `service_end_of_service_warning_days` (`AICT_SYSTEM_SERVICE_END_OF_SERVICE_WARNING_DAYS`) and migration `svceos001`. See `docs/guides/chat-bot/kb-ai-services.md`.
- **Human approvals with expiry**: every human-in-the-loop pause is recorded with its owner and an expiry (`approval_timeout_seconds`, default 1 h). Unanswered approvals are rejected (never approved) by a background sweep, so conversations never stay paused. Answers are accepted once (compare-and-set) and only from the requester.
- **Approvals in the marketplace chat**, with countdown, cancel and a locked composer while waiting; channels that cannot ask a person (MCP, scheduled tasks, OpenAI-compatible API, platform chatbot) reject the pause and return `409 approval_not_supported_in_channel`.
- **Agent stream heartbeats and run timeout**: SSE `: ping` comments every 15 s and `AICT_AGENT_RUN_TIMEOUT_SECONDS` (default 600) per turn.
- **A2A agent server**: agents can be exposed over the Agent2Agent protocol v1.0 (JSON-RPC) with a per-agent opt-in (`a2a_enabled`, new A2A tab in the agent form), per-agent and per-app discovery cards, `X-API-KEY` auth and tasks mapped to conversations. Configured through the `A2A_*` variables (kill switch `A2A_ENABLED`), storage in new `a2a_*` tables (migration `a2a001`). See `docs/ai/a2a-integration.md`.
- **Scheduled task output channels**: results of scheduled tasks can be delivered to Microsoft Teams and webhooks, with delivery tracking, retries and attachments (migration `output001_output_channels`).
- **Agent middlewares with human approvals**: summarization, PII and human-approval middlewares can be attached to agents (migrations `mw001` to `mw008`, `hitl001`).
- **Video and audio through the public silo API**: `POST /silos/{id}/docs/index-file` queues video/audio (202 + `media_id`), plus `POST /silos/{id}/media/youtube` and `GET /silos/{id}/media/{media_id}`; the transcription and video services now live on the silo (migration `mediasilo001_media_services_on_silo`).
- **Indexing failures are visible**: documents record `status` and `error_message`, uploads return `indexing_failures`, the repository page shows an "indexing failed" badge, and AI/embedding services record `last_error` / `last_error_at` when the provider rejects the key or quota (migration `indexerr001_indexing_error_visibility`).
- **Test connection for services**: AI, embedding and sandbox services (app and system) can be tested on creation, and sandbox service usage can be moved to another service before deleting.
- **Metadata dropdown filters in chat**: an agent designer can expose shared metadata fields as end-user dropdown filters in the playground and marketplace chat; values propagate to sub-agents whose silo declares the field (migration `chatfilt001_add_agent_exposed_chat_filters`).
- **Structure-aware PDF loader**: silo indexing reconstructs paragraphs and section headings in PDFs so chunks follow the document structure, with the previous loader as fallback.
- **Tesseract OCR in the sandbox**: the code-interpreter image and the `pdf` system skill OCR pages without a text layer (eng, spa, eus, cat, fra). The code-interpreter image must be republished; existing `pdf` skills are refreshed only when not admin-edited.
- **Per-agent usage statistics**: new per-agent usage endpoint and dashboard replacing the aggregate usage display.
- **Agent last-used date** (migration `agentlast001_add_agent_last_used_date`).

### Changed

- **AI services used by middlewares cannot be deleted**: `DELETE /internal/apps/{app}/ai-services/{id}` returns `409` naming the summarization/PII middlewares that reference it.
- **Middleware export/import**: middlewares can be exported and imported on their own and travel with agent and full-app exports (AI services by name). `Middleware.is_frozen`, never applied, is dropped.
- **Agents used as tools run their middlewares**; the tools their approval rules gate are withheld because a sub-agent cannot pause. Renaming an agent moves the approval rules that name it.
- **Conversation summarization defaults**: agents with memory now summarize at 85% of the model's input window (at most 150,000 tokens; 32,000 for models without a profile), keep the last 20 messages and summarize the whole older history. The summarization middleware uses the same values when its trigger or token limit is left empty. The agent form no longer shows the memory management fields.
- **Rate limiting is per agent**: request budgets are tracked independently for each app-agent pair across the public, OpenAI-compatible, OCR, A2A and marketplace flows, instead of one budget per app. The aggregate usage statistics were removed from the app listing.
- **Media embedding service optional**: the agent's media embedding service is only required for conversational agents; otherwise documents are sent in full in the prompt. Existing conversational agents without one need it on their next save.
- **Database pools and errors**: async, checkpointer and DBOS pools are sized independently (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_ASYNC_POOL_SIZE`, `DB_ASYNC_MAX_OVERFLOW`, `CHECKPOINTER_POOL_MIN`, `CHECKPOINTER_POOL_MAX`, `DBOS_SYS_DB_POOL_SIZE`) and each pool sets an `application_name`; authentication returns `503` with `Retry-After` instead of `401` when the database is unavailable. `ENTRA_LEEWAY` now defaults to 300 s. Size the pools against your Postgres `max_connections`.
- **System services in imports and the UI**: system AI and embedding services are resolved when importing agents and silos and are marked in app settings; structured responses with date fields serialize correctly.
- **Dependencies and tooling**: Vite upgraded from 4.5 to 7.3, `source-map-js` 1.2.2, `uri-js` replaced by `fast-uri`; Dockerfiles install Poetry from a hash-locked requirements file; the real project version is sent to SonarCloud; the `.gitignore` was reorganised (`backend/app` and `backend/data` ignored, see `.env.example`).
- **Documentation and process**: new Git workflow and release guide (`docs/guides/git-workflow.md`), signed commits required, quality gate badge in the README.
- **Upgrade notes (from 0.5.0)**: migrations run automatically at container start (`ALEMBIC_LOCK_TIMEOUT`). New revisions: `a2a001`, `output001_output_channels`, `mw001` to `mw008`, `mwrag001`, `hitl001`, `svceos001`, `mediasilo001_media_services_on_silo`, `indexerr001_indexing_error_visibility`, `siloparser001` (clears cross-app output parser links), `agentdel001` (conversations cascade with their agent), `chatfilt001_add_agent_exposed_chat_filters`, `agentlast001_add_agent_last_used_date` and several merge revisions. New variables (all optional): the `A2A_*` set, `HITL_MAX_APPROVAL_TTL_SECONDS`, `HITL_EXPIRY_SWEEP_SECONDS`, `AICT_AGENT_RUN_TIMEOUT_SECONDS`, the pool variables above, `ALEMBIC_LOCK_TIMEOUT`, `UVICORN_GRACEFUL_SHUTDOWN_SECONDS`, `UVICORN_FORWARDED_ALLOW_IPS` and `CADDY_TRUSTED_PROXIES`. Republish the code-interpreter image to get Tesseract.

### Fixed

- **MCP `tools/list` and `tools/call`** broke after a method rename; both work again.
- **Cross-app references**: silo and repository `embedding_service_id`, and the media services of a playground temp repository, are now checked for ownership; the internal repository `DELETE` checks the app (a repository of another app returns `404`).
- **Internal repository and folder routes were not scoped to their app**: every `/internal/apps/{app_id}/repositories/{repository_id}/...` route (detail, search, export, resources, media, folders) now returns `404` for another app's repository, and resources, media and folders must belong to the repository in the path. Before, a viewer could read and an editor could modify or delete another app's repository content by id.
- **Silo output parsers across apps**: a silo can only reference an output parser of its own app, and deleting a silo or repository no longer deletes another app's parser. Migration `siloparser001` clears existing cross-app links (data fix, not reverted on downgrade).
- **Deleting an agent with conversations failed** (`Conversation.agent_id` had no ON DELETE action) and **app deletion left invisible agents behind** with their conversations: conversations now cascade (migration `agentdel001`), their checkpoints, media, sandboxes and files are removed, and an app deletion aborts instead of orphaning an agent.
- **Turn workspace path**: the local workspace built from the caller's identity is now checked to stay under `TMP_BASE_FOLDER` (CodeQL `py/path-injection`).
- **Full-app import lost tool agents**: agents were imported in name order, so an agent sorted before its tool agent lost the tool silently, and `is_tool` was not exported. Tool agents now import first and keep `is_tool`.
- **Memory could be turned off under a human-approval middleware** when an agent update omitted `middleware_ids`.
- **Summaries lost older context**: the default summarization trimmed the history it summarized to 20 tokens (`memory_summarize_threshold`), so each summary only saw the latest message and dropped the previous summary.
- **Internal agent, OCR and domain routes scoped to their app**: agent detail/create/update no longer accept another app's agent, referenced services/silos/parsers/MCP configs must belong to the agent's app, the internal OCR route requires the viewer role and ownership, and all `/internal/apps/{app_id}/domains/{domain_id}/...` routes return `404` for another app's domain (before, an editor could modify or delete it and a viewer could read it).
- **Usage statistics leak**: internal usage statistics only cover apps the user owns or collaborates on, and the per-app endpoint requires at least `VIEWER`.
- **Raw API keys no longer logged**: the no-op agent access check that logged the full user context was removed.
- **Chatbot history isolated per user** and markdown URLs are sanitized in the frontend.
- **Agents used as tools ignored their output parser**; they now return the structured response as JSON.
- **Daytona sandbox**: generated files now reach the chat as attachments, Python errors are no longer swallowed and the working directory no longer nests; system skills (pptx, word, charts) save under `output/`, and existing YAML system skills are refreshed when their package changes.
- **Anthropic models that reject `temperature`** (Claude 5 family, Opus 4.7+) no longer fail with HTTP 400.
- **Security and maintenance (SonarCloud)**: blocker/major findings resolved across backend, frontend, Dockerfiles and the SharePoint Graph client (path injection), worker cancellation propagated and file I/O kept off the event loop, floating promises handled, and the reasoning-model regex made non-overlapping.

## [0.5.0] - 2026-10-01

### Breaking Changes

- **FAKE auth mode retired**: `AICT_LOGIN=FAKE` and the dev-login endpoint no longer exist. Use `OIDC` or the new `LOCAL` mode.
- **`SECRET_KEY` is mandatory**: The backend fails fast at startup if `SECRET_KEY` is missing, shorter than 32 characters, or a known-insecure placeholder.
- **Plugin system removed**: The `mattin.plugins` entry-point loader and the `/internal/capabilities` endpoint are gone. SharePoint sync and agent metrics are now regular core features.
- **Provider auth errors return 400**: Unauthorized errors from LLM/embedding providers are mapped to HTTP 400 instead of 401, so they no longer log the user out.
- **Release images**: Pushing to `main` no longer builds an image. Stable images are built when a GitHub Release is published (see *Changed*).
- **`requirements.txt` removed**: Dependencies are managed exclusively with Poetry.

### Added

- **LOCAL authentication mode**: Self-hosted, admin-provisioned email + password login with cookie sessions, CSRF protection, refresh-token rotation, per-IP/account throttling and lockout, set/change-password flows, and optional SMTP delivery of set-password emails.
- **Platform-level roles**: Viewer / editor / admin roles at platform level; omniadmin accounts are protected from role changes and hidden from the users list.
- **User deletion and app-ownership transfer**: Admins can delete users transferring or cascading their apps; owners can offer, accept, decline or cancel voluntary ownership transfers.
- **Scheduled tasks**: Agent-based scheduled tasks (DBOS) with run history, produced files, retention, and read-only publication in the marketplace.
- **Code-interpreter sandbox**: Sandbox subsystem (OpenSandbox / E2B / Daytona) for agents with `enable_code_interpreter`, plus `opensandbox-server` and code-interpreter images published to GHCR.
- **Skill packages**: Skills can bundle files (scripts, references, templates), platform-wide system skills are seeded from `system_defaults.yaml`, opt-in skill router, sandbox activation, and Claude plugin import.
- **Metadata-aware RAG**: Dynamic retrieval tool with metadata filtering, per-agent RAG configuration, sub-agent dynamic retrieval, Qdrant `$in` operator, and a resource reindex action.
- **Playground media**: Media upload, audio chunking, agent video support with multiple videos per chat, agent-level media processing configuration, clipboard image paste, and chat response timers.
- **New providers**: AWS Bedrock (AI + embeddings), OpenRouter (AI), and Google embedding models.
- **Output parsers**: Support for optional fields in structured outputs.
- **MCP**: Authentication token support for external MCP servers.
- **Docker**: Multi-environment local stack (`mattin.ps1`) and containerized dev user seeding.

### Changed

- **Release image tagging**: The backend/frontend CI now tags `develop` builds with a moving `nightly` alias, and builds stable images when a **GitHub Release is published** — tagged `X.Y.Z`, `X.Y` and `latest` (the leading `v` is dropped; pre-releases are excluded from `latest`). Pushing to `main` no longer builds an image.
- **Agent metrics reworked**: Metrics dashboards at platform, app and agent level as part of the core.
- **OpenAI Responses API**: OpenAI models use the Responses API so reasoning models work with tools; `temperature` is no longer sent to reasoning models.
- **Current date in system prompt**: The current date is injected into the system prompt instead of being exposed as a tool.
- **Dependencies**: FastAPI upgraded to 0.142 and Starlette to 1.7; vulnerable dependencies upgraded; unused OpenStack Mistral client dropped.
- **Docker**: Defaults to 2 uvicorn workers with a parametrizable DB pool.
- **CI**: SonarCloud analysis for backend and frontend, PR comments, and restricted `GITHUB_TOKEN` permissions.

### Fixed

- **Resilience**: Chat turns and browser tabs stay alive when a dependency fails; DB connection pool hardened against exhaustion; sync DB connections released during LLM streaming and SSE endpoints.
- **Security**: SonarCloud blocker and critical vulnerabilities resolved; anti-enumeration dummy hash derived from random bytes; viewer write exemption matched by route.
- **Sandbox**: 500 errors, cross-user sandbox sharing, and checkpoint data loss after merge.
- **Multi-worker**: Attached-file listings work across uvicorn workers, a single cleanup leader is elected (cross-platform), and agent file uploads respect the file lifecycle to stop disk leaks.
- **RAG**: Resource reindex no longer duplicates chunks; recursive splitter and domain page chunking; silently ignored search filters; public silo search forwards `search_type` / `score_threshold`; PDF/text files vectorized at upload time.
- **Agents**: Attached document content restored in chat turns; MCP tools loaded for agents used as tools; agent-as-tool `args_schema` pinned; MCP + structured output schema completion and sanitized tool names.
- **Auth / OIDC**: Duplicate user creation race condition; auth bootstrap flash and OIDC callback alignment; omniadmins visible/invitable and app admins can invite collaborators.
- **Frontend**: Prompt template defaults to `{question}` and is never saved empty; API base URL resolution with empty runtime placeholder; conversation delete confirmation modal.
- **Misc**: App name conflict checks scoped to the importing user; PGVector/LangChain tables ensured at startup.

## [0.4.2] - 2026-05-21

### Added

- **SharePoint Sync (EE Plugin)**: New Enterprise Edition plugin module (`mattin-ai-plugins/mattin_sharepoint`) that synchronises SharePoint document libraries into Mattin AI repositories. Provides a Graph API client, background worker, and dedicated router/service/repository layers for scheduled content ingestion.
- **Streaming Middleware Source Filtering**: Middleware-level source filtering for SSE streaming responses, with unit test coverage for `streaming_utils`.
- **API Key Recovery on Masked Test-Connection**: When testing a connection for an AI or Embedding service whose key is masked, the stored API key is now recovered and used for the test request instead of sending the masked placeholder.

### Changed

- **LangSmith Tracing Restored (LangChain 1.x)**: Tracing is re-enabled via a centralised `backend/tools/langsmith_config.py` module that works with LangChain 1.x. A per-app `POST /internal/apps/{id}/langsmith/test` endpoint validates connectivity without requiring a server restart.
- **`DEFAULT_MEMORY_SUMMARIZE_THRESHOLD` Centralised**: The constant is now defined once in a shared location and defaulted to `20`. All references updated.

### Fixed

- **PDF Image Artifacts in Silo Indexing**: An artifact-cleaning pass is added to the silo indexing pipeline to strip image-only or decorative chunks produced by `PyMuPDFLoader`, preventing noisy vector store entries.
- **MCP Tools Not Loaded for Agent-as-Tool**: MCP tool configurations were not being loaded when an agent is invoked as a sub-tool by another agent. All configured MCP tools are now wired in regardless of call depth.
- **Embedding Service Model ID Using Description**: The embedding service was incorrectly using the `description` field as the model ID when constructing the embedding client. The correct `model_id` field is now used.
- **Provider-Side Tools Not Deselected**: Selecting a different tool provider in the agent form was not clearing previously selected provider-side tools, leading to stale tool selections being saved.
- **Default Prompt Template for New Agents**: New agents now default to `{question}` as the prompt template instead of an empty string, avoiding empty-prompt errors on first use.
- **Conversation Delete Requires Double-Click**: Deleting a conversation required a double-click. Replaced with a single-click action that opens a confirmation modal, consistent with the rest of the UI.

## [0.4.1] - 2026-04-30

### Added

- **Domain Crawling Policies**: Complete rewrite of the domain crawling pipeline. The legacy `Url` table is replaced by three new models — `DomainUrl`, `CrawlPolicy`, and `CrawlJob` — with dedicated repositories and services (`DomainUrlService`, `CrawlPolicyService`, `CrawlJobService`, `CrawlExecutorService`, `CrawlSchedulerService`). Policies support configurable allowed/blocked URL globs, crawl depth, frequency, user-agent, and adaptive interval backoff. An asyncio worker pool is wired into the FastAPI lifespan for background crawling.
- **Domain Detail Page — 3-Tab UI**: The Domain Detail page is fully rewritten with a three-tab layout: *Configuration* (settings + crawl policy form), *URLs* (enriched URL table with status, discovery source, next-crawl countdown, per-URL detail drawer), and *Job History* (live-polling crawl job progress panel with cancel support and a "Run Now" button).
- **Provider-Driven AI/Embedding Service Wizard**: A four-step wizard (pick provider → enter credentials → select model → confirm) replaces the free-text model name input for creating AI and Embedding services in both app and system scopes. The wizard renders model cards with capability chips, a "New" badge for recent entries, capability filters, search, skeleton loading, and provider-specific error guidance (401 → API key link, 404 → fall back to manual ID).
- **Provider Model Discovery Service**: Backend pipeline (`ProviderModelDiscoveryService`) that queries each provider's models endpoint (OpenAI, Anthropic, MistralAI, Google AI Studio, Ollama), normalises results to a shared `ProviderModelInfo` schema, filters by purpose (chat vs. embedding), drops non-chat models (dall-e, moderation, dated snapshots), and sorts newest-first using `created_at` or version embedded in the model ID.
- **Provider Listing and Test-Connection Endpoints**: New `POST .../list-models` endpoints for AI services, embedding services, system AI services, and system embedding services. Credentials in the request body are used for the listing call and are never persisted. New `POST embedding-services/test-connection` endpoints (app and system scope) mirror the existing AI service test-connection pattern.
- **Marketplace Chat SSE Streaming**: New `POST /internal/marketplace/conversations/{id}/chat/stream` endpoint that mirrors the agent stream endpoint (metadata → tool/thinking → token… → done|error) via `AgentStreamingService`. Quota is only incremented when the `done` event is emitted, so aborted or errored streams do not burn quota. `MarketplaceChatPage` is rewritten to use the shared `useStreamingChat` hook, `StreamingMessage`, scroll-to-bottom FAB, and abort button — matching playground UX exactly.
- **Multimodal RAG**: Video and audio processing with separate chunking configurations per media type. Chunk index is preserved on visual and audio chunks for modality correlation during retrieval. Processing mode is set on media records after video analysis completes.
- **OpenAI API Compatibility**: New `enable_openai_api` per-app setting and a public `/public/v1/openai` router providing OpenAI-compatible `GET /models`, `POST /chat/completions` (including streaming), and vision endpoints. `app_id` parameter now accepts both integer IDs and URL-safe slugs for rate-limit, CORS, and file-size enforcement.
- **Output Parser: Dict/JSON Field Type**: Added `dict` / JSON object as a supported field type in `OutputParser`, alongside the existing string, number, boolean, and array types.
- **GitHub Actions CI/CD Workflows**: Added backend and frontend Docker image build-and-push workflows targeting `ghcr.io/lksnext-ai-lab/mattinai-{backend,frontend}`. Triggers: push to `develop`/`main`, version tags, pull requests (build-only), and `workflow_dispatch`. Docker layer cache via `type=gha` for fast reruns.
- **Demo Workspace Import**: Added a curated demo workspace JSON (`demo_app.json`) with 2 AI services (OpenAI + Ollama), 6 pre-configured agents, and an AWS Docs Search MCP config for showcase and onboarding purposes.
- **Shared UI Primitives Library**: Introduced a foundation for consistent UX across all pages — Sonner toast surface (replaces ad-hoc banners and `window.alert()`), `ConfirmationModal` + `useConfirm` hook (promise-based delete/warning dialogs), `DataTable` wrapper (search, sorting, auto Actions column), `useApiMutation` hook (pairs `toast.promise` with result-based control flow), and `MESSAGES` constants for entity-aware copy. All providers are mounted in `ExtensibleBaseApp` and re-exported from the library entry point.
- **Inline Conversation Title Editing**: Users can now edit conversation titles inline in the Recent Conversations panel. App and agent info is also displayed alongside each conversation.
- **Google AI Studio Frontend Config**: Added Google AI Studio as a selectable provider in the frontend AI service configuration flow.

### Changed

- **Crawling Architecture**: The legacy `Url` model, `UrlRepository`, and `UrlService` are removed. All crawling data is now managed through the new `DomainUrl` / `CrawlPolicy` / `CrawlJob` pipeline with proper normalisation, glob-based filtering, and content hashing to skip unchanged pages.
- **AI/Embedding Service Pages**: All four service pages (settings AI, settings embedding, admin system AI, admin system embedding) now use `ServiceWizard` for creates and a `CompactServiceEditor` for edits. The legacy `BaseServiceForm` / `AIServiceForm` / `EmbeddingServiceForm` component tree is removed.
- **UI Standardization Across All Pages**: Every listing and form page is migrated to the shared `useApiMutation` + `useConfirm` + Sonner toast pattern. `window.confirm()` / `window.alert()` calls are eliminated. Bespoke inline-error blocks and `setNotification` banners are replaced with `toast.error` / `toast.success`. Modals now close only after a confirmed successful save, preventing the "error but entity was created" anti-pattern.
- **Immutability Enforcement**: `vector_db_type` and `embedding_service_id` are now immutable after an entity (Silo, Domain, Repository) is created. The create and update endpoints are split to enforce this at the API layer.
- **Media Configuration**: Audio and video transcription/analysis configuration (chunk duration, overlap, model selection) is moved from individual media uploads to the Repository level, so all media in a repository shares the same processing config.
- **Docker Deployment**: Deployment is centralised under `docker/` with Caddy as the reverse proxy. A single port 80 is exposed to the host; all backend, frontend, Postgres, and Qdrant services are on an internal Docker network. The same `docker-compose.yaml` is used for both local development and client server deployments — only `.env` changes.
- **Container Image Names**: Docker images published to GHCR are renamed from `ia-core-tools-{backend,frontend}` to `mattinai-{backend,frontend}` to match the product name.
- **Alembic Migration Linearization**: The empty merge migration node (`f7a5d9c1e834`) introduced during the multimodal branch is dropped; `14b4c9c42164`'s `down_revision` is updated so `alembic heads` returns a single head without the empty merge node.
- **Documentation**: Updated RAG, API reference, and integration docs for the silo playground revamp, multimodal RAG, and the new Docker deployment layout.

### Fixed

- **System AI Services 500 on List**: `available_providers` was required in `AIServiceDetailSchema` but not populated by the GET endpoints, causing a 500 response whenever the system AI services table had rows. Defaulted to `[]` (matching `EmbeddingServiceDetailSchema`).
- **MCP Config and Output Parser Create 500**: `create_or_update_mcp_config` and `create_or_update_output_parser` were calling the GET handler reuse with `AppRole` and `Session` arguments swapped, raising `'AppRole' object has no attribute 'query'` after a successful commit.
- **Repository Update 500**: The `streamline` repository refactor had removed `RepositoryService.update_repository_router`, leaving every `PUT /internal/apps/{id}/repositories/{id}` returning 500. Restored the method and added `transcription_service_id` / `video_ai_service_id` fields to `UpdateRepositorySchema` which the frontend was already sending.
- **Layout Overflow and Streaming Scroll**: The App Settings sidebar was pushing the document past 100vh and triggering the browser scrollbar. The root is now pinned to `h-screen + overflow-hidden`. Streaming auto-scroll now uses a `userScrolledUpRef` so wheel events always win the race against the next token flush; `scrollIntoView` is replaced with `container.scrollTo` to prevent scroll propagation to ancestor containers.
- **Qdrant Document Deletion Filter Format**: `QdrantStore.delete_documents()` now auto-detects and handles both PGVector-style filters (`field`, `value`, etc.) and Qdrant-native filters (`must`, `should`, `must_not` clauses), fixing document deletion failures in media and repository deletion workflows.
- **`chunk_index` Preservation**: `chunk_index` is now correctly preserved on visual and audio chunks, enabling modality correlation during retrieval (previously lost on re-indexing passes).
- **`processing_mode` Not Set After Video Analysis**: `processing_mode` is now set on the media record after video analysis completes, so the status is no longer stuck at `pending` for processed video media.
- **Vertex AI OOM on Large Videos**: Inline video uploads to Vertex AI are now capped at 50 MB before base64 encoding to prevent out-of-memory errors during video analysis.
- **Google `ChatGoogleGenerativeAI` List-Form Content**: Video analysis response parsing now handles the list-form content returned by `ChatGoogleGenerativeAI`, which previously raised a type error when the content was not a plain string.
- **System AI Services Missing from Repository Selectors**: Repository service selectors (transcription service, video AI service) now include system-level AI services, not only app-scoped ones.
- **TypeScript Build Errors**: Fixed `PlatformChatbotPanel` (`MouseEvent` passed as `string` to `handleSend`), `SystemAIServicesPage` (missing `created_at` / `available_providers` on `SystemAIService` interface), and `ProviderModelInfo` (missing `created_at` field required by `ModelSelectionStep`) — all of which broke `npm run build:lib`.
- **Qdrant Docker Healthcheck**: The Qdrant container healthcheck is switched from an HTTP curl probe to a bash `/dev/tcp` socket check, because recent Qdrant images (Debian 12 slim) ship without `curl` or `wget`.
- **Credential Whitespace**: Leading/trailing and internal whitespace in pasted API keys and credentials is now normalized across all relevant Pydantic schemas to prevent silent authentication failures.
- **DOCX Indexing**: Added missing `docx2txt` dependency; DOCX files were silently failing to index.
- **Skill Create 500**: Fixed swapped `db` / `role` argument order in the skill create router; the modal now also closes on a successful save.
- **Same-Origin Frontend Deployments**: An empty `VITE_API_BASE_URL` is now correctly respected for same-origin deployments (e.g. when the frontend is served from the same host as the backend), instead of being treated as a missing value.
- **Test Suite Reliability**: Fixed `patch.object` targets in subscription and freeze service tests to survive `importlib.reload()`; updated test factories, auth fixtures, endpoint paths, and mock targets to align with current codebase state.

## [0.4.0] - 2026-03-30

### Added

- **Platform Chatbot Widget**: Platform-wide chatbot widget with follow-up suggestions, surfaced as a persistent `PlatformChatbotWidget` overlay available across all app pages.
- **Platform Chatbot Components**: Added `PlatformChatbotWidget`, `Button`, and `Panel` React components to the frontend component library.
- **Platform Chatbot Context**: Added `PlatformChatbotContext` providing session and conversation history management for the platform chatbot.
- **Platform Chatbot API Integration**: Added platform chatbot API methods to `ApiService`; new internal router registered at `/internal/platform-chatbot` with config and chat endpoints; `PlatformChatbotConfigResponse` and `PlatformChatbotChatRequest` Pydantic schemas.
- **Platform Chatbot System Config**: Added `platform_chatbot_agent_id` field to `system_defaults.yaml` to designate the system-level chatbot agent.
- **SaaS Embedding Services**: System embedding services are now included in the Domain and Repository selectors in SaaS mode, making shared infrastructure available to tenant workflows.
- **SaaS Mode Improvements**: Various SaaS mode, marketplace, and admin-panel improvements introduced in the SaaS mode feature branch.

### Changed

- **Agent Execution Pipeline**: Unified the streaming and non-streaming agent execution paths into a single pipeline, eliminating code duplication and improving maintainability.
- **Platform Chatbot Panel**: Simplified `PlatformChatbotPanel` — extracted an `unescape` helper function and fixed abort-controller cleanup on unmount.
- **Documentation**: Updated API reference, architecture guides, and integration docs to reflect user activation flows, system settings, marketplace file handling, and new database models.

### Fixed

- **LLM Usage Tracking in Streaming**: System LLM usage is now correctly tracked in the streaming execution path, which had previously been omitted.
- **SaaS Mode Bug Fixes**: Addressed multiple SaaS mode issues identified during PR review, including edge cases in marketplace and admin flows.

## [0.3.18] - 2026-03-11

### Added

- **Marketplace Call Quota Enforcement**: Added per-user call quota tracking and enforcement for marketplace agents, including `MarketplaceUsageTracking` table, `MarketplaceQuotaService`, and quota enforcement on the marketplace conversation chat route.
- **OMNIADMIN Quota Reset**: Added endpoint for OMNIADMIN users to reset marketplace call quotas for any user.
- **Marketplace Quota UI**: Added quota usage display in chat UI, call usage section on user profile page, and Reset Quota action in admin user list.
- **GFM Table Support**: Added `remark-gfm` plugin for GitHub Flavored Markdown table rendering in chat messages.

### Changed

- **Chat Bubble Layout**: Removed max-width constraint on message bubbles for better content display.

### Fixed

- **Non-conversational Agents**: Fixed `NoneType` iterable error when middleware returns `None` for non-conversational agents.
- **Silo Validation (Security)**: Validated that silo belongs to app in public API document endpoints to prevent cross-app data access.
- **Quota Enforcement**: Enforced marketplace call quota checks on the agent chat route.

## [0.3.17] - 2026-03-08

### Added

- **Release Manager Agent**: Added dedicated agent for orchestrating complete release workflows (version bump, changelog, merge, tag, GitHub release).
- **Agent Documentation**: Added `.github/README.md` documenting all specialized Copilot agents and their capabilities.

## [0.3.16] - 2026-03-08

### Added

- **Chat Image Rendering**: Added inline display support for agent-generated images in chat conversations.
- **SSL Connectivity Option**: Added configuration support to disable SSL verification / allow unsafe SSL connections for integrations that require it.
- **System Settings Management**: Added a full app-scoped settings management experience under `/apps/:appId/settings`, including dedicated sections for `general`, `ai-services`, `embedding-services`, `api-keys`, `collaboration`, `mcp-configs`, and `data-structures`.

### Changed

- **Gemini Chat Handling**: Improved Gemini call handling and rendering behavior for native Gemini-generated images.
- **Development Agent Config**: Updated development agent definitions/instructions.

### Fixed

- **Chat UI Stability**: Resolved image flickering in chat when rendering generated images.
- **Frontend Routing**: Removed orphan non-app-scoped `/settings/*` routes (`ai-services`, `api-keys`, `collaboration`, `embedding-services`, `general`, `mcp-configs`, `data-structures`) that rendered settings pages with undefined `appId` and broken tab navigation.
- **System Settings Access**: Settings pages are now consistently reachable only through app-scoped routes (`/apps/:appId/settings`), preventing undefined context errors.
- **Navigation Targets**: Header settings link and About page shortcuts no longer point to dead non-app-scoped settings routes.

## [0.3.15] - 2026-03-02

### Added

#### Marketplace Agent Ratings
- **Agent Rating System**: User-contributed star ratings for marketplace agents
  - `AgentMarketplaceRating` model — one rating per user per profile, 1-5 stars
  - Rating endpoints: POST `/marketplace/agents/{id}/rate` and GET `/marketplace/agents/{id}/my-rating`
  - Rating requires at least one prior marketplace conversation with the agent
  - Denormalized rating stats in `AgentMarketplaceProfile`: `rating_avg`, `rating_count`

#### Marketplace UI Enhancements
- **Star Rating Component**: Interactive and read-only star display (sm/md sizes)
- **Marketplace Agent Card**:
  - Show rating average + conversation count stats row
  - "Start Chat" button that creates conversation and navigates directly to chat
- **Marketplace Agent Detail Page**:
  - Rating summary header (avg, count, conversation count)
  - Interactive rating sidebar card for users with prior conversations
  - Locked rating UI with hint for users without prior conversations
  - Automatic fetch of user's own rating on page load

#### Marketplace Conversation Tracking
- **Conversation Counter**: Automatically increment `conversation_count` on `AgentMarketplaceProfile` when a new marketplace conversation is created
- **Enhanced Catalog API**: Expose `conversation_count`, `rating_avg`, `rating_count` in catalog and detail response schemas

#### Marketplace Sorting
- **"Top Rated" Sort**: Primary sort by `rating_avg DESC NULLS LAST`, secondary by `rating_count DESC`, tertiary alphabetical

#### Marketplace Metadata
- **Published Date Display**: Always show agent published date in YYYY/MM/DD format on marketplace cards (shows "—" when null)

### Changed

- **Agent Form**: (refer to previous entries)

### Fixed

- **Marketplace API**: Removed explicit `Content-Type` header that was silently overwriting `Authorization` header in rating requests (#8d7f66d)
- **Marketplace Profile**: Back-fill `published_at` timestamp in `create_or_update_marketplace_profile()` for agents published before timestamp field existed (#2d6f20b)

## [0.3.14] - 2026-02-28

### Added

#### Agent Development Tools
- **Python Code Interpreter**: Execute Python code within agent conversations
  - Subprocess-based Python REPL tool with sandboxed execution
  - Automatic file system synchronization for generated outputs
  - Support for file uploads available to agent scripts
  - Dependencies: pandas, openpyxl for data processing

#### Provider-Side Tools
- **Provider-Aware Tool Injection**: Map generic tool names to provider-specific implementations
  - Support for OpenAI, Anthropic, Google, and Azure providers
  - Generic tool names: `web_search`, `image_generation`, `code_interpreter`, `file_search`
  - Provider-specific tool routing in `create_agent()` execution flow
  - `server_tools` JSON field added to Agent model (with migration)

#### File Download Support
- **Workspace Download Tool**: Download files from agent working directories
  - `download_url_to_workspace` tool for programmatic file retrieval
  - Working directory now computed for all agent executions (not just code interpreter)
  - File type detection with proper categorization for images and documents
  - Signed URL endpoint pattern for secure file downloads in agents and marketplace

#### Image Generation
- **Multimodal Image Output**: Handle AI-generated images within conversations
  - Image generation call blocks decoded from base64 and saved to working directory
  - Auto-registration of generated files for download and display
  - UI support for image renders in conversation history

#### Community Governance
- **Code of Conduct**: Adopted community conduct standards for contributors and users

### Changed

- **Agent File Management**: Attached files panel now refreshes automatically after agent responses without requiring page reload (#30c3331)
- **Agent Form UI**: Added Capabilities section with clickable tool cards showing provider compatibility

### Fixed

- **Marketplace**: Refresh attachments panel after agent generates files (#30c3331)

## [0.3.13] - 2026-02-28

### Added

#### Agent Marketplace
- **Agent Marketplace Platform**: Full marketplace system for publishing and discovering agents
  - Marketplace catalog page with search, filtering, and agent cards
  - Agent detail page with conversation history viewing
  - Chat page with simplified consumer experience
  - Profile management section for agent publishing
  - USER role for marketplace consumers
  - Marketplace visibility, profile, and conversation source models
  - MarketplaceService for catalog, profiles, and conversations management
  - Marketplace API router with dedicated endpoints

#### Media & Transcription
- **Audio/Video Processing**: Complete media management system
  - Media upload, storage, and management in repositories
  - Audio and video transcription with configurable services
  - Background task processing for media with polling
  - Transcription service selection in frontend
  - YouTube URL support for media import
  - Media deletion with automatic embedding cleanup
  - Chunking support for audio/video with min/max duration and overlap

#### MCP Integration
- **MCP Server Support**: Expose agents as MCP tools for external consumption
  - MCP server configuration and management
  - Agent-to-MCP-tool mapping system
  - MCP server handler with JSON-RPC 2.0 support
  - Authentication support for MCP servers
  - Connection testing endpoints for MCP configs
  - Documentation for implementing authentication in MCP servers

#### Testing Infrastructure
- **Testing Framework**: Comprehensive testing infrastructure
  - Integration tests for agents, apps, and repositories
  - Unit test suite with pytest fixtures
  - `@test` Copilot agent for test development assistance
  - Testing strategy documentation
  - Test coverage for core services

#### Access Control
- **Role-Based Access Control (RBAC)**: Enhanced permission management
  - VIEWER role implementation with read-only access
  - Role hierarchy system in frontend
  - Role-based access dependencies for all resources
  - Access validation for AI services and embedding services
  - Collaboration page UI improvements for all roles

#### Vector Database
- **Vector Database Abstraction**: Multi-backend vector store support
  - Per-silo vector database type selection (PGVector or Qdrant)
  - Qdrant backend support with metadata filtering
  - VectorStoreInterface abstraction layer
  - Frontend UI for vector database type selection
  - Enhanced error handling for empty documents

#### AI Service Features
- **Connection Testing**: AI service and MCP config validation
  - Connection test endpoints with timeout and validation
  - Resource cleanup after connection tests
  - Error logging improvements for MCP configs
  - Frontend connection test UI

#### Copilot Agents
- **Specialized Agents**: Enhanced development workflow
  - `@test` agent for testing assistance
  - `@oss-manager` agent for open-source governance
  - `@plan-executor` agent for structured plan execution
  - `@alembic-expert` agent for database migrations
  - `@git-github` agent with git handoff convention
  - `commit-and-push` skill for standardized git workflows

#### Documentation
- **Complete Documentation Overhaul**: Comprehensive project documentation
  - Architecture documentation (data flow, technology stack, design decisions)
  - AI & LLM integration guides
  - RAG system documentation
  - API reference documentation (internal and public APIs)
  - Authentication guide
  - Deployment guide
  - File processing reference
  - Environment variables reference
  - Role authorization reference

---
name: zotero
description: Work in the person's Zotero library together with them through the personal-pc MCP - find papers and books, read their full text and notes, add new ones by DOI / arXiv id / ISBN (or from fields), attach local PDFs, write reading notes, tag and file items into collections, and produce citations or BibTeX. Use when the person mentions Zotero, their library, references, citations, a bibliography, a paper or book to save, find, read, summarise or cite, or "what do I have on <topic>".
---

# zotero - one library, shared by the person and the agent

Status: v1 (2026-10-18). Tools: `zotero_*` on the personal-pc MCP. Config: `config/zotero.yaml` in the MCP repo.

## The idea
The person works in the Zotero window; the agent works through the MCP on the **same library**. Zotero is the
shared memory for documents: anything the agent finds, adds or concludes goes into Zotero where the person can see,
correct and keep it, instead of staying in a chat.
- Everything the agent adds is tagged **`mcp-added`** and, unless a collection is given, lands in the collection
  **`MCP inbox`**. The person reviews the inbox and files things away (or asks the agent to, with approval).
- The agent's reading notes are **child notes** under the item, so they sit next to the PDF.
- Nothing can be deleted or trashed through the MCP (L4); removing tags is also left to the person.

## Before the first call
1. `zotero_status`. Needed: `local_api: on` (reading) and, for any change, `key_in_place: true` with write access.
   - Local API off: the person turns on Zotero > Edit > Settings > Advanced > "Allow other applications on this
     computer to communicate with Zotero". Zotero must be running.
   - No key: the person makes one at https://www.zotero.org/settings/keys/new (personal library: library, notes,
     write) and adds the line `ZOTERO_API_KEY=<key>` to the secrets file shown in `key_file`. Never ask for the key
     in chat, never read the secrets file.
2. `operating_mode`: observer = read only; user = reads + L2 adds; supervisor = also L3 with the person's approval.

## Levels
| Tool | Level | What |
|---|---|---|
| zotero_search, zotero_item, zotero_collections, zotero_fulltext, zotero_cite, zotero_status | L0 | read |
| zotero_open | L1 | select the item (or open its PDF) in the Zotero window for the person |
| zotero_add, zotero_add_item, zotero_add_note, zotero_add_tags, zotero_create_collection | L2 | add only |
| zotero_file_items, zotero_update_item, zotero_attach_file | L3 | the person approves in the Tester |

## Recipes
**What do I have on X?** `zotero_search(query="X")`; if few hits, `everything=True` (all fields + indexed full
text). Narrow with `collection=` / `tag=` / `item_type=`. Report title, first author, year and key.

**Read / summarise a paper.** `zotero_item(key)` (fields, notes, attachment paths) -> `zotero_fulltext(key)`; page
with `start=` while the header says `next start=`. If not indexed, read the PDF from the attachment `file` path.
Save the summary with `zotero_add_note(key, text)` when the person wants it kept (Markdown: `# heading`, `- list`,
`**bold**`). Start notes with a heading such as `# Summary (agent, 2026-10-18)` so they are recognisable.

**Save a paper or book.** `zotero_add("10.xxxx/...")`, `zotero_add("arXiv:2101.00465")` or
`zotero_add("ISBN 978...")`, with `collection=`, `tags=` and optionally `note=` (why it matters). It refuses
duplicates of a DOI/ISBN already in the library and returns the existing item. No identifier (manual, report,
thesis, web page, instrument document): `zotero_add_item(item_type, fields)`.

**Attach a PDF from disk** (L3): `zotero_attach_file(local_path, parent_key=...)`; without a parent it becomes a
stand-alone item in the inbox. Only files inside `attach_roots` of the config (Downloads, Documents, OneDrive,
<your folder>) and of the listed types. It uses the person's Zotero storage quota: say how large the file is.

**Organise.** `zotero_collections` for the tree. New collection: `zotero_create_collection(name, parent=)`.
Move from the inbox: `zotero_file_items(keys, "Ptychography/Methods", remove_from="MCP inbox")` (L3). Tag:
`zotero_add_tags(keys, tags)`. Fix metadata: `zotero_update_item(key, {"title": ...})` (L3; the reply shows the old
values). Collections can be given by name, by path `Parent/Child` or by key.

**Cite.** `zotero_cite(keys)` = bibliography in American Physical Society style; `style="nature"`, `"apa"`, ...;
`format="citation"` for in-text, `"bibtex"` / `"biblatex"` / `"ris"` / `"csljson"` for exports to LaTeX etc.

**Show it to the person.** `zotero_open(key)` selects the item in their Zotero window; `pdf=True` opens the reader.

## Things to know
- Adds and changes go through zotero.org and appear in the Zotero window after its next sync (normally within a
  minute; the person can press the sync button). Right after an add, `zotero_search` (local) may not show it yet:
  use the key from the reply.
- Keys are 8 capital letters/digits (e.g. `ABCD2345`).
- Prefer the person's existing collections and tags over inventing new ones; ask before creating a new top-level
  collection.
- When the person asks for a reference list for a document, search the library first and cite what is there;
  only add new items after saying which ones.

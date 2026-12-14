# MCP server

KŌMA Studio ships a local [Model Context Protocol](https://modelcontextprotocol.io)
server so an AI agent (Claude Code, Claude Desktop, or any MCP client) can work on
the project open in the KŌMA window: read pages, look at them, translate, fix
translations, re-run stages and review the result.

Everything stays on your machine. The server listens on `127.0.0.1` only and
requires a token that changes every time KŌMA starts.

## Turning it on

1. Open **Settings → Integrations → Local MCP server** and enable it.
2. The card then shows the live endpoint and a ready-to-paste command, e.g.

   ```sh
   claude mcp add koma -- python "%APPDATA%\com.komastudio.desktop\mcp\koma_mcp_stdio.py"
   ```

3. Run that command once. The status line switches to *connected* when the agent
   makes its first request.

The setting is remembered across restarts. Setting `KOMA_MCP_ENABLED=1` in the
environment forces it on.

### Why a stdio proxy?

The sidecar picks a free port on each launch and the MCP token is generated per
process, so a static `http://…` URL in a client config would break after every
restart. While the server is enabled KŌMA writes `mcp-connection.json`
(`{url, token, pid}`) to its app data folder and copies `koma_mcp_stdio.py` next
to it. The proxy is a dependency-free Python script that re-reads that file for
every message, so the client keeps working across KŌMA restarts. When KŌMA is
closed the proxy still answers `initialize` and `tools/list` (from a cache) and
returns a clear "KŌMA is not running" error for tool calls.

Clients that speak Streamable HTTP directly can use the `url` and send
`Authorization: Bearer <token>` from the connection file instead.

## Tools

| Tool | What it does |
| --- | --- |
| `koma_status` | Server, desktop window and translation-queue status. |
| `koma_get_workspace` | Open pages, current stage per page, languages, stage models, run progress and last run report. |
| `koma_get_page` | Text regions of one page: id, box, OCR text, translation, notes, lock state. |
| `koma_view_page` | The original scan or the page rendered as it would export (JPEG, downscaled). |
| `koma_set_active_page` | Opens a page in the editor. |
| `koma_set_translations` | Rewrites translations by region id. Locked regions are skipped; a render text typed by hand is kept. |
| `koma_set_pipeline_options` | Source/target language, model per stage, stage on/off switches. |
| `koma_list_models` | Model options per stage and whether each is usable right now. |
| `koma_run_pipeline` | Runs the pipeline on every open page (same as the Run button). |
| `koma_run_page_stage` | Re-runs one stage (`detectText`, `recognizeText`, `getTranslations`, `segmentText`, `cleanImage`) on one page. |
| `koma_stop_pipeline` | Stops the current run. |
| `koma_qa_report` | Untranslated, empty or overflowing regions, leftover source script, missing glyphs and low contrast, using the editor's review rules. |
| `koma_next_translation_job` | Takes the next page waiting for the MCP agent translator (long-poll). |
| `koma_submit_translation` | Answers a translation job. |
| `koma_release_translation_job` | Gives a job back to the queue. |

Project tools are executed by the KŌMA window itself, so the window must be open;
they act on exactly what is on screen and every change is visible live.

## The agent as translator

Pick **MCP agent (Claude Code)** as the translation engine (in the stage selector,
or with `koma_set_pipeline_options` → `models.getTranslations = "mcp_agent"`).
During a run each page's OCR text is queued instead of being sent to a translation
service. The agent loops:

```
koma_next_translation_job  →  translate  →  koma_submit_translation
```

and the pipeline continues with cleaning and rendering as usual. A page waits up to
5 minutes for an agent to pick it up and 20 minutes for the answer
(`KOMA_MCP_AGENT_CLAIM_TIMEOUT` / `KOMA_MCP_AGENT_ANSWER_TIMEOUT`, in seconds).

The option only shows as available while the MCP server is enabled.

## A typical session

1. `koma_get_workspace`: see which pages are open.
2. `koma_set_pipeline_options`: set languages and choose `mcp_agent`.
3. `koma_run_pipeline`, then serve translation jobs until the run finishes.
4. `koma_qa_report` and `koma_view_page` (`layer: "rendered"`): review.
5. `koma_set_translations` or `koma_run_page_stage`: fix what needs fixing.

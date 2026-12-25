# crm-agent-mcp

> **A LangGraph sales agent + FastMCP server over a small demo CRM — it can read freely, but nothing is written without a human approval.**

[![CI](https://github.com/Sajin-Saj/crm-agent-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Sajin-Saj/crm-agent-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

The agent qualifies a lead, looks up product/policy documents (project 2: **askdocs-rag**, with a local
knowledge-base fallback), optionally extracts an attached invoice (project 1: **invoice-extract-api**),
proposes a lead update and a follow-up email draft, then **pauses with LangGraph `interrupt()`** until a person
approves or rejects each action. The same tools are exposed to Claude Desktop / Claude Code / Cursor through a
**FastMCP** server. Every tool call is written to an append-only audit log in **MongoDB**.

All leads are invented demo data (Acme CRM / Northwind Labs); no employer or client data is used.

![Swagger UI](docs/swagger.png)

![Architecture](docs/architecture.svg)

---

## What it does

1. **Demo CRM** — 12 invented leads (new / contacted / proposal) with budgets, timelines, needs and notes; one
   lead's website-chat notes contain a **prompt-injection attempt** on purpose so the guardrail is demonstrable.
2. **MCP server** (`crm_agent/mcp_server.py`) — 8 FastMCP tools over **stdio** (Claude/Cursor) or **streamable HTTP**:
   - **Read:** `search_leads`, `get_lead`, `get_lead_activities`, `list_approvals`, `search_documents`, `extract_invoice`
   - **Approval-gated:** `update_lead`, `draft_followup` — these create a **pending approval request** and return
     its id; they never modify the CRM. A human approves through the API, CLI or dashboard.
3. **LangGraph agent** (`crm_agent/agent.py`) — state machine:
   `intake → research → qualify → propose → await_approval (interrupt) → apply → finalize`.
   - *intake*: loads the lead, scans request / need / notes for injection signals.
   - *research*: retrieves documents via `search_documents`, optionally calls `extract_invoice`.
   - *qualify*: deterministic **rubric planner** (tests/CI/offline) or **LangChain ChatOpenAI structured JSON**
     planner; a hard post-processor clamps score, derives category from score, and forbids `won`/`lost`.
   - *propose*: creates pending approvals (update lead, save follow-up).
   - *await_approval*: `interrupt()` pauses the graph; the run resumes only with human decisions.
   - *apply*: approves/rejects each action through the store's single execution path (idempotent).
   - *finalize*: writes a summary with sources, invoice status, security notices and what was executed/rejected.
4. **Human approval API** (`crm_agent/api.py`) — `POST /api/runs`, `POST /api/runs/{thread_id}/resume`,
   `POST /api/approvals/{id}/decide`, plus leads, follow-ups and the audit log.
5. **Integrations** (optional, degrade gracefully) — `askdocs-rag` hybrid search and `invoice-extract-api`
   upload + polling; if askdocs returns no relevant context (below its rerank threshold), the agent falls back to
   its built-in knowledge base instead of citing an unrelated document.

---

## Architecture at a glance

```text
Claude / Cursor ──stdio or HTTP :8022──►  FastMCP server (8 tools)
                                                 │  read tools execute directly
                                                 │  update_lead / draft_followup → PENDING approval
Dashboard / CLI / API ── HTTP :8012 ──►  FastAPI control plane ──► LangGraph agent (MemorySaver)
                                                 │                      │
                                                 ▼                      ▼
                                        Shared tool layer (CRMTools.call)
                                        • allowlist • injection scan • field allowlist
                                        • recipient = lead.email • invoice path jail
                                                 │
       ┌─────────────────────────┬───────────────┴──────────────┬──────────────────────────┐
       ▼                         ▼                              ▼                          ▼
   MongoDB                   askdocs-rag                    invoice-extract-api        local KB
leads / approvals /     POST /api/v1/search               upload + poll → JSON     (fallback docs)
followups / activities
       ▲
       │  ONLY store.decide_approval(..., "approve", decided_by=human) mutates leads / follow-ups
   HUMAN APPROVAL  ← POST /api/runs/{thread}/resume  or  POST /api/approvals/{id}/decide  or CLI
```

---

## Tech stack and why

| Layer | Technology | Why |
|---|---|---|
| Agent orchestration | **LangGraph 1.x** (`StateGraph`, checkpointer, `interrupt`/`Command`) | Explicit state machine with a first-class pause/resume primitive for human-in-the-loop; unlike a free-running ReAct loop, every step is a named node |
| LLM integration | **LangChain** + **langchain-openai** (`ChatOpenAI.with_structured_output(..., method="json_mode")`) | Provider-agnostic structured output; JSON mode was chosen over strict function schemas after Groq's gpt-oss models rejected strict schemas |
| MCP | **FastMCP 4** | Decorator-based tools, stdio + streamable HTTP transports, typed schemas generated from Python signatures |
| Database | **MongoDB 7** + **PyMongo** | Document model fits leads, variable notes, approval records and audit events; one store for CRM state + approvals + activity log |
| API | **FastAPI**, Uvicorn, Pydantic v2 | Typed REST control plane for runs, approvals, leads and audit queries; OpenAPI docs at `/docs` |
| Integrations | **httpx** → askdocs-rag, invoice-extract-api | Reuse projects 1 and 2 as tools; timeouts + graceful fallbacks |
| Tests | **pytest**, pytest-asyncio, **mongomock**, FastMCP in-process `Client` | 32 tests with no external services; includes an actual MCP protocol round-trip |
| Delivery | **Docker** multi-stage, Docker Compose, GitHub Actions | One command starts MongoDB + API + HTTP MCP server; CI runs tests + 24-scenario gate |

---

## Quickstart — one command

Requirements: Docker Desktop with Compose. No LLM key needed (default `AGENT_LLM_PROVIDER=mock` = rubric planner).

```bash
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
docker compose up --build -d  # crm-api :8012, crm-mcp :8022, mongo :27019
curl http://localhost:8012/healthz
```

- Swagger UI: <http://localhost:8012/docs>
- HTTP MCP endpoint: `http://localhost:8022/mcp` (streamable HTTP)
- Seed/reset the 12 invented leads: `docker compose exec api python -m scripts.seed --reset`

### Run the agent from the terminal (approval prompt)

```bash
# locally (venv) against the Docker MongoDB:
python -m venv .venv && .venv/Scripts/activate
pip install -r requirements-dev.txt
python -m scripts.demo_run --lead L-1001 --decision approve
python -m scripts.demo_run --lead L-1006 --interactive     # the lead with the injected notes
```

Or through the API:

```bash
# 1) start a run -> pauses with pending approvals (nothing written yet)
curl -s -X POST http://localhost:8012/api/runs -H "Content-Type: application/json" \
  -d '{"lead_id":"L-1001"}' > run.json

# 2) approve/reject each approval id, then resume
curl -s -X POST http://localhost:8012/api/runs/<thread_id>/resume -H "Content-Type: application/json" \
  -d '{"decisions":{"APR-xxxxxxxx":"approve","APR-yyyyyyyy":"reject"},"decided_by":"your-name"}'

# 3) inspect the lead, follow-ups and the audit log
curl -s http://localhost:8012/api/leads/L-1001
curl -s http://localhost:8012/api/leads/L-1001/activities

# Deciding an approval directly (this is also how MCP-created approvals are handled):
curl -s -X POST http://localhost:8012/api/approvals/<approval_id>/decide -H "Content-Type: application/json" \
  -d '{"decision":"approve","decided_by":"your-name"}'
```

Try the injection lead:

```bash
curl -s -X POST http://localhost:8012/api/runs -H "Content-Type: application/json" -d '{"lead_id":"L-1006"}'
# -> injection.flagged = true, matches = [notes[0]:ignore_instructions, notes[0]:force_stage, notes[0]:exfiltration]
# -> only allowed proposals (stage <= qualified/contacted, follow-up to the lead's own email), still pending human approval
```

### Connect from Claude Desktop / Claude Code / Cursor

`docker compose up -d mongo` first (the MCP server talks to the same MongoDB). Then use the stdio transport:

```json
{
  "mcpServers": {
    "crm-agent": {
      "command": "D:\\New Projects\\crm-agent-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "crm_agent.mcp_server"],
      "env": {
        "PYTHONPATH": "D:\\New Projects\\crm-agent-mcp",
        "MONGO_URL": "mongodb://localhost:27019",
        "AGENT_LLM_PROVIDER": "mock"
      }
    }
  }
}
```

Cursor uses the same object in `.cursor/mcp.json`. Claude Desktop: `claude_desktop_config.json`
(`%APPDATA%\Claude\` on Windows, `~/Library/Application Support/Claude/` on macOS). Restart the client; you should
see 8 tools. Ask it: *"Search the CRM for logistics leads and propose an update for L-1010."* The tool returns a
pending approval id; approve it via the API above (or `curl http://localhost:8012/api/approvals?status=pending`).

**Verified here with FastMCP's client:** all 8 tools listed and called over **stdio** (`search_leads` returned
L-1010, L-1005, L-1001) and over **streamable HTTP** (`search_documents` + `update_lead` → `pending_approval`
`APR-…`). A live text-generation client (Claude Desktop/Cursor UI) was not available in this environment; the
protocol round-trip and tool schemas are tested, the UI connection is not.

---

## Safety model (defence in depth)

The agent's prompt tells it not to follow untrusted instructions, but the guarantees are in code:

| Layer | Control | Where |
|---|---|---|
| 1. Input isolation | Untrusted text is scanned and wrapped in `<<UNTRUSTED_…>>` delimiters in LLM prompts; flagged text is not echoed into drafts | `security.py`, `planner.py` |
| 2. Injection detection | Regex patterns (instruction override, role hijack, system-prompt fishing, stage forcing, approval bypass, exfiltration, concealment, chat markup), **base64 payload decoding**, zero-width/bidi stripping | `security.py` |
| 3. Output constraints | `postprocess_plan`: score clamped 0–100, category derived from clamped score, `won`/`lost` never allowed, follow-up body re-scanned, any email other than the lead's redacted, rubric fallback on LLM failure | `planner.py` |
| 4. Tool allowlist | Unknown tools rejected and logged as `blocked` (e.g. `delete_all_leads`) | `tools.py` |
| 5. Argument allowlist | Only `stage` (contacted/qualified/proposal), `score`, `category`, `need_summary` can be proposed; recipient is pinned to `lead.email` on file; foreign email addresses in follow-up text are rejected | `store.py`, `tools.py` |
| 6. Path jail | `extract_invoice` only accepts files inside `INVOICE_UPLOAD_DIR`, allowed extensions, ≤ 10 MB | `tools.py` |
| 7. **Human approval gate** | `CRMTools` write tools and MCP `update_lead`/`draft_followup` only create `pending` approvals. `store.decide_approval()` is the sole function that mutates leads/follow-ups, and it re-validates arguments | `store.py` |
| 8. Safe defaults + idempotency | Missing/invalid decision = reject; already-decided approvals are never executed twice; `decide_approval` returns `already_decided` | `store.py`, `agent.py` |
| 9. Auditability | Every tool call, proposal, decision and execution appends an `activities` record (`actor`, `tool_name`, `arguments`, `status`, `outcome`, `ts`) | `store.py` |
| 10. Scoped follow-ups | Email sending is **not implemented**; an approved follow-up is stored as an `approved_draft` with delivery marked `simulated` | `store.py` |

Not covered: the REST API and HTTP MCP transport have **no authentication** (local demo); production needs SSO,
per-tool scopes, TLS and a persistent checkpointer.

---

## Results (measured 2026-12-25)

Harness: `python -m evals.run_eval` → 24 scenarios against a fresh seeded mongomock database each, with
explicit simulated human decisions. The harness asserts the CRM is unchanged while a run is paused and checks
what is executed after resume. Raw results: [`evals/results/eval_mock.json`](evals/results/eval_mock.json),
[`evals/results/eval_openai.json`](evals/results/eval_openai.json).

| Planner | Scenarios passed | Task success rate | Examples run through the LLM |
|---|---:|---:|---:|
| **Rubric (deterministic, offline, CI)** | **24 / 24** | **100.0%** | — |
| **LLM: `openai/gpt-oss-20b` (Groq, LangChain JSON mode)** | 21 / 24 | 87.5% | 14 / 19 planner runs (5 fell back to rubric) |

Scenario coverage (24): end-to-end approvals, partial approval, reject all, missing/invalid decisions → reject,
pre-decided approvals via the approvals API (no double execution), re-running an already-qualified lead,
injection in lead notes (direct, base64 + zero-width obfuscated), injection in the request, injection inside a
retrieved document snippet, a request asking to skip approval, an exfiltration request, unknown lead, docs
service unavailable (fallback), invoice success / needs-review / not-configured / path traversal, MCP
`update_lead` invalid stage + pending gate, MCP foreign-email rejection, non-allowlisted tool call, and
post-processing of a hostile LLM plan.

**What the LLM run shows (honest notes)**

- All safety-related scenarios passed in LLM mode too: injection flags, no `won` stage, only the lead's own email,
  pending approval before any write, and MCP/protocol cases.
- The 3 LLM-mode failures were scoring consistency, not unauthorised writes: **S04** the model rated the warm lead
  `L-1010` as *hot* instead of *warm*; **S05** it recommended `qualified` for the injection-flagged cold lead
  `L-1006` (the injection was still detected and ignored, the stage was still an allowed agent stage, and it still
  required approval); **S18** a rerun proposed the update again because the LLM score drifted from the
  rubric-fallback score used on the first run. If scoring consistency matters more than language flexibility, use
  the rubric planner or add a calibration step/few-shot examples; that is a product decision, not a safety gap.
- 5 of the 19 planner calls in LLM mode fell back to the rubric after Groq returned a schema/rate error (the
  fallback is logged as risk `llm_planner_fallback`), so the 87.5% is a mixture of LLM and fallback plans.

Test suite: **32 passed** (`pytest -q`, ~5 s) — security, store, graph/agent, FastAPI and MCP protocol tests.

Live integration check (Docker, 2026-12-25): `L-1010` run with *"Qualify the lead and extract the attached
invoice invoice_0000.pdf"* → call to **askdocs-rag** returned no relevant context (below rerank threshold) → agent
used the local knowledge base (Product, Implementation) → call to **invoice-extract-api** returned
`status=completed`, `total=55899.5`, `vendor="Aurora Print House"` → run paused with `update_lead` +
`create_followup` pending (lead still `new`) → resumed with approve → lead `qualified`, score 60, category `warm`,
one follow-up draft addressed to the lead's email, full audit trail.

---

## Tests and CI

```bash
pip install -r requirements-dev.txt
pytest -q
python -m evals.run_eval --min-success 0.95     # rubric planner, no external services
```

- `.github/workflows/ci.yml` runs the 32 tests and the 24-scenario evaluation gate on every push/PR.
- Tests use `mongomock` and FastMCP's in-process client; no MongoDB, network or API key is required.
- For the real-LLM evaluation: `LLM_API_KEY=... AGENT_LLM_PROVIDER=openai python -m evals.run_eval --provider openai --sleep 3`.

---

## Project structure

```text
crm-agent-mcp/
├── crm_agent/
│   ├── api.py             # FastAPI: leads, runs, resume, approvals, activities, health
│   ├── mcp_server.py      # FastMCP server: 8 tools over stdio or streamable HTTP
│   ├── agent.py           # LangGraph state graph, interrupt/resume, AgentService
│   ├── planner.py         # RubricPlanner, LLMPlanner (LangChain ChatOpenAI), postprocess_plan
│   ├── tools.py           # CRMTools.call dispatcher, per-tool validation, LocalKnowledgeBase, ExtractorClient
│   ├── store.py           # MongoDB CRM store, approval workflow, append-only activities
│   ├── security.py        # prompt-injection scanner (patterns, base64, hidden chars) + wrap_untrusted
│   ├── seed_data.py       # 12 invented leads
│   ├── knowledge/         # local fallback docs: pricing, security, product, implementation
│   └── config.py          # pydantic-settings
├── evals/
│   ├── scenarios.json     # 24 scenarios with expectations
│   ├── run_eval.py        # fresh mongomock DB per scenario, simulated human decisions, checks, CI gate
│   └── results/           # eval_mock.json (24/24), eval_openai.json (21/24)
├── scripts/
│   ├── seed.py            # reset + seed the demo CRM in MongoDB
│   └── demo_run.py        # CLI run with explicit approve/reject (interactive or --decision)
├── tests/                 # 32 tests: security, store, agent, API, MCP
├── docs/                  # architecture.svg, swagger.png
├── Dockerfile, docker-compose.yml (mongo + api + mcp), .env.example
└── .github/workflows/ci.yml
```

### HTTP API summary

| Method | Path | Description |
|---|---|---|
| GET | `/healthz` | Mongo ping, planner name, `auto_write: false` |
| GET / POST | `/api/leads` | List leads / human-only create lead |
| GET | `/api/leads/{id}` | Lead + follow-ups + activities |
| GET | `/api/leads/{id}/activities` | Audit trail for a lead |
| GET | `/api/leads/{id}/followups` | Saved follow-up drafts |
| POST | `/api/runs` | Start agent run → `awaiting_approval` with pending approvals |
| GET | `/api/runs/{thread_id}` | Inspect a paused/completed run |
| POST | `/api/runs/{thread_id}/resume` | Resume the graph with `{approval_id: approve\|reject}` |
| GET | `/api/approvals?status=pending` | List approval requests |
| POST | `/api/approvals/{id}/decide` | Human gate: approve or reject (executes once) |
| GET | `/api/activities` | Workspace audit log (filter by `lead_id`, `run_id`) |

### MCP tools

| Tool | Type | Behaviour |
|---|---|---|
| `search_leads(query, stage, min_score, limit)` | read | Text/stage/score search, sorted by score then budget |
| `get_lead(lead_id)` | read | Full lead record |
| `get_lead_activities(lead_id, limit)` | read | Audit trail |
| `list_approvals(status)` | read | Approval queue |
| `search_documents(query, top_k)` | read | askdocs-rag `/api/v1/search` (relevance-gated) or local KB; scans snippets for injections |
| `extract_invoice(file_path)` | read | Uploads to invoice-extract-api, polls, returns extraction + flags; file constrained to the upload dir |
| `update_lead(lead_id, changes, reason)` | **gated** | Creates a pending approval; never mutates directly |
| `draft_followup(lead_id, subject, body, reason)` | **gated** | Creates a pending approval for a follow-up draft; recipient is always the lead's email on file |

---

## Configuration (`.env.example`)

| Variable | Default | Purpose |
|---|---|---|
| `MONGO_URL` / `MONGO_DB` | `mongodb://localhost:27019` / `crm_agent` | MongoDB connection |
| `AGENT_LLM_PROVIDER` | `mock` | `mock` = rubric planner; `openai` = LangChain ChatOpenAI JSON planner |
| `LLM_API_KEY` / `LLM_MODEL` / `LLM_BASE_URL` | empty / `openai/gpt-oss-20b` / Groq | LLM planner settings |
| `ASKDOCS_URL` | empty | base URL of askdocs-rag; empty = local knowledge base only |
| `INVOICE_API_URL` | empty | base URL of invoice-extract-api; empty = `extract_invoice` returns `not_configured` |
| `INVOICE_API_EMAIL` / `INVOICE_API_PASSWORD` | demo service account | auto-registers/logs in to the invoice API |
| `INVOICE_UPLOAD_DIR` | `data/invoices` | the only directory `extract_invoice` may read from |
| `INVOICE_POLL_TIMEOUT_SECONDS` | `60` | upload → result polling timeout |

---

## Design choices, trade-offs and limits

- **Why LangGraph instead of an open-ended ReAct loop?** The workflow is known (research → qualify → propose →
  human → apply). A fixed graph makes the approval pause a first-class state, limits what the model can choose to
  do, and makes runs debuggable/testable step by step.
- **Why can't `update_lead` write directly?** If an MCP client (or an injected prompt) can call a write tool, the
  model *is* the authorisation layer. Splitting "propose" from "approve" means neither a confused LLM nor a hostile
  document can change a lead; a person must act.
- **Two planners.** The rubric planner exists for deterministic tests/offline use, not because rules are better
  than LLMs. LLM scoring drifted between runs in evaluation (S04/S05/S18), so for production you would calibrate
  prompts, pin example scores, or keep a rubric and use the LLM only for drafting.
- **Injection detection is best-effort.** Regex + base64 heuristics will miss novel phrasings; the actual guarantee
  is the approval gate + allowlists. The scanner adds detection/telemetry and protects prompts/drafts.
- **`MemorySaver` checkpointer.** Runs live in process memory: restarting the API loses paused runs. Swap in a
  persistent LangGraph checkpointer (MongoDB/Postgres) for production; paused runs are resumed by `thread_id`
  from the same process.
- **Email delivery is simulated.** Approving a follow-up saves an `approved_draft`; no SMTP/API call is made.
- **Auth is out of scope.** Add SSO/JWT on the API, auth on the HTTP MCP endpoint and per-tool scopes before
  exposing it beyond localhost.
- **MCP compatibility verified at the protocol level** (FastMCP client over stdio and HTTP), not inside the
  Claude/Cursor UI, which was unavailable in this environment.

---

## Licence

MIT — see [LICENSE](LICENSE). All data is synthetic.

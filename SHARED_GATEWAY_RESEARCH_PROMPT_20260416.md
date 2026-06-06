# Research Prompt: AI_STATION Shared Gateway, Context Routing, and Supervisor Architecture

## Mission

You are conducting a deep architecture research study for a local-first agentic
AI platform called **AI_STATION**.

Your job is **not** to design a greenfield toy system. Your job is to research
the best practical path to evolve an already-working set of local services into
a **true shared gateway** for multi-agent access, retrieval, memory, routing,
and eventually safe OS-level task execution.

You have **no access to local files, code, or runtime state** beyond this
prompt. Treat the facts below as the authoritative project snapshot as of
**April 16, 2026**.

Your output should help us decide:

1. What the target shared-gateway architecture should be
2. How to migrate from the current prototype routing layer to that target
3. How to sequence the work so it improves reliability, token efficiency, and
   future agentic capability without overengineering the stack

---

## Executive Context

AI_STATION is a Windows 11, local-first, multi-agent environment that has
already undergone a major pivot:

- **FileMind** is now the system's semantic file/search layer, effectively the
  "librarian"
- **Mem0** is now the system's durable/cross-agent memory layer, effectively
  the "brain"
- **Bookmarks/X data** are indexed as a separate retrieval source
- **MemMachine** is now legacy and no longer the center of the design
- The canonical filesystem root is now **`C:\AI_STATION`**
- The broader strategy is to make agents more effective by using retrieval and
  live tools rather than raw token-heavy file dumps

The project's higher-level vision is to evolve from a set of useful local AI
tools into a **modular, local-first agentic operating system**, but the current
reality is stronger on **information retrieval** than on **true PC control**
and orchestration.

This research should help bridge that gap in a realistic way.

---

## Current Verified Stack

### FileMind

FileMind is the most mature component in the stack.

Current reality:

- Production-grade semantic/local file search system
- Rough current scale: about **2.9k files** and **~23k vector chunks**
- Hybrid retrieval built from:
  - dense embeddings with **BGE-M3**
  - **BM25** lexical search over the chunk corpus
  - metadata/path search
  - cross-encoder reranking
- API service exposed on **port `8072`**
- Gradio dashboard on **port `7860`**
- Full indexing pipeline exists:
  - scan -> extract -> chunk -> embed -> classify -> store
- Uses **Qdrant** as vector store
- Uses **SQLite + FTS5** for catalog/metadata
- Has a CLI with multiple subcommands

Important FileMind details:

- The project originally had older plans/docs around LanceDB and other earlier
  assumptions, but the **current real implementation uses Qdrant**
- The default supported embedding backend is:
  - `sentence_transformers` for BGE-M3 dense embeddings
- The current supported lexical path in the stable stack is:
  - **BM25**, not true end-to-end BGE sparse retrieval
- An optional experimental backend exists:
  - `flagembedding_experimental`
- That experimental backend is **not** the default at this time

### FileMind Benchmark Decision Already Made

This decision is already made and should be treated as a current constraint:

- The experimental backend is **faster**
- It did **slightly better** on a medium benchmark **without reranking**
- It had **mixed** results once reranking was included
- It also still depends on a split runtime/ops story across environments
- Therefore, the current decision is:
  - keep `sentence_transformers` as the default supported backend
  - keep `flagembedding_experimental` as opt-in only
  - treat BM25 as the supported lexical engine in the stable stack for now

This means your research should **not** assume "make the experimental embedder
the default" is the main next move.

### Mem0

Mem0 is live and active as the durable memory layer.

Current reality:

- Main service on **port `8060`**
- MCP server on **port `8061`**
- Policy is "broad guarded" writes
- Low-signal chatter is filtered out
- Durable writes require relatively high confidence
- Passive ingestion is live from:
  - Claude
  - Qwen
  - Gemini
- Kimi integration is configured but unverified due to CLI/path issues

### Context Layer / Integration Layer

There is already an integration layer project:

- Located conceptually as `ai_station_context`
- MCP server on **port `8070`**
- Includes:
  - `filemind_adapter.py`
  - `bookmark_adapter.py`
  - `context_service.py`
  - service/registry/runtime scripts

This is the closest thing to a gateway today, but it is **not yet a true shared
gateway**.

Current behavior is described as:

- mostly keyword-heuristic routing
- brittle intent detection
- no serious multi-source fusion
- no robust confidence-based fallback logic
- no unified cross-service response contract
- no proper observability layer

### Bookmarks / External Knowledge Source

There is a bookmarks/X dataset already indexed.

Audit reports disagree on exact size:

- one audit reports about **1,918 indexed items**
- another reports about **2,269 items**

Use this as a signal that the dataset exists and is meaningful, but do not
assume the exact number is critical unless your analysis depends on it.

### Other Services

- X API / bookmark-related local service on **port `8000`**
- MemMachine legacy service on **port `8080`**
- Shared Qdrant currently reachable at **`http://127.0.0.1:6333`**

---

## Hardware, OS, and Runtime Constraints

These constraints matter. Do not recommend architectures that ignore them.

- **OS:** Windows 11
- **GPU:** RTX 3080 Ti, 12GB VRAM
- **CPU:** Ryzen 9 5900X
- **RAM:** 32GB
- **Primary language/runtime:** Python
- **Current Python reality:** Python 3.14 is in use in parts of the stack
- **Local model runtime:** Ollama
- **Architecture preference:** local-first, privacy-preserving, practical
- **Protocol preference:** MCP is already valuable for token efficiency and live
  context access

You should assume:

- we prefer **localhost services** or local containers over cloud dependencies
- we want to avoid unnecessary enterprise complexity
- we want practical reliability, not abstract elegance
- we want modularity, but not "microservices for the sake of microservices"

---

## Current North-Star Goals

Research should optimize for these goals in order:

1. **Effortless navigation and retrieval**
   - agents should find the right files/facts/memories/tools with minimal token
     waste and minimal human handholding

2. **Token optimization**
   - retrieval and tool access should replace blind context stuffing
   - agents should stop hallucinating paths or enumerating giant directories

3. **Speed and reliability**
   - low-latency lookup
   - graceful degradation when a service is unavailable
   - faster recovery and safer rebuilds

4. **Persistence and continuity**
   - memory should survive sessions and agent boundaries
   - retrieval context should remain durable and explainable

5. **Agentic PC control**
   - long-term goal is to move from "information expert" toward a genuine local
     operating layer that can assist with real workstation tasks safely

---

## Current Problems / Gaps Identified by Audit

The following gaps were identified and should shape your research:

### 1. No True Shared Gateway

Right now, agents effectively need to know about multiple separate services:

- FileMind
- Mem0
- bookmarks/X tools
- context MCP layer
- legacy services in some cases

There is no single robust gateway that provides:

- unified access
- intelligent routing
- multi-source retrieval
- health-aware failover
- unified response schema
- observability

### 2. Routing Is Brittle

The current context layer behaves more like an if/else keyword router than a
true intent-aware orchestrator.

It lacks:

- confidence scoring
- learned or hybrid intent classification
- cross-source ranking/fusion
- fallback policy based on service health, source reliability, or cost

### 3. No Result Fusion Layer

There is currently no robust mechanism to:

- query FileMind + Mem0 + bookmarks together
- normalize scores
- merge results into one response
- preserve provenance/authority
- explain why a result was chosen

### 4. No Unified Response Contract

Each service returns different data shapes.

This makes it harder to:

- build reliable downstream agent tooling
- compare authority across sources
- add logging and observability
- add approval policies and audit trails

### 5. No Health-Aware Fallback

There is no strong strategy for behavior like:

- if FileMind is down, fall back to local grep/glob/path search
- if Mem0 is unavailable, degrade gracefully
- if bookmarks are stale, lower confidence instead of failing hard
- if Qdrant is unavailable, present partial-but-useful answers

### 6. No Lazy-Start / Switchboard Layer

This is already recognized as a gap.

The system does not yet have a polished layer that:

- starts services only when needed
- keeps hot components warm per session
- manages dependency ordering
- provides a switchboard-like access point for agents

### 7. Qdrant Scaling / Deployment Risk

One audit flags that the shared Qdrant usage is pushing beyond comfortable
local-only expectations, and recommends evaluating a Docker-backed service model.

Related FileMind concern already recognized internally:

- full rebuilds should move toward **alias-backed shadow rebuilds** with
  verify-then-swap and fast rollback

### 8. Structured Parser Gaps

Some important data sources are still ingested in a relatively naive way, rather
than through structured parsers:

- bookmarks/X dataset
- raw chat/session archives
- possibly other semi-structured local knowledge stores

This likely hurts retrieval quality, authority modeling, and routing.

### 9. Information Layer Is Stronger Than Action Layer

The system is currently much stronger at:

- finding information
- surfacing context
- unifying knowledge

than it is at:

- safely taking OS-level actions
- orchestrating cleanup or maintenance tasks
- acting like a true workstation supervisor

### 10. Documentation Drift

Older docs still reference earlier architectural assumptions, including:

- older paths
- older memory center-of-gravity
- older vector-store assumptions

Research should account for migration/governance patterns that reduce this kind
of drift going forward.

---

## Critical Constraints and Existing Decisions

Treat these as current ground truth unless your research explicitly argues why
they should change:

1. **Local-first is non-negotiable**
   - avoid cloud-first solutions
   - avoid heavy managed infrastructure assumptions

2. **Privacy matters**
   - data should remain on the local machine or strictly local network paths
   - any external-service recommendations must be clearly optional

3. **MCP is strategically useful**
   - it reduces token waste
   - it gives agents live context/tooling instead of raw guessing
   - recommendations should build on this, not ignore it

4. **FileMind should remain usable as a strong standalone subsystem**
   - the gateway should not make FileMind worse or more fragile

5. **The stable FileMind lexical path today is BM25**
   - do not assume true sparse BGE retrieval is already solved

6. **The next confirmed FileMind implementation priority is alias-backed shadow
   rebuilds for shared Qdrant**

7. **Avoid overengineering**
   - we do not want a Kubernetes-style answer
   - we do not want five infrastructure layers where one or two will do

8. **This system must support future multi-agent growth**
   - but the next step should still be incremental and practical

---

## What We Need You To Research

Research the best architecture and migration path for a **real shared gateway**
for AI_STATION.

Your analysis must cover the following major topics.

### A. Shared Gateway Architecture

Research and compare realistic patterns for turning the current prototype
integration layer into a true gateway.

You must address:

- whether the gateway should be:
  - an evolution of the current `ai_station_context` service
  - a new dedicated gateway service
  - or a layered combination
- whether the gateway should expose:
  - MCP only
  - REST only
  - or dual surfaces with one canonical internal contract
- how to structure:
  - routing
  - result fusion
  - provenance
  - health checks
  - service registry
  - session-aware/lazy startup

We need practical recommendations, not generic diagrams.

### B. Intelligent Routing

Research how a local-first gateway should classify or route requests between:

- FileMind
- Mem0
- bookmarks/X data
- future structured datasets
- direct filesystem/search fallbacks
- future OS-level action tools

Compare approaches such as:

- heuristic routing
- learned intent classification
- hybrid rules + confidence scoring
- planner/router model approaches
- multi-pass retrieval

We need a recommendation appropriate for:

- low latency
- local execution
- reliability over flashiness

### C. Multi-Source Retrieval and Result Fusion

Research the best design for:

- querying multiple local knowledge sources at once
- normalizing scores across heterogeneous sources
- ranking/fusing results
- preserving source authority and provenance
- returning one schema agents can consume reliably

We care about:

- explainability
- deterministic behavior where possible
- confidence signals
- source-specific strengths

### D. Unified Response Schema

Propose a robust response contract for the shared gateway that can represent:

- files/code/documents
- memories/facts/preferences
- bookmarks/external snippets
- health warnings
- fallback results
- tool/action candidates

The schema should support:

- source identifier
- authority/confidence
- timestamps/freshness
- snippets/highlights
- actionable links or follow-up handles
- traceability/provenance

### E. Health-Aware Fallback and Resilience

Research best practices for gateway behavior when services are degraded or
offline.

We need concrete design guidance for:

- dependency health checks
- startup readiness
- service warm-up
- fallback ranking/policies
- partial availability
- retry/circuit-breaker behavior
- user/agent-visible degradation semantics

### F. Lazy-Start / Switchboard Layer

Research how to implement a local "switchboard" or supervisor for services so
the system can:

- start services on demand
- keep hot ones warm
- surface readiness state
- manage local dependencies
- support multi-agent access cleanly

This should be grounded in Windows/local-first reality, not cloud orchestration
assumptions.

### G. Qdrant Service-Mode Migration

Research the most practical path to move from the current Qdrant usage toward a
more robust service-backed model if warranted.

Address:

- Docker-backed Qdrant on Windows
- local service mode vs embedded/local-only mode
- tradeoffs for multi-agent concurrency
- backup/snapshot strategy
- how alias-backed shadow rebuilds should work with the gateway
- what operational model best fits this workstation-scale environment

### H. Structured Parsers for High-Value Datasets

Research how the system should ingest structured or semi-structured datasets
instead of flattening everything into naive plain text.

Focus especially on:

- bookmarks/X data
- chat/session archives
- any other local semi-structured knowledge sources relevant to this type of
  workstation

We want guidance on:

- parser design
- metadata extraction
- chunking/indexing strategy
- how structured fields should influence routing and ranking

### I. Supervisor Agent / Action Layer

Research the architecture for a future **Supervisor Agent** that uses the
gateway and indexed tools to perform real local tasks safely.

Important:

- this is **future-facing but relevant now**
- we do **not** want a reckless automation layer

Research how such a supervisor should:

- discover and select tools
- use retrieval/memory context safely
- request approvals
- maintain audit trails
- operate in bounded modes
- handle cleanup/reorganization/consolidation workflows

Tie this back to the broader goal of moving from "information expert" to
"practical agentic workstation layer."

### J. Migration Roadmap

We do not just need a target design. We need a realistic phased plan.

Research should recommend the best sequence across:

- immediate next step
- short-term follow-up
- medium-term architecture consolidation
- future expansion toward PC control

This roadmap must account for the fact that:

- FileMind's next known infrastructure priority is alias-backed shadow rebuilds
- the gateway is currently the weak link
- we do not want to destabilize working components unnecessarily

---

## Explicit Questions We Need Answered

Answer these directly.

1. Should AI_STATION evolve the current context layer into the shared gateway,
   or create a new dedicated gateway service?
2. Should the shared gateway's canonical interface be MCP, REST, or a dual
   interface with one internal contract?
3. What is the best practical routing architecture for this local stack:
   heuristics, classifier, planner, hybrid, or something else?
4. How should multi-source result fusion work across FileMind, Mem0, and
   bookmarks?
5. What unified response schema should be used?
6. What should health-aware fallback look like when FileMind, Mem0, or Qdrant
   are unavailable?
7. How should lazy-start/switchboard orchestration be implemented on Windows for
   a localhost-first stack?
8. Is migrating Qdrant to a Docker-backed service model the right move now, and
   if so, what is the safest migration path?
9. How should structured parsers be introduced for bookmarks and chat/session
   archives?
10. What is the best architecture for a future supervisor/action agent that uses
    the shared gateway safely?
11. What are the top 3-5 implementation steps we should actually do next?

---

## What Good Recommendations Must Respect

Your recommendations must be:

- **local-first**
- **privacy-preserving**
- **Windows-practical**
- **token-efficient**
- **incremental**
- **observable**
- **explainable**
- **safe for multi-agent use**

Avoid recommendations that depend on:

- Kubernetes
- heavy cloud infrastructure
- managed enterprise control planes
- replacing the whole stack
- "just use a bigger model" as the main answer

---

## Deliverables Required

Return a comprehensive research report with:

1. **Executive Summary**
   - key conclusion
   - what we should build next
   - what we should not do yet

2. **Current-State Interpretation**
   - synthesize the system described here
   - explain the real bottleneck

3. **Architecture Options**
   - at least 3 viable approaches
   - pros/cons
   - complexity
   - operational fit for this environment

4. **Recommended Target Architecture**
   - concrete proposal
   - boundaries between FileMind, Mem0, gateway, and future supervisor
   - interface/protocol recommendations

5. **Routing and Fusion Design**
   - how intent detection should work
   - how multi-source retrieval should work
   - how provenance/confidence should work

6. **Resilience / Health / Switchboard Design**
   - readiness model
   - fallback rules
   - lazy-start/service supervision model

7. **Qdrant / Storage Deployment Recommendation**
   - whether to migrate now
   - how to do it safely
   - how this interacts with alias-backed shadow rebuilds

8. **Structured Parser Strategy**
   - what to parse first
   - what fields to preserve
   - how this changes retrieval quality

9. **Supervisor Agent Strategy**
   - capability boundaries
   - safety controls
   - how it should integrate with the gateway

10. **Phased Implementation Roadmap**
    - immediate
    - near-term
    - medium-term
    - longer-term

11. **Decision Table**
    - recommended choices for the major open questions

12. **Risk Register**
    - technical risks
    - operational risks
    - drift/documentation risks
    - scope creep risks

13. **Source List / Bibliography**
    - use real sources
    - prefer official docs, architecture writeups, technical references, and
      strong primary/near-primary material

---

## Research Quality Bar

Your work should be rigorous enough to drive implementation decisions.

Please do all of the following:

- use high-quality sources
- prefer official documentation and technical deep dives
- include comparisons, not just one-path advocacy
- give concrete reasoning, not generic slogans
- ground advice in the actual constraints described here
- call out where evidence is strong vs weak
- separate what is proven from what is inferred

If you recommend a specific technology or pattern, explain:

- why it fits this local stack
- why it is better than the obvious alternatives
- what implementation burden it introduces

---

## Final Instruction

Do **not** give a shallow "ideal architecture" answer.

We need a research-backed recommendation for the **best practical migration path
from the current brittle router/proto-gateway into a real shared gateway for a
local-first multi-agent system**, while preserving what already works and
supporting future safe action capability.

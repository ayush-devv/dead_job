# ADR-0004: Engine language and runtime

- **Status:** **Accepted** (29 November 2026)
- **Date:** 2026-11-29
- **Deciders:** project owner (chose Python 3.12+ with `uv`), architecture partner (recommendation)

## Context

ADR-0003 fixed the layers:
- **Spine:** a durable-execution library (DBOS).
- **Brain:** Claude Code headless.
- **Know-how:** Skills (markdown, language-neutral).
- **Hands:** engine MCP tools and Playwright adapters.
- **Interface:** a web console.

Everything except the skills and the brain is **code in one engine**, so this decides its language.

Forces:
- **Reuse:** JobSpy (multi-board discovery incl. Naukri, BF16) and Resume-Matcher (ATS scoring and PDF parsing, BF18/BF19, Apache-2.0) are **Python**. So are the reference prototype's helpers (ATS check, PDF render, IMAP inbox sync, email verification and sending). Resume import and output (ON2: PDF/DOCX/LaTeX/Markdown; C11: PDF/DOCX) need strong document libraries.
- **Spine:** DBOS supports Python, TypeScript (v2), Java (1.0) and Go (1.0). **SQLite as the system database is documented for Python (it's the default)**. For the other languages, only Postgres was confirmed. With SQLite, laptop mode (TM8, IN5) needs no database server.
- **Browser:** Playwright is official for Python, Node and Java. Node usually gets features first. Playwright MCP (a tier-2 candidate, ADR-0005) is a Node tool.
- **MCP server:** official SDKs exist for Python and TypeScript, and a Java SDK exists.
- **Install:** laptop mode on macOS, Linux and Windows (IN2), plus a server container (TM1).
- **Contributors:** software engineers. Most open-source job, agent and browser tools in the market scan are Python (AIHawk, ApplyPilot, JobSpy, Browser Use, Resume-Matcher).
- **Performance:** irrelevant. The workload is I/O- and LLM-bound.

## Options considered

| Criterion | **A. Python 3.12+ (with `uv`)** | B. TypeScript (Node) | C. Java |
|---|---|---|---|
| Reuse of JobSpy, Resume-Matcher and the prototype helpers | **Direct import** | Rewrite, or run them as Python side processes | Rewrite, or side processes |
| Document handling (ON2, C11, BF19) | **Strongest** (pypdf, pdfminer, python-docx, reportlab) | Adequate (pdf-lib, docx) | Adequate (PDFBox, POI) |
| DBOS spine | **Mature; SQLite documented**, so no database server on a laptop | Mature (v2). SQLite not confirmed, so likely Postgres | 1.0. Likely Postgres |
| Playwright | Official | Official, first to get features; Playwright MCP is native | Official |
| MCP server SDK | Official | Official | Exists |
| Laptop install on 3 OSes | **`uv`**: one small binary that also installs the right Python; `uvx snoozehire` | Node + `npx`, smooth | Needs a JVM, heavier |
| Server container | Easy | Easy | Easy (bigger image) |
| Type safety | Good with pydantic + pyright strict in CI | **Native** | **Native** |
| Web console | FastAPI (API) + a light UI (ADR-0008) | Best for a rich UI (React and friends) | Spring, heavier |
| Contributor reach in this niche | **Highest** | High | Lower |

## Decision (accepted)

**A. Python 3.12+, managed with `uv`.** It has the most reuse (three key components are already Python). It's the only option where DBOS's **SQLite mode is documented**, so laptop mode needs no database server. And it has the strongest resume and document handling.

Proposed stack, each part confirmed or swapped in later ADRs:

| Concern | Choice |
|---|---|
| Spine | DBOS for Python |
| Browser | Playwright for Python |
| MCP server | Official MCP Python SDK, served over local HTTP by the engine (ADR-0003) |
| Contracts | pydantic v2 models for the source, apply and connector contracts (X1–X5) |
| Console API | FastAPI; the UI technology is decided in ADR-0008 |
| Quality | pytest and pyright (strict) in CI on all 3 OSes (OS3) |

Node appears **only if** ADR-0005 chooses Playwright MCP for tier 2, and then as a side process.

## Consequences

- **Good:**
  - JobSpy and Resume-Matcher are imported directly instead of rewritten.
  - Laptop mode has no database server.
  - `uv` gives one-command, cross-OS installs.
  - The contributor pool is the largest for this niche.
  - The reference prototype's helpers can be ported, not reinvented.
- **Bad / costs we accept:**
  - Types are weaker than TypeScript or Java, so we enforce pydantic models and strict pyright in CI.
  - A rich web console may later want a TypeScript frontend. The engine stays Python and the UI talks to its API.
  - If Playwright MCP is chosen (ADR-0005), there are two runtimes on the server.
- **Revisit when:**
  - The DBOS spike shows SQLite mode isn't production-ready in Python. Then use Postgres in the server container, keeping SQLite for laptops only if it works.
  - Most contributions turn out to be web-console work. Then consider a separate TypeScript frontend.

## Challenges raised

- **"The owner is a Java backend engineer, so why not Java?"** Java works (DBOS Java 1.0, Playwright Java, an MCP SDK). But it gives up direct reuse of three Python components and SQLite-mode DBOS, and it's heavier to install on laptops. If the owner strongly prefers Java, C is viable. The cost is rewriting the ATS scoring and job-board discovery, or running them as side processes.
- **"TypeScript is better for agents."** That's true for frameworks that call model APIs, which we don't use (ADR-0003). Our brain is Claude Code, and the engine is mostly workflows, browser automation and documents, where Python is at least as strong.

## Sources (read 29 November 2026)
- DBOS languages and databases: [DBOS Transact for TypeScript v2](https://dbos.dev/blog/dbos-transact-v2-typescript), [What's new in DBOS, June 2026](https://dbos.dev/blog/new-in-dbos-june-2026), [August 2026](https://dbos.dev/blog/new-in-dbos-august-2026), [Python database integrations (SQLite default)](https://www.mintlify.com/dbos-inc/dbos-transact-py/integrations/databases), [DBOS docs index](https://docs.dbos.dev/llms.txt)

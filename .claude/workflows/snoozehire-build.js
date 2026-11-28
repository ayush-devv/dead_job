export const meta = {
  name: 'snoozehire-build',
  description: 'Build SnoozeHire offline scope (Stages 0-11): foundation, 10 parallel module builders, integration with end-to-end tests, 5-lens review, fixes, build report',
  whenToUse: 'Run from the repo root on the owner personal laptop. Follows docs/build/BUILD_BRIEF.md. Does not push.',
  phases: [
    { title: 'Foundation', detail: 'repo bootstrap, shared contracts, CI on 3 OSes' },
    { title: 'Build', detail: '10 module agents in parallel git worktrees' },
    { title: 'Integrate', detail: 'merge build branches, wire modules, end-to-end testbed tests' },
    { title: 'Review', detail: '5 independent read-only review lenses' },
    { title: 'Fix', detail: 'fix high and medium findings, re-test, at most 2 rounds' },
    { title: 'Report', detail: 'BUILD_REPORT.md with coverage matrix and manual live checklist' },
  ],
}

const ALL_MODULES = ['core', 'spine', 'resume', 'browser', 'mail', 'discovery', 'outreach', 'console', 'testbed', 'deploy']
const MODULES = (args && Array.isArray(args.modules) && args.modules.length) ? args.modules : ALL_MODULES
const SKIP_FOUNDATION = !!(args && args.skipFoundation)

const TEST_PATHS = {
  testbed: 'testbed/tests',
  deploy: 'engine/tests/deploy',
}

const str = { type: 'string' }
const strList = { type: 'array', items: { type: 'string' } }

const FOUNDATION_SCHEMA = {
  type: 'object',
  properties: { ok: { type: 'boolean' }, commit: str, summary: str, contracts: strList, problems: strList },
  required: ['ok', 'commit', 'summary'],
}
const MODULE_SCHEMA = {
  type: 'object',
  properties: {
    module: str, branch: str, commit: str,
    testsPassed: { type: 'boolean' }, testSummary: str, pyrightClean: { type: 'boolean' },
    filesChanged: strList, contractChangeRequests: strList, dependenciesNeeded: strList,
    deviations: strList, liveOnly: strList, todos: strList,
  },
  required: ['module', 'branch', 'testsPassed', 'testSummary'],
}
const INTEGRATE_SCHEMA = {
  type: 'object',
  properties: {
    ok: { type: 'boolean' }, commit: str, mergedBranches: strList, failingTests: strList,
    e2ePassing: strList, e2eFailing: strList, adrUpdates: strList, notes: str,
  },
  required: ['ok', 'mergedBranches', 'failingTests', 'notes'],
}
const FINDINGS_SCHEMA = {
  type: 'object',
  properties: {
    lens: str,
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          severity: { type: 'string', enum: ['high', 'medium', 'low'] },
          area: str, file: str, summary: str, fix: str,
        },
        required: ['severity', 'area', 'summary'],
      },
    },
  },
  required: ['lens', 'findings'],
}
const FIX_SCHEMA = {
  type: 'object',
  properties: {
    fixed: strList,
    notFixed: { type: 'array', items: { type: 'object', properties: { summary: str, reason: str }, required: ['summary', 'reason'] } },
    testsPassed: { type: 'boolean' }, commit: str,
  },
  required: ['fixed', 'testsPassed'],
}
const REPORT_SCHEMA = {
  type: 'object',
  properties: { reportPath: str, commit: str, headline: str, liveChecklist: strList, knownGaps: strList },
  required: ['reportPath', 'headline', 'liveChecklist'],
}

const COMMON = [
  'You are part of an automated multi-agent build of SnoozeHire, an open-source job-application agent.',
  'Read docs/build/BUILD_BRIEF.md in full before doing anything; it is your binding instruction set (ground truth, rules, layout, modules).',
  'Never push to any remote. Never use real accounts, real LLM calls or non-localhost network in tests.',
  'Never copy personal data from docs/private/ into the repo.',
].join('\n')

// ---------------- Foundation ----------------
let foundation = { ok: true, commit: 'skipped', summary: 'skipped by args.skipFoundation' }
if (!SKIP_FOUNDATION) {
  phase('Foundation')
  foundation = await agent([
    COMMON,
    'ROLE: Foundation agent. Work in the main checkout on branch main.',
    'Do implementation-plan Stage 0 and create everything marked FOUNDATION in BUILD_BRIEF.md section 3:',
    '1) uv workspace root pyproject.toml and engine/pyproject.toml (package "snoozehire", src layout, console script `snoozehire`, Apache-2.0, Python >=3.12). Declare ALL runtime and dev dependencies the modules in section 4 will need (e.g. dbos, playwright, mcp, fastapi, uvicorn, jinja2, python-multipart, sqlalchemy, alembic, pydantic, pydantic-settings, pyyaml, typer, httpx, keyring, cryptography, pypdf, pdfminer.six, python-docx, reportlab, python-jobspy, openpyxl, pytest, pytest-asyncio, ruff, pyright). Run `uv sync` and `uv run playwright install chromium`.',
    '2) engine/src/snoozehire/contracts/*.py exactly as listed in section 3, with complete pydantic models and typing.Protocol interfaces, docstrings that cite requirement IDs, and a working FakeDriver (scripted StepResults) in contracts/driver.py.',
    '3) engine/src/snoozehire/cli/__init__.py: Typer app that auto-discovers `snoozehire.<pkg>.cli` modules exposing `app`; `snoozehire --version` works.',
    '4) Empty package directories with __init__.py for every module path in section 3, plus engine/tests/<module>/ folders and a conftest.py with shared fixtures (synthetic persona "Asha Test", tmp SQLite URL).',
    '5) ruff + pyright strict config, pre-commit, GitHub Actions CI (lint, typecheck, tests on macos-latest, windows-latest, ubuntu-latest; DCO check), CONTRIBUTING.md (personal-device policy, DCO, no personal data), SECURITY.md, CODE_OF_CONDUCT.md, issue templates (portal broke, new portal, new source).',
    '6) Contract unit tests in engine/tests/contracts/. Ensure `uv run pytest` and `uv run pyright` pass.',
    '7) Make sure git user.email is the repo-local no-reply identity from BUILD_BRIEF rule 6, then commit on main with `git commit -s` (message "chore: bootstrap repo and shared contracts").',
    'Return ok=false with problems listed if anything blocks you.',
  ].join('\n'), { label: 'foundation', phase: 'Foundation', schema: FOUNDATION_SCHEMA })

  if (!foundation || !foundation.ok) {
    log('Foundation failed; stopping before module builds.')
    return { stage: 'foundation', foundation }
  }
  log(`Foundation committed ${foundation.commit}`)
}

// ---------------- Build (parallel worktrees) ----------------
phase('Build')
const modulePrompt = (m) => [
  COMMON,
  `ROLE: "${m}" module builder. You are in your own fresh git worktree created from main after the Foundation commit.`,
  `First run: git switch -c build/${m}`,
  `Implement the "${m}" row of BUILD_BRIEF.md section 4 completely, ONLY inside its owned paths, against the contracts in engine/src/snoozehire/contracts/ (read-only for you).`,
  'Read the ADRs and requirement IDs listed for your module before coding. Follow every rule in section 2.',
  'Write thorough tests (unit + fixture-based; testbed-style local HTTP where useful). Live-only code paths must exist but be gated behind config and pytest -m live.',
  `Before finishing: uv sync; uv run pyright on your paths; uv run pytest ${TEST_PATHS[m] || 'engine/tests/' + m}. Fix until green.`,
  `Commit on build/${m} with git commit -s (message "feat(${m}): ..."). Do not merge, do not push.`,
  'Return: branch, commit sha, test results, pyright status, files changed, exact contract change requests, dependencies needed (package + reason), ADR deviations, live-only items, todos.',
].join('\n')

const built = await parallel(MODULES.map((m) => () =>
  agent(modulePrompt(m), { label: `build:${m}`, phase: 'Build', schema: MODULE_SCHEMA, isolation: 'worktree' })))

const results = built.map((r, i) => r || { module: MODULES[i], branch: '', testsPassed: false, testSummary: 'agent failed or was skipped' })
const failedBuilds = results.filter((r) => !r.testsPassed).map((r) => r.module)
log(`Build done: ${results.length - failedBuilds.length}/${results.length} modules green` + (failedBuilds.length ? `; not green: ${failedBuilds.join(', ')}` : ''))

// ---------------- Integrate ----------------
phase('Integrate')
const integ = await agent([
  COMMON,
  'ROLE: Integrator. Work in the main checkout on branch main.',
  'Module build results (JSON):',
  JSON.stringify(results, null, 2),
  'Do BUILD_BRIEF.md section 5 fully:',
  '1) Merge every non-empty build/* branch into main in this order: core, spine, resume, browser, mail, discovery, outreach, console, testbed, deploy. Resolve conflicts carefully.',
  '2) Apply contractChangeRequests and dependenciesNeeded (update contracts/pyproject, then adapt callers). Finish or repair any module that reported failing tests.',
  '3) Wire the MCP tool registry, CLI groups, spine <-> modules, console <-> store.',
  '4) Write the end-to-end tests in engine/tests/e2e/ for every scenario listed in section 5 (FakeDriver, testbed, fake mail). They must pass.',
  '5) Record ADR deviations by editing the relevant docs/adr files (note under a "Build notes" heading), including the adapters/ location note for ADR-0011.',
  '6) uv run pytest and uv run pyright must be green. Commit on main with git commit -s ("feat: integrate modules and end-to-end tests"). Do not push.',
].join('\n'), { label: 'integrate', phase: 'Integrate', schema: INTEGRATE_SCHEMA })

// ---------------- Review + Fix loop ----------------
const LENSES = [
  { key: 'coverage', prompt: 'Requirements coverage: for every requirement ID in docs/requirements.md (including change-log additions), find the implementing code and test, or classify as live-only (legitimately needs real accounts) or MISSING. Report each MISSING or partially-implemented item as a finding (high if it is a hard requirement such as R1, S1-S7, SEC1, C3, PR-1).' },
  { key: 'security', prompt: 'Security: try to find ways untrusted page, post or email text could trigger sends, read mail, navigate off-domain, leak secrets into prompts or logs, bypass the submit gate (Enter key, JS, hidden submit, non-obvious buttons), cross member boundaries (TM9), or abuse the console/webhook (auth, CSRF, signature checks). Cite file and line.' },
  { key: 'exactly-once', prompt: 'Exactly-once and policy: try to break R1 (double submit/send after crash, retry, parallel runs), caps and budgets (S1, S6, T7), kill switch and auto-pause (H7), idempotency key handling and unique constraints, unplanned-submit backstop. Write and run quick throwaway tests locally if useful, but do not commit them.' },
  { key: 'quality', prompt: 'Code quality and test gaps: untested branches in critical paths, swallowed errors, missing type coverage, flaky tests, dead code, inconsistent contracts, docs that contradict code.' },
  { key: 'privacy', prompt: 'Privacy: scan the whole repo (git ls-files) for personal data (real emails other than the GitHub no-reply and example.com, phone numbers, salary figures tied to a person, names of companies from the owner job search, job IDs), secrets, tokens, or content copied from docs/private/. Every hit is a high finding.' },
]

const reviewRound = async (round) => {
  const reviews = await parallel(LENSES.map((l) => () => agent([
    COMMON,
    `ROLE: Reviewer (${l.key} lens), round ${round}. READ-ONLY: do not modify or commit any files in the repo.`,
    l.prompt,
    'Return concrete findings with severity, area, file (path:line when possible), summary and suggested fix. Return an empty list if you find nothing real.',
  ].join('\n'), { label: `review:${l.key}:r${round}`, phase: 'Review', schema: FINDINGS_SCHEMA })))
  return reviews.filter(Boolean).flatMap((r) => r.findings.map((f) => ({ ...f, lens: r.lens })))
}

const fixLog = []
let lastFindings = []
for (let round = 1; round <= 2; round++) {
  phase('Review')
  const findings = await reviewRound(round)
  const seen = new Set()
  const actionable = findings
    .filter((f) => f.severity === 'high' || f.severity === 'medium')
    .filter((f) => { const k = `${f.area}|${f.file || ''}|${f.summary}`; if (seen.has(k)) return false; seen.add(k); return true })
  lastFindings = findings
  log(`Review round ${round}: ${findings.length} findings, ${actionable.length} high/medium`)
  if (!actionable.length) break

  phase('Fix')
  const areas = [...new Set(actionable.map((f) => f.area))]
  for (const area of areas) {
    const group = actionable.filter((f) => f.area === area)
    const fx = await agent([
      COMMON,
      `ROLE: Fixer for area "${area}", round ${round}. Work in the main checkout on branch main (agents run one at a time, so no conflicts).`,
      'Fix these findings properly (code + tests), keep every rule in BUILD_BRIEF section 2:',
      JSON.stringify(group, null, 2),
      'Then run uv run pytest and uv run pyright; both must be green. Commit with git commit -s ("fix: ..."). Do not push.',
      'Report what you fixed and anything you could not fix with the reason.',
    ].join('\n'), { label: `fix:${area}:r${round}`, phase: 'Fix', schema: FIX_SCHEMA })
    fixLog.push({ round, area, result: fx })
  }
}

// ---------------- Report ----------------
phase('Report')
const report = await agent([
  COMMON,
  'ROLE: Reporter. Work in the main checkout on branch main.',
  'Write docs/build/BUILD_REPORT.md per BUILD_BRIEF.md section 7, using these inputs:',
  'Foundation: ' + JSON.stringify(foundation),
  'Module results: ' + JSON.stringify(results),
  'Integration: ' + JSON.stringify(integ),
  'Last review findings: ' + JSON.stringify(lastFindings),
  'Fix log: ' + JSON.stringify(fixLog),
  'Run uv run pytest and uv run pyright once more and record the real numbers. Include a requirement coverage matrix (ID -> done / live-only / missing) and the manual live checklist.',
  'Update docs/architecture.md status line and decision notes if anything deviated. Commit with git commit -s ("docs: build report"). Do not push.',
].join('\n'), { label: 'report', phase: 'Report', schema: REPORT_SCHEMA })

return { foundation, modules: results, integration: integ, fixes: fixLog, report }

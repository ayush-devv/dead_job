# Portal status matrix

Which apply adapters work today (X7). Status comes from real runs: an adapter
that fails repeatedly is marked degraded automatically (R4). Every adapter also
has offline fixture tests that run in CI on every change (X4).

| Adapter | Portal | Status | Last verified | Consecutive failures |
|---|---|---|---|---|
| `linkedin_easy_apply` | linkedin | untested | never | 0 |
| `greenhouse` | greenhouse | untested | never | 0 |
| `lever` | lever | untested | never | 0 |
| `workday` | workday | untested | never | 0 |
| `ashby` | ashby | untested | never | 0 |
| `naukri` | naukri | untested | never | 0 |
| `testbed` | testbed | untested | never | 0 |

**Status meanings**

- **working**: recent real runs succeeded
- **degraded**: repeated recent failures; runs fall back to tier 2 or park
- **broken**: failing; jobs on this portal are parked
- **untested**: not verified on a real portal yet (offline fixtures only)

Unknown portals are handled by the generic tier-2 flow and the
`playbook-unknown` skill; a success is proposed as a new adapter for review (X6).
Report a broken portal with the "portal broke" issue template.

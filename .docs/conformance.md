# Central contract alignment

Reviewed on **2026-12-14** against General and the Mastermind integration branch. Source and local fixtures cover parts of the current contract. The exact signed host and native qualification remains open.

## Corrections applied to the guides

| Earlier description | Current contract |
| --- | --- |
| Vendored policy snapshot is the effective authority | Central `.docs` / `general` owns the rules; the external pin identifies verification evidence only |
| Archive and mirror must always be enrolled together | Select archive, mirror or both. Reader accompanies mirror; readiness checks only declared capabilities |
| Saturn edits schedules, or paired schedules have separate UI controls | The consuming service owns schedule changes; a paired profile uses one enabled state and interval with separate status/receipts |
| Application update keeps disk preimages/spools for 24 hours | The central saved-copy contract requires transient memory/verified tmpfs and the operator's original ZIP for later recovery |
| Shared-agent release controls are part of service Settings | Host install/check/update belongs to `sudo servitor tui`; service Settings manages scoped links and functions |
| Current retrieval is Curator/context-indexing v1 | Weaver/Bibliotekar and `search-content.v2`; legacy storage/routes retain compatibility names |
| September live-provider and image checks describe today's stand | Such records are dated historical evidence; actual current deployment readiness must be observed |

## Remaining implementation and qualification gaps

| Finding | Central requirement | Inspected evidence and consequence |
| --- | --- | --- |
| Group update staging and rollback need exact-host verification | Part 03 §13.2 and Part 05 §34 require volatile update bytes and an effective ceiling | Core verifies its dedicated tmpfs before staging a ZIP, defaults to a 128 MiB update ceiling, and retains the durable job record. Verify the effective systemd, Compose and Nginx paths on the signed candidate. |
| Selective enrollment requires full consumer qualification | The 2026-10-05 decision and Parts 03/09/10 allow archive-only, mirror-only and paired profiles | Mastermind checks the enrolled scope and preserves archive availability in recovery intent. The browser edits only available pipelines. Local contract tests cover the three profiles. Qualify enrollment, schedules, archive denial and reader availability against the signed worker and Saturn. |
| Published producer tuple still needs consumer qualification | Parts 05/09/13 require signed compatible producer artifacts and host dependency verification | `.release/host-services.json` pins the published Kernel, Volt, Saturn and Chronos tags, source identities and manifest bytes. The release verifier pairs those pins and the signed host components with the producer contract evidence. The exact Mastermind host/native suite is still required. |
| Exact release qualification evidence is pending | Parts 00/12 require immutable effective policy and exact-candidate evidence | The catalog is pinned to General `118dff7`. Promotion requires the exact candidate's qualified images, signed-host checks and applicable Part 12 evidence. |
| Complete current deployment acceptance is unverified | Parts 04/06 require real health, native Runtime, recovery and relevant integration checks | Historical Linux/native/live-provider passes belong to their recorded sources. Weaver's 2026-10-02 record left its stack/Linux gates open; later UI fixtures do not close them. |

Record the exact applied rule, compatibility path and actual rollback evidence under the Part 00 divergence procedure. The current migration retains the existing registration, aliases and legacy signed manifests.

## Scope of this review

All Parts 00–13 were mapped to Mastermind's documentation domains in
[Governance](governance.md). The focused comparison covered ownership, UI workflows,
secrets, exposure, backup, updates, host dependencies, retrieval and evidence claims.
This is not a claim that every central requirement has passed implementation audit.
The seven-area impact review remains mandatory on the exact revision before a push.

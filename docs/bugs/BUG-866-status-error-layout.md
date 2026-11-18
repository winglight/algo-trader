# BUG-866: status-read errors still moved the execution action

## Follow-up on 2026-11-18

Retest found a remaining layout change in the Copilot plan dialog. The loading
message already occupied a permanent line, but the error paragraph was conditional.
A failed read inserted it, and the next read cleared it before awaiting the
response. This moved the execution buttons even when no execution state changed.

The new actual-component browser regression fails against frontend main
`0a2fda03678ada5f1d9675d6d441934d2db136da`: after a synthetic HTTP 409
`COPILOT_PLAN_REVALIDATION_FAILED`, the desktop execution button moves from
y=652.265625 to y=683.765625, a 31.5-pixel change.

The repair keeps an error region with a fixed height. Empty content is hidden
from assistive technology; a real error remains an alert and can be focused and
scrolled if its full text exceeds the region. Existing loading, request,
authorization and order-execution behavior is unchanged.

Frontend main commit: `e1c87db81cec6a5675a98ddf9b156b502ae9fabf`.

Validation on the repaired source:

- The isolated browser regression passes at 1400px and 390px. Button bounds stay
  equal before failure, while retry is pending and after successful recovery.
  At the mobile width the test first scrolls the actions into view, so the
  comparison excludes Playwright's automatic scrolling.
- Existing browser checks also pass: unrelated global events cause no reads;
  duplicate related pushes cause one read; closing drops queued reads; retained
  drafts, native receipt display, explicit execution and Escape/focus still work.
- Freshly compiled `TradePlans.test.tsx` passes, including pending-outcome
  recovery with the identical execution body and opening details without writes.
- Production build/typecheck, changed-file ESLint and `git diff --check` pass.
  Vite reports its existing large-chunk advisory and Node reports its loader
  deprecation warning. No claim of full-suite success is made.

## Bounded live observation

In the existing authenticated Chrome session, an already saved MNQ plan dated
2026-11-17 17:44 was opened only for reading. Its single status GET returned
HTTP 409 `COPILOT_PLAN_REVALIDATION_FAILED` in 540ms. The dialog displayed the
error and disabled execution. During a further approximately 86-second idle
observation, no additional plan request appeared. Network recording started
after the conversation was loaded, so it does not describe its earlier SSE or
history requests. The observed initiator asset was `index-u8AP7pNR.js`; its full
deployed Git revision was not established.

This is evidence for one rejected historical plan, not successful execution or
complete acceptance of BUG-866. The new layout repair was tested with synthetic
transport and has not been verified in the running deployment. The card returns
to retest after this follow-up; it must not enter the end node on these facts.

No new AI request, strategy/deployment creation, order, account/risk change,
production release or restart was performed. The diagnostic browser tab was
closed. Raw credentials, headers and conversation responses are not committed.

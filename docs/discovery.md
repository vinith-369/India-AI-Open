# Dellivery NDR Rescue — Discovery Note

**Placement:** 5 days with Ritu Malhotra, Head of Last-Mile Operations. **Source of truth for shipment state:** the TMS sandbox. This note is the scope we will build and defend.

## Users

| User | Job today | What they need from the pilot |
|---|---|---|
| Customer | Misses a COD delivery and gets a phone call, often too late | Chat in their language, fix the problem, get a clear confirmation |
| NDR desk (Fatima, ~40 people, Gurugram) | Calls from a spreadsheet | A live list, the thread, and a way to take over |
| Ops head (Ritu) | Owns RTO rate and brand retention | Contacted, resolved, rescued %, time to resolve, cost per rescue |
| Brand | Pays ₹150–₹200 per RTO | Fewer returns. No discounts promised in their name |

## Today's process

About 18% of COD orders fail on the first attempt. The courier writes an NDR: customer unreachable, bad address, delivery asked for later, refused, or cash not ready. The desk then calls. They reach about 35%, usually after the courier has already marked the shipment for return. A reached customer may give a new slot, a corrected address (house number, landmark, pincode), or agree to pay online. If they insist they never ordered, the desk marks RTO and does not argue. Abuse is closed politely. One follow-up, then the case sits with the desk. STOP means never message again.

The TMS is polled (50 per page). Its webhook drops events. It allows 30 requests per minute and returns random 500s. A retried reschedule without an idempotency key puts the same shipment on a courier's run twice.

North India replies in Hinglish (Roman) or Hindi script. Tamil Nadu replies in Tamil script. Many NDR rows have no preferred language.

## Success metrics

Four-week targets from the brief, on pilot brands:

| Metric | Baseline | Target |
|---|---|---|
| RTO rate | 31% | Below 24% |
| Re-attempt success | Not measured on the desk | Above 70% of re-attempts |
| Time to resolve | Calls land after the return is marked | Median under 2 hours; first message within 30 minutes of the NDR |
| Contact rate | ~35% of NDRs reached by phone | Share of NDRs with at least one outbound chat |
| Rescued % | Not measured | TMS-confirmed recoveries ÷ eligible NDRs. A recovery is a confirmed re-attempt, a confirmed address update, or a confirmed switch to prepaid. RTO and opt-out are not rescues |
| Cost per rescue | Unknown. Finance pushes back above ₹10 | Gemini token cost ÷ rescued shipments, labelled as model cost only |

The sandbox does not report whether the next attempt was delivered. Re-attempt success above 70% is a week-1 field metric. In the pilot, "rescued" means the TMS accepted the recovery write. We will not show 0% rescued just because delivery confirmation never arrives.

## Scope

- Poll open NDRs and accept `ndr.created` webhooks. One active conversation per AWB. A later NDR on the same AWB stays closed until ops reopens it.
- WhatsApp-style web chat. Same engine behind `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages`.
- Five workflows: not reachable, address, future delivery, refused, COD not ready. Reply in English, Hinglish, Hindi script, or Tamil script, matching the customer.
- Collect a slot (today to +3 days IST, no Sunday, morning / afternoon / evening), or an address with landmark and a pincode the TMS serves, or prepaid. Confirm, then write.
- Explicit "I never ordered this, cancel it" plus confirmation → RTO. Unsure cases go to ops. Abuse: one polite close, an ops contact, no TMS write. Off-topic: one redirect, then ops. Discount or refund: refuse, then offer re-attempt or return. No money off, no free delivery.
- Address correction completes with a confirmed `address_update` write only, matching the problem statement and sample address conversations. Do not ask for a slot or write an extra re-attempt.
- One localized reminder (`en`/`hinglish`/`hi`/`ta`), 3 hours (180 min, configurable per brand) after silence, leaving the thread open for replies by default (`REMINDER_AUTO_ESCALATE_MINUTES=0`; can be set positive to auto-escalate silent threads to `pending_ops`).
- STOP calls the TMS opt-out and stops all automation and manual ops replies (`400`), even if that call fails locally first (`OPT_OUT_TMS_PENDING` reconciled in background).
- Ops console: live polling (15s toggle), filters, thread, full timeline (including reminders, ops actions, policy refusals, and pincode/date rejections), takeover and resume (locked on `opted_out`/`resolved`/`closed`), and the metrics above including `Contacted / Resolved` and `Median time to resolve`.
- TMS client: pagination, pooled HTTP client, rate limit, safe `Retry-After` (seconds + HTTP-date), backoff on 500s and 429s, one idempotency key per logical write, payload-aware reconciliation when the response is lost.
- Fail-closed pincode serviceability check (`PINCODE_CHECK_UNAVAILABLE` hands to ops rather than accepting an unverified pincode) and explicit collection of missing slots and landmarks (never fabricates `"morning"` or `"Near landmark"`).
- Explicit cancellation/refusal (`NOT_MY_ORDER`, `CUSTOMER_REFUSAL`, `CUSTOMER_NOT_INTERESTED`) asks for confirmation before marking RTO.
- Off-topic messages get one redirect, then escalate to ops on the second consecutive unclear turn.
- Brand config that the agent reads: greeting, languages, allowed actions. Eval harness on the 300 samples, plus ₹ per rescue.
- Do not ask a language question at start when `preferred_language` is missing. Start the workflow immediately, detect the language from the customer's message, and reply in their language.

## Non-scope

Real WhatsApp, SMS, and outbound voice. Payment capture, refunds, discounts, courier allocation, route planning. Staff login and RBAC. A new TMS. Fine-tuning a model. More than one reminder. Automatic reopen of a closed AWB.

## Risks

| Risk | What we will do |
|---|---|
| Double reschedule when a 500 hides a success | Persist the idempotency key before the call. Retry with the same key. Read the shipment timeline before telling the customer it is booked |
| Address flow writes an unexpected extra TMS action | Complete the workflow on confirmed `address_update` only, matching the problem statement and gold file |
| Language menu blocks or eats the first answer | Do not ask a language question at start; detect language from each message and reply in it |
| Hindi or Tamil reply comes back in Roman letters | Reply in the script the customer used. That is also the bonus |
| Phone or address lands in Gemini or logs | Mask phones (all formats), emails, and keys. Strip `pending_payload` and stored addresses from LLM `workflow_state` and prior turns. Mask pincodes in logs. Keep TMS keys off the client and out of logs |
| Agent offers 10% off to save an RTO | Refusal is a fixed policy. The model cannot call TMS tools |
| Brand config is a table nothing reads | The workflow checks allowed actions and greeting before it speaks or writes |
| All Gemini keys are out of quota | Rotate keys. Tell the customer we will return. Do not invent a TMS success |

## Week 1, if this were live

First message within 30 minutes. Reply rate. Outcome accuracy against a sample of desk reviews. TMS write success versus double-books. Rescued %. RTO rate versus the 31% baseline. Model ₹ per rescue, with a finance note if it is above ₹10. Those are the numbers for the week-1 review with Ritu, separate from the sandbox demo.

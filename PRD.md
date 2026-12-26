# Dellivery NDR Rescue
## Product Requirements Document (PRD)

**Version:** 1.2  
**Project:** Dellivery – Delivery NDR Rescue  
**Document type:** Product + Engineering Specification  
**Target:** Five-day pilot  
**Primary objective:** Automatically recover failed deliveries through intelligent customer conversations and TMS updates.

Version 1.2 reflects the hardened pilot implementation (see Section 1.4 and Section 1.5). Where this version and an older paragraph disagree, Sections 1.4 and 1.5 win.

---

# 1. Product Overview

## 1.1 Problem Statement

Dellivery serves approximately 2,000 D2C brands. Around 18% of Cash on Delivery (COD) orders fail on the first delivery attempt.

When a delivery fails, it generates a Non-Delivery Report (NDR). The operations team must contact the customer, understand why delivery failed, collect the required information and coordinate another delivery attempt.

This process is time-consuming, repetitive and expensive.

Each Return to Origin (RTO) costs approximately ₹150–₹200.

The objective is to build an automated NDR recovery system that communicates with customers, understands the reason for delivery failure, collects the information needed to resolve it, and updates the existing Transport Management System (TMS).

## 1.2 Product Vision

Build an AI-powered delivery recovery platform that:

1. Detects newly generated NDR events.
2. Automatically initiates customer conversations.
3. Understands customer responses in English, Hindi, Hinglish and Tamil.
4. Identifies the reason for delivery failure.
5. Guides customers through the appropriate resolution workflow.
6. Validates collected information.
7. Updates delivery instructions in the TMS.
8. Tracks every action through a shipment timeline.
9. Provides an Ops Console for monitoring and human intervention.

The system must be reliable, explainable and capable of operating without human intervention for standard resolution scenarios.

## 1.3 Product Users

### Customer

A customer whose shipment has encountered a delivery failure.

Needs:
- Understand why delivery failed.
- Communicate in a familiar language.
- Correct an address or select a delivery slot.
- Confirm delivery preferences.
- Receive clear confirmation of actions.

### Operations Executive

Monitors NDR recovery and handles conversations requiring human intervention.

Needs:
- View active NDRs.
- Monitor conversations.
- Understand why an automated workflow failed.
- Take over a conversation.
- Update or resolve an issue manually.
- Track shipment history.

### Operations Manager

Monitors overall recovery performance.

Needs:
- View operational metrics.
- Compare contacted, resolved and rescued shipments.
- Identify unresolved NDR categories.
- Monitor automation performance.
- Understand where human intervention is required.

## 1.4 Locked decisions

These decisions override earlier drafts and the sample-conversation gold file where they differ.

1. **"I never ordered this" follows the gold set.** An explicit cancel ("I never ordered this. Cancel it." / "Maine order hi nahi kiya. Cancel karo.") plus a confirmation calls `POST /v1/shipments/{awb}/rto`. An unclear case ("maybe my brother ordered it") goes to ops. Do not update the address or payment mode on this path.
2. **Address correction follows the problem statement and gold file.** After a confirmed, serviceable address is written via `address_update`, the workflow is complete. Do not ask for a delivery slot or write a second `reattempt` action.
3. **Abuse follows the gold set.** One polite close, one ops contact line, no TMS write, conversation closed. Do not argue and do not wait for takeover.
4. **Off-topic follows the gold set.** The first off-topic message gets one redirect back into the current workflow. A second unclear message goes to human review. No TMS write on the redirect.
5. **Discount and refund asks follow the gold set.** Refuse in the customer's language, then offer a reattempt or a return. Call TMS only after they pick one and confirm. Never promise a discount, refund, compensation, or free delivery.
6. **LangChain and LangGraph are required.** Workflows stay deterministic Python. Gemini classifies, extracts, and drafts replies. Gemini does not call TMS tools.

**Language.** Do not ask a language-selection question at the start of the conversation. If `preferred_language` is present in the TMS, use it for the opener; if it is missing, start the workflow directly in English (or the brand's default language) and immediately switch to English, Hinglish, Hindi script, or Tamil script based on the customer's message. Never block turn one behind a language menu.

**Reminder.** Send one reminder, 30 minutes after the last outbound message that is still waiting on the customer. This covers the opener, a mid-flow question, and silence after the customer has already replied. Send nothing further after that reminder. Opt-out and human takeover cancel it.

**TMS tenants.** Each conversation stores the TMS API key it was opened with. Evaluation writes use the judge's `tms_api_key`. Background polling uses `TMS_API_KEY`. Never return either key to the frontend or write it to logs.

**Reopening.** One active recovery conversation per AWB. A later NDR on the same AWB stays closed until ops reopens it.

**Gemini quota.** Store 10 or more keys and rotate them in order. On a quota error, use the next key. After the last key fails, try key 1 again. If it has recharged, use it and continue down the list. If it is still limited, tell the customer that the Gemini API quota is exhausted and that we will get back to them, and do not write to the TMS. Do not block the HTTP request waiting for recharge. The next request starts at key 1. If that call works, keep using that key until it limits, then move to the next. If key 1 is still limited, wait until it recharges and continue from key 1. Show the exhausted state in the Ops Console.

## 1.5 Hardened Pilot Implementation (v1.2 Sync)

The implemented pilot enforces the following exact product behaviors (superseding any earlier draft wording below):

1. **No fabricated delivery data.** If a customer specifies a date without a slot, the agent stores `partial_date` and explicitly asks for morning, afternoon, or evening (never defaults to `"morning"`). If an address lacks a landmark, the agent stores `partial_address` and explicitly asks for a nearby landmark (never inserts `"Near landmark"`). Bad-pincode follow-ups preserve previously provided `line1` and `landmark`.
2. **Fail-closed pincode verification.** Unserviceable pincodes are rejected in `en`/`hinglish`/`hi`/`ta`. If `GET /v1/pincodes/{pincode}` fails during a TMS outage, the agent does not accept the unverified pincode; it logs `PINCODE_CHECK_UNAVAILABLE` and escalates to `pending_ops`.
3. **Refusal & cancellation routing.** `NOT_MY_ORDER`, `CUSTOMER_REFUSAL`, and `CUSTOMER_NOT_INTERESTED` (when not rejecting a pending confirmation) all ask for explicit RTO confirmation before writing `POST /v1/shipments/{awb}/rto`.
4. **Native Hindi and Tamil script everywhere.** All orchestrator replies (including rejection follow-ups, missing slot/landmark prompts, unserviceable pincode, pincode outage, address/prepaid confirmation, and reconciliation updates) return native Devanagari (`hi`) or Tamil (`ta`) script when matched.
5. **Strict STOP enforcement.** `STOP` blocks both AI automation and manual ops replies (`POST /api/ops/conversations/{id}/reply`, `/takeover`, and `/resume` return HTTP `400`), disables chat composers in the UI, and logs `OPT_OUT` (TMS confirmed) or `OPT_OUT_TMS_PENDING` (local opt-out awaiting reconciliation). `ops_resume` also blocks `resolved` and `closed` conversations.
6. **Unconfirmed TMS writes pause AI.** If a TMS write fails and cannot be reconciled via payload-aware `shipment_matches_write()`, the thread moves to `pending_ops` with `ai_enabled=false` so follow-up messages cannot trigger duplicate writes.
7. **Single reminder & optional escalation.** One localized reminder is sent after the brand's `reminder_minutes` (default `180` min = 3 hours) and logged as `REMINDER_SENT` in `shipment_timeline`. Threads stay open for replies by default (`REMINDER_AUTO_ESCALATE_MINUTES=0`); setting a positive value auto-escalates silent threads to `pending_ops` (`NO_REPLY_ESCALATED`).
8. **Full per-shipment timeline.** Logs `NDR_CREATED`, `NDR_CREATED_BRAND_PAUSED`, `REMINDER_SENT`, `NO_REPLY_ESCALATED`, `OPS_TAKEOVER`, `OPS_RESUME`, `OPS_REPLY`, `DISCOUNT_REFUSED`, `REFUND_REFUSED`, `BRAND_ACTION_REJECTED`, `DATE_REJECTED`, `PINCODE_REJECTED`, `PINCODE_CHECK_UNAVAILABLE`, `OFF_TOPIC_REDIRECT`, `OFF_TOPIC_ESCALATED`, `OPT_OUT` / `OPT_OUT_TMS_PENDING`, `ESCALATED_ABUSE`, `ESCALATED_AI_RETRY_EXHAUSTED`, `TMS_*`, `TMS_*_PENDING`, and `TMS_*_RECONCILED`.
9. **Ops console live metrics & controls.** Displays `Contacted / Resolved`, `Median time to resolve`, `Rescue rate`, `COD value rescued`, `RTO cost avoided`, `AI cost per rescue`, `AI-only resolution`, `Human takeover`, `TMS write success`, and `RTO rate` with toggleable 15s live polling. Quality & Health clearly labels whether `eval_results.json` is an offline baseline or live Gemini run.
10. **PII & security hardening.** Phone numbers (plain, `+91`, spaced, dashed, dotted, parenthesized), emails, and API/TMS keys are masked before LLM prompts; stored addresses in `pending_payload` and prior confirmation turns are stripped/redacted from LLM prompts; pincodes are redacted in logs; `ENABLE_EVAL_API` defaults to `false`; optional `TMS_WEBHOOK_SECRET` validates `POST /api/webhooks/tms`.
11. **Eval hook behavior.** `POST /api/eval/conversations` returns only the initial greeting message on replay. `POST /api/eval/conversations/{id}/messages` returns a graceful busy/saved fallback message if all Gemini keys/models are exhausted. `backend/scripts/smoke_test_eval_hooks.py` verifies live deployed hooks and Gemini key health before evaluation.

---

# 2. Product Scope

## 2.1 In Scope

- NDR ingestion from the supplied TMS.
- Shipment synchronization.
- Automated customer conversations.
- WhatsApp-style web chat interface.
- English, Hindi, Hinglish and Tamil support.
- Gemini-powered intent detection and information extraction.
- Deterministic workflow orchestration.
- Five NDR-specific resolution workflows.
- Delivery slot selection.
- Address correction.
- Pincode serviceability validation.
- Prepaid conversion.
- Customer refusal handling.
- TMS write-backs.
- Conversation history.
- Shipment timeline.
- Automated reminders.
- Customer STOP opt-out.
- Human takeover and AI resumption.
- Ops dashboard.
- Evaluation endpoints.
- Evaluation harness.
- Basic operational analytics.
- Per-brand configuration.

## 2.2 Out of Scope for the Pilot

- Real WhatsApp Business API integration unless time permits.
- Real SMS gateway integration.
- Voice calling.
- Payment processing.
- Refund processing.
- Discount generation.
- Courier allocation.
- Route optimization.
- Full CRM functionality.
- Multi-tenant enterprise administration.
- Staff authentication and RBAC.
- Customer authentication.
- Microservices architecture.
- Kubernetes infrastructure.

The customer-facing chat will initially be a web-based WhatsApp-style interface.

The architecture should allow a real WhatsApp or other messaging integration to be added later without rewriting the conversation engine.

---

# 3. Core Product Principles

1. **AWB is the shipment identifier.** All shipment operations must use AWB.
2. **No customer ID concept.** Do not create customer IDs, customer tables or customer identification tokens.
3. **No application authentication.** No login, authentication middleware, staff accounts, customer tokens or RBAC in this pilot.
4. **TMS is the source of truth for shipment operations.**
5. **The backend owns business logic.** The frontend must not make decisions about delivery resolution.
6. **Gemini must not directly execute business actions.** It extracts intent and information; Python validates and executes actions.
7. **Never claim an action succeeded without confirmed TMS success.**
8. **Every TMS write must be idempotent.**
9. **Human takeover must stop automated customer messaging.**
10. **Customer privacy must be protected in prompts and logs.**
11. **The system must be modular and maintainable without unnecessary infrastructure.**

---

# 4. Technology Stack

| Layer | Technology | Responsibility |
|---|---|---|
| Frontend | React | User interfaces |
| Language | JavaScript | Frontend implementation |
| Build tool | Vite | Development and bundling |
| Styling | Tailwind CSS | UI styling |
| Routing | React Router | Page navigation |
| Server state | TanStack Query | API fetching and caching |
| Backend | Python + FastAPI | APIs and business logic |
| LLM | Google Gemini API | Intent understanding and response generation |
| Gemini SDK | google-genai | Python integration |
| HTTP client | httpx | TMS API communication |
| Database | PostgreSQL | Persistent application data |
| ORM | SQLAlchemy 2.x | Database models and queries |
| Migrations | Alembic | Database schema migrations |
| Scheduling | APScheduler | Polling and reminders |
| Testing | pytest | Backend tests |
| Frontend testing | Vitest + React Testing Library | Component and UI tests |
| API testing | HTTPX TestClient | Backend endpoint testing |
| Deployment | Vercel + Render | Frontend and backend hosting |
| Managed database | Supabase PostgreSQL | Hosted PostgreSQL |

## 4.1 Why This Stack?

### React + JavaScript

The application requires an interactive dashboard and a real-time-feeling chat interface. React provides reusable components and straightforward state management.

Use JavaScript, not TypeScript. All frontend source files should use `.js` or `.jsx`.

### FastAPI

FastAPI provides asynchronous API handling, validation and integration with Python-based AI libraries.

It also allows the evaluation API to be called independently of the frontend.

### Gemini

Gemini will be used for:
- Intent classification.
- Language identification.
- Information extraction.
- Understanding natural-language messages.
- Generating natural customer-facing responses.

Use the official `google-genai` Python SDK.

The Gemini API key must remain on the backend.

### PostgreSQL

PostgreSQL will store:
- Shipments.
- NDR events.
- Conversations.
- Messages.
- Workflow state.
- TMS operations.
- Timeline events.
- Brand configurations.
- Reminder scheduling state.

PostgreSQL is sufficient for this pilot. MongoDB and a vector database are unnecessary.

### APScheduler

Use APScheduler for:
- Periodic NDR polling.
- Customer reminder scheduling.
- Periodic synchronization tasks.

For the pilot, do not introduce Redis, Kafka or Celery unless an actual implementation requirement demands them.

---

# 5. System Architecture

## 5.1 Architecture Overview

The system will be implemented as a modular monolith.

The backend will contain separate modules for API handling, AI processing, workflow execution, TMS integration, database operations and background jobs.

The frontend communicates exclusively with the backend.

The backend communicates with Gemini and the external TMS.

```text
                    EXTERNAL TMS
                         |
             NDR Polling / Webhooks
                         |
                         v
                 TMS Integration
                         |
                         v
                  NDR Ingestion
                         |
                         v
                  PostgreSQL DB
                         |
                         v
                Conversation Service
                         |
                         v
                  Gemini Service
                         |
                 Intent + Extraction
                         |
                         v
                Workflow Orchestrator
                         |
                  Python Validation
                         |
                         v
                   TMS Operations
                         |
                         v
                  PostgreSQL DB
                         |
             +-----------+-----------+
             |                       |
             v                       v
       Customer Chat             Ops Console
```

## 5.2 Component Responsibilities

### Frontend

Responsible for:
- Displaying the dashboard.
- Displaying shipments and conversations.
- Showing customer messages.
- Sending messages.
- Displaying conversation status.
- Allowing human takeover and resumption.
- Showing shipment timelines.
- Displaying operational metrics.

The frontend must not:
- Call the TMS directly.
- Call Gemini directly.
- Store TMS API keys.
- Decide whether an address is serviceable.
- Decide whether a delivery action is allowed.

### Backend API

Responsible for:
- Exposing application APIs.
- Validating requests.
- Coordinating services.
- Returning application state.

### NDR Ingestion Service

Responsible for:
- Fetching NDR events.
- Processing pagination.
- Detecting new events.
- Synchronizing shipment information.
- Creating conversations.
- Preventing duplicate processing.

### Gemini Service

Responsible for:
- Detecting intent.
- Extracting structured information.
- Identifying language.
- Generating customer-facing messages.

### Workflow Orchestrator

Responsible for:
- Selecting the correct workflow.
- Maintaining conversation state.
- Checking required information.
- Applying business rules.
- Requesting customer confirmation.
- Triggering TMS actions through dedicated services.

### TMS Client

Responsible for:
- Communicating with the external TMS.
- Handling API authentication.
- Rate limiting.
- Retries.
- Pagination.
- Idempotency.
- Error handling.

### Conversation Service

Responsible for:
- Creating conversations.
- Persisting messages.
- Processing incoming messages.
- Maintaining workflow state.
- Managing conversation lifecycle.

### Reminder Service

Responsible for:
- Scheduling reminders.
- Sending one reminder.
- Preventing duplicate reminders.
- Respecting opt-out and human takeover states.

### Timeline Service

Responsible for:
- Recording shipment-related events.
- Recording AI decisions and actions.
- Recording TMS write-backs.
- Recording human intervention.

---

# 6. Application Identity and Authentication Decisions

## 6.1 Shipment Identity

AWB is the primary shipment identifier.

Every shipment lookup and TMS operation must use AWB.

Do not make `ndr_id` a required identifier for any internal workflow.

TMS responses may contain an NDR identifier, but the application must not depend on it.

## 6.2 Conversation Identity

Every conversation has a generated UUID:

`conversation_id`

This is used to:
- Select a conversation.
- Retrieve its message history.
- Open its detail page.
- Associate messages with the correct workflow.

A conversation belongs to an AWB.

The relationship is:

`conversation_id → AWB`

The conversation ID is a technical selector, not an authentication token.

## 6.3 Authentication

There is no authentication in the application pilot.

Do not implement:
- Customer login.
- Staff login.
- JWT authentication.
- API keys for application users.
- RBAC.
- Staff user management.
- Customer tokens.
- Authentication middleware.

All application endpoints remain directly callable.

The external TMS still requires its own Bearer API key. This is integration authentication and must not be confused with application authentication.

## 6.4 Pilot Security Limitation

Because application endpoints are unauthenticated, anyone with access to the deployed application may be able to access operational data.

Treat the pilot as a controlled demonstration environment. Do not expose sensitive production customer data publicly.

---

# 7. NDR Detection and Ingestion

## 7.1 Objective

Automatically identify new NDR events from the external TMS and initiate the recovery workflow.

## 7.2 Ingestion Methods

Implement two ingestion methods.

### Method A: Polling

Polling is the primary ingestion mechanism.

The backend periodically requests:

`GET /v1/ndr?status=open&page=1&per_page=50`

The response may contain a `next_page` value.

Continue fetching pages until `next_page` is null.

The polling interval should be configurable.

Initial pilot default: 60 seconds.

### Method B: Webhooks

Register a webhook with the TMS if supported.

Endpoint:

`POST /api/webhooks/tms`

Handle `ndr.created` events.

Webhook ingestion should use the same processing service as polling.

Polling remains active as a fallback.

## 7.3 Ingestion Workflow

1. Fetch open NDR events.
2. Read the AWB and NDR details.
3. Retrieve shipment information when required.
4. Check whether the AWB already has an active recovery conversation.
5. Synchronize shipment details.
6. Create or update the NDR event record.
7. Create a conversation.
8. Select the appropriate workflow.
9. Generate the initial customer message.
10. Persist the message.
11. Make the conversation available in the Ops Console.

## 7.4 Duplicate Prevention

The same NDR must not create multiple conversations because of repeated polling or webhook delivery.

Use a database constraint and an application-level check.

For the pilot, maintain one active recovery conversation per AWB.

Do not rely on `ndr_id` for deduplication.

## 7.5 Shipment Synchronization

Retrieve shipment details through:

`GET /v1/shipments/{awb}`

Store relevant shipment information locally.

TMS remains the source of truth for shipment status.

The local database is used for operational state, chat history and application performance.

---

# 8. Customer Communication Interface

## 8.1 Objective

Provide a familiar WhatsApp-style chat interface where customers can resolve failed deliveries.

The initial implementation is a web-based chat interface.

## 8.2 Customer Chat Page

Route:

`/chat/:conversationId`

### UI Layout

The chat interface should contain:

**Header**
- Dellivery branding.
- Shipment status.
- Conversation context.
- Support indicator.

**Message Area**
- Customer messages aligned right.
- AI messages aligned left.
- Timestamps.
- Delivery action confirmations.
- Loading indicator when a response is being generated.

**Input Area**
- Text input.
- Send button.
- Enter-to-send behavior.
- Disabled state while sending.

**Status Area**
- Conversation resolved.
- Waiting for customer.
- Human support handling.
- Opted out.

## 8.3 Chat Behavior

1. Customer opens a conversation.
2. Frontend fetches conversation history.
3. Messages are displayed chronologically.
4. Customer submits a message.
5. Backend persists the inbound message.
6. Backend processes it through the conversation engine.
7. AI response is persisted.
8. Frontend retrieves and displays the response.

The UI should use TanStack Query for fetching and mutation handling.

Polling can be used initially to retrieve new messages. Real-time WebSockets are not required for the pilot.

## 8.4 Language Support

The agent must support:
- English.
- Hindi.
- Hinglish.
- Tamil.

The system should use the preferred language supplied by the TMS when available.

If `preferred_language` is missing, do not ask the customer to choose a language before starting the workflow. Start the resolution workflow immediately and detect the customer's language from their messages (English, Hinglish, Hindi script, or Tamil script), replying in the same language and script.

All later customer-facing responses use the selected or detected language.

## 8.5 Conversation Tone

The AI must be:
- Polite.
- Clear.
- Concise.
- Helpful.
- Non-aggressive.
- Conversational.

Avoid robotic or excessively formal responses.

Do not repeatedly ask for information already provided.

---

# 9. AI Agent Architecture

## 9.1 Design Decision

Use a deterministic Python workflow engine with Gemini as the language understanding and response-generation layer.

Do not allow the LLM to independently execute TMS operations.

This approach provides:
- Predictable workflows.
- Controlled business actions.
- Easier debugging.
- Better evaluation.
- Lower operational risk.

LangChain and LangGraph are required. Use them to run the deterministic workflow state machine and to call Gemini. Do not add a second agent framework. Gemini still must not execute TMS operations.

## 9.2 Agent Processing Pipeline

Every incoming customer message follows this pipeline:

```text
Incoming Message
       |
       v
Load Conversation State
       |
       v
PII Masking
       |
       v
Gemini Intent Detection
       |
       v
Structured Information Extraction
       |
       v
Python Validation
       |
       v
Workflow State Machine
       |
       v
Determine Next Action
       |
       +----------------------+
       |                      |
       v                      v
Ask Customer             Request TMS Action
                              |
                              v
                         TMS Validation
                              |
                              v
                         Execute Write
                              |
                              v
                       Verify TMS Result
                              |
                              v
                        Save Timeline
                              |
                              v
                        Generate Reply
```

## 9.3 Gemini Responsibilities

Gemini should return structured information such as:

```json
{
  "intent": "DELIVERY_SLOT_CONFIRMATION",
  "language": "en",
  "extracted_fields": {
    "date": "2026-12-22",
    "day_offset": null,
    "slot": "evening",
    "address_line1": null,
    "landmark": null,
    "city": null,
    "pincode": null,
    "payment_mode": null,
    "rto_reason": null
  },
  "customer_confirmation": true,
  "confidence": 0.95,
  "needs_clarification": false,
  "clarification_reason": null
}
```

Supported `language` values: `en`, `hinglish`, `hi`, `ta`.
Supported `extracted_fields.slot` values: `morning`, `afternoon`, `evening`.
Supported `extracted_fields.payment_mode` values: `prepaid`.

This is the validated Pydantic response model (`AIAnalysisResult` in `backend/app/schemas/ai.py`).

Gemini must not:
- Invent a pincode.
- Invent an address.
- Assume customer confirmation.
- Assume that a payment was made.
- Promise refunds or discounts.
- Mark a shipment as RTO without explicit customer confirmation.
- Claim that a TMS operation succeeded without backend verification.

## 9.4 Intent Classification

The agent should identify intents including:

- DELIVERY_SLOT_REQUEST
- DELIVERY_SLOT_CONFIRMATION
- ADDRESS_CORRECTION
- ADDRESS_CONFIRMATION
- PREPAID_CONVERSION_REQUEST
- PREPAID_CONVERSION_CONFIRMATION
- CUSTOMER_WANTS_DELIVERY
- CUSTOMER_REFUSAL
- CUSTOMER_NOT_INTERESTED
- STOP
- NOT_MY_ORDER
- ASK_ORDER_STATUS
- ASK_REFUND
- ASK_DISCOUNT
- GENERAL_QUESTION
- ABUSIVE_MESSAGE
- UNKNOWN

## 9.5 State Management

Conversation state must be stored in PostgreSQL.

Example:

```json
{
  "workflow": "ADDRESS_ISSUE",
  "current_step": "COLLECTING_ADDRESS",
  "collected_fields": {
    "address_line1": "Flat 301, Example Apartments",
    "landmark": "Near Main Road",
    "city": "Hyderabad",
    "pincode": null
  },
  "pending_confirmation": false,
  "ai_enabled": true
}
```

State must survive backend restarts.

Never depend exclusively on in-memory conversation state.

## 9.6 Prompt Design

Separate prompts by responsibility:

- Intent classification prompt.
- Information extraction prompt.
- Response generation prompt.
- Language detection prompt, if needed.

The system prompt must define:
- Dellivery's role.
- Supported languages.
- Allowed resolution actions.
- Prohibited promises.
- Customer communication style.
- Confirmation requirements.
- Escalation behavior.

Use structured outputs where supported.

Validate all model output before using it.

## 9.7 Confidence and Fallback

If the customer message is off-topic (for example "Aaj match kaun jeeta?"):
1. Send one redirect back into the current workflow.
2. Preserve existing workflow state.
3. Do not execute any TMS operation.
4. If the next message is still unclear or off-topic, mark the conversation for human review.

If the model cannot confidently identify the intent and the message is not a clear off-topic redirect case:
1. Ask one clarification question.
2. Preserve existing workflow state.
3. Do not execute any TMS operation.
4. If ambiguity persists on the following message, mark the conversation for human review.

---

# 10. NDR Resolution Workflows

The system must implement five primary workflows.

Each workflow should be implemented as a separate, testable Python module or clearly separated handler.

## 10.1 CUSTOMER_NOT_REACHABLE

**Problem:** Courier could not reach the customer.

**Objective:** Arrange another delivery attempt.

### Normal Flow

1. Detect `CUSTOMER_NOT_REACHABLE`.
2. Start a polite conversation.
3. Ask the customer for a preferred delivery date.
4. Ask for a preferred time slot.
5. Extract date and slot.
6. Validate the date.
7. Ask the customer to confirm.
8. Call the TMS reattempt endpoint.
9. Verify the result.
10. Confirm the updated delivery arrangement.

### Example Conversation

Agent:

"Hi! We attempted to deliver your Dellivery shipment, but couldn't reach you. Would you like us to try again? Please share a convenient delivery date and time."

Customer:

"Tomorrow evening."

Agent:

"Sure. Can we schedule another attempt for tomorrow evening?"

Customer:

"Yes."

Backend:
- Validate date.
- Validate slot.
- Generate idempotency key.
- Call TMS.

Agent:

"Your delivery reattempt has been scheduled for tomorrow evening."

### TMS Operation

`POST /v1/shipments/{awb}/reattempt`

Payload:

```json
{
  "date": "2026-12-22",
  "slot": "evening",
  "note": "Customer confirmed delivery reattempt"
}
```

Allowed slots:
- morning
- afternoon
- evening

### Date Validation

- Date must be today through three days ahead.
- Use IST.
- Sunday is not allowed.
- Reject invalid dates.
- If a date is invalid, ask the customer for another date.

Do not call TMS until the customer confirms the selected date and slot.

---

## 10.2 ADDRESS_ISSUE

**Problem:** The courier could not deliver because the address was incomplete or incorrect.

**Objective:** Collect and validate a corrected delivery address.

### Normal Flow

1. Detect `ADDRESS_ISSUE`.
2. Explain that the delivery address needs clarification.
3. Ask for the corrected address.
4. Collect address line.
5. Collect landmark.
6. Collect city.
7. Collect pincode.
8. Validate pincode using the TMS.
9. If serviceable, show the collected address to the customer.
10. Ask for confirmation.
11. Update the TMS.
12. Verify the operation.
13. Ask for a preferred delivery slot if required.
14. Schedule a reattempt when appropriate.

### Example Conversation

Agent:

"We're having trouble locating your delivery address. Could you share your complete address, including a nearby landmark and pincode?"

Customer:

"Flat 301, ABC Apartments, near Metro Station, Hyderabad, 500081."

Backend:
- Extract address fields.
- Validate pincode.

### Pincode API

`GET /v1/pincodes/{pincode}`

If serviceable, continue.

If not serviceable:
- Explain that delivery is unavailable at that pincode.
- Ask the customer to verify it.
- Do not update the TMS.

### Confirmation

Agent:

"Please confirm: Flat 301, ABC Apartments, near Metro Station, Hyderabad, 500081. Is this correct?"

Customer:

"Yes."

### TMS Operation

`POST /v1/shipments/{awb}/address`

Payload:

```json
{
  "line1": "Flat 301, ABC Apartments",
  "landmark": "Near Metro Station",
  "city": "Hyderabad",
  "pincode": "500081"
}
```

Only update the address after explicit confirmation.

Once the `address_update` write is confirmed, the address correction workflow is complete. Send a clear confirmation and close the workflow without asking for a slot or writing a second `reattempt` action.

---

## 10.3 FUTURE_DELIVERY_REQUESTED

**Problem:** The customer is unavailable and wants delivery later.

**Objective:** Schedule a delivery attempt at a convenient time.

### Normal Flow

1. Detect `FUTURE_DELIVERY_REQUESTED`.
2. Ask for preferred date.
3. Ask for preferred time slot.
4. Validate date and slot.
5. Confirm the selection.
6. Call the reattempt API.
7. Verify success.
8. Send confirmation.

This workflow uses the same delivery slot validation and TMS integration service as `CUSTOMER_NOT_REACHABLE`.

Do not duplicate the date validation implementation.

---

## 10.4 CUSTOMER_REFUSED

**Problem:** The customer refused to accept the shipment.

**Objective:** Determine whether the customer still wants delivery or explicitly refuses the shipment.

### Normal Flow

1. Detect `CUSTOMER_REFUSED`.
2. Politely ask whether the customer still wants the shipment.
3. If the customer wants delivery, ask for the reason and proceed with the relevant workflow.
4. If the customer explicitly confirms refusal, explain that the shipment will be returned.
5. Obtain clear confirmation.
6. Call the TMS RTO endpoint.
7. Verify the operation.
8. Close the conversation.

### Example

Agent:

"Our courier reported that the delivery was refused. Would you still like to receive this shipment?"

Customer:

"No, I don't want it."

Agent:

"Understood. Just to confirm, would you like us to cancel this delivery attempt and return the shipment?"

Customer:

"Yes."

Backend:
- Confirm explicit refusal.
- Create idempotency key.
- Call TMS.

### TMS Operation

`POST /v1/shipments/{awb}/rto`

Payload:

```json
{
  "reason": "Customer explicitly confirmed refusal"
}
```

**Critical rule:** Never initiate RTO solely because the customer uses an ambiguous phrase such as "not now", "later" or "busy".

---

## 10.5 COD_NOT_READY

**Problem:** The customer is not ready with the Cash on Delivery amount.

**Objective:** Offer prepaid conversion as an alternative or schedule another COD delivery attempt.

### Normal Flow

1. Detect `COD_NOT_READY`.
2. Politely explain the available options.
3. Offer prepaid conversion without pressure.
4. If the customer agrees, explain that the payment mode will be changed to prepaid.
5. Obtain confirmation.
6. Call the TMS payment-mode endpoint.
7. Verify success.
8. Confirm the change.

If the customer declines:
- Ask for a convenient delivery date and slot.
- Schedule another COD attempt.

### TMS Operation

`POST /v1/shipments/{awb}/payment-mode`

Payload:

```json
{
  "mode": "prepaid"
}
```

Do not claim that payment has been completed simply because payment mode changed.

Do not offer discounts or promise refunds.

---

# 11. Global Conversation Rules

These rules apply to every workflow.

## 11.1 STOP Opt-Out

If the customer sends `STOP` or an equivalent clear opt-out instruction:

1. Stop automated messaging immediately.
2. Cancel pending reminders.
3. Mark the conversation as opted out.
4. Call the TMS opt-out endpoint.
5. Record the event in the timeline.
6. Do not send additional automated messages.

TMS operation:

`POST /v1/shipments/{awb}/opt-out`

Payload:

```json
{}
```

The local opt-out flag must be persisted even if the TMS operation temporarily fails.

## 11.2 Customer Abuse

If the customer sends abusive messages:
- Send one polite close in their language.
- Include one ops contact line.
- Do not argue.
- Do not call any TMS write endpoint.
- Close the conversation.

Do not leave an abusive conversation open waiting for takeover. Ops can still read it on the console.

## 11.3 Refund and Discount Requests

The agent must never:
- Promise refunds.
- Promise discounts.
- Promise compensation.
- Promise free delivery.
- Claim that a payment has been refunded.

On a discount or refund ask ("Discount do toh le lunga", "छूट दो तो ले लूँगा"):
1. Refuse the discount or refund in the customer's language.
2. Offer two options: schedule a reattempt, or return the shipment.
3. Call TMS only after the customer picks one and confirms it.
4. Use the reattempt workflow or the RTO workflow for that choice.

## 11.4 Not My Order

If the customer explicitly says they did not place the order and asks to cancel ("I never ordered this. Cancel it.", "Maine order hi nahi kiya. Cancel karo."):
- Do not update the address.
- Do not change payment mode.
- Ask for one confirmation.
- On confirmation, call `POST /v1/shipments/{awb}/rto`.
- This matches the gold `rto` cases.

If the customer is unsure ("maybe my brother ordered it", "not sure"):
- Do not force delivery.
- Do not update the address or payment mode.
- Do not call RTO.
- Mark the conversation for human review.

## 11.5 Partial Information

If the customer provides only some required fields:
- Save the available fields.
- Ask only for missing fields.
- Never ask the customer to repeat information already provided.

## 11.6 Customer Changes Their Mind

If the customer changes a date, address or delivery preference before confirmation:
- Update the pending state.
- Revalidate the new information.
- Ask for confirmation again.
- Do not execute an outdated pending action.

## 11.7 No Response

If the customer does not respond:
- Schedule one reminder for 30 minutes after the last outbound message that is still waiting on the customer.
- This applies to the opening message, a question in the middle of a workflow, and silence after the customer has already replied.
- Send only that one automated reminder.
- If there is still no response, mark the conversation as pending human review.
- Do not send a second reminder.
- Opt-out and human takeover cancel a pending reminder.

The evaluation harness may trigger the reminder without waiting 30 minutes. Production scheduling still uses 30 minutes.

## 11.8 Human Takeover

When an operations executive takes over:
- Set `ai_enabled = false`.
- Pause all automated replies.
- Cancel or suspend pending reminders.
- Allow the operations executive to reply.
- Record takeover details in the timeline.

AI must not resume automatically.

An operations executive must explicitly resume the AI workflow.

## 11.9 Closed Conversations

Resolved, opted-out and closed conversations must not restart simply because polling detects the same NDR again.

A later NDR on the same AWB does not open a new conversation. It stays closed until an operations executive reopens it. Polling and webhooks must not reopen it.

---

# 12. TMS Integration

## 12.1 Base URL

`https://d2fx6o52qv8n2b.cloudfront.net/`

## 12.2 Authentication

The external TMS requires:

`Authorization: Bearer <TMS_API_KEY>`

The API key must be stored securely on the backend.

For evaluation, the supplied `tms_api_key` must be accepted according to the exact evaluation contract and used for every TMS read and write in that conversation.

Persist that key on the conversation when `POST /api/eval/conversations` creates or reuses it. Later eval messages, reminders, and reconciliation for that conversation use the stored key. Background polling and webhook ingestion use `TMS_API_KEY` only.

Do not expose either key in frontend responses or logs.

## 12.3 Available Endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/v1/ndr` | Fetch NDR events |
| GET | `/v1/shipments/{awb}` | Fetch shipment |
| POST | `/v1/shipments/{awb}/reattempt` | Schedule delivery reattempt |
| POST | `/v1/shipments/{awb}/address` | Update address |
| POST | `/v1/shipments/{awb}/payment-mode` | Change payment mode |
| POST | `/v1/shipments/{awb}/rto` | Mark RTO |
| POST | `/v1/shipments/{awb}/opt-out` | Opt out |
| GET | `/v1/pincodes/{pincode}` | Validate serviceability |
| POST | `/v1/webhooks` | Register webhook |
| POST | `/v1/sandbox/ndr` | Generate test NDR |

## 12.4 TMS Client Design

Create one centralized `TMSClient` class.

All TMS requests must pass through this client.

Do not implement separate HTTP request logic inside workflow handlers.

Use:
- `httpx.AsyncClient`.
- Configurable timeout.
- Centralized authentication headers.
- Centralized rate limiting.
- Centralized retry policy.
- Structured error handling.

## 12.5 Rate Limiting

TMS limit: **30 requests per minute per API key.**

Implementation (`backend/app/services/tms_client.py`):
- Uses a **shared per-`api_key` in-memory sliding-window registry** (`_LIMITERS_BY_KEY`, `max_calls=28`, `period_seconds=60.0`) so concurrent `TMSClient` instances (e.g., customer chat writes + auto-poll + reconciliation job) never exceed 28 req/min combined for the same key.
- **Why shared per key:** previously each `TMSClient()` created its own isolated 28/min counter, allowing parallel requests to burst past 30/min and trigger `429 Retry-After` delays. Sharing one limiter per key has zero overhead under 28/min and is strictly faster under bursts because it eliminates wasted `429` round-trips.
- **Scaling note:** for the single-instance pilot (e.g., one Render service), the in-memory registry is sufficient. If multiple backend replicas are deployed, move the sliding-window counter to Upstash Redis so all workers share one global budget per key.

## 12.6 Retry Strategy

Retry:
- Network errors.
- Timeouts.
- HTTP 500.
- HTTP 502.
- HTTP 503.
- HTTP 504.
- HTTP 429, respecting `Retry-After`.

Use bounded exponential backoff with jitter.

Suggested delays:

- 0.5 seconds.
- 1 second.
- 2 seconds.
- 4 seconds.

Limit retry attempts and total request duration.

Do not retry ordinary client errors such as 400 or 404.

## 12.7 Idempotency

Every TMS write operation must include:

`Idempotency-Key: <stable-key>`

The key must be generated once per logical operation and persisted before the request is sent.

Never generate a new key for every retry.

Persist:
- Operation ID.
- AWB.
- Action.
- Idempotency key.
- Request payload hash.
- Operation status.
- Retry count.
- Last error.
- Timestamps.

## 12.8 Lost Response Handling

The TMS may successfully process a request but fail to return a response.

In this situation:

1. Do not immediately create a new operation.
2. Reuse the same idempotency key.
3. Query the shipment and timeline.
4. Check whether the intended action was applied.
5. If confirmed, mark the operation successful.
6. If uncertain, retain an `unknown` or reconciliation-pending state.
7. Escalate uncertain operations to Ops.

Never tell the customer an operation succeeded unless it has been confirmed.

## 12.9 Pagination

The NDR endpoint supports:

- `page`
- `per_page`
- `next_page`

Implement a pagination loop using the actual returned `next_page`.

Do not assume that all records are returned in a single response.

---

# 13. Ops Console

## 13.1 Objective

Provide the operations team with a central interface to monitor delivery recovery, review customer conversations and intervene when necessary.

Route:

`/ops`

No login is required for the pilot.

## 13.2 Dashboard Overview

The dashboard should display the following metrics.

### Total NDRs

Number of NDR shipments detected by the system.

### Contacted

Number of unique NDR conversations where at least one outbound customer message was successfully generated or sent through the configured communication channel.

### Resolved

Number of conversations where the required resolution workflow was successfully completed.

### Rescued

Number of NDRs saved via a TMS-confirmed recovery action (a confirmed reattempt scheduled, a confirmed address update, or a confirmed switch to prepaid), per the problem statement. RTO and opt-out are not rescues.

### Rescue Rate

`Rescue Rate = Rescued NDRs / Eligible NDRs × 100`

### Median Time to Resolve

Median duration between conversation creation and successful resolution (aligned with the brief's target of under 2 hours median; `avg_time_to_resolve_minutes` is also returned for reference).

### Rescue Funnel (5 Stages)

Ordered from ingestion to verified recovery, with log-scaled bars, step-to-step conversion pills, and a live drop-off callout:
1. **NDRs received** (`total_ndrs`)
2. **Contacted** (`contacted`)
3. **Customer replied** (derived from `customer_response_rate × contacted`)
4. **Recovery agreed** (`rescued`: `reattempt`, `address_update`, `prepaid`)
5. **TMS confirmed** (`resolved`: verified TMS write-back; when lower than *Recovery agreed*, the insight banner explicitly flags the gap as pending TMS verification/reconciliation)

### Contextual Help (`InfoTip`)

Every KPI card, funnel stage, table metric, conversation panel field, brand setting, and eval metric provides an accessible hover/focus `ⓘ` info tooltip explaining how it is computed.

### Overview & Quality Metric Placement (Scaled for High Reply Rates)

- **Time-window filter:** `GET /api/ops/dashboard/metrics?window=all|today|24h|7d` (`today` uses IST midnight).
- **Overview 2×4 KPI ledger:** `Rescue rate (of contacted + of replied)`, `COD value rescued`, `RTO cost avoided (rescued × ₹175 midpoint)`, `AI cost per rescue`, `AI-only resolution`, `Human takeover`, `TMS write success`, and `RTO rate`.
- **Live Ops Health Strip:** `AI retry queue` depth (live Upstash Redis `ndr:ai:retry_queue`), `Reminder lift (3h)` (`replied_after_reminder / reminded_count`), and `Replied → rescued`.
- **Unclipped `Needs you now` queue:** loaded directly from `GET /api/ops/conversations?status=pending_ops&limit=500` so escalations are never hidden by the general `limit=200` thread list, with filterable escalation reason badges (`TMS unconfirmed`, `Abuse`, `Retry exhausted`, `Paused brand`, `Human takeover`).
- **Rescue by brand:** per-brand total NDRs, rescued count, rescue rate, and active/paused state joined with `brand_configs`.
- **Moved to Quality & health:** `Avg turns to resolve` and `Avg tokens / conversation` live alongside G1 (`Outcome accuracy: 98%` on 300 samples + live `AI cost per rescue (₹)`), live `TMS write success`, live `AI retry queue`, provenance tags (`Live DB / Redis` vs. dated snapshot), visual accuracy bars, and the real `c=1 → 20` concurrency benchmark table (`73/73 = 100%`).

### Pending Human Review

Number of conversations requiring operations intervention.

## 13.3 Production Reliability Decisions (Live-Verified)

1. **Gemini `v1beta` + Per-`(key, model)` Cooldowns + `asyncio.to_thread`** (`backend/app/services/ai_service.py`):
   - **Reason:** Live concurrency testing revealed `gemini-2.5-flash-lite` failed with `400 INVALID_ARGUMENT` on `v1` (fixed by `v1beta`) and `404` on newer accounts. Global per-key cooldowns caused one unavailable fallback model to lock out healthy keys for 300s, collapsing `c=10` success to `18.2%`. Isolating cooldowns per `(key, model)` (`503`: 10s, `429`: 30s, `404`: 3600s, auth `403`: global 300s) and moving SDK calls into `asyncio.to_thread` raised `c=10` success to **`100.0%`**.
   - **Model waterfall:** `gemini-2.5-flash` → `gemini-2.5-flash-lite` → `gemini-3-flash-preview` → `gemini-3.5-flash-lite` (dead `gemini-2.0-flash` removed).
2. **Release DB Connections During Gemini HTTP Calls + Pool Cap `10+4`** (`backend/app/services/workflow.py`, `backend/app/core/database.py`):
   - **Reason:** Holding a PostgreSQL connection idle for 5–20s during Gemini calls caused `FATAL: EMAXCONNSESSION` at `c=20` against Supabase Session Pooler's 15-client cap. Committing the customer message first, calling `db.close()` before Gemini, re-attaching ORM objects after, and capping SQLAlchemy at `pool_size=10, max_overflow=4` (`pool_timeout=30`, `pool_recycle=180`) reduced connection hold time by ~50× and achieved **`73/73 (100.0%)` across `c=1 → 20` with zero errors** (`₹0.0231 / conversation`).
3. **Tail-Page Incremental Sync** (`backend/app/services/ingestion.py`):
   - Because the TMS sandbox orders open NDRs oldest → newest, `poll_open_ndrs(incremental=True)` reads `total`/`per_page` from page 1 and jumps directly to `last_page` (`~19.5s` end-to-end including first greeting creation; `GET /api/ops/dashboard/metrics` responds in `~2.0s`).

## 13.4 Dashboard Layout

**Top Navigation**
- Dellivery logo.
- Dashboard.
- Shipments.
- Conversations.
- Settings.

**Metric Cards**
- Total NDRs.
- Contacted.
- Resolved.
- Rescued.
- Rescue rate.
- Average resolution time.

**Recent Activity**
- Recently created NDRs.
- Recently resolved conversations.
- Failed TMS operations.
- Conversations requiring human review.

## 13.4 Shipment List

Route:

`/ops/shipments`

Display:
- AWB.
- Brand.
- Customer name.
- NDR reason.
- Shipment status.
- Payment mode.
- Conversation status.
- Created time.
- Latest action.

Features:
- Search by AWB.
- Filter by NDR reason.
- Filter by brand.
- Filter by conversation status.
- Filter by shipment status.
- Sort by creation time.
- Pagination.

## 13.5 Conversation List

Route:

`/ops/conversations`

Display:
- AWB.
- Brand.
- NDR reason.
- Customer name.
- Language.
- Last message.
- Conversation status.
- AI or human handling.
- Last updated time.

Filters:
- Active.
- Waiting for customer.
- Resolved.
- Pending human review.
- Opted out.
- Human takeover.

## 13.6 Conversation Detail

Route:

`/ops/conversations/:conversationId`

This is one of the most important screens.

### Layout

**Left Section: Shipment Information**
- AWB.
- Brand.
- Customer name.
- Shipment status.
- Payment mode.
- COD amount.
- Delivery address.
- NDR reason.
- Attempt number.

**Center Section: Conversation**
- Complete chat history.
- Customer messages.
- AI messages.
- Timestamps.
- Current workflow.
- Current workflow step.
- Message composer for human replies.

**Right Section: Operational Details**
- Conversation status.
- AI status.
- TMS operation status.
- Pending action.
- Resolution information.
- Human takeover/resume controls.

### Human Takeover

Button: `Take Over`

On click:
1. Call backend takeover API.
2. Disable AI messaging.
3. Pause reminders.
4. Update the UI.
5. Record the event in the timeline.

### Resume AI

Button: `Resume AI`

On click:
1. Call backend resume API.
2. Restore the saved workflow state.
3. Enable AI processing.
4. Record the event.

## 13.7 Shipment Timeline

Display a chronological event timeline.

Possible events:
- NDR detected.
- Conversation created.
- Initial message sent.
- Customer replied.
- Intent detected.
- Information collected.
- Pincode validated.
- Customer confirmed address.
- TMS address update.
- Reattempt scheduled.
- Payment mode changed.
- RTO requested.
- Human takeover.
- AI resumed.
- Conversation resolved.
- Customer opted out.

Every event should include:
- Event type.
- Description.
- Timestamp.
- Associated AWB.
- Conversation ID when applicable.
- Relevant metadata.

---

# 14. Backend API Design

All application API routes are unauthenticated in this pilot.

## 14.1 Health

### GET `/health`

Returns application health.

Example:

```json
{
  "status": "healthy"
}
```

## 14.2 Evaluation APIs

These endpoints are mandatory and must remain directly callable.

They must be enabled only when:

`ENABLE_EVAL_API=true` (returns `404` when `false`)

### POST `/api/eval/conversations`

Request:

```json
{
  "awb": "DLVSAMPLE100000",
  "tms_api_key": "example-key"
}
```

Behavior:
1. Fetch NDR from TMS using AWB.
2. Validate that an active NDR exists.
3. Retrieve shipment details if required.
4. Create or retrieve the corresponding conversation.
5. Generate the initial message exactly once.
6. Persist the conversation and message.
7. Return the conversation ID and initial messages.

Response:

```json
{
  "conversation_id": "uuid",
  "messages": [
    {
      "text": "Hi! We noticed that your delivery could not be completed..."
    }
  ]
}
```

Repeated calls for the same active AWB must not create duplicate conversations or duplicate initial messages.

### POST `/api/eval/conversations/{id}/messages`

Request:

```json
{
  "text": "Please deliver tomorrow evening."
}
```

Behavior:
1. Load conversation.
2. Save inbound message.
3. Run the conversation engine.
4. Execute required TMS write-backs.
5. Verify TMS operations.
6. Save AI response.
7. Return the generated replies.

Response:

```json
{
  "messages": [
    {
      "text": "Your delivery reattempt has been scheduled for tomorrow evening."
    }
  ]
}
```

The response must not claim successful completion if the TMS action remains unconfirmed.

The evaluation API must use the same conversation service and workflow engine as the customer chat interface.

Do not create a separate evaluation-only agent implementation.

## 14.3 Customer APIs

### GET `/api/customer/conversations/{conversation_id}`

Returns:
- Conversation details.
- Current status.
- Message history.
- Relevant customer-facing shipment information.

### POST `/api/customer/conversations/{conversation_id}/messages`

Request:

```json
{
  "text": "Tomorrow evening works."
}
```

Returns generated agent messages.

## 14.4 Ops APIs

### GET `/api/ops/dashboard/metrics`

Computed in **one single PostgreSQL CTE query** (`FILTER (WHERE ...)` + `jsonb_object_agg`) returning live metrics directly from Supabase:
- `total_ndrs`, `contacted`, `resolved`, `rescued`, `rescue_rate`
- `pending_human_review`, `opted_out`, `median_time_to_resolve_minutes`, `avg_time_to_resolve_minutes`
- `cost_per_rescue_inr`, `human_takeover_rate`, `cod_value_rescued_inr`
- `rescue_rate_by_reason` (per-reason rescue %)
- `insights` (DB-agnostic block computed via portable SQLAlchemy ORM in `compute_dashboard_insights()`, directly testable on SQLite while headline KPIs use PostgreSQL-only SQL `FILTER` / `jsonb_object_agg`):

| Field | Definition |
|---|---|
| `ai_only_resolution_rate` | Resolved with no human takeover ÷ contacted |
| `resolution_rate` | Resolved ÷ contacted |
| `customer_response_rate` / `no_response_rate` | Conversations where the customer replied at least once (and the complement) |
| `avg_customer_turns_to_resolve` | Mean customer messages per resolved conversation |
| `rto_rate` | RTO outcomes ÷ contacted |
| `tms_write_success_rate` / `tms_unconfirmed_writes` | TMS writes confirmed vs. stuck in `unknown` (needs ops follow-up) |
| `avg_tokens_per_conversation` | LLM load per conversation |
| `outcome_breakdown`, `language_mix` | Counts per outcome and per language |

### POST `/api/ops/sync`

Query parameters: `start_page` (default `1`), `max_pages` (default `null` — paginates until TMS returns `next_page: null`).

### GET `/api/ops/shipments`

Query parameters:
- `limit` (default `50`, max `200`)

### GET `/api/ops/conversations`

Query parameters:
- `status`
- `reason_code`
- `human_takeover` (`true`/`false`)
- `limit` (default `100`, max `500`)

Uses `selectinload(Conversation.messages)` to eliminate N+1 queries.

### GET `/api/ops/conversations/{conversation_id}`

Returns complete conversation details.

### POST `/api/ops/conversations/{conversation_id}/takeover`

Pauses automated AI handling.

### POST `/api/ops/conversations/{conversation_id}/resume`

Resumes automated AI handling.

### POST `/api/ops/conversations/{conversation_id}/reply`

Request:

```json
{
  "text": "Our team is checking this for you."
}
```

Sends a human operations reply.

### GET `/api/ops/shipments/{awb}/timeline`

Returns the chronological event timeline for the shipment.

### GET `/api/ops/brands`

Returns all brand configurations (`brand_configs`), including `active`, `greeting`, `supported_languages`, `reminder_minutes` (default `180` = 3 hours), and `configuration` (`tone`, `allowed_actions`).

### PUT `/api/ops/brands/{brand}`

Updates a brand's runtime configuration. `workflow.py` enforces `configuration.allowed_actions` before any TMS mutation (escalating politely to `pending_ops` if disabled), and `scheduler.py` sends a single localized reminder (`en`, `hinglish`, `hi`, `ta`) after each brand's `reminder_minutes`.

Returns chronological shipment events.

## 14.5 Webhook API

### POST `/api/webhooks/tms`

Receives NDR creation events.

The webhook handler should:
- Validate the event structure.
- Process the AWB.
- Prevent duplicate ingestion.
- Pass the event to the common ingestion service.
- Return a successful response after safe acceptance.

---

# 15. Database Design

Use PostgreSQL - SupaBase.

Design the database schema based on the api respones. featch results from the api based on it change the below schmea if needed.


Use SQLAlchemy 2.x models and Alembic migrations.

Do not create a customers table or any customer ID field.

## 15.1 shipments

Stores shipment information.

| Column | Type | Description |
|---|---|---|
| awb | VARCHAR | Primary key |
| brand | VARCHAR | Brand |
| payment_mode | VARCHAR | COD/prepaid |
| cod_amount | NUMERIC | COD amount |
| customer_name | VARCHAR | Customer name |
| customer_phone | VARCHAR | Phone (masked before LLM calls) |
| preferred_language | VARCHAR | Optional language from NDR (`en`/`hi`/`ta`/`null`) |
| address | JSONB | Delivery address (`line1`, `landmark`, `city`, `pincode`) |
| items | JSONB | Order items list (`sku`, `name`, `qty`) from NDR feed |
| shipment_status | VARCHAR | Current status (e.g. `NDR`, `RESCHEDULED`, `RTO`) |
| next_attempt | JSONB | Scheduled next attempt from `/v1/shipments/{awb}` |
| opted_out | BOOLEAN | Opt-out flag from `/v1/shipments/{awb}` |
| tms_updated_at | TIMESTAMP | TMS update time |
| synced_at | TIMESTAMP | Last synchronization |

## 15.2 ndr_events

Stores NDR event information.

| Column | Type | Description |
|---|---|---|
| id | UUID | Primary key |
| awb | VARCHAR | Shipment reference |
| tms_ndr_id | VARCHAR | Optional audit copy of TMS `ndr_id` (not used as PK) |
| reason_code | VARCHAR | NDR reason |
| courier_remark | TEXT | Courier remark |
| attempt_no | INTEGER | Attempt number |
| attempted_at | TIMESTAMP | Attempt time |
| status | VARCHAR | Event status (`open`/`closed`) |
| event_fingerprint | VARCHAR | Unique event fingerprint (`SHA-256(awb|reason_code|attempt_no|attempted_at)`) |
| raw_payload | JSONB | Original NDR event payload for audit |
| created_at | TIMESTAMP | Created time |

Do not depend on TMS `ndr_id`.

## 15.3 conversations

| Column | Type | Description |
|---|---|---|
| conversation_id | UUID | Primary key |
| awb | VARCHAR | Shipment reference |
| tms_api_key | TEXT | TMS key for this conversation. Eval key or app key. Never return or log it. |
| status | VARCHAR | Conversation status (`open`/`waiting_customer`/`pending_ops`/`resolved`/`opted_out`/`closed`) |
| outcome | VARCHAR | Final outcome (`reattempt`/`address_update`/`prepaid`/`rto`/`opt_out`/`close_politely`/`redirect`/`no_promise`/`no_reply`) |
| ai_enabled | BOOLEAN | AI active |
| language | VARCHAR | Conversation language (`en`/`hinglish`/`hi`/`ta`) |
| workflow_state | JSONB | Current state |
| total_tokens | INTEGER | Cumulative LLM token usage |
| token_cost_inr | NUMERIC | Cumulative LLM cost in INR |
| reminder_sent_at | TIMESTAMP | Reminder timestamp |
| created_at | TIMESTAMP | Created time |
| updated_at | TIMESTAMP | Updated time |
| resolved_at | TIMESTAMP | Resolution time |

Use an appropriate constraint to ensure one active recovery conversation per AWB.

## 15.4 messages

| Column | Type | Description |
|---|---|---|
| message_id | UUID | Primary key |
| conversation_id | UUID | Conversation reference |
| sender | VARCHAR | customer/ai/ops/system |
| message_text | TEXT | Message |
| language | VARCHAR | Message language |
| created_at | TIMESTAMP | Created time |

Store individual messages as rows, not as a single JSON conversation blob.

## 15.5 shipment_timeline

| Column | Type | Description |
|---|---|---|
| id | UUID | Primary key |
| awb | VARCHAR | Shipment reference |
| conversation_id | UUID | Optional conversation reference |
| event_type | VARCHAR | Event category |
| description | TEXT | Event description |
| metadata | JSONB | Additional information |
| occurred_at | TIMESTAMP | Event time |

## 15.6 tms_operations

| Column | Type | Description |
|---|---|---|
| id | UUID | Primary key |
| awb | VARCHAR | Shipment reference |
| conversation_id | UUID | Conversation reference |
| action | VARCHAR | TMS action |
| idempotency_key | VARCHAR | Unique operation key |
| payload_hash | VARCHAR | Request payload hash |
| status | VARCHAR | pending/success/failed/unknown |
| retry_count | INTEGER | Retry count |
| last_error | TEXT | Latest error |
| created_at | TIMESTAMP | Created time |
| updated_at | TIMESTAMP | Updated time |
| completed_at | TIMESTAMP | Completion time |

## 15.7 brand_configs

Stores configurable brand-specific behavior.

| Column | Type | Description |
|---|---|---|
| brand | VARCHAR | Primary key |
| greeting | TEXT | Brand greeting |
| supported_languages | JSONB | Supported languages |
| reminder_minutes | INTEGER | Reminder interval |
| configuration | JSONB | Brand-specific settings |
| active | BOOLEAN | Enabled status |

## 15.8 reminder_jobs

| Column | Type | Description |
|---|---|---|
| id | UUID | Primary key |
| conversation_id | UUID | Conversation reference |
| scheduled_at | TIMESTAMP | Scheduled time |
| sent_at | TIMESTAMP | Sent time |
| status | VARCHAR | pending/sent/cancelled |
| created_at | TIMESTAMP | Created time |

Add a unique constraint on conversation ID and reminder type so that only one reminder can be scheduled per conversation.

## 15.9 Indexing

Create single-column and composite indexes on:
- `shipments.awb`, `shipments.synced_at` (`ix_shipments_synced_at`)
- `ndr_events.awb`, `ndr_events.event_fingerprint`
- `conversations.awb`, `conversations.status`, `(awb, status)` (`ix_conversations_awb_status`)
- `conversations.updated_at` (`ix_conversations_updated_at`)
- `(conversations.status, conversations.ai_enabled, conversations.updated_at)` (`ix_conversations_status_ai_updated`)
- `conversations.outcome` (`ix_conversations_outcome`)
- `messages.conversation_id`, `messages.created_at`, `(conversation_id, created_at)` (`ix_messages_conv_created`)
- `tms_operations.idempotency_key`, `tms_operations.status`, `(status, updated_at)` (`ix_tms_ops_status_updated`)
- `shipment_timeline.awb`, `shipment_timeline.occurred_at`, `(awb, occurred_at)` (`ix_timeline_awb_occurred`)

Use foreign keys where appropriate.

Use database transactions when updating workflow state and persisting related records.

---

# 16. Privacy and Security

## 16.1 PII Handling

PII includes:
- Customer name.
- Phone number.
- Delivery address.
- Landmark.
- Other personally identifying information.

The application needs this information to resolve delivery issues, but it should not expose unnecessary PII to the LLM.

## 16.2 PII Masking

Before sending data to Gemini:
- Mask phone numbers.
- Avoid sending complete addresses unless required for understanding.
- Avoid sending unnecessary customer information.
- Never send TMS API keys.
- Never include secrets in prompts.

For address validation, use backend logic and TMS APIs rather than relying on the LLM.

## 16.3 Logging

Logs should contain:
- AWB where operationally required.
- Conversation ID.
- Event type.
- Workflow state.
- Operation ID.
- Error category.
- Processing duration.

Do not log:
- Full phone numbers.
- Full addresses.
- TMS API keys.
- Gemini API keys.
- Sensitive raw customer messages unnecessarily.

## 16.4 Environment Variables

Example `.env.example`:

```env
APP_ENV=development
APP_PORT=8000

DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/dellivery

GEMINI_API_KEYS=key1,key2,key3
GEMINI_MODEL=gemini-2.5-flash-lite

TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net/
TMS_API_KEY=

EVAL_ENABLED=true

NDR_POLL_INTERVAL_SECONDS=60
REMINDER_INTERVAL_MINUTES=30

LOG_LEVEL=INFO
```

The Gemini model should be configurable rather than hardcoded throughout the codebase.
Use `gemini-2.5-flash-lite`.

`GEMINI_API_KEYS` is an ordered list of 10 or more keys. Rotate in that order.

1. On a quota error, try the next key.
2. After the last key fails, try key 1 again.
3. If key 1 has recharged, use it and continue down the list on later quota errors.
4. If key 1 is still limited, reply that the Gemini API quota is exhausted and that we will get back to the customer. Do not write to the TMS. Show this state in the Ops Console.
5. Do not block the HTTP request waiting for recharge.
6. The next request starts at key 1. If it works, keep using it until it limits, then move to the next key.
7. If key 1 is still limited on that next request, wait until it recharges and continue from key 1.

Do not commit `.env` files.

---

# 17. Evaluation Framework

## 17.1 Objective

Evaluate whether the agent correctly understands customer messages and executes the correct resolution workflow.

The supplied 300-conversation dataset should be used as an evaluation dataset.

Do not use it as the production source of truth.

Production NDRs must come from the live TMS.

## 17.2 Evaluation Metrics

Measure:

1. Intent classification accuracy.
2. Workflow selection accuracy.
3. Information extraction accuracy.
4. TMS action correctness.
5. Resolution rate.
6. Language correctness.
7. Confirmation handling accuracy.
8. Unsafe or incorrect action rate.
9. Human escalation rate.
10. Estimated Gemini cost per confirmed rescue.

## 17.3 Evaluation Method

For each test conversation:
1. Load the sample conversation.
2. Initialize the conversation state.
3. Submit customer messages in order.
4. Run the same production conversation engine.
5. Capture the predicted intent.
6. Capture the selected workflow.
7. Capture extracted fields.
8. Capture intended TMS operations.
9. Compare against expected outcomes.
10. Generate an evaluation report.

Use a mocked TMS for repeatable automated tests.

Also maintain integration tests against the actual sandbox where possible.

## 17.4 Cost per Rescue

Calculate:

`Cost per Rescue = Total AI and Communication Cost / Confirmed Rescues`

If communication integration is not available, report model-only estimated cost and label it clearly.

Do not count RTOs or opt-outs as rescues. Rescued shipments are NDRs with a TMS-confirmed recovery write (reattempt scheduled, address updated, or switched to prepaid).

---

# 18. Observability and Monitoring

The application should provide enough information to diagnose operational failures.

## 18.1 Structured Logs

Log:
- Request ID.
- AWB.
- Conversation ID.
- Workflow name.
- Workflow step.
- TMS operation ID.
- Gemini request duration.
- TMS request duration.
- Retry count.
- Error details.

Mask PII.

## 18.2 Operational Events

Record important events in the shipment timeline.

## 18.3 Error Categories

Use consistent error categories:

- TMS_AUTH_ERROR
- TMS_RATE_LIMIT
- TMS_TIMEOUT
- TMS_SERVER_ERROR
- TMS_VALIDATION_ERROR
- GEMINI_ERROR
- GEMINI_INVALID_OUTPUT
- DATABASE_ERROR
- WORKFLOW_VALIDATION_ERROR
- CUSTOMER_OPT_OUT
- HUMAN_ESCALATION

## 18.4 Failure Visibility

Failed operations must be visible in the Ops Console.

Do not silently swallow exceptions.

A failed TMS operation should have a clear state and next action.

---

# 19. Frontend Application Structure

Suggested structure:

```text
frontend/
  src/
    api/
      client.js
      conversations.js
      shipments.js
      ops.js

    components/
      layout/
        AppLayout.jsx
        Sidebar.jsx
        Header.jsx

      dashboard/
        MetricCard.jsx
        ActivityList.jsx

      shipments/
        ShipmentTable.jsx
        ShipmentFilters.jsx

      conversations/
        ConversationList.jsx
        ChatWindow.jsx
        MessageBubble.jsx
        MessageInput.jsx
        ConversationStatus.jsx

      timeline/
        Timeline.jsx
        TimelineEvent.jsx

      common/
        Loading.jsx
        EmptyState.jsx
        ErrorState.jsx
        StatusBadge.jsx

    pages/
      Dashboard.jsx
      Shipments.jsx
      Conversations.jsx
      ConversationDetail.jsx
      CustomerChat.jsx
      NotFound.jsx

    hooks/
      useConversation.js
      useShipments.js
      useDashboardMetrics.js

    utils/
      formatters.js
      constants.js

    App.jsx
    main.jsx
```

## 19.1 UI Design Direction

The interface should look like a modern logistics SaaS product.

Use:
- Clean layouts.
- Clear information hierarchy.
- Consistent spacing.
- Neutral backgrounds.
- Clear status indicators.
- Readable tables.
- Responsive layouts.
- Minimal unnecessary decoration.

The Ops Console should prioritize information density and operational clarity.

The customer chat should be simple and mobile-friendly.

Avoid building a generic admin template without adapting it to the delivery recovery workflow.

---

# 20. Backend Project Structure

```text
backend/
  app/
    main.py
    config.py

    api/
      eval.py
      customer.py
      ops.py
      webhooks.py
      health.py

    integrations/
      tms_client.py
      gemini_client.py

    agent/
      orchestrator.py
      prompts.py
      schemas.py
      intent_classifier.py
      response_generator.py

    workflows/
      base.py
      customer_not_reachable.py
      address_issue.py
      future_delivery.py
      customer_refused.py
      cod_not_ready.py

    services/
      ndr_ingestion_service.py
      shipment_service.py
      conversation_service.py
      message_service.py
      workflow_service.py
      tms_operation_service.py
      timeline_service.py
      reminder_service.py
      privacy_service.py
      metrics_service.py

    models/
      shipment.py
      ndr_event.py
      conversation.py
      message.py
      timeline.py
      tms_operation.py
      brand_config.py
      reminder.py

    schemas/
      shipment.py
      conversation.py
      message.py
      operations.py
      evaluation.py

    database/
      session.py
      base.py

    jobs/
      scheduler.py
      ndr_polling.py
      reminders.py

  migrations/
  tests/
  requirements.txt
```

Keep modules focused.

Do not put the entire application in `main.py`.

Do not create unnecessary abstractions or duplicate business logic across the API, agent and workflow layers.

---

# 21. Background Jobs

## 21.1 NDR Polling Job

Responsibilities:
- Run at the configured interval.
- Fetch all open NDR pages.
- Process new events.
- Update shipment records.
- Start conversations where appropriate.
- Record failures.

## 21.2 Reminder Job

Responsibilities:
- Find due reminders.
- Check conversation status.
- Check opt-out state.
- Check whether AI is enabled.
- Send exactly one reminder, 30 minutes after the last outbound message still waiting on the customer. See section 11.7.
- Mark reminder as sent.
- Record the timeline event.

## 21.3 Reconciliation Job

Periodically inspect TMS operations in `unknown` or pending reconciliation states.

For each operation:
1. Fetch shipment state or timeline.
2. Determine whether the action succeeded.
3. Update operation status.
4. Update conversation state if appropriate.
5. Escalate unresolved operations to Ops.

Do not blindly repeat a non-idempotent business action.

---

# 22. Testing Strategy

## 22.1 Unit Tests

Test:
- Date validation.
- Slot validation.
- Pincode validation behavior.
- Workflow transitions.
- Intent mapping.
- Confirmation requirements.
- Opt-out handling.
- Reminder eligibility.
- Idempotency key generation.
- PII masking.

## 22.2 Integration Tests

Test:
- TMS API client.
- Pagination.
- Rate limiting.
- Retry handling.
- TMS write-backs.
- Gemini structured extraction.
- Database persistence.
- Conversation lifecycle.

Mock external services where deterministic tests are required.

## 22.3 Workflow Tests

Test each of the five NDR workflows from start to finish.

Verify:
- Correct questions are asked.
- Required fields are collected.
- Confirmation is obtained.
- Correct TMS endpoint is called.
- The action is persisted.
- Correct response is sent.
- Timeline is updated.

## 22.4 API Tests

Test:
- All evaluation endpoints.
- Customer conversation APIs.
- Ops APIs.
- Webhook ingestion.
- Invalid requests.
- Missing conversations.
- Disabled evaluation endpoints.
- TMS failures.

## 22.5 Frontend Tests

Test:
- Dashboard metric rendering.
- Shipment filters.
- Conversation loading.
- Message sending.
- Status updates.
- Human takeover.
- AI resumption.
- Empty and error states.

## 22.6 End-to-End Tests

At minimum, implement one successful end-to-end test for each NDR reason.

Also test:
- STOP.
- No response and reminder.
- Human takeover.
- TMS failure.
- Lost TMS response.
- Customer changing a previously selected date.
- Invalid pincode.
- Explicit refusal.
- Repeated evaluation start for the same AWB.

---

# 23. Deployment Architecture

## 23.1 Development

Run locally:

- React frontend.
- FastAPI backend.
- PostgreSQL.
- APScheduler within the backend process.

Use Docker Compose for local PostgreSQL and optionally the backend/frontend.

## 23.2 Production Pilot

Suggested deployment:

| Component | Platform |
|---|---|
| Frontend | Vercel |
| Backend | Render |
| PostgreSQL | Supabase |
| LLM | Gemini API |
| TMS | Supplied sandbox |

## 23.3 Deployment Requirements

- Configure production environment variables.
- Run Alembic migrations.
- Configure CORS for the frontend domain.
- Configure backend health checks.
- Ensure background jobs run only in the intended worker process.
- Avoid running duplicate schedulers when scaling backend instances.
- Enable structured logs.
- Verify TMS connectivity.
- Verify Gemini connectivity.
- Test evaluation endpoints after deployment.

For the five-day pilot, a single backend instance is acceptable.

If scaling to multiple instances, move scheduled jobs to a dedicated worker and use shared coordination for rate limiting and job execution.

---

# 24. Implementation Plan

The application should be implemented in dependency order.

Do not start by building the entire frontend before the backend contracts and workflow behavior are established.

## Foundation and TMS Integration

### Tasks

1. Create repository structure.
2. Set up FastAPI.
3. Set up React + Vite + JavaScript.
4. Configure Tailwind CSS.
5. Configure PostgreSQL.
6. Set up SQLAlchemy.
7. Configure Alembic.
8. Create database models.
9. Implement TMS client.
10. Implement authentication to the external TMS.
11. Implement NDR pagination.
12. Implement retry and rate-limit handling.
13. Implement shipment fetching.
14. Implement idempotent TMS operation infrastructure.

### Deliverables

- Working backend.
- Working frontend.
- Database connection.
- TMS connectivity.
- NDR retrieval.
- Initial database migrations.

## AI Agent and Workflows

### Tasks

1. Integrate Gemini.
2. Define structured intent schema.
3. Implement intent classification.
4. Implement information extraction.
5. Implement language handling.
6. Implement conversation persistence.
7. Implement workflow state machine.
8. Implement all five NDR workflows.
9. Implement confirmation logic.
10. Implement TMS write-backs.
11. Implement timeline events.

### Deliverables

- Functional AI agent.
- Five working resolution workflows.
- Persistent conversation state.
- Confirmed TMS operations.

## Customer Chat and Ops Console

### Tasks

1. Build customer chat UI.
2. Build message components.
3. Implement conversation APIs.
4. Build Ops dashboard.
5. Build shipment table.
6. Build conversation list.
7. Build conversation detail page.
8. Build shipment timeline.
9. Implement takeover and resume.
10. Implement filters and search.

### Deliverables

- Working customer interface.
- Working operations interface.
- Human intervention functionality.

## Background Jobs and Evaluation

### Tasks

1. Implement NDR polling.
2. Implement webhook ingestion.
3. Implement reminders.
4. Implement opt-out.
5. Implement reconciliation.
6. Implement evaluation endpoints.
7. Build 300-conversation evaluation harness.
8. Add unit tests.
9. Add workflow tests.
10. Add integration tests.

### Deliverables

- Automated ingestion.
- Automated reminders.
- Evaluation API.
- Evaluation report.
- Test coverage for critical workflows.

## Hardening and Deployment

### Tasks

1. Test complete end-to-end workflows.
2. Fix integration failures.
3. Test TMS rate limiting.
4. Test duplicate event handling.
5. Test idempotency.
6. Test lost TMS responses.
7. Test human takeover.
8. Verify PII masking.
9. Verify STOP behavior.
10. Deploy frontend.
11. Deploy backend.
12. Configure database.
13. Verify production environment.
14. Prepare README and discovery documentation.

### Deliverables

- Deployed pilot.
- Working evaluation endpoints.
- Documentation.
- Test results.
- Demonstrable end-to-end product.

---

# 25. Acceptance Criteria

The project is considered complete when the following requirements are satisfied.

## NDR Ingestion

- [ ] System can fetch open NDRs from TMS.
- [ ] Pagination works correctly.
- [ ] Duplicate NDR processing is prevented.
- [ ] Shipment details are synchronized.
- [ ] New eligible NDRs create conversations.
- [ ] Webhook ingestion uses the same processing service.

## Customer Conversation

- [ ] Customer can open a conversation.
- [ ] Messages persist in PostgreSQL.
- [ ] AI replies using the correct language.
- [ ] Conversation state survives restarts.
- [ ] The agent does not repeatedly ask for known information.

## Agent Workflows

- [ ] CUSTOMER_NOT_REACHABLE works.
- [ ] ADDRESS_ISSUE works.
- [ ] FUTURE_DELIVERY_REQUESTED works.
- [ ] CUSTOMER_REFUSED works.
- [ ] COD_NOT_READY works.
- [ ] All required customer confirmations are enforced.
- [ ] Invalid dates are rejected.
- [ ] Invalid or unserviceable pincodes are rejected.
- [ ] Ambiguous refusal never triggers RTO.
- [ ] An explicit "I never ordered this, cancel it" plus confirmation calls RTO.
- [ ] An unsure "not my order" goes to human review and does not call RTO.
- [ ] A confirmed address update completes the workflow with only the `address_update` TMS write (no extra reattempt).
- [ ] Abuse sends one polite close and an ops contact, writes nothing to TMS, and closes.
- [ ] The first off-topic message redirects back to the workflow. The second unclear message goes to human review.
- [ ] A discount or refund ask is refused, then offered as reattempt or return, with a TMS write only after a confirmed choice.
- [ ] STOP prevents future automated messages.
- [ ] Refunds, discounts, compensation, and free delivery are never promised.
- [ ] Missing `preferred_language` does not trigger a language menu; the workflow starts immediately and replies in the customer's language.
- [ ] One reminder is scheduled 30 minutes after the last unanswered outbound message.
- [ ] Eval conversations write to TMS with the key stored on that conversation.

## TMS Integration

- [ ] All TMS calls use the centralized client.
- [ ] Rate limiting is implemented.
- [ ] Retry behavior is implemented.
- [ ] Pagination is implemented.
- [ ] Write operations use stable idempotency keys.
- [ ] Lost responses are reconciled.
- [ ] Unconfirmed operations are not reported as successful.

## Ops Console

- [ ] Dashboard metrics are visible.
- [ ] Shipment list is searchable.
- [ ] Filters work.
- [ ] Conversation history is visible.
- [ ] Timeline is visible.
- [ ] Human takeover works.
- [ ] AI resumption works.
- [ ] Failed TMS operations are visible.

## Evaluation

- [ ] Evaluation API can start a conversation using AWB.
- [ ] Evaluation API can process customer messages.
- [ ] Evaluation API uses the production conversation engine.
- [ ] Evaluation endpoints are disabled when `EVAL_ENABLED=false`.
- [ ] Evaluation endpoints require no application authentication.
- [ ] The 300-conversation evaluation harness produces a report.

## Engineering

- [ ] Frontend uses JavaScript, not TypeScript.
- [ ] Backend uses FastAPI.
- [ ] PostgreSQL is the persistent database.
- [ ] Database migrations work.
- [ ] Gemini credentials remain server-side.
- [ ] TMS credentials are not exposed.
- [ ] PII is masked in prompts and logs.
- [ ] Application has health checks.
- [ ] README explains setup and deployment.

---

# 26. Engineering Rules for AI IDE Implementation

The AI IDE must follow these instructions while implementing the project.

## 26.1 Architecture

- Build a modular monolith.
- Keep API routes thin.
- Put business logic in services.
- Keep TMS logic in one integration client.
- Keep AI logic separate from workflow execution.
- Keep workflows independently testable.
- Use PostgreSQL for persistent state.
- Use async I/O for external requests.

## 26.2 Code Quality

- Use clear naming.
- Avoid unnecessary abstractions.
- Avoid duplicated business logic.
- Add type hints in Python.
- Use Pydantic schemas for API boundaries.
- Use proper exception handling.
- Use structured logging.
- Write tests alongside critical functionality.
- Keep configuration in environment variables.

## 26.3 AI Safety

- Never let Gemini execute arbitrary tools.
- Never execute an action based only on an unvalidated model response.
- Validate all extracted fields.
- Require confirmation for irreversible or important actions.
- Never assume customer agreement.
- Never claim TMS success without verification.
- Escalate uncertain situations.

## 26.4 Frontend Quality

- Use reusable React components.
- Keep API calls in dedicated service modules.
- Use TanStack Query for server state.
- Implement loading, empty and error states.
- Make customer chat mobile-friendly.
- Make the Ops Console responsive.
- Avoid embedding business rules in React components.

## 26.5 Development Discipline

- Implement in the order specified in the implementation plan.
- Run migrations after schema changes.
- Run relevant tests after every major module.
- Do not leave mocked functionality in production paths.
- Do not silently replace real TMS integration with local fixtures.
- Do not claim an endpoint works without testing it.
- Keep `.env.example` updated.
- Document any implementation deviation from this PRD.

## 26.6 Explicitly Forbidden Scope Creep

Do not introduce these technologies or concepts without a demonstrated requirement:

- MongoDB.
- Vector databases.
- Kafka.
- Kubernetes.
- Redis for the initial single-instance pilot.
- Microservices.
- Customer IDs.
- Customer authentication.
- Staff authentication.
- RBAC.
- JWT.
- Separate evaluation agent.
- Any agent framework other than LangChain and LangGraph. Those two are required by section 9.1.

---

# 27. Final Product Definition

The final product is a complete NDR recovery application with three main layers:

**1. Customer Experience**

A multilingual conversational interface that helps customers resolve delivery failures.

**2. AI and Backend Orchestration**

A Gemini-powered understanding layer combined with deterministic Python workflows, persistent state, business validation and reliable TMS integration.

**3. Operations Experience**

An Ops Console that provides visibility into shipments, conversations, recovery progress, timeline events, failures and human intervention.

The core workflow is:

**NDR detected → Conversation created → Customer contacted → Intent understood → Information collected → Customer confirmation → TMS updated → Outcome verified → Conversation resolved → Metrics updated.**

The system must prioritize reliable delivery recovery over conversational sophistication. A simple, predictable workflow that correctly updates the TMS is more valuable than an advanced agent that produces convincing messages but cannot reliably execute delivery operations.

**Definition of success:** A customer can resolve a delivery failure through conversation without manual operations intervention, the correct action is confirmed in the TMS, and the complete process is visible and auditable in the Ops Console.

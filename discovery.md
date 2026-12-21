# Dellivery NDR Rescue — Discovery Note

## 1. Problem Statement

Dellivery supports approximately 2,000 D2C brands. Around 18% of Cash on Delivery (COD) orders fail on the first delivery attempt. Failed deliveries generate Non-Delivery Reports (NDRs), which can eventually result in Return to Origin (RTO).

Each RTO costs approximately ₹150–₹200 in logistics and operational expenses. A significant number of these failures may be preventable if customers are contacted promptly and given a convenient way to resolve delivery issues.

The goal of this pilot is to build an AI-powered NDR Rescue system that automatically contacts customers, understands why delivery failed, collects the required information, and coordinates a re-attempt through the existing Transport Management System (TMS).

## 2. Users

| User | Responsibilities / Needs |
|---|---|
| Customer | Understand the failed delivery, communicate the issue, and choose a suitable resolution. |
| Operations Team | Monitor failed deliveries, track conversations, intervene when necessary, and handle unresolved cases. |
| Operations Manager | Monitor NDR resolution, re-attempt success, RTO reduction, and overall pilot performance. |
| Dellivery / Brand Team | Configure brand-specific messaging and monitor delivery recovery performance. |

## 3. Today's Process

The typical NDR handling process involves the following steps:

1. A courier partner attempts delivery but cannot complete it.
2. The courier partner generates an NDR with a reason, such as customer unavailable, address issue, future delivery request, customer refusal, or COD payment not ready.
3. The NDR is recorded in the TMS.
4. The operations team reviews the failed delivery and attempts to contact the customer through manual calls or messages.
5. The customer communicates the issue and provides updated delivery instructions.
6. The operations team coordinates with the courier partner and updates the TMS with the appropriate action.
7. The shipment is scheduled for another delivery attempt or marked for RTO when delivery cannot be recovered.

### Current Challenges

- Manual customer follow-ups consume significant operational time.
- Customers may not respond to calls or messages.
- Language differences can make communication difficult.
- Address corrections and delivery preferences require manual coordination.
- Delayed follow-ups reduce the chances of successful re-delivery.
- Operations teams have limited visibility into conversation outcomes and recovery performance.

## 4. Success Metrics

The pilot will measure both operational efficiency and delivery recovery.

| Metric | Definition | Target / Measurement |
|---|---|---|
| RTO Rate | Shipments returned to origin divided by shipments reaching the relevant delivery outcome cohort. | Reduce compared with baseline. |
| Re-attempt Success Rate | Successful deliveries after an NDR re-attempt divided by shipments for which a re-attempt was initiated. | Increase compared with baseline. |
| NDR Resolution Rate | NDR cases resolved through a confirmed customer decision and corresponding action. | Track percentage of eligible NDRs resolved. |
| Customer Contact Rate | NDR cases where the customer responds divided by cases contacted. | Track engagement. |
| Rescue Rate | NDR shipments successfully delivered after intervention divided by eligible NDR shipments contacted. | Maximize recoveries. |
| Time to Resolution | Time between NDR detection and confirmed resolution. | Minimize average time. |
| Cost per Rescue | Operational and technology cost divided by successfully rescued shipments. | Track pilot economics. |

Baseline values will be collected from available TMS data. Final improvement targets will be established after analysing the pilot results.

## 5. Pilot Scope

The five-day pilot will include:

- Integration with the provided mock TMS to fetch NDRs and shipment details.
- Automated customer conversations through a WhatsApp-style web chat interface.
- Multilingual communication in English, Hindi, Hinglish, and Tamil.
- AI-based identification of NDR reasons and customer intent.
- Reason-specific resolution workflows:
  - **Customer not reachable:** Ask for a convenient delivery time.
  - **Address issue:** Collect corrected address, landmark, and pincode; validate the pincode before updating.
  - **Future delivery requested:** Collect a preferred delivery date and time slot.
  - **Customer refused:** Understand the reason and proceed with the appropriate resolution or RTO workflow.
  - **COD not ready:** Offer the option to switch to prepaid.
- Customer confirmation before executing relevant TMS actions.
- TMS write-backs for re-attempt, address correction, payment-mode changes, RTO, and opt-out.
- One reminder for customers who do not respond.
- STOP handling to record opt-out and prevent further communication.
- Operations Console with NDR lists, filters, conversation history, shipment timelines, metrics, and human takeover.
- API resilience through pagination, rate limiting, retries, backoff, and idempotent write-backs.
- Evaluation using the provided sample conversation dataset.

## 6. Non-Scope

The following are excluded from the five-day pilot:

- Building a new logistics or Transport Management System.
- Real courier partner integrations beyond the provided mock TMS.
- Actual WhatsApp Business API integration; a WhatsApp-style web chat will be used.
- Automated outbound voice calls.
- Refunds, discounts, compensation, or payment collection.
- Predictive delivery-failure models.
- Training or fine-tuning a custom language model.
- Complex multi-level user permissions or authentication.
- Large-scale production deployment and multi-region infrastructure.

## 7. Risks and Mitigation

| Risk | Mitigation |
|---|---|
| Incorrect AI interpretation of customer intent | Use structured intent extraction, predefined workflows, validation, and confirmation before TMS actions. |
| Incorrect address or pincode | Validate pincode through the TMS and collect a landmark before submitting address corrections. |
| TMS downtime or rate limits | Implement bounded retries, exponential backoff, timeouts, and rate limiting. |
| Duplicate TMS actions | Use stable idempotency keys and maintain an operation history. |
| TMS succeeds but response is lost | Reconcile shipment state before retrying; never claim success without confirmation. |
| Customer uses an unsupported language | Ask for clarification or route the case to the operations team. |
| Customer does not respond | Send one reminder and then mark the case for operations follow-up. |
| PII exposure | Mask customer phone numbers and other personal information before sending prompts to the LLM or writing application logs. |
| Incorrect promises by AI | Restrict the agent from promising refunds, discounts, or unsupported delivery guarantees. |
| Duplicate or stale NDR events | Deduplicate using NDR identifiers and maintain shipment synchronization status. |

## 8. Pilot Outcome

The pilot will demonstrate whether an AI-driven, multilingual NDR resolution workflow can reduce manual operations effort, improve re-attempt success, and prevent avoidable RTOs.

The primary outcome is a working system that detects NDRs, communicates with customers, executes validated delivery-resolution actions through the TMS, and gives operations teams visibility into every case.

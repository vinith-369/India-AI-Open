
---
trigger: always_on
description: Keep PRD.md and architecture.md synchronized with every meaningful product logic, business logic, system design, or architecture change.
---

# Documentation Synchronization Rule

## Primary Requirement

Treat `PRD.md` and `architecture.md` as mandatory, continuously maintained project documentation.

Whenever you make a change that affects the product's behavior, business logic, system design, architecture, or technical implementation, you MUST update the relevant documentation in the SAME task.

Never leave the documentation outdated after completing an implementation.

## 1. Before Making Changes

Before implementing any feature or modifying existing functionality:

1. Read the relevant sections of `PRD.md`.
2. Read the relevant sections of `architecture.md`.
3. Understand the existing requirements, design decisions, system boundaries, and implementation.
4. Identify whether the proposed change modifies existing documented behavior or introduces a new design decision.
5. If the requested implementation conflicts with existing documentation, identify the conflict and resolve it before proceeding. Do not silently ignore existing requirements.

## 2. When Documentation Must Be Updated

Update documentation whenever changes affect any of the following:

- Application architecture or component boundaries.
- Backend or frontend responsibilities.
- Business logic, workflows, or decision-making rules.
- API endpoints, request/response contracts, or integrations.
- Database schema, entities, relationships, or data ownership.
- Data flow between services or components.
- AI agents, LLM interactions, prompts, tools, or orchestration.
- TMS integration and external service communication.
- Background jobs, webhooks, polling, and event processing.
- Error handling, retries, timeouts, and idempotency.
- State management and lifecycle transitions.
- Authentication, authorization, and security design.
- Infrastructure, deployment, caching, and scalability.
- New features, removed features, or changed requirements.
- Edge cases that change system behavior.

## 3. Which File to Update

### PRD.md

Update PRD.md when a change affects:

- Product requirements and functionality.
- User journeys and interaction flows.
- Business rules and expected behavior.
- Functional and non-functional requirements.
- Feature scope and acceptance criteria.
- Normal flows and edge cases.
- Customer chat and operations dashboard behavior.
- Product-level decisions.

### architecture.md

Update architecture.md when a change affects:

- System architecture and design decisions.
- Component responsibilities and boundaries.
- Service communication and data flow.
- Database design and data models.
- API design and contracts.
- Technology stack and dependencies.
- AI agent architecture and orchestration.
- TMS integration.
- Reliability, performance, scalability, and deployment.
- Error handling and infrastructure decisions.

If a change affects both product behavior and system architecture, update BOTH files.

## 4. Implementation Workflow

For every meaningful change, follow this sequence:

1. Inspect existing documentation.
2. Understand the requested change.
3. Identify impacted components and requirements.
4. Implement the change.
5. Run relevant tests and validate the implementation.
6. Update PRD.md and/or architecture.md.
7. Verify that the documentation accurately reflects the actual implementation.
8. Report the code changes, tests, and documentation updates.

Documentation updates are part of implementation completion, not optional follow-up work.

## 5. Documentation Quality Rules

- Keep documentation aligned with the actual codebase.
- Describe implemented behavior, not imagined or planned behavior.
- Do not remove existing valid requirements unnecessarily.
- Do not duplicate entire sections when a small update is sufficient.
- Modify existing sections where possible.
- Add new sections when introducing new functionality or architecture.
- Remove or mark obsolete decisions when they are no longer applicable.
- Keep API names, database fields, component names, and workflows accurate.
- Do not introduce contradictions between PRD.md and architecture.md.
- Preserve useful historical context when changing major design decisions.

## 6. Important Exceptions

Documentation updates are not required for changes that have no impact on product behavior, architecture, business logic, interfaces, or technical design.

Examples:
- Formatting-only changes.
- Typographical corrections in code.
- Variable renaming without behavioral impact.
- Non-functional code cleanup.
- Test-only changes that do not alter implementation or requirements.

When uncertain whether a change affects documentation, inspect both files and update them if necessary.

## 7. Final Completion Checklist

Before declaring a task complete, verify:

- [ ] Implementation matches the intended requirements.
- [ ] Relevant tests have been executed.
- [ ] PRD.md reflects changed product behavior.
- [ ] architecture.md reflects changed technical design.
- [ ] Both documents are consistent with each other.
- [ ] No outdated descriptions or contradictory decisions remain.

Never claim documentation was updated unless you actually modified and verified the files.
